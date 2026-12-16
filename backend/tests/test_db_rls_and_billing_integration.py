"""PostgreSQL 16 integration tests: forced RLS isolation, cache isolation, Whop double-grant guard & job queue."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid

import pytest
from backend.app.api.runs_routes import CreateRunRequest, create_run
from backend.app.auth.service import AuthContext
from backend.app.billing.ledger import (
    InsufficientCreditsError,
    process_whop_webhook_idempotently,
    reserve_credits_for_run,
    settle_run_credits,
)
from backend.app.billing.whop import verify_whop_webhook_signature
from backend.app.db.models import (
    CreditLedgerEntry,
    DurableJob,
    Environment,
    Membership,
    Organization,
    Project,
    Run,
    User,
)
from backend.app.db.session import get_admin_session, get_tenant_session, reset_engines
from backend.app.orchestrator.queue import DurableJobQueue
from fastapi import HTTPException
from sqlalchemy import select


def _sign_whop(webhook_id: str, ts: int, body: bytes, secret: str) -> dict[str, str]:
    msg = f"{webhook_id}.{ts}.".encode() + body
    sig = base64.b64encode(hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).digest()).decode("ascii")
    return {
        "webhook-id": webhook_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": f"v1,{sig}",
    }


@pytest.mark.integration
@pytest.mark.asyncio
async def test_postgres_forced_rls_and_whop_idempotency_and_credit_ledger() -> None:
    reset_engines()
    uid_a = uuid.uuid4()
    uid_b = uuid.uuid4()
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    proj_a = uuid.uuid4()
    proj_b = uuid.uuid4()

    async with get_admin_session() as db:
        db.add(User(id=uid_a, email=f"a-{uid_a.hex[:6]}@example.com", name="Org A Owner"))
        db.add(User(id=uid_b, email=f"b-{uid_b.hex[:6]}@example.com", name="Org B Owner"))
        await db.flush()
        db.add(Organization(id=org_a, name="Org A", slug=f"orga-{org_a.hex[:6]}", owner_user_id=uid_a, credit_balance=0))
        db.add(Organization(id=org_b, name="Org B", slug=f"orgb-{org_b.hex[:6]}", owner_user_id=uid_b, credit_balance=0))
        await db.flush()
        db.add(Project(id=proj_a, org_id=org_a, name="A Project", primary_url="https://a.example.com"))
        db.add(Project(id=proj_b, org_id=org_b, name="B Project", primary_url="https://b.example.com"))
        await db.flush()

    # 1. Verify forced PostgreSQL RLS as crowdlens_app (non-superuser, NOBYPASSRLS)
    async with get_tenant_session(org_a) as db_a:
        rows_a = (await db_a.execute(select(Project))).scalars().all()
        ids_a = {r.id for r in rows_a}
        assert proj_a in ids_a
        assert proj_b not in ids_a  # Tenant B is completely invisible!

    async with get_tenant_session(org_b) as db_b:
        rows_b = (await db_b.execute(select(Project))).scalars().all()
        ids_b = {r.id for r in rows_b}
        assert proj_b in ids_b
        assert proj_a not in ids_b

    # 2. Verify Whop webhook double-grant prevention across payment.succeeded + membership.activated + duplicate replay
    secret = "ws_integration_secret_12345"
    now = int(time.time())
    pay_payload = json.dumps(
        {
            "type": "payment.succeeded",
            "data": {
                "id": f"pay_{org_a.hex[:10]}",
                "payment_id": f"pay_{org_a.hex[:10]}",
                "membership_id": f"mem_{org_a.hex[:10]}",
                "metadata": {"crowdlens_org_id": str(org_a), "crowdlens_plan_slug": "builder"},
            },
        }
    ).encode("utf-8")
    evt1 = verify_whop_webhook_signature(
        raw_body=pay_payload, headers=_sign_whop(f"wh_{org_a.hex[:8]}_1", now, pay_payload, secret), secret=secret, now_ts=now
    )

    act_payload = json.dumps(
        {
            "type": "membership.activated",
            "data": {
                "id": f"mem_{org_a.hex[:10]}",
                "membership_id": f"mem_{org_a.hex[:10]}",
                "payment_id": f"pay_{org_a.hex[:10]}",
                "metadata": {"crowdlens_org_id": str(org_a), "crowdlens_plan_slug": "builder"},
            },
        }
    ).encode("utf-8")
    evt2 = verify_whop_webhook_signature(
        raw_body=act_payload, headers=_sign_whop(f"wh_{org_a.hex[:8]}_2", now, act_payload, secret), secret=secret, now_ts=now
    )

    async with get_admin_session() as db:
        r1 = await process_whop_webhook_idempotently(db, event=evt1, raw_body=pay_payload)
        assert r1["processed"] is True
        # Exact same webhook_id replayed -> ignored
        r1_dup = await process_whop_webhook_idempotently(db, event=evt1, raw_body=pay_payload)
        assert r1_dup["duplicate"] is True
        # Paired membership.activated -> updates subscription status WITHOUT double-granting 120 credits!
        r2 = await process_whop_webhook_idempotently(db, event=evt2, raw_body=act_payload)
        assert r2["processed"] is True

    async with get_admin_session() as db:
        org_row = (await db.execute(select(Organization).where(Organization.id == org_a))).scalar_one()
        assert org_row.credit_balance == 120
        assert org_row.plan_slug == "builder"

        # 3. Verify atomic reserve & refund settlement
        run_uuid = uuid.uuid4()
        from backend.app.db.models import Environment, Run

        env_a = Environment(org_id=org_a, project_id=proj_a, name="Stage", base_url="http://127.0.0.1:8765/saas", origin_host="127.0.0.1:8765")
        db.add(env_a)
        await db.flush()
        db.add(Run(id=run_uuid, org_id=org_a, project_id=proj_a, environment_id=env_a.id, agent_count=20))
        await db.flush()

        bal_after_res = await reserve_credits_for_run(db, org_id=org_a, run_id=run_uuid, credits_needed=20)
        assert bal_after_res == 100
        await settle_run_credits(db, org_id=org_a, run_id=run_uuid, credits_reserved=20, credits_consumed=12)
        org_row2 = (await db.execute(select(Organization).where(Organization.id == org_a))).scalar_one()
        assert org_row2.credit_balance == 108  # 8 unused refunded!

        with pytest.raises(InsufficientCreditsError):
            await reserve_credits_for_run(db, org_id=org_a, run_id=uuid.uuid4(), credits_needed=500)

        # 4. Verify refund revokes exact granted amount (120)
        ref_payload = json.dumps(
            {
                "type": "payment.refunded",
                "data": {
                    "id": f"pay_{org_a.hex[:10]}",
                    "payment_id": f"pay_{org_a.hex[:10]}",
                    "membership_id": f"mem_{org_a.hex[:10]}",
                    "metadata": {"crowdlens_org_id": str(org_a)},
                },
            }
        ).encode("utf-8")
        evt_ref = verify_whop_webhook_signature(
            raw_body=ref_payload, headers=_sign_whop(f"wh_{org_a.hex[:8]}_3", now, ref_payload, secret), secret=secret, now_ts=now
        )
        await process_whop_webhook_idempotently(db, event=evt_ref, raw_body=ref_payload)
        org_row3 = (await db.execute(select(Organization).where(Organization.id == org_a))).scalar_one()
        assert org_row3.plan_slug == "instant_audit"
        assert org_row3.credit_balance == 0

    # 5. Verify DurableJobQueue SKIP LOCKED enqueue & claim
    jq = DurableJobQueue(worker_id="test-worker")
    jid = await jq.enqueue(org_id=org_a, run_id=None, job_type="test_ping", payload={"ok": True})
    claimed = await jq.claim_next_job()
    assert claimed is not None and claimed.id == jid
    await jq.complete_job(jid)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_create_run_does_not_reserve_credits_when_baseline_is_invalid() -> None:
    reset_engines()
    user_id = uuid.uuid4()
    org_id = uuid.uuid4()
    project_id = uuid.uuid4()

    async with get_admin_session() as db:
        user = User(id=user_id, email=f"run-owner-{user_id.hex[:6]}@example.com", name="Run Owner")
        org = Organization(
            id=org_id,
            name="Run Org",
            slug=f"run-org-{org_id.hex[:6]}",
            owner_user_id=user_id,
            credit_balance=5,
            reserved_credits=0,
        )
        db.add(user)
        await db.flush()
        db.add(org)
        await db.flush()
        db.add(Membership(org_id=org_id, user_id=user_id, role="owner"))
        project = Project(id=project_id, org_id=org_id, name="Run Project", primary_url="https://run.example.com")
        db.add(project)
        await db.flush()
        env = Environment(
            org_id=org_id,
            project_id=project_id,
            name="Primary",
            base_url="https://run.example.com",
            origin_host="run.example.com",
            mode="observe",
        )
        db.add(env)
        await db.flush()
        env_id = env.id

    auth = AuthContext(user=user, org=org, role="owner", session_id=uuid.uuid4())
    async with get_tenant_session(org_id) as tenant_db:
        with pytest.raises(HTTPException) as exc_info:
            await create_run(
                CreateRunRequest(environment_id=env_id, agent_count=2, baseline_run_id=uuid.uuid4()),
                auth=auth,
                db=tenant_db,
            )
        assert exc_info.value.status_code == 404

    async with get_admin_session() as db:
        org_after = (await db.execute(select(Organization).where(Organization.id == org_id))).scalar_one()
        assert org_after.credit_balance == 5
        assert org_after.reserved_credits == 0
        assert (await db.execute(select(CreditLedgerEntry).where(CreditLedgerEntry.org_id == org_id))).first() is None
        assert (await db.execute(select(Run).where(Run.org_id == org_id))).first() is None
        assert (await db.execute(select(DurableJob).where(DurableJob.org_id == org_id))).first() is None

    async with get_tenant_session(org_id) as tenant_db:
        result = await create_run(
            CreateRunRequest(environment_id=env_id, agent_count=2),
            auth=auth,
            db=tenant_db,
        )
    run_id = uuid.UUID(str(result["id"]))

    async with get_admin_session() as db:
        org_after_success = (await db.execute(select(Organization).where(Organization.id == org_id))).scalar_one()
        assert org_after_success.credit_balance == 3
        assert org_after_success.reserved_credits == 2
        assert (await db.execute(select(Run).where(Run.id == run_id))).scalar_one().credits_reserved == 2
        assert (
            await db.execute(select(CreditLedgerEntry).where(CreditLedgerEntry.org_id == org_id))
        ).scalar_one().reference_id == str(run_id)
        queued_job = (await db.execute(select(DurableJob).where(DurableJob.run_id == run_id))).scalar_one()
        assert queued_job.status == "pending"
        assert queued_job.payload_json == {"run_id": str(run_id)}
