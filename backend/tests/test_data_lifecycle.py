"""Customer data ends when it should, notifications survive failure, and conditions that need a person are raised."""
import asyncio
import base64
import contextlib
import hashlib
import hmac
import os
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from backend.app.db.models import (
    AgentSession,
    AgentStep,
    Artifact,
    CreditLedgerEntry,
    DurableJob,
    Finding,
    FindingCluster,
    HumanCompanionTask,
    Membership,
    Organization,
    OutboundWebhook,
    Persona,
    Project,
    Run,
    ScheduledRun,
    Subscription,
    User,
    UserSession,
)
from backend.app.db.session import get_admin_session, get_tenant_session
from backend.app.evidence.store import EvidenceStore, index_artifact
from backend.app.orchestrator import health, lifecycle, maintenance, webhooks
from backend.tests.test_run_admission_integration import workspaces  # noqa
from fastapi import HTTPException
from sqlalchemy import func, select, text

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def finished_run(store, org, project, env, *, days, status="completed"):
    """A run with one row in every table that evidence reaches, and its bytes on disk."""
    ended = datetime.now(UTC) - timedelta(days=days)
    async with get_admin_session() as db:
        run = Run(org_id=org, project_id=project, environment_id=env, status=status, completed_at=ended,
                  summary_json={"finding_counts": {"total": 1}}, manifest_json={"artifacts": []}, manifest_signature="v")
        db.add(run)
        await db.flush()
        persona = Persona(org_id=org, run_id=run.id, name="P", segment_id="s", narrative_json={},
                          behavioral_profile_json={}, mission_json={})
        cluster = FindingCluster(org_id=org, project_id=project, signature=uuid.uuid4().hex, title="t",
                                 category="functional")
        db.add_all([persona, cluster])
        await db.flush()
        session = AgentSession(org_id=org, run_id=run.id, persona_id=persona.id, status="completed")
        db.add(session)
        await db.flush()
        db.add(AgentStep(org_id=org, run_id=run.id, session_id=session.id, step_index=1, state_signature="s",
                         url="https://site.test/", action_type="click"))
        db.add(Finding(org_id=org, run_id=run.id, cluster_id=cluster.id, category="functional", engine="functional",
                       title="t", summary="s", provenance="measured", severity="low", confidence=.9,
                       evidence_refs_json=[]))
        artifact = store.put_bytes(org_id=str(org), run_id=str(run.id), kind="evidence_json",
                                   content_type="application/json", data=str(run.id).encode())
        await index_artifact(db, org_id=org, run_id=run.id, artifact=artifact)
    return run.id, artifact


async def rows(model, **where):
    async with get_admin_session() as db:
        return await db.scalar(select(func.count()).select_from(model).filter_by(**where))


async def test_evidence_expires_on_the_workspaces_own_schedule(workspaces, tmp_path):
    client, [(org, project, env, headers), (peer, other_project, other_env, _)] = workspaces
    store = EvidenceStore(tmp_path)
    assert (await client.patch("/api/settings/organization", headers=headers, json={"retention_days": 30})).status_code == 200
    old, old_file = await finished_run(store, org, project, env, days=31)
    new, new_file = await finished_run(store, org, project, env, days=29)
    kept, kept_file = await finished_run(store, peer, other_project, other_env, days=31)
    # A crash after the bytes went but before the rows did must finish on the next pass.
    store.erase(str(org), str(old))
    assert await lifecycle.expire_evidence(store) >= 1
    for model in (Artifact, AgentSession, AgentStep, Persona, Finding):
        assert await rows(model, run_id=old) == 0 and await rows(model, run_id=new) == 1 and await rows(model, run_id=kept) == 1
    assert not store.verify_bytes(old_file.storage_key, old_file.sha256)
    assert store.verify_bytes(new_file.storage_key, new_file.sha256) and store.verify_bytes(kept_file.storage_key, kept_file.sha256)
    detail = (await client.get(f"/api/runs/{old}", headers=headers)).json()
    assert detail["evidence_expired_at"] and detail["findings"] == [] and not detail["manifest_verified"]
    assert (await client.get(f"/api/runs/{old}/export/html", headers=headers)).status_code == 410
    async with get_admin_session() as db:
        assert (await db.get(Run, old)).summary_json == {"evidence_expired": True, "finding_counts": {"total": 1}}


async def test_unindexed_objects_are_collected_but_never_live_or_indexed_ones(workspaces, tmp_path):
    _, [(org, project, env, _), _] = workspaces
    store = EvidenceStore(tmp_path)
    _, indexed = await finished_run(store, org, project, env, days=1)
    live, _ = await finished_run(store, org, project, env, days=1, status="running")
    def put(run, data):
        return store.put_bytes(org_id=str(org), run_id=str(run), kind="k", content_type="c", data=data).storage_key
    abandoned, active, fresh = put(uuid.uuid4(), b"a"), put(live, b"b"), put(uuid.uuid4(), b"c")
    past = datetime.now(UTC).timestamp() - 2 * 86400
    for key in (indexed.storage_key, abandoned, active):
        os.utime(tmp_path / key, (past, past))
    assert await lifecycle.collect_orphans(store) == 1
    assert not (tmp_path / abandoned).exists()
    assert all((tmp_path / key).exists() for key in (indexed.storage_key, active, fresh))


class Provider:
    def __init__(self, failures=0):
        self.calls, self.failures = [], failures

    async def cancel_subscription(self, membership):
        self.calls.append(membership)
        if len(self.calls) <= self.failures:
            raise HTTPException(502, "synthetic outage")
        return {"status": "canceling"}


async def closure(org):
    async with get_admin_session() as db:
        await db.execute(text("UPDATE workspace_closures SET next_attempt_at = CURRENT_TIMESTAMP WHERE org_id=:o"), {"o": org})
        return (await db.execute(text("SELECT * FROM workspace_closures WHERE org_id=:o"), {"o": org})).mappings().one_or_none()


async def test_closing_a_workspace_cancels_erases_and_keeps_the_books(workspaces, tmp_path):
    client, [(org, project, env, headers), (peer, peer_project, peer_env, peer_headers)] = workspaces
    store = EvidenceStore(tmp_path)
    _, artifact = await finished_run(store, org, project, env, days=1)
    _, peer_artifact = await finished_run(store, peer, peer_project, peer_env, days=1)
    member = f"mem_{uuid.uuid4().hex}"
    async with get_admin_session() as db:
        name = (await db.get(Organization, org)).name
        person = await db.scalar(select(Membership.user_id).where(Membership.org_id == org))
        email = (await db.get(User, person)).email
        db.add_all([
            Subscription(org_id=org, external_membership_id=member, external_plan_id="plan", plan_slug="builder"),
            CreditLedgerEntry(org_id=org, entry_type="grant_subscription", delta=3, balance_after=3,
                              reference_id=f"whop_pay:pay_{uuid.uuid4().hex}", description="Verified payment."),
            ScheduledRun(org_id=org, project_id=project, environment_id=env, cron_expr="@daily",
                         next_run_at=datetime.now(UTC) + timedelta(days=1)),
            Run(org_id=org, project_id=project, environment_id=env, status="queued"),
        ])
    close = lambda **body: client.request("DELETE", "/api/auth/account", headers=headers, json=body)  # noqa: E731
    assert (await close(confirm_name="something else")).status_code == 422
    async with get_admin_session() as db:
        await db.execute(text("UPDATE user_sessions SET created_at = CURRENT_TIMESTAMP - interval '16 minutes' WHERE active_org_id=:o"), {"o": org})
    assert (await close(confirm_name=name)).status_code == 403
    async with get_admin_session() as db:
        await db.execute(text("UPDATE user_sessions SET created_at = CURRENT_TIMESTAMP WHERE active_org_id=:o"), {"o": org})
    assert (await close(confirm_name=name)).json()["closing"]
    # Access ends at once, before any background step runs.
    assert (await client.get("/api/auth/me", headers=headers)).status_code == 401
    assert (await client.post("/api/auth/test-session", json={"email": email})).status_code == 403
    client.cookies.clear()

    provider = Provider(failures=1)
    for _ in range(3):
        await closure(org)
        await lifecycle.advance_closures(store, provider=provider)
    record = await closure(org)
    assert record["state"] == "retained" and provider.calls == [member, member]  # one failure, one acknowledgement
    assert record["provider_receipts"] == {member: {"status": "canceling"}}
    assert record["purge_after"] > datetime.now(UTC) + timedelta(days=2550)
    assert not (tmp_path / str(org)).exists() and store.verify_bytes(peer_artifact.storage_key, peer_artifact.sha256)
    for model in (Run, Project, Artifact, Finding, ScheduledRun, DurableJob, Membership):
        assert await rows(model, org_id=org) == 0
    assert await rows(CreditLedgerEntry, org_id=org) == 1 and await rows(Subscription, org_id=org) == 1
    assert await rows(UserSession, active_org_id=org) == 0 and await rows(Run, org_id=peer) == 1
    async with get_admin_session() as db:
        user, workspace = await db.get(User, person), await db.get(Organization, org)
        assert (user.is_active, user.google_sub, user.name) == (False, None, "Closed account") and email not in user.email
        assert workspace.status == "closed" and name != workspace.name
        await db.execute(text("UPDATE workspace_closures SET purge_after = CURRENT_TIMESTAMP WHERE org_id=:o"), {"o": org})
    # The same person can start again with a clean account.
    again = await client.post("/api/auth/test-session", json={"email": email})
    assert again.status_code == 200 and again.json()["org_id"] != str(org)
    client.cookies.clear()
    await lifecycle.advance_closures(store, provider=provider)
    assert (await closure(org))["state"] == "purged" and await rows(CreditLedgerEntry, org_id=org) == 0
    assert await rows(User, id=person) == 0 and (await client.get("/api/auth/me", headers=peer_headers)).status_code == 200


@pytest.mark.parametrize(("status", "ending", "asked"), [("past_due", False, True), ("revoked", False, True), ("expired", False, False), ("active", True, False)])
async def test_closing_a_workspace_ends_every_membership_that_could_still_charge(workspaces, tmp_path, status, ending, asked):
    client, [(org, _, _, headers), _] = workspaces
    member = f"mem_{uuid.uuid4().hex}"
    async with get_admin_session() as db:
        name = (await db.get(Organization, org)).name
        db.add(Subscription(org_id=org, external_membership_id=member, external_plan_id="plan", plan_slug="builder", status=status,
                            cancel_at_period_end=ending))
    assert (await client.request("DELETE", "/api/auth/account", headers=headers, json={"confirm_name": name})).json()["closing"]
    provider = Provider()
    await closure(org)
    await lifecycle.advance_closures(EvidenceStore(tmp_path), provider=provider)
    assert provider.calls == [member] * asked and (await closure(org))["state"] == "retained"


async def test_only_the_owner_can_close(workspaces):
    client, [(org, _, _, headers), _] = workspaces
    async with get_admin_session() as db:
        session = await db.scalar(select(UserSession.id).where(UserSession.active_org_id == org))
        user = await db.scalar(select(UserSession.user_id).where(UserSession.id == session))
        other = await db.scalar(select(UserSession.id).where(UserSession.active_org_id != org).limit(1))
        await db.execute(text("UPDATE memberships SET role='admin' WHERE org_id=:o"), {"o": org})
        await db.execute(text("UPDATE user_sessions SET revoked_at=NULL WHERE id=:s"), {"s": session})
    assert (await client.request("DELETE", "/api/auth/account", headers=headers, json={"confirm_name": "x"})).status_code == 403
    async with get_tenant_session(org) as db:
        for candidate in (session, other, user):
            assert await db.scalar(text("SELECT cl_close_workspace(:s)"), {"s": candidate}) == "denied"


class Endpoint:
    """Stands in for the customer's server behind the pinned client."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    @contextlib.asynccontextmanager
    async def __call__(self, url, *, request_timeout):
        def answer(request):
            self.requests.append(request)
            value = self.answers.pop(0)
            if value is None:
                raise httpx.ConnectError("synthetic outage")
            return httpx.Response(value)
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            yield client


async def make_hook(client, monkeypatch, project, headers):
    monkeypatch.setattr("backend.app.api.projects_routes.validate_and_pin_url", lambda url: url)
    base = f"/api/projects/{project}/webhooks"
    async with get_admin_session() as db:
        await db.execute(text("DELETE FROM webhook_deliveries"))  # Leftovers of an interrupted run on a reused test database.
    assert (await client.post(base, headers=headers, json={"url": "http://hooks.example.test/x"})).status_code == 422
    assert (await client.post(base, headers=headers, json={"url": "https://h.example.test/", "events": ["other"]})).status_code == 422
    made = (await client.post(base, headers=headers, json={"url": "https://hooks.example.test/x", "secret_hmac": "customer-chosen"})).json()
    assert len(base64.b64decode(made["signing_secret"].removeprefix("whsec_"))) == 32
    listing = (await client.get(base, headers=headers)).text
    assert made["signing_secret"] not in listing and "secret" not in listing
    return base, made


async def due_now():
    async with get_admin_session() as db:
        await db.execute(text("UPDATE webhook_deliveries SET next_attempt_at = CURRENT_TIMESTAMP - interval '1 second' WHERE status='pending'"))


async def test_a_notification_is_signed_retried_and_never_duplicated(workspaces, monkeypatch):
    client, [(org, project, _, headers), (_, _, _, stranger)] = workspaces
    base, hook = await make_hook(client, monkeypatch, project, headers)
    run = uuid.uuid4()
    async with get_tenant_session(org) as db:
        for expected in (1, 0):  # A repeated finalisation queues nothing.
            assert await webhooks.queue_event(db, org_id=org, project_id=project, event="run.completed", subject=run,
                                              data={"run_id": str(run)}) == expected
    endpoint = Endpoint(None, 503, 200)
    for _ in range(4):
        await webhooks.deliver_due(client=endpoint)
        await due_now()
    assert len(endpoint.requests) == 3
    sent = endpoint.requests[-1]
    signed = f"{sent.headers['webhook-id']}.{sent.headers['webhook-timestamp']}.".encode() + sent.content
    key = base64.b64decode(hook["signing_secret"][6:])
    assert sent.headers["webhook-signature"] == "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    assert len({request.headers["webhook-id"] for request in endpoint.requests}) == 1
    log = f"{base}/{hook['id']}/deliveries"
    delivery, = (await client.get(log, headers=headers)).json()
    assert (delivery["status"], delivery["attempts"], delivery["response_status"]) == ("delivered", 3, 200)
    assert (await client.get(log, headers=stranger)).status_code == 404

    rotated = (await client.post(f"{base}/{hook['id']}/rotate", headers=headers)).json()["signing_secret"]
    assert rotated != hook["signing_secret"]


async def test_revoked_gone_and_hopeless_endpoints_stop(workspaces, monkeypatch):
    client, [(org, project, _, headers), _] = workspaces
    base, hook = await make_hook(client, monkeypatch, project, headers)

    async def send(endpoint, rounds=1):
        subject = uuid.uuid4()
        async with get_tenant_session(org) as db:
            await webhooks.queue_event(db, org_id=org, project_id=project, event="run.completed", subject=subject, data={})
        for _ in range(rounds):
            await webhooks.deliver_due(client=endpoint)
            await due_now()
        async with get_admin_session() as db:
            return await db.scalar(text("SELECT status FROM webhook_deliveries WHERE dedupe_key=:k"), {"k": f"run.completed:{subject}"})

    hopeless = Endpoint(*[500] * 20)
    assert await send(hopeless, rounds=10) == "abandoned" and len(hopeless.requests) == 6
    async with get_tenant_session(org) as db:
        await webhooks.queue_event(db, org_id=org, project_id=project, event="run.completed", subject=uuid.uuid4(), data={})
    assert (await client.delete(f"{base}/{hook['id']}", headers=headers)).json() == {"revoked": True}
    silent = Endpoint()
    await webhooks.deliver_due(client=silent)
    assert silent.requests == [] and await send(silent) is None
    _, second = await make_hook(client, monkeypatch, project, headers)
    assert await send(Endpoint(410)) == "abandoned"
    async with get_admin_session() as db:
        assert not (await db.get(OutboundWebhook, uuid.UUID(second["id"]))).enabled


async def test_companion_links_take_bounded_concurrent_input_and_end(workspaces, tmp_path):
    client, [(org, project, env, headers), (_, _, _, stranger)] = workspaces
    run, _ = await finished_run(EvidenceStore(tmp_path), org, project, env, days=0)
    base = f"/api/runs/{run}/human-companion"
    body = {"task_title": "Find the guide", "task_instructions": "Open the site and find the guide."}
    task = (await client.post(base, headers=headers, json=body)).json()
    link = f"/api/public/companion/{task['share_token']}"
    entry = {"participant_label": "V", "completed": True, "duration_seconds": 5}
    assert (await client.get(link)).json()["task_title"] == body["task_title"]
    answers = await asyncio.gather(*(client.post(f"{link}/submit", json=entry) for _ in range(50)))
    assert {answer.status_code for answer in answers} == {200}
    reported, = (await client.get(base, headers=headers)).json()
    assert len(reported["submissions"]) == 50 and reported["open"]
    assert (await client.get(base, headers=stranger)).json() == []
    async with get_admin_session() as db:
        await db.execute(text("""INSERT INTO companion_submissions(org_id,task_id,source_digest,payload)
            SELECT :o, :t, 'x', '{}' FROM generate_series(1,50)"""), {"o": org, "t": task["id"]})
    assert (await client.post(f"{link}/submit", json=entry)).status_code == 429
    assert (await client.post(f"{link}/submit", json={**entry, "notes": "n" * 1001})).status_code == 422
    assert (await client.delete(f"{base}/{task['id']}", headers=headers)).json() == {"revoked": True}
    assert (await client.get(link)).status_code == 404 and (await client.post(f"{link}/submit", json=entry)).status_code == 404
    expired = (await client.post(base, headers=headers, json=body)).json()
    async with get_admin_session() as db:
        (await db.get(HumanCompanionTask, uuid.UUID(expired["id"]))).expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert (await client.get(f"/api/public/companion/{expired['share_token']}")).status_code == 404


async def test_alerts_open_once_resolve_and_reopen(workspaces, monkeypatch):
    _, [(org, *_), _] = workspaces
    monkeypatch.setattr(health.get_settings(), "alert_webhook_url", "https://alerts.example.test/")

    async def set_gap(amount):
        async with get_admin_session() as db:
            net = await db.scalar(select(func.coalesce(func.sum(CreditLedgerEntry.delta), 0)).where(CreditLedgerEntry.org_id == org))
            (await db.get(Organization, org)).credit_balance = net + amount

    async def alert():
        async with get_admin_session() as db:
            return (await db.execute(text("SELECT * FROM operational_alerts WHERE code='ledger_mismatch' AND scope=:s"),
                                     {"s": str(org)})).mappings().one_or_none()

    endpoint = Endpoint(None, *[200] * 10)
    await set_gap(7)
    await health.run_checks(notify=endpoint)
    assert (await alert())["notified_at"] is None  # The channel was down, so it is announced on the next pass.
    for _ in range(2):
        await health.run_checks(notify=endpoint)
    told = [request for request in endpoint.requests[1:] if str(org) in request.content.decode()]
    assert len(told) == 1 and "differ by -7" in (await alert())["detail"]
    await set_gap(0)
    await health.run_checks(notify=endpoint)
    assert (await alert())["resolved_at"]
    await set_gap(2)
    await health.run_checks(notify=endpoint)
    assert (await alert())["resolved_at"] is None
    await set_gap(0)
    await health.run_checks(notify=endpoint)


async def test_one_failing_duty_neither_stops_others_nor_overlaps(workspaces, monkeypatch, tmp_path):
    seen = []

    async def broken():
        seen.append("broken")
        raise ValueError("synthetic")

    async def slow():
        seen.append("slow")
        await asyncio.sleep(.3)

    monkeypatch.setattr(maintenance, "duties", lambda: [maintenance.Duty("a", .05, broken), maintenance.Duty("b", .05, slow)])
    stop = asyncio.Event()
    task = asyncio.create_task(maintenance.run_forever(stop, tmp_path / "alive"))
    await asyncio.sleep(.15)
    assert not await maintenance.perform(maintenance.Duty("b", 1, slow), 1)
    await asyncio.sleep(.6)
    stop.set()
    await task
    assert seen.count("broken") >= 3 and seen.count("slow") >= 2 and (tmp_path / "alive").exists()
