"""Complete end-to-end Run Pipeline: Discovery -> Personas -> Batched 20-Agent Loop -> 9 Engines -> Verification -> Manifest."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlsplit

from playwright.async_api import Error as BrowserError
from sqlalchemy import select

from backend.app.agent.journey import fingerprint, page_context
from backend.app.agent.objectives import ObjectiveContract
from backend.app.agent.runtime import AgentSessionOutcome, CandidateFinding, run_persona_session
from backend.app.appintel.explorer import DiscoveryResult, discover_application, route_family
from backend.app.billing.ledger import settle_run_credits
from backend.app.browser.pool import get_browser_pool
from backend.app.browser.resources import BrowserCapacityError
from backend.app.config import get_settings
from backend.app.db.models import (
    AgentSession,
    AgentStep,
    AppModel,
    CoverageItem,
    CredentialSet,
    Environment,
    Finding,
    FindingCluster,
    LoadAuthorization,
    LoadTest,
    Organization,
    OutboundWebhook,
    Persona,
    Run,
    StateUnderstandingCache,
)
from backend.app.db.session import get_tenant_session
from backend.app.detectors.accessibility import run_accessibility_engine
from backend.app.detectors.cross_browser import run_cross_browser_engine
from backend.app.detectors.functional import run_functional_engine
from backend.app.detectors.links import inspect_section_links
from backend.app.detectors.load import compile_har_to_k6, run_authorized_load_test
from backend.app.detectors.payments import passive_offer_checks, run_payments_engine
from backend.app.detectors.performance import run_performance_engine
from backend.app.detectors.responsive import run_responsive_engine
from backend.app.detectors.security_hygiene import run_security_hygiene_engine
from backend.app.detectors.usability import run_usability_engine
from backend.app.evidence.pipeline import verify_and_assemble_findings
from backend.app.evidence.store import EvidenceStore, StoredArtifact, index_artifact, sign_run_manifest
from backend.app.llm.allocation import persona_wallet
from backend.app.llm.gateway import LLMGateway
from backend.app.llm.spending import VALIDATION_PERSONAS_PER_RUN, BudgetExceededError
from backend.app.orchestrator import progress
from backend.app.orchestrator.apg_diagnostic import (
    apg_objectives,
    continuation_execution,
    read_apg_stage,
    require_apg_followup,
)
from backend.app.orchestrator.coordination import (
    Check,
    CoordinationMode,
    DeterministicAdviser,
    Inspection,
    Objective,
    SonnetAdviser,
    State,
    coordinate,
)
from backend.app.orchestrator.queue import get_job_queue
from backend.app.orchestrator.recovery import KEY as UNITS_KEY
from backend.app.orchestrator.recovery import EngineResult, ObserveUnits, current_claim
from backend.app.orchestrator.resource_pause import RESOURCE_LEASE_DIRECTORY, SpecialistResourcePause
from backend.app.personas.generator import GeneratedPersona, build_coverage_map, generate_persona_population
from backend.app.reporting.exporters import diff_findings_against_baseline
from backend.app.security.apg_diagnostic import configured_apg_stages
from backend.app.security.http_client import http_origin, pinned_http_client
from backend.app.security.policy_gate import EnvironmentMode
from backend.app.security.redactor import redact_evidence, redact_evidence_url, redact_session_memory
from backend.app.security.validation_scope import VALIDATION_ENGINES, validation_entries, validation_request_allowed
from backend.app.security.vault import decrypt_secret
from backend.app.verification.service import has_current_authority, normalize_target_host, validate_load_dispatch


def specialist_states(entry_url: str, discovered: list[dict[str, Any]], outcomes: list[AgentSessionOutcome],
                      *, sealed_scope: bool) -> list[dict[str, Any]]:
    """Add a bounded set of successful browser-observed documents after the independent journeys finish."""
    known = {row["url"] for row in discovered}
    added_families: set[tuple[str, ...]] = set()
    added = []
    for outcome in outcomes:
        for url in outcome.memory.get("inspected_documents", {}):
            try:
                parts = urlsplit(url)
                permitted = (url not in known and not (parts.query or parts.fragment)
                             and http_origin(url) == http_origin(entry_url)
                             and (not sealed_scope or validation_request_allowed(url, "GET", "document")))
            except ValueError:
                continue
            if not permitted or (family := route_family(url)) in added_families:
                continue
            added.append({"url": url, "source": "persona_browser_document"})
            added_families.add(family)
            if len(added) == 4:
                return discovered[:1] + added + discovered[1:]
    return discovered[:1] + added + discovered[1:]


class LiveRunEventBus:
    """In-memory pub/sub broadcasting live step updates, CDP screencast frames & findings to SSE viewers."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}

    def subscribe(self, run_id: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        self._subscribers.setdefault(run_id, set()).add(q)
        return q

    def unsubscribe(self, run_id: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        subs = self._subscribers.get(run_id)
        if subs:
            subs.discard(q)

    async def publish(self, run_id: str, event: dict[str, Any]) -> None:
        for q in list(self._subscribers.get(run_id, set())):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(event)


_event_bus = LiveRunEventBus()


def get_run_event_bus() -> LiveRunEventBus:
    return _event_bus


async def execute_full_run(
    run_id: uuid.UUID,
    *,
    org_id: uuid.UUID,
    llm_gateway_override: LLMGateway | None = None,
    isolated_agent_gateway: LLMGateway | None = None,
    isolated_adviser_gateway: LLMGateway | None = None,
    coordination_mode: CoordinationMode = "legacy",
    bind_observe_actions: bool = False,
    do_cross_browser: bool = True,
    do_lighthouse: bool = True,
    do_live_replay: bool = True,
    specified_objectives: tuple[ObjectiveContract, ...] | None = None,
) -> dict[str, Any]:
    """Execute complete CrowdLens assessment pipeline for a persisted Run record."""
    settings = get_settings()
    if (isolated_agent_gateway or isolated_adviser_gateway or bind_observe_actions or specified_objectives is not None) and (
        settings.app_env != "test" or not settings.isolate_target_processes
    ):
        raise RuntimeError("Diagnostic objectives and gateway overrides require the isolated test environment.")
    if specified_objectives is not None and settings.live_validation_admission:
        raise RuntimeError("The existing sealed live cohort requires autonomous master assignment.")
    bus = get_run_event_bus()
    queue = get_job_queue()
    store = EvidenceStore()
    run_id_str = str(run_id)
    lease = current_claim(org_id, run_id)
    diagnostic_stage = None
    apg_master = None

    async with get_tenant_session(org_id) as db:
        run_row = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one()
        if run_row.status != "running":
            raise RuntimeError("Execution requires an admitted running job.")
        env_row = (await db.execute(select(Environment).where(
            Environment.id == run_row.environment_id, Environment.org_id == run_row.org_id,
            Environment.project_id == run_row.project_id,
        ))).scalar_one()
        cred_rows = (
            await db.execute(select(CredentialSet).where(
                CredentialSet.environment_id == env_row.id, CredentialSet.org_id == run_row.org_id,
            ))
        ).scalars().all()

        if run_row.org_id != org_id:
            raise RuntimeError("Execution does not match the admitted tenant.")
        project_id = run_row.project_id
        env_id = env_row.id
        entry_url = env_row.base_url
        mode: EnvironmentMode = run_row.mode  # type: ignore[assignment]
        if specified_objectives is not None and mode != "observe":
            raise RuntimeError("Independent diagnostic objectives require Observe mode.")
        agent_count = run_row.agent_count
        is_instant = run_row.is_instant_audit
        unified = settings.unified_intelligence and not is_instant
        preview = settings.unified_intelligence and is_instant
        if settings.unified_intelligence:
            coordination_mode = "deterministic" if mode == "observe" else "legacy"
        concurrency = max(1, min(run_row.concurrency, settings.max_concurrent_browsers)) if (
            coordination_mode == "legacy" and not settings.unified_intelligence) else 1
        baseline_run_id = run_row.baseline_run_id
        focus_areas = list(run_row.focus_areas or [])
        allowed_third_party = set(env_row.allowed_third_party_origins or [])
        if settings.validation_apg_profile:
            diagnostic_stage = configured_apg_stages(settings).get((entry_url, agent_count))
            if (not diagnostic_stage or not settings.live_validation_admission or settings.validation_heldout_profile
                    or not settings.isolate_target_processes or settings.max_concurrent_browsers != 1
                    or not unified or mode != "observe" or run_row.concurrency != 1
                    or cred_rows or allowed_third_party or set(focus_areas) != VALIDATION_ENGINES):
                raise RuntimeError("The run is outside the sealed private APG diagnostic scope.")
            if diagnostic_stage in {"B", "C"}:
                apg_master, master_digest = await read_apg_stage(db, run_row, "A", store)
            if diagnostic_stage == "B":
                specified_objectives = apg_objectives()
            if diagnostic_stage == "C":
                if settings.validation_apg_continuation:
                    apg_execution, execution_digest = continuation_execution(run_row, store)
                else:
                    apg_execution, execution_digest = await read_apg_stage(db, run_row, "B", store)
                require_apg_followup(master_digest, execution_digest, apg_execution)
        elif settings.live_validation_admission and (
            not unified or mode != "observe" or entry_url not in validation_entries() or allowed_third_party or cred_rows
            or set(focus_areas) != VALIDATION_ENGINES or agent_count != VALIDATION_PERSONAS_PER_RUN
        ):
            raise RuntimeError("The validation run is outside the sealed public read-only scope.")
        credits_reserved = run_row.credits_reserved
        is_verified = await has_current_authority(db, env_row)
        if settings.app_env == "production" and not settings.live_validation_admission and (
            not is_verified or mode != env_row.mode or allowed_third_party
        ):
            raise RuntimeError("Environment authority changed before execution.")

        eligible = (lease is not None and unified and coordination_mode == "deterministic" and mode == "observe"
                    and not cred_rows and not allowed_third_party and not settings.live_validation_admission
                    and specified_objectives is None and isolated_agent_gateway is None and isolated_adviser_gateway is None
                    and not bind_observe_actions and not settings.validation_apg_resource_monitor)
        if lease and lease.packet and not eligible:
            raise RuntimeError("The execution scope no longer permits recovery.")
        scope = {"project": str(project_id), "environment": str(env_id), "entry": entry_url, "count": agent_count,
                 "focus": focus_areas, "baseline": str(baseline_run_id), "cross_browser": do_cross_browser,
                 "lighthouse": do_lighthouse, "replay": do_live_replay, "environment_kind": settings.app_env,
                 "ceiling": run_row.inference_ceiling_micros}
        if env_row.observe_read_paths:
            scope["reads"] = sorted(set(env_row.observe_read_paths))

        # Decrypt vault credentials strictly inside worker memory (never serialized to DB/logs/LLMs)
        decrypted_creds: dict[str, dict[str, str]] = {}
        auth_ctx_hash = "anonymous"
        for cr in cred_rows:
            decrypted_creds[cr.alias] = {
                "username": decrypt_secret(org_id, cr.username_ciphertext),
                "password": decrypt_secret(org_id, cr.password_ciphertext),
            }
            auth_ctx_hash = cr.auth_context_hash

        # Load isolated StateUnderstandingCache strictly matching (org, project, env, auth_ctx_hash)
        cache_rows = (
            await db.execute(
                select(StateUnderstandingCache).where(
                    StateUnderstandingCache.org_id == org_id,
                    StateUnderstandingCache.project_id == project_id,
                    StateUnderstandingCache.environment_id == env_id,
                    StateUnderstandingCache.auth_context_hash == auth_ctx_hash,
                )
            )
        ).scalars().all()
        state_cache: dict[str, dict[str, Any]] = {
            f"{auth_ctx_hash}:{c.state_signature}": dict(c.understanding_json) for c in cache_rows
        }

    if coordination_mode != "legacy" and mode != "observe":
        raise RuntimeError("Coverage follow-ups require Observe mode.")
    extra_secrets = tuple(value for pair in decrypted_creds.values() for value in pair.values())
    allow_media = settings.app_env != "production" and not extra_secrets
    gw = llm_gateway_override or LLMGateway(use_configured_provider=not preview)
    budget_cap = settings.max_instant_audit_cost_usd if is_instant else settings.max_run_cost_usd

    parsed_entry = urlparse(entry_url)
    primary_host = (
        f"{parsed_entry.hostname}:{parsed_entry.port}"
        if parsed_entry.port
        else (parsed_entry.hostname or "")
    ).lower()
    allowed_primary_hosts = {primary_host, (parsed_entry.hostname or "").lower()}

    units = await asyncio.to_thread(lease.restore, scope, store) if lease and lease.packet else None
    resumed = units is not None
    await progress.publish(org_id, run_id, {"type": "phase", "phase": "discovery"})
    await bus.publish(run_id_str, {
        "type": "phase", "phase": "discovery", "message": f"Exploring {redact_evidence_url(entry_url, extra_secrets)}",
    })

    # 1. Shared Application Discovery & Intelligence
    discovery: DiscoveryResult = (units.discovery if units else DiscoveryResult.model_validate(apg_master["discovery"])
                                  if diagnostic_stage == "C" else await discover_application(
        entry_url=entry_url,
        run_id=run_id_str,
        org_id=str(org_id),
        mode=mode,
        max_states=8 if is_instant else 24, agent_count=agent_count,
        llm_gateway=gw,
        state_cache=state_cache,
        auth_context_hash=auth_ctx_hash,
        intelligence_mode="observed" if specified_objectives is not None else "opus" if unified else "observed" if preview else (
            settings.application_intelligence if mode == "observe" else "legacy"),
        extra_secrets=extra_secrets,
        budget_cap=budget_cap,
        quality_first=not settings.unified_intelligence and settings.quality_first_personas
        and settings.application_intelligence == "opus" and mode == "observe",
        allow_layout=settings.inference_layout_maps,
        unified_intelligence=unified, is_instant_audit=is_instant,
    ))
    intelligence = discovery.app_model.get("intelligence", {})
    assignment_recovery = diagnostic_stage in {"L", "M"} and intelligence.get("assignment_issues") is not None
    if settings.live_validation_admission and diagnostic_stage != "B" and (
        not unified or (intelligence.get("advisory_status") != "accepted" and not assignment_recovery)
    ):
        diagnostic = {"status": intelligence.get("advisory_status", "unavailable"),
                      "failure": intelligence.get("advisory_failure") or {"code": "master_unavailable"},
                      "observed_states": len(discovery.app_model.get("states", [])),
                      "offered_objectives": len(intelligence.get("objectives", [])), "scheduled_personas": agent_count}
        async with get_tenant_session(org_id) as db:
            failed_run = await db.get(Run, run_id, with_for_update=True)
            if failed_run is not None and failed_run.status == "running":
                failed_run.summary_json = {**(failed_run.summary_json or {}), "discovery_admission": diagnostic}
                try:
                    artifact = store.put_bytes(org_id=str(org_id), run_id=str(run_id), kind="discovery_failure_json",
                                               data=json.dumps(diagnostic, sort_keys=True).encode(), content_type="application/json")
                except OSError:
                    artifact = None
                if artifact is not None:
                    await index_artifact(db, org_id=org_id, run_id=run_id, artifact=artifact)
        raise RuntimeError("The validation requires accepted Opus assignments; no persona fallback was executed.")

    if not resumed:
        # Persist isolated state understanding cache entries & AppModel
        async with get_tenant_session(org_id) as db:
            if lease:
                await lease.lock(db)
            for sig_key, u_dict in state_cache.items():
                sig_only = sig_key.split(":", 1)[1] if ":" in sig_key else sig_key
                existing = (
                    await db.execute(
                        select(StateUnderstandingCache).where(
                            StateUnderstandingCache.org_id == org_id,
                            StateUnderstandingCache.project_id == project_id,
                            StateUnderstandingCache.environment_id == env_id,
                            StateUnderstandingCache.auth_context_hash == auth_ctx_hash,
                            StateUnderstandingCache.state_signature == sig_only,
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    db.add(
                        StateUnderstandingCache(
                            org_id=org_id,
                            project_id=project_id,
                            environment_id=env_id,
                            auth_context_hash=auth_ctx_hash,
                            state_signature=sig_only,
                            understanding_json=redact_evidence(u_dict, extra_secrets),
                        )
                    )
            app_model_row = AppModel(
                org_id=org_id,
                project_id=project_id,
                environment_id=env_id,
                version=1,
                brief_json=redact_evidence(discovery.app_brief.model_dump(), extra_secrets),
                graph_json=redact_evidence(discovery.app_model, extra_secrets),
                fingerprint_json=redact_evidence(discovery.fingerprint, extra_secrets),
            )
            db.add(app_model_row)
            await db.flush()
            run_row = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one()
            run_row.app_model_id = app_model_row.id

    await bus.publish(
        run_id_str,
        {
            "type": "app_model",
            "states": redact_evidence(discovery.app_model["states"], extra_secrets),
            "edges": redact_evidence(discovery.app_model["edges"], extra_secrets),
            "brief": redact_evidence(discovery.app_brief.model_dump(), extra_secrets),
        },
    )

    # 2. Coverage Map & Application-Agnostic Persona Generation (1..20)
    async with get_tenant_session(org_id) as db:
        la_res = (
            await db.execute(
                select(LoadAuthorization).where(
                    LoadAuthorization.environment_id == env_id,
                    LoadAuthorization.org_id == org_id,
                    LoadAuthorization.revoked_at.is_(None),
                )
            )
        ).scalars().first()
        has_load_auth = bool(la_res and is_verified and env_row.is_sandbox_attested)

    requested_engines = focus_areas if focus_areas else None
    grounded_intelligence = "intelligence" in discovery.app_model
    coverage_items = build_coverage_map(discovery, mode=mode, has_load_auth=has_load_auth, requested_engines=requested_engines)
    if diagnostic_stage == "A":
        coverage_items = [item.model_copy(update={"status": "inapplicable", "reason": "Discovery-only APG stage"})
                          for item in coverage_items]
    from backend.app.security.policy_gate import PolicyContext

    objective_policy = PolicyContext(mode=mode, allowed_origins=allowed_primary_hosts,
                                     test_inbox_domains=set(), payment_sandbox_verified=False, live_payment_detected=False)
    personas = (units.personas if units else [GeneratedPersona.model_validate(p).model_copy(update={"id": str(uuid.uuid4())})
                 for p in apg_master["personas"][:2]] if diagnostic_stage == "C" else
                await generate_persona_population(
        discovery=discovery,
        agent_count=agent_count,
        is_instant_audit=is_instant,
        llm_gateway=gw,
        run_id=run_id_str,
        org_id=str(org_id),
        use_master_assignments=unified and specified_objectives is None,
        specified_objectives=specified_objectives,
        assign_independent_modalities=diagnostic_stage == "B",
        assignment_policy=objective_policy,
        sealed_assignments=settings.live_validation_admission,
    ))
    if (diagnostic_stage == "A" and len(personas) != 6) or (diagnostic_stage == "C" and len(personas) != 2):
        raise RuntimeError("The APG cohort did not preserve its sealed persona allocation.")

    for persona in personas:
        objective = persona.mission.objective_contract
        if objective is not None:
            objective.admit(objective_policy, persona.behavioral_profile.input_modality,
                            sealed=settings.live_validation_admission, require_journey=specified_objectives is not None)

    if eligible and (not grounded_intelligence or any(
        item.status == "scheduled" and item.engine in {"load", "payments"} for item in coverage_items
    )):
        if resumed:
            raise RuntimeError("The read-only work boundary has changed.")
        eligible = False
    if not resumed:
        async with get_tenant_session(org_id) as db:
            if eligible:
                units = ObserveUnits(scope=scope, discovery=discovery, personas=personas)
                await lease.save(db, units)
            for ci in coverage_items:
                db.add(CoverageItem(org_id=org_id, run_id=run_id, engine=ci.engine, status=ci.status, reason=ci.reason))
            for p in personas:
                db.add(
                    Persona(
                        id=uuid.UUID(p.id),
                        org_id=org_id,
                        run_id=run_id,
                        name=p.name,
                        segment_id=p.segment_id,
                        narrative_json={
                            "background": p.background,
                            "expectations": p.expectations,
                            "abandonment_triggers": p.abandonment_triggers,
                        },
                        behavioral_profile_json=p.behavioral_profile.model_dump(),
                        domain_attributes_json=p.domain_attributes,
                        mission_json=redact_evidence(p.mission.model_dump(), extra_secrets),
                    )
                )

    await bus.publish(
        run_id_str,
        {
            "type": "personas_ready",
            "count": len(personas),
            "coverage_map": [c.model_dump() for c in coverage_items],
        },
    )

    # 3. Batched Concurrent Autonomous Browser Execution (respecting BoundedBrowserPool concurrency)
    brief_summary = f"{discovery.app_brief.application_name}: {discovery.app_brief.purpose}"
    payment_sandbox_verified = bool(discovery.fingerprint.get("payment_sandbox_verified"))
    live_payment_detected = bool(discovery.fingerprint.get("live_payment_detected"))

    async def _run_one_agent(p_idx: int, p: Any, sess_id_str: str) -> AgentSessionOutcome:
        frame_counter = 0

        async def _on_step(step_rec: Any) -> None:
            observed = step_rec.action_payload
            await progress.publish(org_id, run_id, {
                "observed_outcome": observed.get("observed_outcome"),
                "effect": observed.get("effect"), "policy_limited": observed.get("policy_limited"),
                "type": "agent_step", "session_id": sess_id_str, "persona_id": p.id,
                "step_index": step_rec.step_index, "state_signature": step_rec.state_signature,
                "action_type": step_rec.action_type, "frustration": step_rec.frustration_after,
            })
            await bus.publish(
                run_id_str,
                {
                    "type": "agent_step",
                    "session_id": sess_id_str,
                    "persona_id": p.id,
                    "persona_name": p.name,
                    "step_index": step_rec.step_index,
                    "state_signature": step_rec.state_signature,
                    "url": redact_evidence_url(step_rec.url, extra_secrets),
                    "action_type": step_rec.action_type,
                    "frustration": step_rec.frustration_after,
                    "think_aloud": redact_evidence(step_rec.think_aloud, extra_secrets),
                    "klm_ms": step_rec.klm_ms,
                },
            )

        async def _on_frame(jpeg_bytes: bytes) -> None:
            nonlocal frame_counter
            frame_counter += 1
            if frame_counter % 2 == 1:
                await bus.publish(
                    run_id_str,
                    {
                        "type": "screencast_frame",
                        "session_id": sess_id_str,
                        "persona_name": p.name,
                        "jpeg_b64": base64.b64encode(jpeg_bytes).decode("ascii"),
                    },
                )

        async def _check_cancel() -> bool:
            return await queue.is_run_cancelled(run_id)

        return await run_persona_session(
            run_id=run_id_str,
            org_id=str(org_id),
            session_id=sess_id_str,
            persona=p,
            app_brief_summary=brief_summary,
            mode=mode,
            allowed_primary_hosts=allowed_primary_hosts,
            allowed_third_party_hosts=allowed_third_party,
            payment_sandbox_verified=payment_sandbox_verified,
            live_payment_detected=live_payment_detected,
            credentials=decrypted_creds,
            llm_gateway=isolated_agent_gateway or gw,
            cancel_check=_check_cancel,
            step_callback=_on_step,
            screencast_callback=_on_frame if allow_media and p_idx < 4 else None,
            max_run_budget_override=budget_cap,
            bind_observe_actions=bind_observe_actions,
            grounded_intelligence=grounded_intelligence,
            adaptive_routing=not settings.unified_intelligence and settings.adaptive_persona_routing
            and grounded_intelligence and not settings.quality_first_personas,
            quality_first=not settings.unified_intelligence and settings.quality_first_personas
            and grounded_intelligence and mode == "observe",
            unified_intelligence=unified,
        )

    extra_artifacts: list[StoredArtifact] = list(units.artifacts) if units else []
    har_dicts: list[dict[str, Any]] = []

    async def checkpoint_session(o: AgentSessionOutcome) -> None:
        async with get_tenant_session(org_id) as db:
            if lease:
                await lease.lock(db)
            current = await db.scalar(select(Run.status).where(Run.id == run_id, Run.org_id == org_id).with_for_update())
            if current != "running":
                raise RuntimeError("The run already reached a terminal state.")
            record = redact_evidence({
                "session_id": o.session_id, "persona_id": o.persona_id, "status": o.status,
                "outcome": o.outcome, "outcome_verified": o.outcome_verified, "step_count": len(o.steps),
            }, extra_secrets)
            record["memory"] = redact_session_memory(o.memory, extra_secrets)
            checkpoint = store.put_bytes(
                org_id=str(org_id), run_id=run_id_str, kind="journey_checkpoint_json", content_type="application/json",
                data=json.dumps(record, sort_keys=True).encode(),
            )
            extra_artifacts.append(checkpoint)
            await index_artifact(db, org_id=org_id, run_id=run_id, artifact=checkpoint)
            trace_sha: str | None = None
            har_sha: str | None = None
            video_sha: str | None = None
            if allow_media and o.har_path and Path(o.har_path).exists():
                raw_har_bytes = Path(o.har_path).read_bytes()
                with contextlib.suppress(Exception):
                    har_dicts.append(json.loads(raw_har_bytes.decode("utf-8")))
                art = store.put_bytes(org_id=str(org_id), run_id=run_id_str, kind="har", content_type="application/json", data=raw_har_bytes)
                extra_artifacts.append(art)
                har_sha = art.sha256
                await index_artifact(db, org_id=org_id, run_id=run_id, artifact=art)
            if allow_media and o.trace_path and Path(o.trace_path).exists():
                art = store.put_bytes(org_id=str(org_id), run_id=run_id_str, kind="trace", content_type="application/zip", data=Path(o.trace_path).read_bytes())
                extra_artifacts.append(art)
                trace_sha = art.sha256
                await index_artifact(db, org_id=org_id, run_id=run_id, artifact=art)
            if allow_media and o.video_path and Path(o.video_path).exists():
                art = store.put_bytes(org_id=str(org_id), run_id=run_id_str, kind="video", content_type="video/webm", data=Path(o.video_path).read_bytes())
                extra_artifacts.append(art)
                video_sha = art.sha256
                await index_artifact(db, org_id=org_id, run_id=run_id, artifact=art)

            sess_uuid = uuid.UUID(o.session_id)
            db.add(
                AgentSession(
                    id=sess_uuid,
                    org_id=org_id,
                    run_id=run_id,
                    persona_id=uuid.UUID(o.persona_id),
                    status=o.status,
                    outcome=redact_evidence(o.outcome, extra_secrets),
                    outcome_verified=o.outcome_verified,
                    frustration_score=o.frustration_score,
                    modeled_human_ms=o.modeled_human_ms,
                    measured_latency_ms=o.measured_latency_ms,
                    step_count=len(o.steps),
                    trace_artifact_sha256=trace_sha,
                    har_artifact_sha256=har_sha,
                    video_artifact_sha256=video_sha,
                    memory_json=record["memory"],
                    abandonment_cause=redact_evidence(o.abandonment_cause, extra_secrets),
                )
            )
            await db.flush()
            for st in o.steps:
                shot_sha: str | None = None
                som_sha: str | None = None
                if allow_media and st.screenshot_png:
                    sa = store.put_bytes(org_id=str(org_id), run_id=run_id_str, kind="step_screenshot", content_type="image/png", data=st.screenshot_png)
                    extra_artifacts.append(sa)
                    await index_artifact(db, org_id=org_id, run_id=run_id, artifact=sa)
                    shot_sha = sa.sha256
                if allow_media and st.som_screenshot_png:
                    sa2 = store.put_bytes(org_id=str(org_id), run_id=run_id_str, kind="step_som", content_type="image/png", data=st.som_screenshot_png)
                    extra_artifacts.append(sa2)
                    await index_artifact(db, org_id=org_id, run_id=run_id, artifact=sa2)
                    som_sha = sa2.sha256
                db.add(
                    AgentStep(
                        org_id=org_id,
                        run_id=run_id,
                        session_id=sess_uuid,
                        step_index=st.step_index,
                        state_signature=st.state_signature,
                        url=redact_evidence_url(st.url, extra_secrets),
                        action_type=st.action_type,
                        action_payload_json=redact_evidence(st.action_payload, extra_secrets),
                        locator_bundle_json=redact_evidence(st.locator_bundle, extra_secrets),
                        policy_decision_json=redact_evidence(st.policy_decision, extra_secrets),
                        think_aloud=redact_evidence(st.think_aloud, extra_secrets),
                        frustration_after=st.frustration_after,
                        klm_ms=st.klm_ms,
                        page_latency_ms=st.page_latency_ms,
                        is_mutating=st.is_mutating,
                        screenshot_sha256=shot_sha,
                        som_screenshot_sha256=som_sha,
                        detectors_triggered=redact_evidence(st.detectors_triggered, extra_secrets),
                    )
                )

            if units:
                # Never store raw screenshots, tracing paths or HAR data inside queue metadata.
                units.outcomes.append(replace(o, trace_path=None, har_path=None, video_path=None,
                    steps=[replace(st, screenshot_png=None, som_screenshot_png=None) for st in o.steps],
                    candidate_findings=[replace(f, screenshot_png=None) for f in o.candidate_findings]))
                units.artifacts = list(extra_artifacts)
                units.active_seat = None
                units.active_session = None
                await lease.save(db, units)

    await progress.publish(org_id, run_id, {"type": "phase", "phase": "agents"})
    await bus.publish(run_id_str, {"type": "phase", "phase": "agents", "message": f"Running {len(personas)} autonomous agents"})
    agent_slots = asyncio.Semaphore(concurrency)

    async def run_in_slot(index: int, persona: Any) -> AgentSessionOutcome:
        async with agent_slots:
            session_id = str(uuid.uuid4())
            if units:
                if index < len(units.outcomes):
                    return units.outcomes[index]
                if not units.begin_seat(index, persona.id, session_id):
                    # The prior worker may have dispatched a request or action before dying.
                    # Preserve every attempt and reservation, isolate this seat, continue the rest.
                    interrupted = AgentSessionOutcome(
                        session_id=units.active_session or session_id, persona_id=persona.id, persona_name=persona.name,
                        status="failed", outcome="Interrupted before checkpoint. No action or inference was retried.",
                        outcome_verified=False, frustration_score=0.0, modeled_human_ms=0, measured_latency_ms=0,
                        steps=[], candidate_findings=[], recorded_actions=[], memory={"interrupted": True},
                        abandonment_cause=None,
                    )
                    await checkpoint_session(interrupted)
                    return interrupted
                await lease.persist(units)
            try:
                if persona.mission.assignment_status == "unrecoverable":
                    outcome = AgentSessionOutcome(
                        session_id=session_id, persona_id=persona.id, persona_name=persona.name,
                        status="failed", outcome="No authorized, witnessed journey could be assigned.",
                        outcome_verified=False, frustration_score=0.0, modeled_human_ms=0,
                        measured_latency_ms=0, steps=[], candidate_findings=[], recorded_actions=[],
                        memory={}, abandonment_cause=None,
                    )
                else:
                    with persona_wallet(persona.id):
                        outcome = await _run_one_agent(index, persona, session_id)
            except BudgetExceededError:
                outcome = AgentSessionOutcome(
                    session_id=session_id, persona_id=persona.id, persona_name=persona.name,
                    status="failed", outcome="The inference admission or spending gate closed for this persona.",
                    outcome_verified=False, frustration_score=0.0, modeled_human_ms=0,
                    measured_latency_ms=0, steps=[], candidate_findings=[], recorded_actions=[],
                    memory={"inference_admission_closed": True}, abandonment_cause=None,
                )
            except (BrowserCapacityError, BrowserError):
                outcome = AgentSessionOutcome(
                    session_id=session_id, persona_id=persona.id, persona_name=persona.name,
                    status="failed", outcome="The persona's browser session became unavailable.",
                    outcome_verified=False, frustration_score=0.0, modeled_human_ms=0,
                    measured_latency_ms=0, steps=[], candidate_findings=[], recorded_actions=[],
                    memory={"browser_failure": True}, abandonment_cause=None,
                )
            if persona.mission.assignment_status:
                outcome.memory["objective_assignment"] = {"status": persona.mission.assignment_status,
                                                           "failure": persona.mission.assignment_failure}
            await checkpoint_session(outcome)
            return outcome

    async with asyncio.TaskGroup() as tasks:
        agent_tasks = [tasks.create_task(run_in_slot(idx, persona)) for idx, persona in enumerate(personas)
                       if diagnostic_stage != "A"]
    agent_outcomes = [task.result() for task in agent_tasks]

    # 4. Run All Applicable Deterministic Quality Engines
    await progress.publish(org_id, run_id, {"type": "phase", "phase": "engines"})
    await bus.publish(run_id_str, {"type": "phase", "phase": "engines", "message": "Running deterministic testing engines"})
    pause = None
    if settings.validation_apg_resource_monitor:
        if not diagnostic_stage or not RESOURCE_LEASE_DIRECTORY.is_dir() or not settings.live_validation_stop_file:
            raise RuntimeError("Specialist recovery requires the private APG telemetry mount.")
        pause = SpecialistResourcePause(RESOURCE_LEASE_DIRECTORY, Path(settings.live_validation_stop_file))
        async with get_tenant_session(org_id) as db:
            row = await db.scalar(select(Run).where(Run.id == run_id, Run.org_id == org_id).with_for_update())
            if row is None or row.status != "running" or row.cancel_requested:
                raise RuntimeError("Specialist recovery requires an active run.")
            row.summary_json = {**(row.summary_json or {}), "read_only_specialists": True}

    async def specialist(operation):
        return await (pause.run(operation) if pause else operation())

    async def measured_unit(engine: str, operation):
        if not units:
            return await specialist(operation)
        if engine in units.specialists:
            saved = units.specialists[engine]
            return saved.findings, saved.metadata
        # Recheck ownership before opening a fresh specialist context.
        async with get_tenant_session(org_id) as db:
            await lease.lock(db)
        if await queue.is_run_cancelled(run_id):
            raise RuntimeError("Cancelled before specialist execution.")
        findings, metadata = await specialist(operation)
        units.specialists[engine] = EngineResult(
            findings=[replace(f, screenshot_png=None) for f in findings], metadata=metadata)
        await lease.persist(units)
        return findings, metadata

    cov_by_engine = {c.engine: c for c in coverage_items}
    all_candidates: list[CandidateFinding] = []
    discovery_states = discovery.app_model["states"]
    states_list = specialist_states(entry_url, discovery_states, agent_outcomes,
                                    sealed_scope=settings.live_validation_admission) if mode == "observe" else discovery_states

    functional_meta: dict[str, Any] = {}
    if cov_by_engine["functional"].status == "scheduled":
        async def functional_probe():
            stats: dict[str, Any] = {}
            findings = await run_functional_engine(
                run_id=run_id_str,
                entry_url=entry_url,
                discovered_states=states_list,
                agent_outcomes=agent_outcomes,
                mode=mode,
                stats=stats,
            )
            return findings, stats

        functional_findings, functional_meta = await measured_unit("functional", functional_probe)
        all_candidates.extend(functional_findings)

    journey_analytics: dict[str, Any] = {}
    if cov_by_engine["usability"].status == "scheduled":
        usability_findings, journey_analytics = await measured_unit("usability", lambda: run_usability_engine(
            run_id=run_id_str, org_id=str(org_id), app_model=discovery.app_model, agent_outcomes=agent_outcomes,
        ))
        all_candidates.extend(usability_findings)

    a11y_meta: dict[str, Any] = {}
    if cov_by_engine["accessibility"].status == "scheduled":
        a11y_findings, a11y_meta = await measured_unit("accessibility", lambda: run_accessibility_engine(
            run_id=run_id_str, entry_url=entry_url, discovered_states=states_list, agent_outcomes=agent_outcomes,
        ))
        all_candidates.extend(a11y_findings)

    responsive_urls: set[str] = set()
    responsive_limits: list[dict[str, Any]] = []
    if cov_by_engine["responsive"].status == "scheduled":
        async def responsive_probe():
            urls: set[str] = set()
            limits: list[dict[str, Any]] = []
            findings = await run_responsive_engine(
                run_id=run_id_str, entry_url=entry_url, discovered_states=states_list, completed_urls=urls,
                coverage_limits=limits,
            )
            return findings, {"urls": sorted(urls), "limits": limits}

        responsive_findings, viewport_results = await measured_unit("responsive", responsive_probe)
        responsive_urls = set(viewport_results["urls"])
        responsive_limits = viewport_results["limits"]
        all_candidates.extend(responsive_findings)

    xbr_meta: dict[str, Any] = {}
    if cov_by_engine["cross_browser"].status == "scheduled" and do_cross_browser and not is_instant:
        xbr_findings, xbr_meta = await measured_unit("cross_browser", lambda: run_cross_browser_engine(
            run_id=run_id_str, entry_url=entry_url, discovered_states=states_list
        ))
        all_candidates.extend(xbr_findings)

    perf_meta: dict[str, Any] = {}
    if cov_by_engine["performance"].status == "scheduled":
        perf_findings, perf_meta = await measured_unit("performance", lambda: run_performance_engine(
            run_id=run_id_str, entry_url=entry_url, discovered_states=states_list,
            include_external_checks=do_lighthouse and not settings.live_validation_admission,
        ))
        all_candidates.extend(perf_findings)

    pay_meta: dict[str, Any] = {}
    if cov_by_engine["payments"].status == "scheduled":
        pay_findings, pay_meta = await run_payments_engine(
            run_id=run_id_str,
            entry_url=entry_url,
            discovered_states=states_list,
            fingerprint=discovery.fingerprint,
            mode=mode,
        )
        all_candidates.extend(pay_findings)
    if cov_by_engine["payments"].reason != "Excluded by run configuration":
        pay_meta["passive_offers"] = passive_offer_checks(discovery_states)

    sec_meta: dict[str, Any] = {}
    if cov_by_engine["security_hygiene"].status == "scheduled":
        sec_findings, sec_meta = await measured_unit("security_hygiene", lambda: run_security_hygiene_engine(
            entry_url=entry_url, discovered_states=states_list, agent_outcomes=agent_outcomes,
        ))
        all_candidates.extend(sec_findings)

    load_meta: dict[str, Any] = {}
    if cov_by_engine["load"].status == "scheduled":
        try:
            if await queue.is_run_cancelled(run_id):
                raise ValueError("Load test cancelled before dispatch.")
            async with get_tenant_session(org_id) as db:
                owned_env = await db.scalar(select(Environment).where(Environment.id == env_id, Environment.org_id == org_id))
                grants = (await db.scalars(select(LoadAuthorization).where(
                    LoadAuthorization.environment_id == env_id, LoadAuthorization.org_id == org_id,
                    LoadAuthorization.revoked_at.is_(None),
                ).order_by(LoadAuthorization.window_end.desc()))).all()
                la = None
                if owned_env is not None:
                    for grant in grants:
                        try:
                            validate_load_dispatch(owned_env, grant, org_id=org_id, vus=15, duration_seconds=12)
                        except ValueError:
                            continue
                        la = grant
                        break
            if la is None:
                raise ValueError("No current authorization covers the automatic load profile.")
            load_hosts = {normalize_target_host(entry_url)}
            documents = dict.fromkeys(url for agent in agent_outcomes for url in agent.memory.get("load_documents", []))
            profile_source = har_dicts or [{"log": {"entries": [{"request": {"method": "GET", "url": url}} for url in documents]}}]
            k6_script = compile_har_to_k6(
                har_dicts=profile_source,
                allowed_primary_hosts=load_hosts,
                target_vus=15,
                duration_seconds=12,
            )
            load_findings, load_meta = await run_authorized_load_test(
                run_id=run_id_str,
                entry_url=entry_url,
                k6_script=k6_script,
                target_vus=15,
                duration_seconds=12,
                allowed_primary_hosts=load_hosts,
                work_dir=settings.artifacts_path / str(org_id) / run_id_str / "load",
                window_end=la.window_end,
            )
            all_candidates.extend(load_findings)
            async with get_tenant_session(org_id) as db:
                db.add(
                    LoadTest(
                        org_id=org_id,
                        run_id=run_id,
                        authorization_id=la.id,
                        profile="recorded" if har_dicts else "entry_route",
                        target_vus=15,
                        duration_seconds=12,
                        status=load_meta.get("status", "completed"),
                        k6_script_text=k6_script,
                        abort_reason=load_meta.get("aborted_reason"),
                        metrics_json=load_meta,
                    )
                )
        except Exception as exc:
            load_meta = {"status": "skipped", "error": type(exc).__name__}

    engine_execution = {
        item.engine: {"status": "completed" if item.status == "scheduled" else item.status, "reason": item.reason}
        for item in coverage_items
    }
    if pay_meta.get("passive_offers"):
        engine_execution["payments"]["passive_read_only"] = "measured"
    incomplete_resources = sum(functional_meta.get("resource_observations", {}).values())
    if incomplete_resources:
        engine_execution["functional"] = {"status": "partial", "reason":
            f"{incomplete_resources} coverage observations could not be attributed to the application. See functional evidence details."}
    if cov_by_engine["accessibility"].status == "scheduled" and not a11y_meta.get("observed_urls"):
        engine_execution["accessibility"] = {"status": "inconclusive", "reason": "No page completed the accessibility check."}
    elif (a11y_meta.get("failed_states") or a11y_meta.get("coverage_limits")
          or any(row["status"] != "observed" for row in a11y_meta.get("interaction_states", []))):
        engine_execution["accessibility"] = {"status": "partial", "reason": "Some pages or interaction checks were incomplete. See accessibility coverage details."}
    if cov_by_engine["responsive"].status == "scheduled" and not responsive_urls:
        engine_execution["responsive"] = {"status": "inconclusive", "reason": "No page completed the viewport checks."}
    if cov_by_engine["performance"].status == "scheduled" and not perf_meta.get("lab_vitals"):
        engine_execution["performance"] = {"status": "inconclusive", "reason": "No lab measurements were available."}
    if cov_by_engine["cross_browser"].status == "scheduled":
        if not do_cross_browser or is_instant:
            engine_execution["cross_browser"] = {"status": "skipped", "reason": "Cross-browser execution was disabled for this run."}
        elif xbr_meta.get("unavailable_engines") or any(result.get("failed_routes") for result in xbr_meta.get("results", {}).values()):
            engine_execution["cross_browser"] = {"status": "partial", "reason": "At least one browser or requested document was unavailable."}
    if cov_by_engine["load"].status == "scheduled":
        engine_execution["load"] = {"status": load_meta.get("status", "inconclusive"),
                                    "reason": "See the recorded load execution outcome."}

    first_wave = {
        "navigation": {scope for outcome in agent_outcomes for scope in outcome.memory.get("observed_scope_ids", [])},
        "accessibility": {fingerprint(url) for url in a11y_meta.get("observed_urls", [])},
        "responsive": {fingerprint(url) for url in responsive_urls},
        "performance": {fingerprint(sample["url"]) for sample in perf_meta.get("lab_vitals", [])},
    }
    checks: list[Check] = []
    for engine in ("accessibility", "responsive", "performance"):
        if cov_by_engine[engine].status == "scheduled":
            checks.append(engine)
    if cov_by_engine["functional"].status == "scheduled":
        checks.append("links")
    adviser = DeterministicAdviser()
    adviser_gateway = isolated_adviser_gateway or gw
    if coordination_mode == "sonnet" and adviser_gateway.is_live_configured:
        adviser = SonnetAdviser(adviser_gateway, org_id=str(org_id), run_id=run_id_str, budget=budget_cap, secrets=extra_secrets)

    async def inspect_objective(task: Objective, state: State) -> Inspection:
        if task.check == "links":
            evidence, findings = await specialist(lambda: inspect_section_links(run_id=run_id_str, url=state.url, task_id=task.task_id))
            return Inspection(evidence, findings)
        scoped = [{"url": state.url, "disclosure": state.disclosure}]
        if task.check == "accessibility":
            findings, meta = await specialist(lambda: run_accessibility_engine(
                run_id=run_id_str, entry_url=entry_url, discovered_states=scoped, agent_outcomes=[],
            ))
            checked = state.url in meta.get("observed_urls", [])
            return Inspection(({"check": task.check, "rules_flagged": meta["axe_violations_total"]},) if checked else (), tuple(findings))
        if task.check == "responsive":
            async def scoped_responsive():
                completed: set[str] = set()
                limits: list[dict[str, Any]] = []
                findings = await run_responsive_engine(
                    run_id=run_id_str, entry_url=entry_url, discovered_states=scoped, completed_urls=completed,
                    coverage_limits=limits,
                )
                return findings, completed, limits

            findings, completed, limits = await specialist(scoped_responsive)
            responsive_limits.extend(limits)
            verified_state = state.id if state.disclosure else state.url
            return Inspection(({"check": task.check, "findings": len(findings)},) if verified_state in completed else (), tuple(findings))
        if task.check == "performance":
            findings, meta = await specialist(lambda: run_performance_engine(
                run_id=run_id_str, entry_url=entry_url, discovered_states=scoped, include_external_checks=False,
            ))
            return Inspection(tuple(sample for sample in meta["lab_vitals"] if sample["url"] == state.url), tuple(findings))
        raise ValueError("The specialist is not enabled.")

    coordination = await coordinate(
        mode=coordination_mode, org_id=str(org_id), run_id=run_id_str, first_wave=first_wave, checks=tuple(checks), adviser=adviser,
        states=(*tuple(State(s["url"], s.get("title", ""), s.get("element_count", 0)) for s in states_list),
                *tuple(State(row["url"], "Expanded interaction state", 1, row["selector"], ("responsive",))
                       for row in a11y_meta.get("interaction_states", []) if row["status"] == "observed")),
        trusted_origins={http_origin(entry_url)}, execute=inspect_objective, cancel=lambda: queue.is_run_cancelled(run_id),
        extra_secrets=extra_secrets,
    )
    if coordination_mode == "sonnet" and not adviser_gateway.is_live_configured:
        coordination.fallback = "adviser_unavailable"
    all_candidates.extend(coordination.findings)

    # 5. Evidence Verification, 3x Deterministic Replay, Dedupe & Severity Rubric
    await progress.publish(org_id, run_id, {"type": "phase", "phase": "verification"})
    await bus.publish(run_id_str, {"type": "phase", "phase": "verification", "message": "Verifying and deduplicating findings"})

    async def verify_candidates():
        stats: dict[str, int] = {}
        findings, artifacts = await verify_and_assemble_findings(
            run_id=run_id_str,
            org_id=str(org_id),
            entry_url=entry_url,
            candidates=all_candidates,
            report_version=2,
            total_personas=len(personas),
            allowed_primary_hosts=allowed_primary_hosts,
            store=store,
            llm_gateway=None if grounded_intelligence or pause else gw,
            do_live_replay=do_live_replay,
            allow_media=allow_media,
            verify_browser_controls=unified and mode == "observe" and do_live_replay,
            extra_secrets=extra_secrets,
            stats=stats,
        )
        return findings, artifacts, stats

    verified_findings, finding_artifacts, verification_stats = await specialist(verify_candidates)

    coordination_report = redact_evidence(coordination.report(), extra_secrets)
    if coordination_mode != "legacy":
        artifact = store.put_bytes(org_id=str(org_id), run_id=run_id_str, kind="coverage_json", content_type="application/json",
                                   data=json.dumps(coordination_report, sort_keys=True).encode())
        finding_artifacts.append(artifact)
        coordination_report["artifact_sha256"] = artifact.sha256

    objective_coverage = None
    if "intelligence" in discovery.app_model:
        destinations = {row["state_signature"]: page_context(row["url"]) for row in discovery.app_model["states"]}
        objective_coverage = {
            "track": "independent_execution" if specified_objectives is not None else "autonomous",
            "discovered": [{"id": row["id"], "kind": "journey" if row["kind"] == "navigation" else "exploration",
                            "destination_context": destinations.get(row["destination_state"])}
                           for row in discovery.app_model["intelligence"]["objectives"]],
            "assignments": [{"persona_id": persona.id, "id": contract.id, "kind": contract.kind,
                             "destination_context": contract.destination_context}
                            for persona in personas if (contract := persona.mission.objective_contract) is not None],
        }
        art = store.put_bytes(org_id=str(org_id), run_id=run_id_str, kind="objective_coverage_json",
                              content_type="application/json", data=json.dumps(objective_coverage, sort_keys=True).encode())
        finding_artifacts.append(art)
        objective_coverage["artifact_sha256"] = art.sha256

    # Signed Run Manifest covering all stored SHA-256 artifacts
    if diagnostic_stage:
        apg_packet = {"stage": diagnostic_stage, "run_id": run_id_str}
        if diagnostic_stage == "A":
            apg_packet.update(discovery=discovery.model_dump(mode="json"),
                              personas=[persona.model_dump(mode="json") for persona in personas])
        elif diagnostic_stage == "B":
            assigned = {persona.id: persona.mission.objective_id for persona in personas}
            apg_packet.update(assigned=sorted(assigned.values()), verified=sorted(
                assigned[outcome.persona_id] for outcome in agent_outcomes if outcome.outcome_verified))
        elif diagnostic_stage == "C":
            apg_packet.update(master_sha256=master_digest, execution_sha256=execution_digest,
                              verified=sum(outcome.outcome_verified for outcome in agent_outcomes), denominator=2)
        else:
            apg_packet.update(verified=sum(outcome.outcome_verified for outcome in agent_outcomes), denominator=agent_count)
        finding_artifacts.append(store.put_bytes(
            org_id=str(org_id), run_id=run_id_str, kind="apg_stage_json", content_type="application/json",
            data=json.dumps(apg_packet, sort_keys=True).encode(),
        ))
    all_stored = extra_artifacts + finding_artifacts
    manifest_payload = {
        "run_id": run_id_str,
        "org_id": str(org_id),
        "entry_url": redact_evidence_url(entry_url, extra_secrets),
        "completed_at": datetime.now(UTC).isoformat(),
        "artifacts": [
            {"sha256": a.sha256, "kind": a.kind, "storage_key": a.storage_key, "byte_size": a.byte_size}
            for a in all_stored
        ],
    }
    manifest_sig = sign_run_manifest(manifest_payload)

    # Historical regression comparison if baseline_run_id set
    baseline_clusters_dicts: list[dict[str, Any]] = []
    if baseline_run_id:
        async with get_tenant_session(org_id) as db:
            base_rows = (
                await db.execute(select(Finding, FindingCluster).join(FindingCluster).where(
                    Finding.run_id == baseline_run_id, Finding.org_id == org_id, FindingCluster.project_id == project_id,
                ))
            ).all()
            baseline_clusters_dicts = [{"cluster_signature": fc.signature} for _f, fc in base_rows]
    base_sig_set = {b["cluster_signature"] for b in baseline_clusters_dicts}

    # Persist findings, clusters, settle credits & finalize Run
    gateways = {id(gateway): gateway for gateway in (gw, isolated_agent_gateway, isolated_adviser_gateway) if gateway is not None}
    actual_cost_usd = sum(gateway.spend_tracker.per_run_usd.get(run_id_str, 0.0) for gateway in gateways.values())
    actual_cost_usd = round(actual_cost_usd, 4)
    async with get_tenant_session(org_id) as db:
        if lease:
            final_job = await lease.lock(db)
            final_job.payload_json = {key: value for key, value in final_job.payload_json.items() if key != UNITS_KEY}
        await db.scalar(select(Organization.id).where(Organization.id == org_id).with_for_update())
        run_row = (await db.execute(
            select(Run).where(Run.id == run_id, Run.org_id == org_id).with_for_update()
        )).scalar_one()
        if run_row.status != "running":
            raise RuntimeError("Run was already finalized by recovery.")
        for art in finding_artifacts:
            await index_artifact(db, org_id=org_id, run_id=run_id, artifact=art)
        for vf in verified_findings:
            fc = (
                await db.execute(
                    select(FindingCluster).where(
                        FindingCluster.project_id == project_id,
                        FindingCluster.signature == vf.cluster_signature,
                    )
                )
            ).scalar_one_or_none()
            if fc is None:
                fc = FindingCluster(
                    org_id=org_id,
                    project_id=project_id,
                    signature=vf.cluster_signature,
                    category=vf.category,
                    title=vf.title[:300],
                )
                db.add(fc)
                await db.flush()
            reg_state = "persisted" if vf.cluster_signature in base_sig_set else "new"
            db.add(
                Finding(
                    org_id=org_id,
                    run_id=run_id,
                    cluster_id=fc.id,
                    category=vf.category,
                    engine=vf.engine,
                    title=vf.title[:300],
                    summary=vf.summary,
                    provenance=vf.provenance,
                    severity=vf.severity,
                    severity_breakdown_json=vf.severity_breakdown,
                    confidence=vf.confidence,
                    reproduction_json=vf.reproduction,
                    evidence_refs_json=vf.evidence_refs,
                    metrics_json=vf.metrics,
                    affected_json=vf.affected,
                    standards_json=vf.standards,
                    recommendation_json=vf.recommendation,
                    regression_state=reg_state,
                )
            )

        diff_summary = (
            diff_findings_against_baseline(
                [{"cluster_signature": vf.cluster_signature} for vf in verified_findings],
                baseline_clusters_dicts,
            )
            if baseline_run_id
            else {}
        )

        settled = 0
        if credits_reserved > 0:
            settled = await settle_run_credits(
                db,
                org_id=org_id,
                run_id=run_id,
                credits_reserved=credits_reserved,
                credits_consumed=sum(outcome.status in {"completed", "abandoned"} for outcome in agent_outcomes),
            )

        was_cancelled = run_row.cancel_requested
        run_row.status = "cancelled" if was_cancelled else "completed"
        run_row.completed_at = datetime.now(UTC)
        run_row.actual_cost_usd = max(float(run_row.actual_cost_usd), actual_cost_usd)
        run_row.credits_settled = settled
        run_row.manifest_json = manifest_payload
        run_row.manifest_signature = manifest_sig
        run_row.summary_json = {
            "intelligence_profile": ("unified" if unified and discovery.app_model["intelligence"]["advisory_status"] == "accepted"
                                     else "deterministic_intake" if unified else "deterministic_preview" if preview else None),
            "objective_assignments": {status: sum(persona.mission.assignment_status == status for persona in personas)
                                      for status in ("master", "repaired", "unrecoverable")},
            "journey_analytics": journey_analytics,
            "engine_execution": engine_execution,
            "recovered_observe_units": resumed,
            "specialist_resource_pauses": pause.pauses if pause else 0,
            "specialist_persona_routes": [state["url"] for state in states_list if state.get("source") == "persona_browser_document"],
            "a11y_meta": a11y_meta,
            "responsive_coverage_limits": responsive_limits,
            "functional_meta": functional_meta,
            "performance_meta": perf_meta,
            "cross_browser_meta": xbr_meta,
            "payments_meta": pay_meta,
            "security_hygiene_meta": sec_meta,
            "load_meta": load_meta,
            "regression_diff": diff_summary,
            "coordination": coordination_report,
            "finding_verification": verification_stats,
            "objective_coverage": objective_coverage,
            **({"apg_stage": diagnostic_stage} if diagnostic_stage else {}),
            "model_routing": [
                {"session_id": session.session_id, "persona_id": session.persona_id,
                 "decisions": session.memory["model_routing"]}
                for session in agent_outcomes if session.memory.get("model_routing")
            ],
            "finding_counts": {
                "total": len(verified_findings),
                "critical": sum(1 for v in verified_findings if v.severity == "critical"),
                "high": sum(1 for v in verified_findings if v.severity == "high"),
                "medium": sum(1 for v in verified_findings if v.severity == "medium"),
                "low": sum(1 for v in verified_findings if v.severity == "low"),
            },
        }

        # Dispatch outbound signed webhooks
        hooks = (await db.execute(select(OutboundWebhook).where(
            OutboundWebhook.org_id == org_id, OutboundWebhook.project_id == project_id,
            OutboundWebhook.enabled.is_(True), OutboundWebhook.url.startswith("https://"),
        ))).scalars().all()
        for hook in hooks if not diagnostic_stage else ():
            if not was_cancelled and "run.completed" in hook.events:
                payload_bytes = json.dumps({"event": "run.completed", "run_id": run_id_str, "findings": len(verified_findings)}).encode("utf-8")
                with contextlib.suppress(Exception):
                    hsec = decrypt_secret(org_id, hook.secret_hmac).encode("utf-8")
                    hsig = hmac.new(hsec, payload_bytes, hashlib.sha256).hexdigest()
                    async with pinned_http_client(hook.url, request_timeout=5.0) as client:
                        await client.post(hook.url, content=payload_bytes, headers={"X-CrowdLens-Signature": hsig, "Content-Type": "application/json"})

    await bus.publish(
        run_id_str,
        {
            "type": "completed",
            "status": "cancelled" if was_cancelled else "completed",
            "findings_count": len(verified_findings),
            "actual_cost_usd": actual_cost_usd,
        },
    )
    _ = get_browser_pool
    return {"run_id": run_id_str, "findings_count": len(verified_findings), "actual_cost_usd": actual_cost_usd}
