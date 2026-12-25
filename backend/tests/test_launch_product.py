"""Funded worker acceptance on independently developed apps with original bytes."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from backend.app import main
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.config import get_settings
from backend.app.db.models import DurableJob, Environment, Organization, Project, Run, ScheduledRun
from backend.app.db.session import (
    get_admin_engine,
    get_admin_session,
    get_app_engine,
    get_tenant_session,
    reset_engines,
)
from backend.app.detectors.accessibility import _find_axe_script, install_axe
from backend.app.llm.gateway import CassetteAdapter, LLMGateway
from backend.app.llm.spending import _exposure
from backend.app.orchestrator import runner
from backend.app.orchestrator.queue import DurableJobQueue
from backend.app.perception.serializer import capture_observation
from backend.app.security.egress_proxy import EgressScopePolicy, isolated_egress_proxy
from backend.app.security.process_sandbox import isolated_command
from backend.app.security.redactor import redact_text
from backend.evals.launch_apps import APPLICATIONS, TERMINAL, serve_application
from backend.evals.launch_diagnostics import observe_original_objective
from backend.evals.launch_product import LaunchGateway, exchange
from playwright.async_api import Error as BrowserError
from sqlalchemy import select

ENGINES = ["functional", "usability", "accessibility", "responsive", "performance"]


async def verify_findings(report):
    """Independently reproduce exact axe rule/control pairs and identified absent anchors."""
    findings = report.get("findings", [])
    judgments = {item["id"]: "unconfirmed" for item in findings}
    targets = {}
    for item in findings:
        url = item["affected"].get("url")
        detail = item["metrics"]
        if (url and urlsplit(url).netloc == "127.0.0.1:8765"
                and (detail.get("root_cause") == "missing_fragment_target" or detail.get("rule_id"))):
            targets.setdefault(url, []).append(item)
    for url, items in targets.items():
        async with get_browser_pool().open_session(BrowserSessionSpec(
            run_id="launch-verification", session_id=uuid.uuid4().hex, allowed_primary_hosts={"127.0.0.1:8765"},
            read_only=True, record_har=False, record_video=False,
        )) as browser:
            await browser.page.goto(url, wait_until="domcontentloaded", timeout=15_000)
            axe_items = [item for item in items if item["metrics"].get("rule_id")]
            if axe_items:
                await install_axe(browser.page, _find_axe_script())
                rules = sorted({item["metrics"]["rule_id"] for item in axe_items})
                violations = await browser.page.evaluate(
                    "async ids => (await axe.run({runOnly:{type:'rule',values:ids}})).violations", rules)
                actual = {entry["id"]: {node.get("html", "")[:140] for node in entry["nodes"]} for entry in violations}
                for item in axe_items:
                    expected = {node for node in item["metrics"].get("nodes", []) if isinstance(node, str) and node}
                    if expected & actual.get(item["metrics"]["rule_id"], set()):
                        judgments[item["id"]] = "reproduced_rule_and_exact_control"
            for item in items:
                detail = item["metrics"]
                if detail.get("root_cause") == "missing_fragment_target" and await browser.page.evaluate(
                    """([control,target]) => [...document.querySelectorAll('a[href]')].some(a =>
                    a.id === control && a.getAttribute('href') === '#' + target) &&
                    !document.getElementById(target) && !document.getElementsByName(target).length""",
                    [detail.get("control"), detail.get("target")],
                ):
                    judgments[item["id"]] = "reproduced_exact_link_and_missing_destination"
    return judgments


async def admit(client, org, headers, project_id, env_id, queue, scheduled, key, agent_count):
    if not scheduled:
        response = await client.post("/api/runs", headers={**headers, "Idempotency-Key": f"launch-{key}"}, json={
            "environment_id": str(env_id), "agent_count": agent_count, "concurrency": 1, "coordination": "deterministic",
            "focus_areas": ENGINES,
        })
        assert response.status_code == 200, response.status_code
        return uuid.UUID(response.json()["id"])
    response = await client.post(f"/api/projects/{project_id}/schedules", headers=headers, json={
        "environment_id": str(env_id), "cron_expr": "0 0 * * *", "agent_count": agent_count,
    })
    assert response.status_code == 200, response.status_code
    async with get_tenant_session(org) as db:
        schedule = await db.get(ScheduledRun, uuid.UUID(response.json()["id"]))
        schedule.next_run_at = datetime.now(UTC) - timedelta(seconds=1)
    await queue.enqueue_due_schedules(datetime.now(UTC))
    async with asyncio.timeout(35):
        while True:
            async with get_tenant_session(org) as db:
                row = await db.scalar(select(Run).where(Run.project_id == project_id))
                if row:
                    return row.id
            await asyncio.sleep(0.25)


async def run_job(client, tenant, outsider, app, entry, queue, scheduled, agent_count, request_key=None):
    org, headers = tenant
    other_org, other_headers = outsider
    baseline = None
    if app.proof_text:
        async with get_browser_pool().open_session(BrowserSessionSpec(
            run_id="launch-oracle", session_id=app.id, allowed_primary_hosts={"127.0.0.1:8765"},
            read_only=True, record_har=False, record_video=False,
        )) as browser:
            await browser.page.goto(entry, wait_until="domcontentloaded", timeout=15_000)
            with suppress(BrowserError):
                await browser.page.wait_for_load_state("networkidle", timeout=2000)
            observation = await capture_observation(browser.page, include_screenshot=False)
            baseline = app.proof_text.lower() in observation.visible_text.lower()
    async with get_admin_session() as db:
        (await db.get(Organization, org)).credit_balance = 200
        project = Project(org_id=org, name=app.id, primary_url=entry)
        db.add(project)
        await db.flush()
        environment = Environment(org_id=org, project_id=project.id, name="Isolated upstream release",
                                  base_url=entry, origin_host="127.0.0.1:8765")
        db.add(environment)
        await db.flush()
        project_id, env_id = project.id, environment.id
    run_id = await admit(client, org, headers, project_id, env_id, queue, scheduled, request_key or app.id, agent_count)
    async with asyncio.timeout(1120 if scheduled else 340):
        while True:
            async with get_tenant_session(org) as db:
                job = await db.get(DurableJob, run_id)
                if job and job.status in TERMINAL:
                    break
            await asyncio.sleep(0.35)
    async with get_tenant_session(org) as db:
        funds_released = (await db.get(Organization, org)).reserved_credits == 0
    async with get_tenant_session(other_org) as db:
        assert await db.get(Run, run_id) is None
    customer = f"/api/runs/{run_id}"
    owner = await client.get(customer, headers=headers)
    assert owner.status_code == 200 and (await client.get(customer, headers=other_headers)).status_code == 404
    report = owner.json()
    assert report["status"] == job.status and funds_released
    schema_issues = []
    for session in report["sessions"]:
        if "schema validation" not in session["outcome"]:
            continue
        details = await client.get(f"{customer}/agents/{session['id']}", headers=headers)
        assert details.status_code == 200
        schema_issues.append(details.json()["session"]["memory"]["planner_issue"])
    result = {"application": app.id, "test_objective": app.goal, "job_status": job.status, "scheduled": scheduled,
              "scheduled_personas": agent_count, "funds_released": funds_released, "cross_tenant_denied": True, "customer_report": report,
              "job_error": redact_text(job.last_error or "")[:600] or None,
              "persona_schema_issues": schema_issues,
              "objective_already_true_before_actions": baseline,
              "verified_completion_count": sum(bool(session["outcome_verified"] and session["step_count"] and baseline is False)
                                               for session in report["sessions"])}
    if job.status == "completed":
        assert report["manifest_verified"] and len(report["sessions"]) == agent_count
        assert all(session["status"] in TERMINAL for session in report["sessions"])
        coverage = report["summary"]["coordination"]
        assert coverage["mode"] == "deterministic"
        if scheduled:
            final_engines = report["summary"]["engine_execution"]
            assert set(final_engines) == {engine["engine"] for engine in report["coverage_map"]}
            assert all(engine["status"] not in {"scheduled", "pending", "running"} for engine in final_engines.values())
        artifact = f"{customer}/artifacts/{coverage['artifact_sha256']}"
        content = await client.get(artifact, headers=headers)
        assert content.status_code == 200 and hashlib.sha256(content.content).hexdigest() == coverage["artifact_sha256"]
        assert (await client.get(artifact, headers=other_headers)).status_code == 404
        export = await client.get(f"{customer}/export/html", headers=headers)
        assert export.status_code == 200 and "text/html" in export.headers["content-type"]
        result["customer_html"] = export.text
        try:
            result["independent_findings"] = await verify_findings(report)
        except (TimeoutError, BrowserError) as exc:
            result["verification_error"] = type(exc).__name__
    return result


async def isolation_probe():
    async with isolated_egress_proxy(EgressScopePolicy(run_id="launch-proof", primary_hosts=set())) as (_, proxy):
        command = isolated_command((os.path.realpath(sys.executable), "-S", "-c", "import os; "
                                    "assert not os.path.exists('/test-broker.sock'); "
                                    "assert not os.path.exists('/launch-assets'); "
                                    "assert not any(key.startswith('ANTHROPIC') for key in os.environ)"), proxy_socket=proxy)
        process = await asyncio.create_subprocess_exec(*command)
        assert await process.wait() == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_independent_product_cohort(monkeypatch):
    if not os.environ.get("CROWDLENS_TEST_BROKER") or not Path("/launch-assets/sources.json").is_file():
        pytest.skip("Run the independent launch worker launcher.")
    settings = get_settings()
    assert settings.app_env == "test" and settings.database_url.endswith("@127.0.0.1:55439/phase0_crowdlens")
    assert not settings.anthropic_api_key and not settings.enable_orchestration_adviser
    monkeypatch.setattr(settings, "isolate_target_processes", True)
    monkeypatch.setattr(settings, "max_concurrent_browsers", 1)
    monkeypatch.setattr(settings, "max_experiment_budget_usd", 0.25)
    reset_engines()
    async with get_admin_session() as db:  # What earlier tests of this month left behind does not count.
        used = (await _exposure(db, uuid.uuid4(), uuid.uuid4())).global_micros
    monkeypatch.setattr(settings, "max_experiment_budget_usd", 0.25 + used / 1_000_000)
    await isolation_probe()
    cohort = await exchange({"operation": "cohort"})
    if cohort["workload"]:
        monkeypatch.setattr(settings, "deterministic_observe_schedules", True)
    if cohort.get("adaptive"):
        monkeypatch.setattr(settings, "application_intelligence", "observed")
    if cohort.get("routing_cassette"):
        assert not cohort["live"]
        monkeypatch.setattr(settings, "application_intelligence", "sonnet")
        monkeypatch.setattr(settings, "adaptive_persona_routing", True)
        monkeypatch.setattr(settings, "inference_layout_maps", True)
    current = {}
    generate = runner.generate_persona_population

    async def objectives(**options):
        personas = await generate(**options)
        if cohort.get("adaptive"):
            for persona in personas:
                persona.mission.max_steps = 2 if cohort["workload"] else 5
            return personas
        app, entry = current["app"], current["entry"]
        for persona in personas:
            persona.mission.goal_description = app.goal
            persona.mission.entry_url = entry
            persona.mission.max_steps = 4 if cohort["workload"] else 6
            persona.mission.postconditions = [{"type": "text_contains", "value": app.proof_text}] if app.proof_text else []
        return personas

    def recorded_decision(*, model, system_prompt, user_text, image_png):
        payload = json.loads(user_text.split("\n", 1)[1].rsplit("\n", 1)[0])
        if "states" in payload:
            assert image_png is None and model == "claude-sonnet-5-5"
            return {"category": "offline cassette", "purpose": "Verify the typed interpretation path", "audience": [],
                    "risks": [], "unknowns": [], "source_states": [payload["states"][0]["id"]],
                    "ranked_objective_ids": []}
        choice = "finish" if user_text.startswith("Step 3/") else "scroll"
        assert choice in payload["actions"]
        return {"choice": choice, "rationale": "Scripted test response for the observed action contract"}

    async def execute(run_id, *, org_id, coordination_mode="legacy"):
        gateway = (LLMGateway(adapter=CassetteAdapter(Path("/tmp/launch-routing-cassette"), handler=recorded_decision))
                   if cohort.get("routing_cassette") else None)
        return await runner.execute_full_run(run_id, org_id=org_id, coordination_mode=coordination_mode,
                                             llm_gateway_override=gateway,
                                             isolated_agent_gateway=LaunchGateway() if cohort["live"] else None,
                                             do_lighthouse=False, do_cross_browser=False)

    monkeypatch.setattr(runner, "generate_persona_population", objectives)
    monkeypatch.setattr(main, "execute_full_run", execute)
    queue = DurableJobQueue(worker_id="independent-launch", lease_seconds=25)
    queue.register_handler("execute_run", main._handle_execute_run)
    queue.register_handler("trigger_scheduled_run", main._handle_scheduled_trigger)
    queue.start_background()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test.local") as client:
            tenants = []
            for _ in range(2):
                session = await client.post("/api/auth/test-session", json={"email": f"{uuid.uuid4().hex}@example.test"})
                assert session.status_code == 200
                client.cookies.clear()
                tenants.append((uuid.UUID(session.json()["org_id"]), {"Authorization": f"Bearer {session.json()['token']}"}))
            for key in cohort["applications"]:
                if not (await exchange({"operation": "begin", "application": key}))["accepted"]:
                    continue
                start = time.monotonic()
                with serve_application(APPLICATIONS[key], Path("/launch-assets"), Path("/launch-cyberchef.zip")) as entry:
                    current.update(app=APPLICATIONS[key], entry=entry)
                    objective_controls = (await observe_original_objective(key, entry)
                                          if cohort.get("original_objective_controls") else None)
                    result = await run_job(client, *tenants, APPLICATIONS[key], entry, queue, cohort["workload"], cohort["agent_count"])
                if objective_controls is not None:
                    result["historical_objective_controls"] = objective_controls
                if cohort.get("routing_cassette"):
                    result["inference_source"] = "scripted cassette, no provider call"
                    report = result["customer_report"]
                    assert report["app_graph"]["intelligence"]["advisory_status"] == "accepted"
                    decisions = report["summary"]["model_routing"][0]["decisions"]
                    assert [item["model"] for item in decisions[:2]] == ["claude-sonnet-5-5", "claude-haiku-5-5"]
                result["elapsed_ms"] = round((time.monotonic() - start) * 1000)
                assert await exchange({"operation": "finish", "application": key, "report": result}) == {"saved": True}
                print("LAUNCH_CELL " + json.dumps({"application": key, "status": result["job_status"],
                                                   "elapsed_ms": result["elapsed_ms"]}), flush=True)
    finally:
        await queue.stop_background()
        await get_browser_pool().shutdown()
        await get_admin_engine().dispose()
        await get_app_engine().dispose()
        reset_engines()
