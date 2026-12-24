"""Actual funded worker validation behind the isolated pilot relay."""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from backend.app import main
from backend.app.agent import runtime
from backend.app.browser.pool import get_browser_pool
from backend.app.config import get_settings
from backend.app.db.session import get_admin_engine, get_app_engine, reset_engines
from backend.app.orchestrator import runner
from backend.app.orchestrator.queue import DurableJobQueue
from backend.evals.intelligence_pilot import CAP, HOLD, PERSONA_SLOT, PilotGateway
from backend.evals.intelligence_validation import PERSONAS, SECTION_GOAL, STEPS, check_control_panel, panel_visible
from backend.evals.launch_apps import APPLICATIONS, serve_application
from backend.evals.launch_product import exchange
from backend.tests.test_launch_product import isolation_probe, run_job


@pytest.mark.integration
async def test_intelligence_pilot(monkeypatch):
    if os.environ.get("CROWDLENS_TEST_BROKER") != "/test-broker.sock" or not Path("/launch-assets/sources.json").is_file():
        pytest.skip("Run under the sealed local relay.")
    settings = get_settings()
    assert settings.app_env == "test" and not settings.anthropic_api_key and not settings.enable_orchestration_adviser
    assert settings.database_url.endswith("@127.0.0.1:55439/phase0_crowdlens")
    for key, value in {"isolate_target_processes": True, "max_concurrent_browsers": 1,
                       "max_experiment_budget_usd": (CAP - HOLD) / 1e6, "inference_layout_maps": False}.items():
        monkeypatch.setattr(settings, key, value)
    reset_engines()
    await isolation_probe()
    cohort = await exchange({"operation": "cohort"})
    app = APPLICATIONS["tiddlywiki"]
    with serve_application(app, Path("/launch-assets"), Path("/launch-cyberchef.zip")) as entry:
        if cohort["eligibility"]:
            results = await check_control_panel(entry)
            assert await exchange({"operation": "eligibility", "controls": results}) == {"saved": True}
            await get_browser_pool().shutdown()
            return
        seal = cohort["charter"]
        expected = seal["controls"]["mouse"]
        match = replace(app, goal=SECTION_GOAL, proof_text="")
        generate = runner.generate_persona_population
        session = runner.run_persona_session
        catalog = runtime.bound_observe_actions
        observed_personas = []
        assigned = {}

        def shared_catalog(obs, journey, policy, actions, **_):
            return catalog(obs, journey, policy, actions, include_inspection=True)

        async def intents(**options):
            # Sample the actual twenty-persona generator from the same observed application.
            population = await generate(**{**options, "agent_count": 20})
            observed_personas[:] = [persona.model_dump() for persona in population]
            # Held assessment mission is independent from the generated objectives, two matched behavior profiles.
            chosen = [population[3], population[4]]
            for slot, persona in enumerate(chosen):
                assigned[persona.id] = slot
                persona.mission.goal_description = SECTION_GOAL
                persona.mission.entry_url = entry
                persona.mission.max_steps = STEPS
                persona.mission.objective_kind = "navigation"
                persona.mission.postconditions = [{"type": "url_exact", "value": expected["destination_url"]}]
            return chosen

        async def observe(**options):
            token = PERSONA_SLOT.set(assigned[options["persona"].id])
            try:
                return await session(**options, isolated_completion_check=panel_visible)
            finally:
                PERSONA_SLOT.reset(token)

        async def dispatch(run_id, *, org_id, coordination_mode):
            return await runner.execute_full_run(run_id, org_id=org_id, coordination_mode=coordination_mode,
                                                 llm_gateway_override=PilotGateway() if arm != "A" else None,
                                                 isolated_agent_gateway=PilotGateway(), bind_observe_actions=arm == "A",
                                                 do_cross_browser=False, do_lighthouse=False)

        monkeypatch.setattr(runtime, "bound_observe_actions", shared_catalog)
        monkeypatch.setattr(runner, "generate_persona_population", intents)
        monkeypatch.setattr(runner, "run_persona_session", observe)
        monkeypatch.setattr(main, "execute_full_run", dispatch)
        queue = DurableJobQueue(worker_id="intelligence-pilot", lease_seconds=25)
        queue.register_handler("execute_run", main._handle_execute_run)
        queue.start_background()
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test.local") as client:
                tenants = []
                for _ in range(2):
                    res = await client.post("/api/auth/test-session", json={"email": f"{uuid.uuid4().hex}@example.test"})
                    assert res.status_code == 200
                    client.cookies.clear()
                    tenants.append((uuid.UUID(res.json()["org_id"]), {"Authorization": f"Bearer {res.json()['token']}"}))
                for trial in cohort["schedule"]:
                    await exchange({"operation": "begin", "trial": trial})
                    arm = trial.partition("/")[2]
                    assigned.clear()
                    observed_personas.clear()
                    monkeypatch.setattr(settings, "application_intelligence", "legacy" if arm == "A" else "sonnet")
                    monkeypatch.setattr(settings, "adaptive_persona_routing", arm == "C")
                    result = await run_job(client, *tenants, match, entry, queue, False, PERSONAS, request_key=f"pilot-{arm}")
                    report = result["customer_report"]
                    for persona_session in report["sessions"]:
                        path = f"/api/runs/{report['id']}/agents/{persona_session['id']}"
                        data = await client.get(path, headers=tenants[0][1])
                        assert data.status_code == 200
                        assert (await client.get(path, headers=tenants[1][1])).status_code == 404
                        persona_session["detail"] = data.json()
                    verified = sum(bool(row["outcome_verified"] and row["step_count"]) for row in report["sessions"])
                    advisory = ((report.get("app_graph") or {}).get("intelligence") or {}).get("advisory_status")
                    technical = (result["job_status"] == "completed" and report["manifest_verified"] and len(observed_personas) == 20
                                 and not result["persona_schema_issues"] and (arm == "A" or advisory == "accepted"))
                    packet = {**result, "case": app.id, "arm": arm, "run_status": result["job_status"],
                              "technical_pass": technical, "verified_completion_count": verified,
                              "generated_population": observed_personas.copy()}
                    status = await exchange({"operation": "finish", "trial": trial, "report": packet})
                    print(f"INTELLIGENCE_CELL {arm}: {result['job_status']}, verified {verified}/{PERSONAS}", flush=True)
                    if status["halted"]:
                        break
        finally:
            await queue.stop_background()
            await get_browser_pool().shutdown()
            await get_admin_engine().dispose()
            await get_app_engine().dispose()
