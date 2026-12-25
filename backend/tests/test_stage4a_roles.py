from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from backend.app.auth.capabilities import CAPABILITIES, allowed
from backend.app.auth.service import hash_session_token
from backend.app.db.models import Membership, Project, UserSession
from backend.app.db.session import get_admin_session, get_tenant_session
from backend.tests.test_run_admission_integration import workspaces  # noqa
from backend.tests.test_stage4_routes import ROUTES
from sqlalchemy import select, text


@pytest.mark.asyncio
async def test_role_matrix(workspaces):
    client, [(org, project, env, headers), (_, _, _, peer)] = workspaces
    for role in ("owner", "admin", "member", "expired"):
        async with get_admin_session() as db:
            member = await db.scalar(select(Membership).filter_by(org_id=org))
            if role == "expired":
                session = await db.scalar(select(UserSession).filter_by(active_org_id=org, revoked_at=None))
                session.expires_at = datetime.now(UTC) - timedelta(seconds=5)
            else:
                member.role = role
                await db.flush()
                if role != "owner":
                    token = uuid4().hex
                    db.add(UserSession(user_id=member.user_id, active_org_id=org, token_hash=hash_session_token(token),
                                       expires_at=datetime.now(UTC) + timedelta(hours=1)))
                    headers = {"Authorization": "Bearer " + token}
        for key, gate in ROUTES.items():
            if gate == "custom":
                continue
            method, path = key.split()
            path = path.replace("{project_id}", str(project)).replace("{env_id}", str(env))
            if role == "expired" or gate == "require_admin" or gate in CAPABILITIES and not allowed(role, gate):
                result = await client.request(method, path, headers=headers, json={})
                assert result.status_code == (401 if role == "expired" else 403), (role, key, result.status_code)
        if role != "expired":
            assert (await client.get(f"/api/projects/{project}", headers=headers)).status_code == 200
            assert (await client.get(f"/api/projects/{project}", headers=peer)).status_code == 404
            if role != "member":
                assert (await client.get("/api/billing/summary", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_restricted_admission(workspaces):
    _, [(org, project, *_), (peer, *_)] = workspaces
    async with get_tenant_session(org) as db:
        assert await db.scalar(text("SELECT NOT rolbypassrls AND NOT rolsuper FROM pg_roles WHERE rolname=current_user"))
        assert (await db.scalars(select(Project.id))).all() == [project]
        check = text("SELECT public.cl_can_commit(:tenant,1,900000000,900000000)")
        assert await db.scalar(check, {"tenant":org})
        assert not await db.scalar(check, {"tenant":peer})
        assert not await db.scalar(text("SELECT public.cl_can_commit(:tenant,2,100,1)"), {"tenant":org})
    async with get_admin_session() as db:
        sid = await db.scalar(select(UserSession.id).filter_by(active_org_id=org))
    for workspace in (peer, org):
        async with get_tenant_session(workspace) as db:
            ok = await db.scalar(text("SELECT public.cl_checkout(:sid,:digest,:checkout,'plan','slug')"),
                                 dict(sid=sid, digest=uuid4().hex*2, checkout=uuid4().hex))
            assert ok == (workspace == org)
            assert not await db.scalar(text("SELECT has_table_privilege('billing_checkout_intents','SELECT')"))


@pytest.mark.asyncio
async def test_health_during_resolution_and_revocation(workspaces, monkeypatch):
    import asyncio
    import time

    from backend.app.security import egress_proxy as proxy
    client, _ = workspaces
    server = proxy.EgressProxyServer()
    server.register_run(proxy.EgressScopePolicy("local", {"example.test"}))
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()

    def resolve(url):
        loop.call_soon_threadsafe(entered.set)
        time.sleep(5)
        return object()

    monkeypatch.setattr(proxy, "validate_and_pin_url", resolve)
    task = asyncio.create_task(server._check_policy_and_pin("local", "https://example.test/"))
    await asyncio.wait_for(entered.wait(), 1)
    start = time.monotonic()
    assert (await client.get("/health")).status_code == 200
    assert time.monotonic() - start < .1 and not task.done()
    server.abort_run("local")
    with pytest.raises(proxy.SSRFBlockedError, match="revoked"):
        await task


@pytest.mark.asyncio
async def test_mailbox_alone_never_links_provider(workspaces):
    from backend.app.auth.service import upsert_google_user_and_create_session
    from backend.app.db.models import User
    from fastapi import HTTPException
    _, [(org, *_), _] = workspaces
    async with get_admin_session() as db:
        user = await db.scalar(select(User).join(Membership, Membership.user_id == User.id)
                               .where(Membership.org_id == org))
        user.google_sub = None
        email = user.email
    for subject, expected in ((uuid4().hex, 409), ("", 403)):
        with pytest.raises(HTTPException) as exc:
            await upsert_google_user_and_create_session(email=email, google_sub=subject, name="Test", avatar_url=None)
        assert exc.value.status_code == expected
    async with get_admin_session() as db:
        assert (await db.get(User, user.id)).google_sub is None


@pytest.mark.asyncio
async def test_admit_credit_partitions_and_reject_before_queue(workspaces, monkeypatch):
    from backend.app.db.models import DomainVerification, DurableJob, Environment, Organization, Run
    from backend.app.llm.allocation import COMPLEX, MASTER, MIN_DECISIONS, VERIFICATION, Allocation, check_wallet
    from backend.app.orchestrator import admission
    from fastapi import HTTPException

    _, accounts = workspaces
    price = MIN_DECISIONS * COMPLEX
    policy = admission.get_settings().model_copy(update=dict(app_env="production",
        max_experiment_budget_usd=1000, max_workspace_cost_usd=1000, max_run_cost_usd=1000))
    monkeypatch.setattr(admission, "get_settings", lambda: policy)
    for (org, _, env, _), count in zip(accounts, (1, 20), strict=True):
        async with get_admin_session() as db:
            (await db.get(Organization, org)).credit_balance = 20
            target = await db.get(Environment, env)
            target.is_verified = True
            db.add(DomainVerification(org_id=org, environment_id=env, status="verified", verified_at=datetime.now(UTC),
                                      target_host=target.origin_host, method="dns_txt", token=uuid4().hex))
        async with get_tenant_session(org) as db:
            args = dict(org_id=org, environment_id=env, agent_count=count, concurrency=1, request_key=uuid4().hex)
            original = (await db.get(Organization, org)).credit_balance
            policy.inference_micros_per_credit = 1
            with pytest.raises(HTTPException) as exc:
                await admission.admit_funded_run(db, **args)
            assert exc.value.status_code == 402
            assert not await db.scalar(select(DurableJob.id).filter_by(org_id=org))
            assert not await db.scalar(select(Run.id).filter_by(org_id=org))
            assert (await db.get(Organization, org)).credit_balance == original
            policy.inference_micros_per_credit = price
            run = await admission.admit_funded_run(db, **args)
            assert run.credits_reserved == count and run.inference_ceiling_micros == MASTER + VERIFICATION + price * count
            wallet = Allocation(count, run.inference_ceiling_micros)
            run.status = "running"
            for bucket in ("discovery", "judge"):
                # Provider attempts are readable only by the control role, exactly as the gateway uses it.
                async with get_admin_session() as control:
                    with pytest.raises(ValueError):
                        await check_wallet(control, run, bucket, wallet.limit(bucket, None) + 1)
