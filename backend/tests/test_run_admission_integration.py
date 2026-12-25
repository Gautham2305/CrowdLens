"""Exercise funded launch through the API and a real isolated PostgreSQL ledger."""

import asyncio
import json
import os
import threading
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from backend.app import main
from backend.app.appintel.intelligence import PRODUCTION_MASTER_PROMPT
from backend.app.billing.ledger import InsufficientCreditsError, settle_run_credits
from backend.app.browser.pool import get_browser_pool
from backend.app.config import get_settings
from backend.app.db.models import (
    AgentSession,
    Artifact,
    CreditLedgerEntry,
    DurableJob,
    Environment,
    LLMSpendAttempt,
    LLMSpendLedger,
    Organization,
    Persona,
    Project,
    Run,
    ScheduledRun,
)
from backend.app.db.session import (
    get_admin_engine,
    get_admin_session,
    get_app_engine,
    get_tenant_session,
    reset_engines,
)
from backend.app.evidence.store import EvidenceStore, index_artifact
from backend.app.llm.gateway import CassetteAdapter, LLMCallResult, LLMGateway
from backend.app.llm.pricing import RequestEstimate
from backend.app.llm.spending import reserve_attempt, settle_attempt
from backend.app.main import _handle_scheduled_trigger, app
from backend.app.orchestrator import admission
from backend.app.orchestrator import runner as product_runner
from backend.app.orchestrator.queue import DurableJobQueue
from backend.app.security.egress_proxy import EgressScopePolicy, isolated_egress_proxy
from backend.app.security.process_sandbox import isolated_command
from backend.evals.intelligence_pilot import _unwrap
from backend.evals.live_trial import sheet
from backend.evals.product_bridge import ProductGateway
from sqlalchemy import delete, select, text

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def workspaces():
    reset_engines()
    settings = get_settings()
    if settings.app_env != "test" or not all(
        url.endswith("@127.0.0.1:55439/phase0_crowdlens") for url in (settings.database_url, settings.database_admin_url)
    ):
        pytest.skip("Run only with the disposable PostgreSQL test launcher.")
    async with get_admin_session() as db:
        assert await db.scalar(text("SELECT current_database()")) == "phase0_crowdlens"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test.local",
    ) as client:
        identities = []
        for _ in range(2):
            res = await client.post("/api/auth/test-session", json={"email": f"{uuid.uuid4().hex}@example.test"})
            assert res.status_code == 200
            body = res.json()
            client.cookies.clear()
            org_id = uuid.UUID(body["org_id"])
            async with get_admin_session() as db:
                org = await db.get(Organization, org_id)
                assert org is not None
                # Tests that use this fixture count ledger rows, so its seed balance replaces the trial grant.
                await db.execute(delete(CreditLedgerEntry).where(CreditLedgerEntry.org_id == org_id))
                org.credit_balance = 3
                url = "http://127.0.0.1:8765/saas"
                project = Project(org_id=org_id, name="Synthetic test target", primary_url=url)
                db.add(project)
                await db.flush()
                env = Environment(org_id=org_id, project_id=project.id, name="Observe", base_url=url, origin_host="127.0.0.1:8765")
                db.add(env)
                await db.flush()
            identities.append((org_id, project.id, env.id, {"Authorization": f"Bearer {body['token']}"}))
        try:
            yield client, identities
        finally:
            org_ids = [identity[0] for identity in identities]
            async with get_admin_session() as db:
                # The cron loop scans all tenants. Retire the fixture's due
                # schedules before clearing jobs or later workers recreate them.
                await db.execute(delete(ScheduledRun).where(ScheduledRun.org_id.in_(org_ids)))
                await db.execute(delete(LLMSpendLedger).where(LLMSpendLedger.org_id.in_(org_ids)))
                await db.execute(delete(LLMSpendAttempt).where(LLMSpendAttempt.org_id.in_(org_ids)))
                await db.execute(delete(DurableJob).where(DurableJob.org_id.in_(org_ids)))
    await get_admin_engine().dispose()
    await get_app_engine().dispose()
    reset_engines()


async def state(org_id):
    async with get_admin_session() as db:
        org = await db.get(Organization, org_id)
        assert org is not None
        runs = (await db.scalars(select(Run).where(Run.org_id == org_id))).all()
        entries = (await db.scalars(select(CreditLedgerEntry).where(CreditLedgerEntry.org_id == org_id))).all()
        jobs = (await db.scalars(select(DurableJob).where(DurableJob.org_id == org_id, DurableJob.job_type == "execute_run"))).all()
        return org.credit_balance, org.reserved_credits, runs, entries, jobs


async def test_funded_worker_persists_browser_history_and_releases_reservation(workspaces, monkeypatch):
    client, [(org_id, _, environment_id, headers), (other, _, _, _)] = workspaces
    monkeypatch.setattr(get_settings(), "isolate_target_processes", True)
    broker = os.environ.get("CROWDLENS_TEST_BROKER")
    if broker:
        assert not get_settings().anthropic_api_key
        async with isolated_egress_proxy(EgressScopePolicy(run_id="integration-proof", primary_hosts=set())) as (_, sock):
            command = isolated_command(("/usr/bin/python3", "-S", "-c",
                                        "import os; assert not os.path.exists('/test-broker.sock'); "
                                        "assert not any(k.startswith('ANTHROPIC') for k in os.environ)"), proxy_socket=sock)
            proof = await asyncio.create_subprocess_exec(*command)
            assert await proof.wait() == 0
        gateway = ProductGateway(Path(broker))
        original = product_runner.generate_persona_population

        async def bounded_personas(**kwargs):
            personas = await original(**kwargs)
            for persona in personas:
                persona.mission.max_steps = min(persona.mission.max_steps, 8)
            return personas

        async def with_broker(run_id, *, org_id):
            return await product_runner.execute_full_run(run_id, org_id=org_id, isolated_agent_gateway=gateway)

        monkeypatch.setattr(product_runner, "generate_persona_population", bounded_personas)
        monkeypatch.setattr(main, "execute_full_run", with_broker)

    class Fixture(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        pages = {
            "/saas": "<h1>Locker schedule</h1><p>Find the collection guide.</p>"
                     "<a href='/guide'>Collection guide</a><button type='button'><span aria-hidden='true'>◇</span></button>",
            "/guide": "<h1>Collection guide</h1><p>Parcel collection opens at 08:35.</p><a href='/saas'>Home</a>",
        }

        def log_message(self, *args):
            pass

        def do_GET(self):
            body = self.pages.get(self.path)
            if body is None:
                self.send_error(404)
                return
            payload = f'<!doctype html><html lang="en"><title>Locker schedule</title><main>{body}</main>'.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 8765), Fixture) as service:
        thread = threading.Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            response = await client.post("/api/runs", json={"environment_id": str(environment_id), "agent_count": 1,
                                                            "focus_areas": ["functional", "usability"]},
                                         headers={**headers, "Idempotency-Key": "worker-browser-journey"})
            assert response.status_code == 200
            run_id = uuid.UUID(response.json()["id"])
            worker = DurableJobQueue(worker_id="browser-integration", lease_seconds=180)
            job = await worker.claim_next_job()
            assert job is not None and job.run_id == run_id
            async with asyncio.timeout(120):
                await main._handle_execute_run(job)
            await worker.complete_job(job.id, job.attempts)
        finally:
            await get_browser_pool().shutdown()
            service.shutdown()
            thread.join(timeout=2)

    async with get_tenant_session(org_id) as db:
        run = await db.get(Run, run_id)
        assert run.status == "completed"
        assert (run.actual_cost_usd > 0) if broker else (run.actual_cost_usd == 0)
        assert (await db.get(DurableJob, job.id)).status == "completed"
        session = (await db.scalars(select(AgentSession).where(AgentSession.run_id == run_id))).one()
        if not broker:
            assert session.memory_json["action_history"]
            assert any(item["kind"] == "unnamed_control" for item in session.memory_json["browser_evidence"])
        assert (await db.get(Organization, org_id)).reserved_credits == 0
    async with get_tenant_session(other) as db:
        assert await db.get(AgentSession, session.id) is None
    if broker:
        print("PRODUCT_PROBE " + json.dumps({
            "run_status": run.status, "persona_status": session.status, "verified": session.outcome_verified,
            "persona_outcome": session.outcome,
            "persisted_actions": len(session.memory_json["action_history"]),
            "persisted_browser_evidence": len(session.memory_json["browser_evidence"]),
            "planner_issue": session.memory_json.get("planner_issue"), "cost_usd_db": float(run.actual_cost_usd),
            "target_broker_inaccessible": True, "other_tenant_session_inaccessible": True,
        }), flush=True)


async def test_funded_run_commits_one_parent_reservation_and_job(workspaces):
    client, [(org_id, _, environment_id, headers), _] = workspaces
    body = {"environment_id": str(environment_id), "agent_count": 2}
    headers = {**headers, "Idempotency-Key": "fixture-funded-run"}
    initial = await client.post("/api/runs", json=body, headers=headers)
    assert initial.status_code == 200
    replay = await client.post("/api/runs", json=body, headers=headers)
    assert replay.status_code == 200 and replay.json()["id"] == initial.json()["id"]
    conflict = await client.post("/api/runs", json={**body, "agent_count": 1}, headers=headers)
    assert conflict.status_code == 409
    balance, reserved, runs, entries, jobs = await state(org_id)
    assert (balance, reserved, len(runs), len(entries), len(jobs)) == (1, 2, 1, 1, 1)
    assert runs[0].id == entries[0].run_id == jobs[0].run_id == uuid.UUID(initial.json()["id"])
    assert entries[0].delta == -2


@pytest.mark.parametrize("scenario", [False, True, "two_seats_loop", "checks_break"])
async def test_unified_worker_runs_twenty_scheduled_personas_offline(workspaces, monkeypatch, tmp_path, scenario):
    interrupt, loops = scenario is True, scenario == "two_seats_loop"
    client, [(org_id, _, env_id, headers), (_, _, _, other_headers)] = workspaces
    settings = get_settings()
    assert not settings.anthropic_api_key
    monkeypatch.setattr(type(settings), "unified_intelligence", property(lambda _: True))
    monkeypatch.setattr(settings, "isolate_target_processes", True)
    monkeypatch.setattr(settings, "inference_micros_per_credit", 200_000)  # The documented price, as in production.

    # A harmless button that calls itself a submit button. Its panel is a state of its own, which the closing inspection must cope with.
    panel = ("<button type='submit' aria-expanded='false' aria-controls='hours' onclick=\"const box = document.getElementById('hours'); box.hidden = !box.hidden;"
             "this.setAttribute('aria-expanded', String(!box.hidden))\">Opening hours</button><div id='hours' hidden><p>Open on weekdays.</p></div>")
    tabs, returned = Counter(), set()

    class Fixture(BaseHTTPRequestHandler):
        def do_GET(self):
            entry = self.path == "/saas"
            if not entry and self.path != "/guide":
                self.send_error(404)
                return
            page = (f"<h1>Parcel desk</h1>{panel if interrupt else ''}<a href='/guide'>Collection guide</a><button></button>" if entry else
                    "<h1>Collection guide</h1><p>Parcel collection opens at 08:35.</p>")
            body = f'<!doctype html><html lang="en"><title>Parcel desk</title><main>{page}</main>'.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    models = []

    def cassette(model, system_prompt, user_text, image_png):
        models.append(model)
        if system_prompt == PRODUCTION_MASTER_PROMPT:
            intake = json.loads(_unwrap(user_text))
            assert len(intake["persona_slots"]) == 20
            goal = next(item for item in intake["objectives"] if item["label"] == "Collection guide")
            return {"category": "parcel desk", "purpose": "Share parcel collection information", "audience": [],
                    "risks": [], "unknowns": [], "source_states": [goal["source_state"]], "ranked_objective_ids": [goal["id"]],
                    "claims": [], "persona_assignments": [{"slot": slot, "objective_id": goal["id"],
                    "complexity": "complex" if slot % 2 == 0 else "simple", "role": f"Parcel visitor {slot}",
                    "motivation": "Read the collection guide before visiting."} for slot in range(1, 21)]}
        data = json.loads(_unwrap(user_text.split(" | ", 2)[2]))
        actions = data["actions"]
        if loops and data["persona"]["role"] in {"Parcel visitor 1", "Parcel visitor 2"}:
            return {"choice": "finish", "rationale": "Offline seat that never makes progress."}
        if data["persona"]["role"] == "Parcel visitor 1" and user_text.startswith(("Step 1/", "Step 2/")):
            return {"choice": "finish", "rationale": "Offline rejected completion decision."}
        if interrupt and "tab" in actions and tabs[data["persona"]["role"]] < 2:
            tabs[data["persona"]["role"]] += 1
            return {"choice": "tab", "rationale": "Offline keyboard visitor on the way to the link."}
        # With the panel, some visitors get a second goal: they go back from the guide and open it.
        if interrupt and "back" in actions and "Collection guide" not in actions.values():
            returned.add(data["persona"]["role"])
            return {"choice": "back", "rationale": "Offline visitor with a second goal."}
        wanted = "Opening hours" if data["persona"]["role"] in returned else "Collection guide"
        choice = ("activate_focus" if "activate_focus" in actions else "tab" if "tab" in actions else
                  next(key for key, label in actions.items() if label == wanted))
        return {"choice": choice, "rationale": "Offline fixture decision using the observed catalog."}

    gateway = LLMGateway(adapter=CassetteAdapter(tmp_path / "offline", handler=cassette))

    async def synthetic_execute(run_id, *, org_id, coordination_mode):
        return await product_runner.execute_full_run(run_id, org_id=org_id, coordination_mode=coordination_mode,
            llm_gateway_override=gateway, do_cross_browser=False, do_lighthouse=False)

    monkeypatch.setattr(main, "execute_full_run", synthetic_execute)
    if interrupt:
        original_accessibility = product_runner.run_accessibility_engine
        original_functional = product_runner.run_functional_engine
        completed_units = []

        async def count_functional(**kwargs):
            result = await original_functional(**kwargs)
            completed_units.append("functional")
            return result

        async def lose_worker(**kwargs):
            raise asyncio.CancelledError("injected loss of the worker")

        monkeypatch.setattr(product_runner, "run_functional_engine", count_functional)
        monkeypatch.setattr(product_runner, "run_accessibility_engine", lose_worker)
    if scenario == "checks_break":
        async def breaks(**kwargs):
            raise RuntimeError("synthetic fault in one check")

        async def never_ends(**kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(product_runner, "run_accessibility_engine", breaks)
        monkeypatch.setattr(product_runner, "run_usability_engine", never_ends)
        monkeypatch.setattr(product_runner, "CHECK_SECONDS", 40)
    async with get_admin_session() as db:
        (await db.get(Organization, org_id)).credit_balance = 25
        (await db.get(Environment, env_id)).observe_read_paths = ["/guide"]
    with ThreadingHTTPServer(("127.0.0.1", 8765), Fixture) as service:
        server = threading.Thread(target=service.serve_forever, daemon=True)
        server.start()
        try:
            result = await client.post("/api/runs", headers=headers, json={"environment_id": str(env_id),
                "agent_count": 20, "concurrency": 4, "focus_areas": ["functional", "usability", "accessibility"]})
            assert result.status_code == 200
            run_id = uuid.UUID(result.json()["id"])
            worker = DurableJobQueue(worker_id="production-intelligence-offline", lease_seconds=500)
            job = await worker.claim_next_job()
            assert job is not None and job.run_id == run_id and job.payload_json["coordination"] == "deterministic"
            async with asyncio.timeout(420):
                if interrupt:
                    with pytest.raises(asyncio.CancelledError):
                        await main._handle_execute_run(job)
                    from dataclasses import replace

                    from backend.app.evidence.store import EvidenceStore
                    from backend.app.orchestrator.recovery import Claim

                    dispatched = list(models)
                    async with get_admin_session() as db:
                        row = await db.get(DurableJob, job.id, with_for_update=True)
                        assert row.payload_json.get("observe_units_v1")
                        assert "Parcel desk" not in json.dumps(row.payload_json)
                        prior = Claim(org_id, run_id, row.id, row.locked_by, row.attempts,
                                      row.payload_json["observe_units_v1"])
                        row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    for invalid in (prior, replace(prior, org=uuid.uuid4()), replace(prior, run=uuid.uuid4()),
                                    replace(prior, packet=prior.packet[:-5] + "XXXXX")):
                        with pytest.raises(RuntimeError, match="checkpoint authentication"):
                            invalid.restore({"count": 20, "entry": "invalid"}, EvidenceStore())
                    monkeypatch.setattr(product_runner, "run_accessibility_engine", original_accessibility)
                    worker = DurableJobQueue(worker_id="replacement-offline", lease_seconds=500)
                    job = await worker.claim_next_job()
                    assert job.attempts == 2
                    async with get_tenant_session(org_id) as db:
                        with pytest.raises(RuntimeError, match="lease"):
                            await prior.lock(db)
                await main._handle_execute_run(job)
                if interrupt:
                    assert models == dispatched
                    assert completed_units == ["functional"]
                    async with get_admin_session() as db:
                        assert "observe_units_v1" not in (await db.get(DurableJob, job.id)).payload_json
            await worker.complete_job(job.id, job.attempts)
        finally:
            await get_browser_pool().shutdown()
            service.shutdown()
            server.join(timeout=2)

    report_url = f"/api/runs/{run_id}"
    response = await client.get(report_url, headers=headers)
    assert response.status_code == 200 and (await client.get(report_url, headers=other_headers)).status_code == 404
    report = response.json()
    assert report["manifest_verified"] and report["concurrency"] == 1
    assert report["summary"]["recovered_observe_units"] is interrupt
    html = await client.get(report_url + "/export/html", headers=headers)
    assert html.status_code == 200 and html.headers["content-type"].startswith("text/html")
    assert html.headers["content-disposition"].startswith("attachment;")
    assert "sandbox" in html.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in html.headers["content-security-policy"]
    assert (await client.get(report_url + "/export/html", headers=other_headers)).status_code == 404
    async with get_tenant_session(org_id) as db:
        artifact = await db.scalar(select(Artifact).where(Artifact.run_id == run_id,
                                   Artifact.kind == "journey_checkpoint_json"))
    import hashlib

    from backend.app.evidence.store import EvidenceStore

    artifact_path = report_url + "/artifacts/" + artifact.sha256
    download = await client.get(artifact_path, headers=headers)
    assert download.status_code == 200 and hashlib.sha256(download.content).hexdigest() == artifact.sha256
    assert (await client.get(artifact_path, headers=other_headers)).status_code == 404
    with monkeypatch.context() as altered_read:
        altered_read.setattr(EvidenceStore, "read_bytes", lambda *_: b"altered after manifest creation")
        assert (await client.get(artifact_path, headers=headers)).status_code == 404
    assert report["summary"]["intelligence_profile"] == "unified"
    assert report["summary"]["coordination"]["mode"] == "deterministic"
    if scenario == "checks_break":
        # Twenty finished seats survive a check that throws and a check that never returns, and the report says so.
        engines = report["summary"]["engine_execution"]
        assert report["status"] == "completed" and report["credits_settled"] == 20, report["status"]
        assert "fault on our side" in engines["accessibility"]["reason"] and "ran out of time" in engines["usability"]["reason"], engines
        assert engines["functional"]["status"] in {"completed", "partial"}, engines
        return
    if loops:
        # Two seats that waste every decision must not cost the other eighteen theirs, and must say how they ended.
        cohort = report["summary"]["cohort"]
        assert cohort["accounted"] == 20 and cohort["seats_without_decisions"] == 0, cohort
        assert sum(session["outcome_verified"] for session in report["sessions"]) == 18 == cohort["terminations"]["goal_verified"], cohort
        assert cohort["terminations"]["invalid_model_response"] == 2 == cohort["untested_seats"] and report["credits_settled"] == 18, cohort
        assert max(cohort["decisions_per_seat"]) <= 12, cohort
        return
    assert sum(session["outcome_verified"] for session in report["sessions"]) == len(report["sessions"]) == 20, [
        (s["persona_name"] if "persona_name" in s else s["persona_id"], s["outcome"]) for s in report["sessions"] if not s["outcome_verified"]]
    assert bool(tabs) is interrupt  # Keyboard visitors did pass the button.
    assert models.count("claude-opus-5-5") == 1
    assert set(models) == {"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"}
    assert any(decision["reason"] == "recovery" for item in report["summary"]["model_routing"] for decision in item["decisions"])
    assert report["summary"]["finding_verification"]["unnamed_controls_reproduced"] >= 1
    assert any(finding["metrics"].get("fresh_browser_replay") == "same_unnamed_control"
               and finding["evidence_status"] == "browser_reproduced" for finding in report["findings"])
    # The review sheet for a live trial is made from this very export.
    exported = (await client.get(report_url + "/export/json", headers=headers)).raise_for_status().json()
    shown, key = sheet({"id": "desk", "journeys": [f"s{n}" for n in range(20)]}, exported)
    ends = [{"url": "http://127.0.0.1:8765/guide", "headings": ["Collection guide"]}]
    if returned:
        ends.append({"url": "http://127.0.0.1:8765/saas", "headings": ["Parcel desk"]})
    assert len(shown["journeys"]) == 20 and all(row["goal"] and row["ended_at"] in ends for row in shown["journeys"]), [
        row["ended_at"] for row in shown["journeys"]]
    assert any("Collection guide" in str(step["target"]) for row in shown["journeys"] for step in row["record"]), shown["journeys"][0]
    assert len(shown["findings"]) + sum(key["not_claims"].values()) == exported["findings_total"] and shown["findings"], key
    assert all(row["url"] and row["title"] for row in shown["findings"]), shown["findings"]
    async with get_tenant_session(org_id) as db:
        assert len((await db.scalars(select(Artifact).where(Artifact.run_id == run_id,
            Artifact.kind == "journey_checkpoint_json"))).all()) == 20
        assert (await db.get(Organization, org_id)).reserved_credits == 0
    print(f"UNIFIED_OFFLINE verified=20/20 requests_simulated={len(models)} checkpoints=20 live_cost_usd=0", flush=True)


async def test_concurrent_reservations_and_tenant_bound_inputs(workspaces):
    client, [(org_id, project_id, env_id, headers), (other_id, _, other_env, _)] = workspaces
    other_input = {"environment_id": str(other_env), "agent_count": 1}
    foreign = await client.post("/api/runs", json=other_input, headers=headers)
    assert foreign.status_code == 404
    foreign_schedule = await client.post(f"/api/projects/{project_id}/schedules", json=other_input, headers=headers)
    assert foreign_schedule.status_code == 404
    body = {"environment_id": str(env_id), "agent_count": 2}
    responses = await asyncio.gather(
        client.post("/api/runs", json=body, headers={**headers, "Idempotency-Key": "simultaneous-a"}),
        client.post("/api/runs", json=body, headers={**headers, "Idempotency-Key": "simultaneous-a"}),
        client.post("/api/runs", json=body, headers={**headers, "Idempotency-Key": "simultaneous-b"}),
    )
    successful = [reply.json()["id"] for reply in responses if reply.status_code == 200]
    assert successful and len(set(successful)) == 1
    assert all(reply.status_code in (200, 402) for reply in responses)
    assert any(reply.status_code == 402 for reply in responses)
    balance, reserved, runs, entries, jobs = await state(org_id)
    assert (balance, reserved, len(runs), len(entries), len(jobs)) == (1, 2, 1, 1, 1)
    assert await state(other_id) == (3, 0, [], [], [])


async def test_queue_failure_and_interrupted_transaction_leave_no_partial_reservation(workspaces, monkeypatch):
    client, [(org_id, _, env_id, headers), _] = workspaces
    body = {"environment_id": str(env_id), "agent_count": 2}
    headers = {**headers, "Idempotency-Key": "fixture-interrupted"}
    add_job = admission.add_execution_job

    async def fail_after_job_flush(*args, **kwargs):
        await add_job(*args, **kwargs)
        raise RuntimeError("synthetic failure after all writes")

    with monkeypatch.context() as patch:
        patch.setattr(admission, "add_execution_job", fail_after_job_flush)
        failure = await client.post("/api/runs", json=body, headers=headers)
        assert failure.status_code == 500
    assert await state(org_id) == (3, 0, [], [], [])

    with pytest.raises(asyncio.CancelledError):
        async with get_tenant_session(org_id) as db:
            await admission.admit_funded_run(db, org_id=org_id, environment_id=env_id, agent_count=2,
                                            concurrency=1, request_key="cancelled-transaction")
            raise asyncio.CancelledError
    assert await state(org_id) == (3, 0, [], [], [])
    result = await client.post("/api/runs", json=body, headers=headers)
    assert result.status_code == 200
    balance, reserved, runs, entries, jobs = await state(org_id)
    assert (balance, reserved, len(runs), len(entries), len(jobs)) == (1, 2, 1, 1, 1)


@pytest.mark.parametrize("deterministic", [False, True])
async def test_cron_claim_and_dispatch_share_funded_admission(workspaces, monkeypatch, deterministic):
    monkeypatch.setattr(get_settings(), "deterministic_observe_schedules", deterministic)
    client, [(org_id, project_id, env_id, headers), _] = workspaces
    count_personas = 20 if deterministic else 2
    if deterministic:
        async with get_admin_session() as db:
            (await db.get(Organization, org_id)).credit_balance = count_personas + 1
    result = await client.post(f"/api/projects/{project_id}/schedules", headers=headers, json={
        "environment_id": str(env_id), "agent_count": count_personas,
    })
    assert result.status_code == 200
    schedule_id = uuid.UUID(result.json()["id"])
    fixture_time = datetime(2000, 1, 1, tzinfo=UTC)
    async with get_admin_session() as db:
        schedule = await db.get(ScheduledRun, schedule_id)
        schedule.next_run_at = fixture_time - timedelta(hours=1)

    queue_a = DurableJobQueue(worker_id="schedule-a")
    queue_b = DurableJobQueue(worker_id="schedule-b")
    await asyncio.gather(queue_a.enqueue_due_schedules(fixture_time), queue_b.enqueue_due_schedules(fixture_time))
    async with get_admin_session() as db:
        count = (await db.scalars(select(DurableJob).where(
            DurableJob.org_id == org_id, DurableJob.job_type == "trigger_scheduled_run",
        ))).all()
        assert len(count) == 1
    trigger = await queue_a.claim_next_job()
    assert trigger is not None and trigger.id == count[0].id
    await asyncio.gather(_handle_scheduled_trigger(trigger), _handle_scheduled_trigger(trigger))
    await queue_a.complete_job(trigger.id, trigger.attempts)
    balance, reserved, runs, entries, jobs = await state(org_id)
    assert (balance, reserved, len(runs), len(entries), len(jobs)) == (1, count_personas, 1, 1, 1)
    assert runs[0].environment_id == env_id and runs[0].project_id == project_id
    assert runs[0].agent_count == count_personas
    assert jobs[0].payload_json.get("coordination", "legacy") == ("deterministic" if deterministic else "legacy")

    async with get_admin_session() as db:
        schedule = await db.get(ScheduledRun, schedule_id)
        schedule.next_run_at = fixture_time
    await queue_a.enqueue_due_schedules(fixture_time)
    second = await queue_a.claim_next_job()
    assert second is not None and second.id != trigger.id
    with pytest.raises(InsufficientCreditsError):
        await _handle_scheduled_trigger(second)
    balance, reserved, runs, entries, jobs = await state(org_id)
    assert (balance, reserved, len(runs), len(entries), len(jobs)) == (1, count_personas, 1, 1, 1)


async def test_settlement_is_idempotent_and_pending_cancellation_releases_balance(workspaces):
    client, [(org_id, _, env_id, headers), _] = workspaces
    payload = {"environment_id": str(env_id), "agent_count": 2}
    result = await client.post("/api/runs", headers=headers, json=payload)
    assert result.status_code == 200
    run_id = uuid.UUID(result.json()["id"])

    async def settle():
        async with get_admin_session() as db:
            return await settle_run_credits(db, org_id=org_id, run_id=run_id, credits_reserved=2, credits_consumed=1)

    assert await asyncio.gather(settle(), settle()) == [1, 1]
    second = await client.post("/api/runs", headers=headers, json=payload)
    assert second.status_code == 200
    cancelled_id = uuid.UUID(second.json()["id"])
    queue = DurableJobQueue()
    await asyncio.gather(
        queue.request_run_cancellation(cancelled_id, org_id=org_id),
        queue.request_run_cancellation(cancelled_id, org_id=org_id),
    )
    balance, reserved, runs, entries, jobs = await state(org_id)
    assert balance == 2 and reserved == 0 and sum(entry.delta for entry in entries) == -1
    assert len(jobs) == 2 and len(entries) == 6
    assert next(run for run in runs if run.id == cancelled_id).status == "cancelled"
    cancelled = next(job for job in jobs if job.id == cancelled_id)
    assert cancelled.status == "cancelled" and cancelled.attempts == 0
    assert cancelled.locked_by is None and cancelled.lease_expires_at is None


async def test_dispatched_run_is_not_replayed_after_interruption(workspaces, monkeypatch):
    client, [(org_id, _, env_id, headers), (other_org, _, _, other_headers)] = workspaces
    result = await client.post("/api/runs", headers=headers, json={"environment_id": str(env_id), "agent_count": 2})
    assert result.status_code == 200
    run_id = uuid.UUID(result.json()["id"])
    async with get_admin_session() as db:
        queued = await db.get(DurableJob, run_id)
        queued.available_at = datetime(1998, 1, 1, tzinfo=UTC)

    calls = []

    async def interrupted_worker(admitted_run_id, *, org_id):
        calls.append(admitted_run_id)
        async with get_tenant_session(org_id) as db:
            persona = Persona(org_id=org_id, run_id=admitted_run_id, name="Retained persona", segment_id="test",
                              narrative_json={}, behavioral_profile_json={}, mission_json={})
            db.add(persona)
            await db.flush()
            db.add(AgentSession(org_id=org_id, run_id=admitted_run_id, persona_id=persona.id, status="completed",
                                outcome="Synthetic verified predicate", outcome_verified=True))
            for value in (b"retained synthetic checkpoint", b"corruption test checkpoint"):
                store = EvidenceStore()
                artifact = store.put_bytes(org_id=str(org_id), run_id=str(admitted_run_id), kind="journey_checkpoint_json",
                                           content_type="application/json", data=value)
                await index_artifact(db, org_id=org_id, run_id=admitted_run_id, artifact=artifact)
                if value.startswith(b"corruption"):
                    (store.base_dir / artifact.storage_key).write_bytes(b"changed disposable test bytes")
        raise RuntimeError("synthetic interruption before finalization")

    monkeypatch.setattr(main, "execute_full_run", interrupted_worker)
    worker_a = DurableJobQueue(worker_id="worker-a")
    worker_b = DurableJobQueue(worker_id="worker-b")
    first = await worker_a.claim_next_job()
    assert first is not None and first.run_id == run_id
    with pytest.raises(RuntimeError, match="synthetic interruption"):
        await main._handle_execute_run(first)

    async with get_admin_session() as db:
        persisted = await db.get(DurableJob, first.id)
        persisted.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.add(LLMSpendLedger(org_id=other_org, run_id=run_id, provider="anthropic", model="claude-haiku-5-5",
                              bucket="inference", cost_usd=0.1))
    attempt = await reserve_attempt(org_id=str(org_id), run_id=str(run_id), model="claude-haiku-5-5", bucket="inference",
                                    estimate=RequestEstimate(11_000, 500, 5_000), run_budget_override=None)
    reply = LLMCallResult(text="", parsed={}, model="claude-haiku-5-5", provider="anthropic", input_tokens=10_000,
                          output_tokens=400, cache_read_tokens=0, cache_write_tokens=0, cost_usd=0.0012, latency_ms=20)
    assert await settle_attempt(attempt, reply) == (1200, False)
    second = await worker_b.claim_next_job()
    assert second is not None and second.run_id == run_id
    await main._handle_execute_run(first)
    await main._handle_execute_run(second)
    await worker_a.complete_job(first.id, first.attempts)
    await worker_b.complete_job(second.id, second.attempts)
    balance, reserved, runs, entries, jobs = await state(org_id)
    assert (balance, reserved, len(runs), len(entries), len(jobs)) == (3, 0, 1, 3, 1)
    assert calls == [run_id] and runs[0].status == "failed" and jobs[0].status == "failed"
    assert float(runs[0].actual_cost_usd) == 0.0012
    url = f"/api/runs/{run_id}"
    report = (await client.get(url, headers=headers)).json()
    assert report["manifest_verified"] and report["manifest_scope"] == "partial"
    assert report["summary"]["retained_verified_journeys"] == 1 and report["summary"]["unavailable_checkpoints"] == 1
    assert (await client.get(url, headers=other_headers)).status_code == 404
    digest = runs[0].manifest_json["artifacts"][0]["sha256"]
    assert (await client.get(f"{url}/artifacts/{digest}", headers=headers)).content == b"retained synthetic checkpoint"
    assert (await client.get(f"{url}/artifacts/{digest}", headers=other_headers)).status_code == 404


async def test_started_run_failure_preserves_first_reason_and_is_terminal(workspaces, monkeypatch):
    client, [(org_id, _, env_id, headers), _] = workspaces
    response = await client.post("/api/runs", headers=headers, json={"environment_id": str(env_id), "agent_count": 1})
    assert response.status_code == 200
    run_id = uuid.UUID(response.json()["id"])
    async with get_admin_session() as db:
        queued = await db.get(DurableJob, run_id)
        queued.available_at = datetime(1998, 1, 1, tzinfo=UTC)

    async def interrupted(run_id, *, org_id):
        raise RuntimeError("synthetic worker failure")

    monkeypatch.setattr(main, "execute_full_run", interrupted)
    worker = DurableJobQueue(worker_id="first-failure")
    job = await worker.claim_next_job()
    assert job.run_id == run_id
    with pytest.raises(RuntimeError, match="synthetic worker failure"):
        await main._handle_execute_run(job)
    reason = "Job execution failed (Error) in accessibility.py:130."
    await worker.fail_job(job.id, reason, job.attempts)
    balance, reserved, runs, _, jobs = await state(org_id)
    assert (balance, reserved) == (3, 0)
    assert runs[0].status == jobs[0].status == "failed"
    assert jobs[0].attempts == 1 and jobs[0].last_error == reason


async def test_a_failed_attempt_with_saved_seats_continues_and_one_without_them_refunds(workspaces):
    from backend.app.orchestrator.recovery import KEY
    client, [(org_id, _, env_id, headers), _] = workspaces
    worker = DurableJobQueue(worker_id="saved-seats", lease_seconds=60)

    async def attempt(saved):
        async with get_admin_session() as db:
            (await db.get(Organization, org_id)).credit_balance = 3
        assert (await client.post("/api/runs", headers=headers, json={"environment_id": str(env_id), "agent_count": 2})).status_code == 200
        job = await worker.claim_next_job()
        async with get_admin_session() as db:
            (await db.get(Run, job.run_id)).status = "running"
            row = await db.get(DurableJob, job.id)
            row.payload_json = {**row.payload_json, **({KEY: "sealed"} if saved else {})}
        await worker.fail_job(job.id, "synthetic", job.attempts)
        async with get_admin_session() as db:
            row, run = await db.get(DurableJob, job.id), await db.get(Run, job.run_id)
            state = row.status, run.status, (await db.get(Organization, org_id)).reserved_credits
            row.attempts, row.status, row.locked_by = row.max_attempts, "running", worker.worker_id
            row.lease_expires_at = datetime.now(UTC) + timedelta(seconds=60)
        if saved:
            # The last attempt gives up and returns every credit.
            await worker.fail_job(job.id, "synthetic", job.max_attempts)
            async with get_admin_session() as db:
                assert (await db.get(Run, job.run_id)).status == "failed"
                assert (await db.get(Organization, org_id)).reserved_credits == 0
                assert KEY not in (await db.get(DurableJob, job.id)).payload_json
        return state

    assert await attempt(saved=True) == ("pending", "running", 2)
    assert await attempt(saved=False) == ("failed", "failed", 0)
