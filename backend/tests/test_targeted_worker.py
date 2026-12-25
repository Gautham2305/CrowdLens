"""Keyless funded-run test for independently specified journey execution."""

import json
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from backend.app import main
from backend.app.agent.objectives import ObjectiveCondition, ObjectiveContract
from backend.app.browser.pool import get_browser_pool
from backend.app.config import get_settings
from backend.app.db.models import Artifact
from backend.app.db.session import get_admin_engine, get_app_engine, get_tenant_session, reset_engines
from backend.app.llm.gateway import CassetteAdapter, LLMGateway
from backend.app.orchestrator import runner
from backend.app.orchestrator.queue import DurableJobQueue
from backend.evals.component_validation import score_execution
from backend.evals.intelligence_pilot import _unwrap
from backend.tests.test_launch_product import isolation_probe, run_job
from backend.tests.test_targeted_components import ComponentSite
from sqlalchemy import select


@pytest.mark.integration
async def test_worker_separates_independent_goal_from_private_completion_conditions(monkeypatch, tmp_path):
    settings = get_settings()
    assert settings.app_env == "test" and not settings.anthropic_api_key
    monkeypatch.setattr(type(settings), "unified_intelligence", property(lambda _: True))
    monkeypatch.setattr(settings, "isolate_target_processes", True)
    monkeypatch.setattr(settings, "max_concurrent_browsers", 1)
    # Earlier tests share this database and its month. The budget is not what this test is about.
    monkeypatch.setattr(settings, "max_experiment_budget_usd", 1000.0)
    reset_engines()
    await isolation_probe()
    entry = "http://127.0.0.1:8765/affected"
    destination = ObjectiveCondition(type="url_exact", value=entry + "#assembly")

    def objective(id_, heading, complexity):
        return ObjectiveContract(id=id_, goal="Find the assembly instructions in the repair notes.", start_url=entry,
                                 kind="journey", feasibility="independently_specified", complexity=complexity,
                                 start_conditions=(ObjectiveCondition(type="heading_exact", value="Repair notes"),),
                                 completion=(destination, ObjectiveCondition(type="heading_exact", value=heading)))

    goals = (objective("positive-private", "Assembly steps", "simple"),
             objective("negative-private", "Unreachable evaluator sentinel", "complex"))
    seen = set()

    def decision(model, system_prompt, user_text, image_png):
        seen.add(model)
        assert "Unreachable evaluator sentinel" not in user_text + system_prompt
        assert "positive-private" not in user_text + system_prompt and "negative-private" not in user_text + system_prompt
        if model == "claude-sonnet-5-5":
            assert image_png and image_png.startswith(b"\x89PNG")
        else:
            assert image_png is None
        actions = json.loads(_unwrap(user_text.split(" | ", 2)[2]))["actions"]
        selected = next((key for key, label in actions.items() if key.startswith("open_") and label == "Assembly steps"), None)
        return {"choice": selected or ("finish" if "finish" in actions else "stop"), "rationale": "Keyless action contract control."}

    gateway = LLMGateway(adapter=CassetteAdapter(tmp_path / "independent-objectives", handler=decision))

    async def execute(run_id, *, org_id, coordination_mode):
        return await runner.execute_full_run(run_id, org_id=org_id, coordination_mode=coordination_mode,
            specified_objectives=goals, llm_gateway_override=gateway, do_cross_browser=False, do_lighthouse=False)

    monkeypatch.setattr(main, "execute_full_run", execute)
    server = ThreadingHTTPServer(("127.0.0.1", 8765), ComponentSite)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    queue = DurableJobQueue(worker_id="component-objectives-control", lease_seconds=120)
    queue.register_handler("execute_run", main._handle_execute_run)
    queue.start_background()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test.local") as client:
            tenants = []
            for _ in range(2):
                response = await client.post("/api/auth/test-session", json={"email": f"{uuid4().hex}@example.test"})
                assert response.status_code == 200
                client.cookies.clear()
                identity = response.json()
                tenants.append((UUID(identity["org_id"]), {"Authorization": f"Bearer {identity['token']}"}))
            fixture = SimpleNamespace(id="component-objectives", proof_text="", goal=goals[0].goal)
            result = await run_job(client, *tenants, fixture, entry, queue, False, len(goals))
            report = result["customer_report"]
            assert result["job_status"] == "completed", result["job_error"]
            assert result["funds_released"] and result["cross_tenant_denied"] and report["manifest_verified"]
            assignments = report["summary"]["objective_coverage"]
            assert assignments["track"] == "independent_execution"
            personas = {row["id"]: row["persona_id"] for row in assignments["assignments"]}
            path = f"/api/runs/{report['id']}/artifacts/"
            org, headers = tenants[0]
            assert (await client.get(path + assignments["artifact_sha256"], headers=headers)).status_code == 200
            async with get_tenant_session(org) as db:
                digests = (await db.scalars(select(Artifact.sha256).where(Artifact.run_id == UUID(report["id"]),
                               Artifact.kind == "journey_checkpoint_json"))).all()
            checkpoints = {}
            for digest in digests:
                response = await client.get(path + digest, headers=headers)
                assert response.status_code == 200
                checkpoint = response.json()
                checkpoints[checkpoint["persona_id"]] = checkpoint
            assert [score_execution(goal, checkpoints[personas[goal.id]], manifest_verified=report["manifest_verified"])
                    for goal in goals] == ["pass", "execution_or_product_verifier_failed"]
            assert seen == {"claude-haiku-5-5", "claude-sonnet-5-5"}
            assert report["actual_cost_usd"] == 0
    finally:
        await queue.stop_background()
        await get_browser_pool().shutdown()
        await get_admin_engine().dispose()
        await get_app_engine().dispose()
        reset_engines()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
