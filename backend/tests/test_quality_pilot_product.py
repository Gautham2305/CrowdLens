"""Quality-first application trial using the actual funded API and isolated worker."""

import os
import time
import uuid
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from backend.app import main
from backend.app.browser.pool import get_browser_pool
from backend.app.config import get_settings
from backend.app.db.session import get_admin_engine, get_app_engine, reset_engines
from backend.app.orchestrator import runner
from backend.app.orchestrator.queue import DurableJobQueue
from backend.evals.intelligence_pilot import PERSONA_SLOT
from backend.evals.intelligence_validation import check_control_panel
from backend.evals.launch_apps import APPLICATIONS, serve_application
from backend.evals.launch_product import exchange
from backend.evals.quality_cases import CHECKS, DONE, GOALS, OPEN, baseline_replay, check_todos, seeded_session
from backend.evals.quality_pilot import CAP, EXPECTED_CARRYOVER, QualityGateway
from backend.tests.test_launch_product import isolation_probe, run_job


@pytest.mark.integration
async def test_quality_pilot(monkeypatch):
    if os.environ.get("CROWDLENS_TEST_BROKER") != "/test-broker.sock" or not Path("/launch-assets/sources.json").is_file():
        pytest.skip("Run with the local quality-first study launcher.")
    settings = get_settings()
    assert settings.app_env == "test" and not settings.anthropic_api_key and not settings.enable_orchestration_adviser
    assert settings.database_url.endswith("@127.0.0.1:55439/phase0_crowdlens")
    for key, value in {"isolate_target_processes": True, "max_concurrent_browsers": 1, "application_intelligence": "opus",
                       "quality_first_personas": True, "inference_layout_maps": True,
                       "max_experiment_budget_usd": (CAP - EXPECTED_CARRYOVER) / 1e6}.items():
        monkeypatch.setattr(settings, key, value)
    reset_engines()
    await isolation_probe()
    fleet = await exchange({"operation": "cohort"})
    assets, cyberchef = Path("/launch-assets"), Path("/launch-cyberchef.zip")
    pool = get_browser_pool()
    if fleet["eligibility"]:
        controls = {}
        with serve_application(APPLICATIONS["tiddlywiki"], assets, cyberchef) as entry:
            controls["tiddlywiki"] = {"checks": await check_control_panel(entry), "unnamed_control_replays": await baseline_replay(entry)}
        with serve_application(APPLICATIONS["todomvc"], assets, cyberchef) as entry:
            controls["todomvc"] = {"checks": await check_todos(entry), "data_seed": [DONE, OPEN]}
        assert await exchange({"operation": "eligibility", "controls": controls}) == {"saved": True}
        await pool.shutdown()
        return

    generate, run_session = runner.generate_persona_population, runner.run_persona_session
    case = entry = None
    participants, population = {}, []

    async def generate_missions(**options):
        graph = options["discovery"].app_model["intelligence"]
        assert graph["advisory_status"] == "accepted" and graph["advisory_model"] == "claude-opus-5-5"
        people = await generate(**{**options, "agent_count": 20})
        population[:] = [person.model_dump() for person in people]
        chosen = [people[3], people[4]]
        for slot, person in enumerate(chosen):
            participants[person.id] = slot
            person.mission.goal_description = GOALS[case]
            person.mission.entry_url = entry
            person.mission.max_steps = 4
            person.mission.objective_kind = "navigation"
            person.mission.postconditions = []  # the evaluator remains outside the provider prompt
        return chosen

    async def observe(**options):
        token = PERSONA_SLOT.set(participants[options["persona"].id])
        try:
            return await run_session(**options, isolated_completion_check=CHECKS[case])
        finally:
            PERSONA_SLOT.reset(token)

    async def execute(run_id, *, org_id, coordination_mode):
        return await runner.execute_full_run(run_id, org_id=org_id, coordination_mode=coordination_mode,
                                             llm_gateway_override=QualityGateway(), isolated_agent_gateway=QualityGateway(),
                                             do_cross_browser=False, do_lighthouse=False)

    monkeypatch.setattr(runner, "generate_persona_population", generate_missions)
    monkeypatch.setattr(runner, "run_persona_session", observe)
    monkeypatch.setattr(main, "execute_full_run", execute)
    queue = DurableJobQueue(worker_id="quality-first", lease_seconds=25)
    queue.register_handler("execute_run", main._handle_execute_run)
    queue.start_background()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test.local") as client:
            tenants = []
            for _ in range(2):
                response = await client.post("/api/auth/test-session", json={"email": f"{uuid.uuid4().hex}@example.test"})
                assert response.status_code == 200
                client.cookies.clear()
                tenants.append((uuid.UUID(response.json()["org_id"]), {"Authorization": f"Bearer {response.json()['token']}"}))
            for trial in fleet["schedule"]:
                case = trial.partition("/")[0]
                await exchange({"operation": "begin", "trial": trial})
                participants.clear()
                population.clear()
                started = time.monotonic()
                with serve_application(APPLICATIONS[case], assets, cyberchef) as entry, monkeypatch.context() as flags:
                    seed = fleet["seal"]["controls"][case].get("data_seed")
                    opener = pool.open_session
                    if seed:
                        assert seed == [DONE, OPEN]
                        flags.setattr(pool, "open_session", lambda spec: seeded_session(opener, spec, entry))  # noqa: B023
                    app = replace(APPLICATIONS[case], goal=GOALS[case], proof_text="")
                    result = await run_job(client, *tenants, app, entry, queue, False, 2, request_key=f"quality-{case}")
                report = result["customer_report"]
                for session in report["sessions"]:
                    path = f"/api/runs/{report['id']}/agents/{session['id']}"
                    detail = await client.get(path, headers=tenants[0][1])
                    assert detail.status_code == 200 and (await client.get(path, headers=tenants[1][1])).status_code == 404
                    session["detail"] = detail.json()
                verified = sum(bool(item["outcome_verified"] and item["step_count"]) for item in report["sessions"])
                packet = {**result, "case": case, "arm": "quality", "run_status": result["job_status"],
                          "technical_pass": report["manifest_verified"] and len(population) == 20 and bool(verified),
                          "verified_completion_count": verified, "generated_population": population.copy(),
                          "elapsed_ms": round(1000 * (time.monotonic()-started))}
                status = await exchange({"operation": "finish", "trial": trial, "report": packet})
                print(f"QUALITY_CELL {case}: {result['job_status']}, verified {verified}/2", flush=True)
                if status["halted"]:
                    break
    finally:
        await queue.stop_background()
        await pool.shutdown()
        await get_admin_engine().dispose()
        await get_app_engine().dispose()
