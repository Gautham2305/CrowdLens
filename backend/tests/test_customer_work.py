"""What a customer asks for after a run: a document, a load test, a price and the state of a payment."""
import asyncio
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import UUID, uuid4

import pytest
from backend.app.config import get_settings
from backend.app.db.models import (
    DomainVerification,
    DurableJob,
    Environment,
    LoadAuthorization,
    LoadTest,
    Organization,
    Run,
)
from backend.app.db.session import get_admin_session
from backend.app.evidence.store import evidence_store
from backend.app.orchestrator import customer_jobs
from backend.app.orchestrator.queue import DurableJobQueue
from backend.app.verification.service import sign_load_authorization
from backend.tests.test_money_controls import NOW, Shop
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from backend.tests.test_service_boundaries import sign_in_as
from sqlalchemy import func, select, text, update

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def finished_run(client, env, headers):
    run = (await client.post("/api/runs", headers=headers, json={"environment_id": str(env), "agent_count": 1})).raise_for_status().json()["id"]
    async with get_admin_session() as db:
        await db.execute(update(Run).where(Run.id == UUID(run)).values(status="completed", completed_at=datetime.now(UTC)))
        await db.execute(update(DurableJob).where(DurableJob.id == UUID(run)).values(status="completed"))
    return run


async def jobs(org, kind):
    async with get_admin_session() as db:
        return (await db.scalars(select(DurableJob).where(DurableJob.org_id == org, DurableJob.job_type == kind))).all()


async def test_pdf_is_made_by_a_worker_and_served_only_when_it_matches_its_signature(workspaces):
    client, [(org, _, env, headers), (_, _, _, peer)] = workspaces
    run = await finished_run(client, env, headers)
    url = f"/api/runs/{run}/export/pdf"

    async def state():
        rows = (await client.get(f"/api/runs/{run}/exports", headers=headers)).raise_for_status().json()
        return next(row["status"] for row in rows if row["format"] == "pdf")

    assert await state() == "on_request" and (await client.get(url, headers=headers)).status_code == 409
    for _ in range(2):  # A second click joins the first request.
        assert (await client.post(f"/api/runs/{run}/exports/pdf", headers=headers)).status_code == 202
    assert await state() == "queued"
    [job] = await jobs(org, customer_jobs.PDF_JOB)
    await customer_jobs.render_pdf(job)
    assert await state() == "ready"
    answer = await client.get(url, headers=headers)
    assert answer.status_code == 200 and answer.content.startswith(b"%PDF-") and answer.headers["cache-control"] == "private, no-store"
    for path in (url, f"/api/runs/{run}/exports"):
        assert (await client.get(path, headers=peer)).status_code in (404, 409)
    assert (await client.post(f"/api/runs/{run}/exports/pdf", headers=peer)).status_code == 404

    async with get_admin_session() as db:
        digest = await db.scalar(text("SELECT sha256 FROM report_exports WHERE run_id = :run"), {"run": UUID(run)})
        await db.execute(text("""UPDATE report_exports SET statement_json = jsonb_set(statement_json, '{run_manifest_signature}', '"x"')
                                 WHERE run_id = :run"""), {"run": UUID(run)})
    assert evidence_store().read_bytes(f"{org}/{run}/{digest}")
    assert (await client.get(url, headers=headers)).status_code == 404


async def test_a_document_that_no_worker_could_make_says_so_and_can_be_asked_for_again(workspaces):
    client, [(org, _, env, headers), _] = workspaces
    run = await finished_run(client, env, headers)
    await client.post(f"/api/runs/{run}/exports/pdf", headers=headers)
    [job] = await jobs(org, customer_jobs.PDF_JOB)
    async with get_admin_session() as db:
        await db.execute(update(DurableJob).where(DurableJob.id == job.id).values(max_attempts=1))

    async def broken(_job):
        raise RuntimeError("no browser")

    queue = DurableJobQueue(worker_id="pdf-failure", lease_seconds=30)
    queue.register_handler(customer_jobs.PDF_JOB, broken)
    queue.start_background()
    try:
        async with asyncio.timeout(15):
            while True:
                rows = (await client.get(f"/api/runs/{run}/exports", headers=headers)).json()
                if next(row for row in rows if row["format"] == "pdf")["status"] == "failed":
                    break
                await asyncio.sleep(0.1)
    finally:
        await queue.stop_background()
    assert (await client.post(f"/api/runs/{run}/exports/pdf", headers=headers)).status_code == 202
    assert len(await jobs(org, customer_jobs.PDF_JOB)) == 2


class Target(BaseHTTPRequestHandler):
    arrivals: list[float] = []

    def do_GET(self):
        Target.arrivals.append(time.monotonic())
        body = b"<h1>Synthetic target</h1>"
        self.send_response(200)
        self.send_header("content-type", "text/html")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def target():
    Target.arrivals = []
    server = ThreadingHTTPServer(("127.0.0.1", 8765), Target)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield Target.arrivals
    server.shutdown()
    server.server_close()


async def allow_load(org, env):
    """A verified, attested copy with a signed one-hour permission."""
    now = datetime.now(UTC)
    async with get_admin_session() as db:
        row = await db.get(Environment, env)
        row.is_verified = row.is_sandbox_attested = True
        row.mode, row.sandbox_attestation_at = "load", now
        db.add(DomainVerification(org_id=org, environment_id=env, method="dns_txt", token="synthetic", status="verified",
                                  target_host=row.origin_host, verified_at=now))
        claim = {"org_id": org, "environment_id": env, "owner_name": "Test only", "max_vus": 5, "max_duration_seconds": 30,
                 "window_start": now - timedelta(minutes=1), "window_end": now + timedelta(hours=1)}
        owner = (await db.get(Organization, org)).owner_user_id
        grant = LoadAuthorization(**claim, authorized_by_user_id=owner, signature=sign_load_authorization(**claim))
        db.add(grant)
        await db.flush()
        return str(grant.id)


async def load_row(identity):
    async with get_admin_session() as db:
        return await db.get(LoadTest, UUID(identity))


async def test_load_needs_a_current_permission_and_stops_within_two_seconds(workspaces, target):
    client, [(org, _, env, headers), (_, _, _, peer)] = workspaces
    run = await finished_run(client, env, headers)
    url = f"/api/runs/{run}/load"
    body = {"authorization_id": str(uuid4()), "target_vus": 3, "duration_seconds": 25}
    assert (await client.post(url, headers=headers, json=body)).status_code == 403
    assert not await jobs(org, customer_jobs.LOAD_JOB)
    body["authorization_id"] = await allow_load(org, env)
    assert (await client.post(url, headers=headers, json={**body, "target_vus": 6})).status_code == 403
    assert (await client.post(url, headers=peer, json=body)).status_code == 404
    accepted = await client.post(url, headers=headers, json=body)
    assert accepted.status_code == 202, accepted.text
    assert (await client.post(url, headers=headers, json=body)).status_code == 409  # One at a time.

    [job] = await jobs(org, customer_jobs.LOAD_JOB)
    work = asyncio.create_task(customer_jobs.run_load(job))
    async with asyncio.timeout(20):
        while len(target) < 20:  # noqa: ASYNC110 - the visits arrive on another thread
            await asyncio.sleep(0.1)
    asked = time.monotonic()
    assert (await client.post(url + "/abort", headers=headers)).json() == {"aborted": True}
    await asyncio.wait_for(work, 10)
    assert max(target) - asked < 2, "Traffic continued after the stop request."
    row = await load_row(accepted.json()["id"])
    # Requests that our own stop refused must not become a complaint about the site.
    assert row.status == "aborted" and row.metrics_json["findings"] == []
    assert (await client.post(url + "/abort", headers=headers)).json() == {"aborted": False}

    # The permission ends while the request waits in the queue.
    waiting = (await client.post(url, headers=headers, json=body)).raise_for_status().json()["id"]
    async with get_admin_session() as db:
        await db.execute(update(LoadAuthorization).where(LoadAuthorization.id == UUID(body["authorization_id"])).values(
            revoked_at=datetime.now(UTC)))
    before = len(target)
    await customer_jobs.run_load(next(job for job in await jobs(org, customer_jobs.LOAD_JOB) if job.payload_json["load_test_id"] == waiting))
    assert (await load_row(waiting)).status == "blocked" and len(target) == before


async def test_a_completed_load_test_reports_what_it_measured(workspaces, target):
    client, [(org, _, env, headers), _] = workspaces
    run = await finished_run(client, env, headers)
    body = {"authorization_id": await allow_load(org, env), "target_vus": 2, "duration_seconds": 10}
    (await client.post(f"/api/runs/{run}/load", headers=headers, json=body)).raise_for_status()
    [job] = await jobs(org, customer_jobs.LOAD_JOB)
    await customer_jobs.run_load(job)
    [row] = (await client.get(f"/api/runs/{run}", headers=headers)).json()["load_tests"]
    assert row["status"] == "completed" and row["metrics"]["total_requests"] > 5 and row["metrics"]["fail_rate"] == 0
    assert "script_k6" not in row["metrics"] and "export default" in row["k6_script_text"]
    assert (await client.get(f"/api/runs/{run}/export/k6", headers=headers)).text == row["k6_script_text"]


async def test_the_preview_gives_the_answer_that_admission_would_give_and_leaves_nothing_behind(workspaces):
    client, [(org, _, env, headers), (_, _, other, _)] = workspaces

    async def preview(**extra):
        return (await client.post("/api/runs/estimate", headers=headers, json={"agent_count": 2, "environment_id": str(env), **extra})).json()

    async def count():
        async with get_admin_session() as db:
            return (await db.scalar(select(func.count()).select_from(Run).where(Run.org_id == org)),
                    (await db.get(Organization, org)).credit_balance, len(await jobs(org, "execute_run")))

    before = await count()
    ready = await preview()
    assert ready["blocking_reason"] is None and ready["mode"] == "observe" and ready["credits_required"] == 2
    assert await count() == before
    assert (await preview(agent_count=4))["blocking_reason"] == "Insufficient spendable workspace credits."
    assert (await preview(environment_id=str(other)))["blocking_reason"] == "Environment not found"
    async with get_admin_session() as db:
        await db.execute(update(Organization).where(Organization.id == org).values(model_processing=False))
    assert "Model processing is off" in (await preview())["blocking_reason"]
    async with get_admin_session() as db:
        await db.execute(update(Organization).where(Organization.id == org).values(model_processing=True))
    get_settings_limit = get_settings().max_workspace_open_runs
    async with get_admin_session() as db:
        await db.execute(update(Organization).where(Organization.id == org).values(credit_balance=50))
    for _ in range(get_settings_limit):
        (await client.post("/api/runs", headers=headers, json={"environment_id": str(env), "agent_count": 1})).raise_for_status()
    assert "queue is full" in (await preview())["blocking_reason"]


async def test_the_preview_tells_how_long_the_queue_is(workspaces):
    client, [(_, _, env, headers), _] = workspaces

    async def wait():
        return (await client.post("/api/runs/estimate", headers=headers, json={"agent_count": 1})).json()["expected_wait_minutes"]

    async with get_admin_session() as db:
        await db.execute(text("DELETE FROM service_heartbeats"))
        # The estimate looks at everyone's latest runs, so those of other tests may not count here.
        await db.execute(text("UPDATE runs SET started_at = NULL WHERE completed_at IS NOT NULL"))
    assert await wait() is None  # No worker reports, so nobody can tell.
    async with get_admin_session() as db:
        await db.execute(text("INSERT INTO service_heartbeats(service, instance) VALUES ('worker', 'test')"))
    try:
        assert await wait() == 0
        done = await finished_run(client, env, headers)
        async with get_admin_session() as db:
            now = datetime.now(UTC)
            await db.execute(update(Run).where(Run.id == UUID(done)).values(started_at=now - timedelta(minutes=6), completed_at=now))
        (await client.post("/api/runs", headers=headers, json={"environment_id": str(env), "agent_count": 1})).raise_for_status()
        assert await wait() == 6
    finally:
        async with get_admin_session() as db:
            await db.execute(text("DELETE FROM service_heartbeats"))


async def test_checkout_state_follows_signed_events_only(workspaces, monkeypatch):
    client, [(org, _, _, headers), (_, _, _, peer)] = workspaces
    shop = Shop(org, monkeypatch)
    await shop.open_checkout(NOW + timedelta(hours=1))
    url = f"/api/billing/checkouts/{shop.checkout}"

    async def state():
        return (await client.get(url, headers=headers)).raise_for_status().json()["state"]

    assert await state() == "awaiting_payment"
    assert (await client.get(url, headers=peer)).status_code == 404
    failure = {"id": "pay_" + uuid4().hex, "company_id": shop.company, "plan_id": shop.builder, "membership_id": shop.member,
               "updated_at": NOW.isoformat(), "metadata": {"crowdlens_link_nonce": shop.nonce}}
    await shop.deliver(failure, "payment.failed")
    assert await state() == "failed"
    await shop.deliver(shop.receipt(amount=10))  # Far below the price, so an operator decides.
    assert await state() == "paid_pending_credit"
    await shop.deliver(shop.receipt())
    assert await state() == "credited"


async def test_the_account_lists_what_each_role_may_do(workspaces):
    client, [(org, *_), _] = workspaces
    seen = {}
    for role in ("member", "admin", "owner"):
        body = (await client.get("/api/auth/me", headers=await sign_in_as(org, role))).raise_for_status().json()
        seen[role] = set(body["capabilities"])
    assert seen["member"] < seen["admin"] < seen["owner"]
    assert "report.export" in seen["member"] and "run.manage" not in seen["member"] and "billing.manage" in seen["owner"] - seen["admin"]


async def test_supervision_stops_traffic_when_the_permission_cannot_be_read(monkeypatch):
    from backend.app.orchestrator import load_runs
    asked = 0

    async def withdrawn():
        nonlocal asked
        asked += 1
        if asked > 1:
            raise ConnectionError("database away")
        return False

    async def traffic(*, abort_event, **_profile):
        await asyncio.wait_for(abort_event.wait(), 3)
        return [], {"status": "aborted"}

    monkeypatch.setattr(load_runs, "run_authorized_load_test", traffic)
    assert (await load_runs.run_supervised(withdrawn))[1]["status"] == "aborted"
