"""Serial funded API/worker arms in an isolated synthetic fixture namespace."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from backend.app import main
from backend.app.agent.runtime import verify_postconditions
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.config import get_settings
from backend.app.db.models import (
    AgentSession,
    AgentStep,
    DurableJob,
    Environment,
    Finding,
    Organization,
    Persona,
    Project,
    Run,
)
from backend.app.db.session import (
    get_admin_engine,
    get_admin_session,
    get_app_engine,
    get_tenant_session,
    reset_engines,
)
from backend.app.orchestrator import runner
from backend.app.orchestrator.queue import DurableJobQueue
from backend.app.perception.serializer import capture_observation
from backend.app.security.egress_proxy import EgressScopePolicy, isolated_egress_proxy
from backend.app.security.process_sandbox import isolated_command
from backend.evals.hierarchy_bridge import HierarchyAdapter, HierarchyGateway
from backend.evals.hierarchy_cases import ARMS, CASES, PERSONAS, STEPS, fixture_html
from backend.evals.hierarchy_v2_cases import CASES_V2, completion_predicates
from playwright.async_api import Error as BrowserError
from sqlalchemy import select


@pytest.mark.integration
@pytest.mark.asyncio
async def test_paired_funded_worker_study(monkeypatch):
    relay = os.environ.get("CROWDLENS_HIERARCHY_MODE")
    if relay not in {"offline", "live", "remaining", "v2-offline", "v2-fault", "v2-live"}:
        pytest.skip("Run the private hierarchy relay launcher.")
    settings = get_settings()
    assert settings.app_env == "test" and not settings.anthropic_api_key
    assert settings.database_url.endswith("@127.0.0.1:55439/phase0_crowdlens")
    monkeypatch.setattr(settings, "enable_orchestration_adviser", True)
    monkeypatch.setattr(settings, "isolate_target_processes", True)
    monkeypatch.setattr(settings, "max_concurrent_browsers", 1)
    monkeypatch.setattr(settings, "max_experiment_budget_usd", 0.50)
    reset_engines()

    async with isolated_egress_proxy(EgressScopePolicy(run_id="relay-proof", primary_hosts=set())) as (_, sock):
        command = isolated_command(("/usr/bin/python3", "-S", "-c",
                                    "import os; assert not os.path.exists('/test-broker.sock'); "
                                    "assert not any(k.startswith('ANTHROPIC') for k in os.environ)"), proxy_socket=sock)
        child = await asyncio.create_subprocess_exec(*command)
        assert await child.wait() == 0

    versioned = relay.startswith("v2-")
    cohort = CASES_V2 if versioned else CASES
    cases = {"offline": CASES[:1], "live": CASES, "remaining": CASES[1:],
             "v2-offline": CASES_V2, "v2-fault": CASES_V2[:1], "v2-live": CASES_V2}[relay]
    resources = {f"/{case.id}{path}": fixture_html(case, page) for case in cohort for path, page in case.pages.items()}

    class KnownFixture(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            body = resources.get(self.path)
            if self.path == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    current = {}
    generate = runner.generate_persona_population

    async def paired_personas(**kwargs):
        personas = await generate(**kwargs)
        case = current["case"]
        for index, persona in enumerate(personas):
            persona.name = PERSONAS[index]
            persona.behavioral_profile.input_modality = "pointer"
            persona.behavioral_profile.digital_proficiency = (0.35, 0.90)[index]
            persona.mission.goal_description = case.goal
            persona.mission.entry_url = case.url("/")
            persona.mission.max_steps = STEPS
            persona.mission.postconditions = completion_predicates(case)
        return personas

    async def worker_run(run_id, *, org_id, coordination_mode="legacy"):
        trial = f"{current['case'].id}/{current['arm']}"
        assert coordination_mode == current["arm"]
        if relay == "v2-fault" and coordination_mode == "legacy":
            raise RuntimeError("Synthetic independent arm failure")
        gateway = HierarchyGateway(Path("/test-broker.sock"), trial, role="persona")
        adviser = HierarchyGateway(Path("/test-broker.sock"), trial, role="adviser") if coordination_mode == "sonnet" else None
        return await runner.execute_full_run(
            run_id, org_id=org_id, coordination_mode=coordination_mode, isolated_agent_gateway=gateway,
            isolated_adviser_gateway=adviser, bind_observe_actions=True, do_lighthouse=False, do_cross_browser=False,
        )

    monkeypatch.setattr(runner, "generate_persona_population", paired_personas)
    monkeypatch.setattr(main, "execute_full_run", worker_run)
    if relay == "v2-fault":
        execute_persona = runner.run_persona_session

        async def one_browser_failure(**kwargs):
            if current["arm"] == "deterministic" and kwargs["persona"].name == PERSONAS[0]:
                raise BrowserError("Synthetic persona-local browser closure")
            return await execute_persona(**kwargs)

        monkeypatch.setattr(runner, "run_persona_session", one_browser_failure)
    queue = DurableJobQueue(worker_id="hierarchy-study", lease_seconds=20)
    queue.register_handler("execute_run", main._handle_execute_run)

    with ThreadingHTTPServer(("127.0.0.1", 8765), KnownFixture) as service:
        thread = threading.Thread(target=service.serve_forever, daemon=True)
        thread.start()
        queue.start_background()
        try:
            if relay == "v2-offline":
                for case in cases:
                    await _verify_fixture_in_browser(case)
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test.local") as client:
                tenants = []
                for _ in range(2):
                    signed = await client.post("/api/auth/test-session", json={"email": f"{uuid.uuid4().hex}@example.test"})
                    assert signed.status_code == 200
                    client.cookies.clear()
                    tenants.append((uuid.UUID(signed.json()["org_id"]), {"Authorization": f"Bearer {signed.json()['token']}"}))
                (org_id, headers), (other_id, other_headers) = tenants
                for case in cases:
                    async with get_admin_session() as db:
                        org = await db.get(Organization, org_id)
                        org.credit_balance = 30
                        project = Project(org_id=org_id, name=case.id, primary_url=case.url("/"))
                        db.add(project)
                        await db.flush()
                        env = Environment(org_id=org_id, project_id=project.id, name="Observe", base_url=case.url("/"),
                                          origin_host="127.0.0.1:8765")
                        db.add(env)
                        await db.flush()
                        env_id = env.id
                    for shift in range(len(ARMS)):
                        arm = ARMS[(cohort.index(case) + shift) % len(ARMS)]
                        trial = f"{case.id}/{arm}"
                        if versioned:
                            checkpoint = HierarchyAdapter(Path("/test-broker.sock"), trial)
                            claim = await checkpoint.exchange({"operation": "claim", "trial": trial})
                            assert isinstance(claim.get("claimed"), bool)
                            if not claim["claimed"]:
                                continue
                        current.update(case=case, arm=arm)
                        report = await _run_cell(client, org_id, headers, other_id, other_headers, case, arm, env_id)
                        if versioned:
                            saved = await checkpoint.exchange({"operation": "finish", "trial": trial, "report": report})
                            assert saved == {"saved": True}
                        else:
                            assert report["run_status"] == report["job_status"] == "completed"
        finally:
            await queue.stop_background()
            await get_browser_pool().shutdown()
            service.shutdown()
            thread.join(timeout=3)
            await get_admin_engine().dispose()
            await get_app_engine().dispose()
            reset_engines()


async def _verify_fixture_in_browser(case):
    """Independent oracle using actual fragment activation and Chromium's :target state."""
    spec = BrowserSessionSpec(run_id="fixture-oracle", session_id=case.id, allowed_primary_hosts={"127.0.0.1:8765"},
                              read_only=True, record_har=False, record_video=False)
    async with get_browser_pool().open_session(spec) as session:
        page = session.page
        seen_edges = {}
        observed_missing = set()
        predicates = completion_predicates(case)

        async def verify():
            observed = await capture_observation(page, modality="pointer", include_screenshot=False)
            return verify_postconditions(predicates, observed, session, require_task_evidence=True)[0]

        for path in case.pages:
            await page.goto(case.url(path), wait_until="domcontentloaded")
            assert await verify() == (path == case.destination)
            links = await page.locator("a").evaluate_all("links => links.map(a => [a.id, a.getAttribute('href'), a.href])")
            seen_edges[case.url(path)] = {url for _, href, url in links if not href.startswith("#")}
            for control, href, url in links:
                if href.startswith("#"):
                    await page.goto(case.url(path), wait_until="domcontentloaded")
                    await page.locator(f"a[id={json.dumps(control)}]").click()
                    assert page.url == url
                    target = page.locator(":target")
                    fragment = urlsplit(url).fragment
                    if not await target.count():
                        observed_missing.add((path, control, fragment))
                    else:
                        assert await target.count() == 1 and await target.is_visible()
                        assert await target.evaluate("node => node.tagName === 'H2' && node.id !== ''")
                        assert await target.get_attribute("id") == fragment
        assert observed_missing == set(case.defects)
        reachable = {case.url("/")}
        while True:
            expanded = reachable | {destination for origin in reachable for destination in seen_edges[origin]}
            if expanded == reachable:
                break
            assert expanded <= seen_edges.keys()
            reachable = expanded
        assert case.url(case.destination) in reachable and case.destination != "/"

        await page.goto(case.url("/"))
        await page.locator("h1").evaluate("(element, text) => element.textContent = text", predicates[1]["value"])
        assert not await verify(), "A matching heading alone must not satisfy the objective."
        await page.goto(case.url(case.destination))
        await page.locator("h1").evaluate("element => element.parentElement.style.visibility = 'hidden'")
        assert not await verify(), "A hidden heading at the correct URL must not satisfy the objective."
    print(f"HIERARCHY_ORACLE {case.id}: {len(case.pages)} pages, {len(observed_missing)} absent targets, objective controls passed.",
          flush=True)


async def _run_cell(client, org_id, headers, other_id, other_headers, case, arm, env_id):
    start = time.monotonic()
    body = {"environment_id": str(env_id), "agent_count": 2, "concurrency": 1, "coordination": arm,
            "focus_areas": ["functional", "usability"]}
    key = {**headers, "Idempotency-Key": f"paired-{case.id}-{arm}"}
    response = await client.post("/api/runs", headers=key, json=body)
    assert response.status_code == 200
    run_id = uuid.UUID(response.json()["id"])
    assert (await client.post("/api/runs", headers=key, json=body)).json()["id"] == str(run_id)
    assert (await client.post("/api/runs", headers=key, json={**body, "coordination": "deterministic" if arm == "legacy" else "legacy"})).status_code == 409
    async with asyncio.timeout(145):
        while True:
            async with get_tenant_session(org_id) as db:
                job = await db.get(DurableJob, run_id)
                if job and job.status in {"completed", "failed", "cancelled"}:
                    break
            await asyncio.sleep(0.25)
    async with get_tenant_session(org_id) as db:
        run = await db.get(Run, run_id)
        sessions = list(await db.scalars(select(AgentSession).where(AgentSession.run_id == run_id)))
        persona_names = dict((await db.execute(select(Persona.id, Persona.name).where(Persona.run_id == run_id))).all())
        steps = list(await db.scalars(select(AgentStep).where(AgentStep.run_id == run_id).order_by(AgentStep.step_index)))
        findings = list(await db.scalars(select(Finding).where(Finding.run_id == run_id)))
        scope = run.summary_json.get("coordination", {}) if run.summary_json else {}
        verification = run.summary_json.get("finding_verification", {}) if run.summary_json else {}
        if run.status == "completed":
            assert scope["mode"] == arm and len(sessions) == len(PERSONAS)
            assert (await db.get(Organization, org_id)).reserved_credits == 0
    async with get_tenant_session(other_id) as db:
        assert await db.get(Run, run_id) is None
        for session in sessions:
            assert await db.get(AgentSession, session.id) is None
    assert (await client.get(f"/api/runs/{run_id}", headers=other_headers)).status_code == 404
    if arm != "legacy" and run.status == "completed":
        artifact = f"/api/runs/{run_id}/artifacts/{scope['artifact_sha256']}"
        allowed = await client.get(artifact, headers=headers)
        assert allowed.status_code == 200 and allowed.json()["evidence"] == scope["evidence"]
        assert hashlib.sha256(allowed.content).hexdigest() == scope["artifact_sha256"]
        assert (await client.get(artifact, headers=other_headers)).status_code == 404
    report = {"case": case.id, "arm": arm, "run_status": run.status, "job_status": job.status, "finding_verification": verification,
              "elapsed_ms": round((time.monotonic() - start) * 1000), "coordination": scope,
              "journeys": [{"persona": persona_names[s.persona_id], "verified": s.outcome_verified, "status": s.status, "outcome": s.outcome,
                            "browser_failure": s.memory_json.get("browser_failure", False),
                            "planner_issue": s.memory_json.get("planner_issue"), "observed": s.memory_json.get("observed_scope_ids", []),
                            "actions": [{"action": st.action_type, "url": st.url, "policy": st.policy_decision_json}
                                        for st in steps if st.session_id == s.id]} for s in sessions],
              "findings": [{"title": f.title, "provenance": f.provenance, "affected": f.affected_json,
                            "detail": f.metrics_json, "evidence_refs": f.evidence_refs_json} for f in findings],
              "isolation_verified": True, "database_cost": float(run.actual_cost_usd or 0)}
    print("HIERARCHY_CELL " + json.dumps(report, ensure_ascii=True), flush=True)
    assert run.status == job.status
    return report
