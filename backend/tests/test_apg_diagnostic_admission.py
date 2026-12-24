"""Keyless validation of the private APG profile through product entry points."""

import json
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from backend.app import main
from backend.app.agent.objectives import ObjectiveCondition, ObjectiveContract
from backend.app.appintel.intelligence import PRODUCTION_MASTER_PROMPT, ProductionInterpretation
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.config import get_settings
from backend.app.db.models import DurableJob, LLMSpendAttempt, LLMSpendLedger, Organization, Run
from backend.app.db.session import get_admin_engine, get_admin_session, get_app_engine, reset_engines
from backend.app.evidence.store import sign_run_manifest
from backend.app.llm.gateway import CassetteAdapter, LLMCallResult, LLMGateway
from backend.app.llm.pricing import RequestEstimate, estimate_from_token_limits, estimate_request
from backend.app.llm.spending import BudgetExceededError, reserve_attempt, settle_attempt
from backend.app.orchestrator import apg_diagnostic as approvals
from backend.app.orchestrator import runner
from backend.app.orchestrator.queue import DurableJobQueue
from backend.app.security import validation_fixture
from backend.app.security.apg_diagnostic import (
    APG_COMBINED_CAP_MICROS,
    APG_DISCOVERY,
    APG_EXECUTION,
    APG_HISTORICAL_MICROS,
    APG_HOST,
    APG_MODEL_LIMITS,
    APG_NEW_CAP_MICROS,
    APG_PROPOSED_SEAL_SHA256,
    APG_STAGES,
    APG_SWITCH_ENTRY,
)
from backend.app.security.validation_scope import VALIDATION_ENGINES, validation_request_allowed
from backend.evals.intelligence_pilot import _unwrap
from sqlalchemy import delete, select


def test_apg_resource_scope_admits_pinned_image_namespace_only(monkeypatch):
    archive = Path("/audit/apg.zip")
    private_profile(monkeypatch, apg_archive=archive if archive.is_file() else None)
    image = f"https://{APG_HOST}/images/pattern-tabs.svg"
    assert validation_request_allowed(image, "GET", "image")
    assert not validation_request_allowed(image, "GET", "document")
    assert not validation_request_allowed(image, "POST", "image")
    assert not validation_request_allowed(f"https://{APG_HOST}/images/helper.js", "GET", "script")
    assert not validation_request_allowed(f"https://{APG_HOST}/images/../pattern-tabs.svg", "GET", "image")
    if archive.is_file():
        try:
            mime, image_bytes = validation_fixture.apg_resources()["/images/pattern-tabs.svg"]
            assert mime == "image/svg+xml" and b"<svg" in image_bytes
        finally:
            validation_fixture.apg_resources.cache_clear()


def test_apg_sealed_tariffs_and_witness_contract():
    assert sum(count * micros for count, _, _, micros in APG_MODEL_LIMITS.values()) == APG_NEW_CAP_MICROS
    assert APG_HISTORICAL_MICROS + APG_NEW_CAP_MICROS == APG_COMBINED_CAP_MICROS == 1_775_341
    for model, (_, input_limit, output_limit, micros) in APG_MODEL_LIMITS.items():
        assert estimate_from_token_limits(model, input_limit, output_limit, cache_ttl="none").micros == micros
    for contract in approvals.apg_objectives():
        assert contract.start_url == contract.destination and any(c.type == "control_panel" for c in contract.completion)
    with pytest.raises(ValueError, match="new destination"):
        ObjectiveContract(id="bad", goal="Read a protected panel", start_url=APG_DISCOVERY, kind="journey",
            feasibility="witnessed_link", completion=(ObjectiveCondition(type="url_exact", value=APG_DISCOVERY),
                                                       ObjectiveCondition(type="heading_exact", value="Disclosure")))


def private_profile(monkeypatch, *, apg_archive=None):
    settings = get_settings()
    assert settings.app_env == "test" and not settings.anthropic_api_key
    assert settings.database_admin_url.endswith("@127.0.0.1:55439/phase0_crowdlens")
    monkeypatch.setattr(type(settings), "unified_intelligence", property(lambda _: True))
    for key, value in {"validation_apg_profile": True, "live_validation_admission": True,
                       "isolate_target_processes": True, "max_concurrent_browsers": 1,
                       "inference_layout_maps": True, "validation_historical_exposure_micros": APG_HISTORICAL_MICROS,
                       "max_experiment_budget_usd": 2.25}.items():
        monkeypatch.setattr(settings, key, value)
    if apg_archive:
        monkeypatch.setattr(validation_fixture, "_APG_FILE", apg_archive)
        validation_fixture.apg_resources.cache_clear()
    return settings


def sign_file(path, data):
    path.write_text(json.dumps({"approval": data, "signature": sign_run_manifest(data)}))


async def setup_project(client):
    response = await client.post("/api/auth/test-session", json={"email": f"{uuid4()}@example.test"})
    response.raise_for_status()
    identity = response.json()
    org = UUID(identity["org_id"])
    headers = {"Authorization": f"Bearer {identity['token']}"}
    client.cookies.clear()
    async with get_admin_session() as db:
        (await db.get(Organization, org)).credit_balance = 50
    project = await client.post("/api/projects", headers=headers, json={"name": "Private APG", "primary_url": APG_DISCOVERY})
    project.raise_for_status()
    project_id = project.json()["id"]
    environments = {}
    for entry in {APG_DISCOVERY, APG_EXECUTION}:
        result = await client.post(f"/api/projects/{project_id}/environments", headers=headers,
                                   json={"name": "Sealed APG", "base_url": entry, "mode": "observe"})
        result.raise_for_status()
        environments[entry] = result.json()["id"]
    return org, headers, environments


async def admit(client, headers, env, count):
    response = await client.post("/api/runs", headers=headers, json={
        "environment_id": env, "agent_count": count, "concurrency": 1, "focus_areas": sorted(VALIDATION_ENGINES),
    })
    return response


@pytest.mark.integration
async def test_apg_reservations_allow_only_the_financial_amendment(monkeypatch, tmp_path):
    import backend.app.llm.spending as spending

    reset_engines()
    settings = private_profile(monkeypatch)
    approval_path = tmp_path / "financial.json"
    marker = tmp_path / "STOP"
    monkeypatch.setattr(approvals, "APG_FINANCIAL_APPROVAL", approval_path)
    monkeypatch.setattr(spending, "APG_STOP_FILE", marker)
    monkeypatch.setattr(settings, "live_validation_stop_file", str(marker))
    org = None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test.local") as client:
            org, headers, envs = await setup_project(client)
            disallowed = await admit(client, headers, envs[APG_DISCOVERY], 5)
            assert disallowed.status_code == 422
            response = await admit(client, headers, envs[APG_DISCOVERY], 6)
            response.raise_for_status()
            assert (await admit(client, headers, envs[APG_DISCOVERY], 6)).status_code == 409
            run_id = response.json()["id"]
            async with get_admin_session() as db:
                (await db.get(Run, UUID(run_id))).status = "running"
                (await db.get(DurableJob, UUID(run_id))).status = "completed"
            model = "claude-opus-5-5"
            limits = {"org_id": str(org), "run_id": run_id, "model": model, "bucket": "discovery",
                      "run_budget_override": None}
            estimate = RequestEstimate(44219, 4096, 258796)
            with pytest.raises(BudgetExceededError, match="not approved"):
                await reserve_attempt(estimate=estimate, **limits)
            approved = {"purpose": "apg_financial_approval", "seal_sha256": "previous-seal",
                        "combined_micros": APG_COMBINED_CAP_MICROS, "new_micros": APG_NEW_CAP_MICROS,
                        "historical_micros": APG_HISTORICAL_MICROS, "sonnet_hold_micros": 28880,
                        "confirmed_provider_credit_micros": APG_NEW_CAP_MICROS, "auto_reload": False}
            sign_file(approval_path, approved)
            with pytest.raises(BudgetExceededError, match="not approved"):
                await reserve_attempt(estimate=estimate, **limits)
            approved.update(seal_sha256=APG_PROPOSED_SEAL_SHA256)
            sign_file(approval_path, approved)
            marker.touch()
            with pytest.raises(BudgetExceededError, match="resource gate"):
                await reserve_attempt(estimate=estimate, **limits)
            marker.unlink()
            with pytest.raises(BudgetExceededError, match="per-model envelope"):
                await reserve_attempt(estimate=RequestEstimate(48001, 4096, 273924), **limits)
            key = await reserve_attempt(estimate=estimate, **limits)
            with pytest.raises(BudgetExceededError, match="settled"):
                await reserve_attempt(estimate=estimate, **limits)
            synthetic = LLMCallResult(text="", parsed={}, model=model, provider="anthropic", input_tokens=5000,
                                      output_tokens=500, cache_write_tokens=0, cache_read_tokens=0,
                                      cost_usd=0, latency_ms=0, provider_request_id="local-apg-control")
            assert await settle_attempt(key, synthetic) == (30_000, False)
            with pytest.raises(BudgetExceededError, match="request count"):
                await reserve_attempt(estimate=estimate, **limits)
            async with get_admin_session() as db:
                attempt = await db.scalar(select(LLMSpendAttempt).where(LLMSpendAttempt.id == key))
                assert attempt.provider_request_id == "local-apg-control" and attempt.status == "settled"
            next_run = await admit(client, headers, envs[APG_EXECUTION], 4)
            next_run.raise_for_status()
            next_id = next_run.json()["id"]
            async with get_admin_session() as db:
                (await db.get(Run, UUID(next_id))).status = "running"
                (await db.get(DurableJob, UUID(next_id))).status = "completed"
            for persona_model in ("claude-sonnet-5-5", "claude-haiku-5-5"):
                count, maximum_input, maximum_output, maximum_cost = APG_MODEL_LIMITS[persona_model]
                parameters = {**limits, "run_id": next_id, "model": persona_model, "bucket": "inference"}
                ceiling = RequestEstimate(maximum_input, maximum_output, maximum_cost)
                for index in range(count):
                    request = await reserve_attempt(estimate=ceiling, **parameters)
                    reply = LLMCallResult(text="", parsed={}, model=persona_model, provider="anthropic",
                        input_tokens=maximum_input, output_tokens=maximum_output, cache_write_tokens=0, cache_read_tokens=0,
                        cost_usd=0, latency_ms=0, provider_request_id=f"local-{persona_model}-{index}")
                    assert await settle_attempt(request, reply) == (maximum_cost, False)
                with pytest.raises(BudgetExceededError, match="request count"):
                    await reserve_attempt(estimate=ceiling, **parameters)
    finally:
        if org is not None:
            async with get_admin_session() as db:
                await db.execute(delete(LLMSpendLedger).where(LLMSpendLedger.org_id == org))
                await db.execute(delete(LLMSpendAttempt).where(LLMSpendAttempt.org_id == org))
        await get_admin_engine().dispose()
        await get_app_engine().dispose()
        reset_engines()


@pytest.mark.integration
async def test_keyless_funded_apg_stages_use_virtual_browser_and_signed_master(monkeypatch, tmp_path):
    archive = Path("/audit/apg.zip")
    if not archive.is_file():
        pytest.skip("Use the pinned APG keyless runner.")
    reset_engines()
    private_profile(monkeypatch, apg_archive=archive)
    approval = tmp_path / "coverage.json"
    monkeypatch.setattr(approvals, "APG_COVERAGE_APPROVAL", approval)
    assert validation_request_allowed(APG_DISCOVERY, "GET", "document")
    assert not validation_request_allowed(APG_DISCOVERY, "POST", "document")
    assert not validation_request_allowed(f"https://{APG_HOST}/benchmark.json", "GET", "document")
    assert not validation_request_allowed("https://www.w3.org/WAI/ARIA/apg/", "GET", "document")
    assert not validation_request_allowed(f"https://{APG_HOST}/patterns/../README.html", "GET", "document")
    assert len(validation_fixture.apg_resources()) > 0
    pool = get_browser_pool()
    requests = []
    active_stage = "A"

    def decide(model, system_prompt, user_text, image_png):
        requests.append((active_stage, model))
        if system_prompt == PRODUCTION_MASTER_PROMPT:
            proposal = json.loads(_unwrap(user_text))
            assert active_stage == "A" and image_png and image_png.startswith(b"\x89PNG")
            assert len(proposal["persona_slots"]) == 6 and len(proposal["states"]) >= 6
            budget = estimate_request(model, system_prompt, user_text, ProductionInterpretation.model_json_schema(),
                                      image_png, 4096, cache_ttl="none")
            _, input_ceiling, _, reservation = APG_MODEL_LIMITS[model]
            assert budget.input_tokens <= input_ceiling and budget.micros <= reservation
            print(f"APG_MASTER input_reserved={budget.input_tokens} cost_micros_reserved={budget.micros} "
                  f"states={len(proposal['states'])} slots={len(proposal['persona_slots'])}", flush=True)
            objectives = proposal["objectives"]
            return {"category": "documentation", "purpose": "Find accessible design examples.",
                    "audience": [], "risks": [], "unknowns": [], "source_states": [proposal["states"][0]["id"]],
                    "ranked_objective_ids": [objectives[0]["id"]], "claims": [], "persona_assignments": [
                        {"slot": slot["slot"], "objective_id": objectives[i % len(objectives)]["id"],
                         "complexity": "complex" if i == 1 else "simple", "role": f"Documentation reader {i + 1}",
                         "motivation": "Learn an interaction from the reference documentation."}
                        for i, slot in enumerate(proposal["persona_slots"])]}
        data = json.loads(_unwrap(user_text.split(" | ", 2)[2]))
        assert "panel_has_table" not in user_text and "No exceptions are made" not in data["objective"]
        if active_stage == "C":
            return {"choice": "stop", "rationale": "Keyless check of reused master assignments."}
        assert active_stage == "B"
        goal = data["objective"]
        target = next(label for hint, label in {
            "biography": "Ida da Fonseca", "holidays": "holidays",
            "shipping": "Shipping Address", "chart": "Data Table for Minard",
        }.items() if hint in goal)
        prefixes = ("activate_focus", "tab_to_") if data["persona"]["modality"] == "keyboard_only" else ("panel_",)
        for prefix in prefixes:
            for key, label in data["actions"].items():
                if key.startswith(prefix) and target.casefold() in label.casefold():
                    return {"choice": key, "rationale": "Keyless check of an observed authorized control."}
        return {"choice": "finish", "rationale": "Let the independent verifier check the current state."}

    gateway = LLMGateway(adapter=CassetteAdapter(tmp_path / "apg-product", handler=decide))
    stock_runner = runner.execute_full_run
    build_coverage = runner.build_coverage_map

    def admission_only_coverage(*args, **kwargs):
        # This check exercises admission and browser proof. Engine regressions run separately.
        return [item.model_copy(update={"status": "inapplicable", "reason": "Offline admission control"})
                for item in build_coverage(*args, **kwargs)]

    monkeypatch.setattr(runner, "build_coverage_map", admission_only_coverage)

    async def execute(run_id, **options):
        return await stock_runner(run_id, **options, llm_gateway_override=gateway, do_lighthouse=False, do_live_replay=False)

    monkeypatch.setattr(main, "execute_full_run", execute)
    queue = DurableJobQueue(worker_id="sealed-apg-worker", lease_seconds=600)
    try:
        async with pool.open_session(BrowserSessionSpec(str(uuid4()), "apg-boundary",
                                     allowed_primary_hosts={APG_HOST}, record_har=False, record_video=False)) as session:
            assert (await session.page.goto(APG_DISCOVERY)).status == 200
            assert await session.page.get_by_role("heading", name="Disclosure (Show/Hide)", exact=False).count()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test.local") as client:
            _, headers, envs = await setup_project(client)

            async def run_stage(stage):
                nonlocal active_stage
                active_stage = stage
                (entry, count), = [item for item, name in APG_STAGES.items() if name == stage]
                new = await admit(client, headers, envs[entry], count)
                new.raise_for_status()
                run_id = new.json()["id"]
                job = await queue.claim_next_job()
                assert job and str(job.run_id) == run_id
                await main._handle_execute_run(job)
                await queue.complete_job(job.id, job.attempts)
                result = await client.get(f"/api/runs/{run_id}", headers=headers)
                result.raise_for_status()
                report = result.json()
                assert report["status"] == "completed", report
                assert report["manifest_verified"] and report["summary"]["apg_stage"] == stage
                print(f"APG_STAGE {stage}: signed={report['manifest_verified']} sessions={len(report['sessions'])}", flush=True)
                async with get_admin_session() as db:
                    row = await db.get(Run, UUID(run_id))
                    ref, = [a for a in row.manifest_json["artifacts"] if a["kind"] == "apg_stage_json"]
                return report, ref["sha256"]

            discovery, master = await run_stage("A")
            assert not discovery["sessions"] and len(discovery["personas"]) == 6
            execution, independent = await run_stage("B")
            assert len(execution["sessions"]) == 4
            assert all(session["outcome_verified"] for session in execution["sessions"]), execution["sessions"]
            with pytest.raises(RuntimeError):
                approvals.require_apg_followup(master, independent, {"verified": ["B1"]})
            sign_file(approval, {"purpose": "apg_coverage_approval", "master_sha256": master,
                                 "execution_sha256": independent, "goal_denominator": 6, "matched_goal_count": 5})
            followup, _ = await run_stage("C")
            assert len(followup["sessions"]) == 2
            assert requests.count(("A", "claude-opus-5-5")) == 1
            assert all(model != "claude-opus-5-5" for stage, model in requests if stage != "A")
            assert all(r["actual_cost_usd"] == 0 for r in (discovery, execution, followup))
            print("APG_FUNDED stages=A,B,C assignments=6 independent_verified=4/4 reused=2 provider_requests=0")
    finally:
        await pool.shutdown()
        validation_fixture.apg_resources.cache_clear()
        await get_admin_engine().dispose()
        await get_app_engine().dispose()
        reset_engines()


@pytest.mark.integration
async def test_keyless_switch_holdout_funded_worker(monkeypatch, tmp_path):
    archive, subject = Path("/audit/apg.zip"), Path("/audit/switch")
    if not archive.is_file() or not subject.is_dir():
        pytest.skip("Use the pinned APG admission runner.")
    reset_engines()
    settings = private_profile(monkeypatch, apg_archive=archive)
    monkeypatch.setattr(settings, "validation_apg_continuation", True)
    monkeypatch.setattr(settings, "validation_apg_switch_holdout", True)
    monkeypatch.setattr(validation_fixture, "_SWITCH_SUBJECT", subject)
    pool = get_browser_pool()
    models = []

    def decide(model, system_prompt, user_text, image_png):
        models.append(model)
        if system_prompt != PRODUCTION_MASTER_PROMPT:
            body = json.loads(_unwrap(user_text.split(" | ", 2)[2]))
            action = next((key for key, label in body["actions"].items()
                           if key.startswith("section_") and label.removeprefix("Read visible section: ") in body["objective"]), None)
            return {"choice": action or "finish", "rationale": "Keyless verification from an observed section."}
        body = json.loads(_unwrap(user_text))
        assert len(body["persona_slots"]) == 5 and image_png.startswith(b"\x89PNG")
        assert all(field not in body for field in ("defect_controls", "expected_defect", "clean_controls"))
        estimate = estimate_request(model, system_prompt, user_text, ProductionInterpretation.model_json_schema(),
                                    image_png, 4096, cache_ttl="none")
        assert estimate.input_tokens <= 50_000 and estimate.micros <= 281_920
        journeys = [objective for objective in body["objectives"] if objective.get("section_heading")]
        assert journeys
        return {"category": "documentation", "purpose": "Review public interface patterns.", "audience": [],
                "risks": [], "unknowns": [], "source_states": [body["states"][0]["id"]],
                "ranked_objective_ids": [journeys[0]["id"]], "claims": [], "persona_assignments": [
                    {"slot": slot["slot"], "objective_id": journeys[i % len(journeys)]["id"],
                     "complexity": "complex" if i == 1 else "simple", "role": f"Documentation reader {i + 1}",
                     "motivation": "Learn how to navigate the reference library."}
                    for i, slot in enumerate(body["persona_slots"])]}

    gateway = LLMGateway(adapter=CassetteAdapter(tmp_path / "switch-worker", handler=decide))

    async def execute(run_id, **options):
        return await runner.execute_full_run(run_id, **options, llm_gateway_override=gateway, do_lighthouse=False)

    monkeypatch.setattr(main, "execute_full_run", execute)
    queue = DurableJobQueue(worker_id="keyless-switch", lease_seconds=600)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test.local") as client:
            identity = (await client.post("/api/auth/test-session", json={"email": f"{uuid4()}@example.test"})).raise_for_status().json()
            headers = {"Authorization": f"Bearer {identity['token']}"}
            client.cookies.clear()
            async with get_admin_session() as db:
                (await db.get(Organization, UUID(identity["org_id"]))).credit_balance = 20
            project = (await client.post("/api/projects", headers=headers, json={
                "name": "Offline Switch", "primary_url": APG_DISCOVERY})).raise_for_status().json()
            env = (await client.post(f"/api/projects/{project['id']}/environments", headers=headers, json={
                "name": "Offline", "base_url": APG_SWITCH_ENTRY, "mode": "observe"})).raise_for_status().json()
            started = (await admit(client, headers, env["id"], 5)).raise_for_status().json()
            run_id = started["id"]
            job = await queue.claim_next_job()
            assert job and str(job.run_id) == run_id
            await main._handle_execute_run(job)
            await queue.complete_job(job.id, job.attempts)
            report = (await client.get(f"/api/runs/{run_id}", headers=headers)).raise_for_status().json()
            assert report["manifest_verified"] and report["summary"]["apg_stage"] == "J"
            assert report["status"] == "completed" and len(report["sessions"]) == 5 and report["actual_cost_usd"] == 0
            assert models.count("claude-opus-5-5") == 1
            assert {"claude-haiku-5-5", "claude-sonnet-5-5"} <= set(models)
            a11y = report["summary"]["a11y_meta"]
            library = APG_SWITCH_ENTRY.rsplit("/", 1)[0]
            assert {f"{library}/{name}.html" for name in ("illustrations", "search", "overview")} <= set(a11y["observed_urls"])
            subjects = {"illustrations.html": {"image-alt", "role-img-alt"}, "search.html": {"input-image-alt"},
                        "overview.html": {"image-alt", "role-img-alt", "input-image-alt"}}
            exact_counts = {}
            for name, rules in subjects.items():
                # Preserve the frozen rule/target counts. Repeating axe establishes
                # replay only. These rules have no independent V2 adjudicator.
                rows = [row for row in report["findings"] if row["affected"]["url"] == f"{library}/{name}"
                        and row["metrics"].get("rule_id") in rules]
                assert all(row["disposition"] != "confirmed_defect" for row in rows)
                reproduced = [row for row in rows if row["replay_status"] == "reproduced"]
                assert all(row["disposition"] == "reproduced_candidate"
                           and row["evidence_status"] == "browser_reproduced"
                           and row["metrics"].get("target_path") for row in reproduced)
                exact_counts[name] = len({(row["metrics"]["rule_id"], str(row["metrics"]["target_path"]))
                                          for row in reproduced})
            assert exact_counts == {"illustrations.html": 3, "search.html": 3, "overview.html": 0}
            peer = (await client.post("/api/auth/test-session", json={"email": f"{uuid4()}@example.test"})).raise_for_status().json()
            assert (await client.get(f"/api/runs/{run_id}", headers={"Authorization": f"Bearer {peer['token']}"})).status_code == 404
            print(f"SWITCH_KEYLESS {len(report['sessions'])} signed sessions, {len(report['findings'])} findings, zero provider requests")
            print(f"SWITCH_KEYLESS_ACCESSIBLE_NAME {json.dumps(exact_counts, sort_keys=True)}")
    finally:
        await pool.shutdown()
        validation_fixture.apg_resources.cache_clear()
        await get_admin_engine().dispose()
        await get_app_engine().dispose()
        reset_engines()
