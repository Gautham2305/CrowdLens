"""Complete end-to-end Run Pipeline: Discovery -> Personas -> Batched 20-Agent Loop -> 9 Engines -> Verification -> Manifest."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import select

from backend.app.agent.runtime import AgentSessionOutcome, CandidateFinding, run_persona_session
from backend.app.appintel.explorer import DiscoveryResult, discover_application
from backend.app.billing.ledger import settle_run_credits
from backend.app.browser.pool import get_browser_pool
from backend.app.config import get_settings
from backend.app.db.models import (
    AgentSession,
    AgentStep,
    AppModel,
    Artifact,
    CoverageItem,
    CredentialSet,
    Environment,
    Finding,
    FindingCluster,
    LoadTest,
    OutboundWebhook,
    Persona,
    Run,
    StateUnderstandingCache,
)
from backend.app.db.session import get_admin_session
from backend.app.detectors.accessibility import run_accessibility_engine
from backend.app.detectors.cross_browser import run_cross_browser_engine
from backend.app.detectors.functional import run_functional_engine
from backend.app.detectors.load import compile_har_to_k6, run_authorized_load_test
from backend.app.detectors.payments import run_payments_engine
from backend.app.detectors.performance import run_performance_engine
from backend.app.detectors.responsive import run_responsive_engine
from backend.app.detectors.security_hygiene import run_security_hygiene_engine
from backend.app.detectors.usability import run_usability_engine
from backend.app.evidence.pipeline import verify_and_assemble_findings
from backend.app.evidence.store import EvidenceStore, StoredArtifact, sign_run_manifest
from backend.app.llm.gateway import LLMGateway
from backend.app.orchestrator.queue import get_job_queue
from backend.app.personas.generator import build_coverage_map, generate_persona_population
from backend.app.reporting.exporters import diff_findings_against_baseline
from backend.app.security.policy_gate import EnvironmentMode
from backend.app.security.vault import decrypt_secret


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
    llm_gateway_override: LLMGateway | None = None,
    do_cross_browser: bool = True,
    do_lighthouse: bool = True,
    do_live_replay: bool = True,
) -> dict[str, Any]:
    """Execute complete CrowdLens assessment pipeline for a persisted Run record."""
    settings = get_settings()
    bus = get_run_event_bus()
    queue = get_job_queue()
    store = EvidenceStore()
    run_id_str = str(run_id)

    async with get_admin_session() as db:
        run_row = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one()
        env_row = (await db.execute(select(Environment).where(Environment.id == run_row.environment_id))).scalar_one()
        cred_rows = (
            await db.execute(select(CredentialSet).where(CredentialSet.environment_id == env_row.id))
        ).scalars().all()
        run_row.status = "running"
        run_row.started_at = datetime.now(UTC)

        org_id = run_row.org_id
        project_id = run_row.project_id
        env_id = env_row.id
        entry_url = env_row.base_url
        mode: EnvironmentMode = run_row.mode  # type: ignore[assignment]
        agent_count = run_row.agent_count
        is_instant = run_row.is_instant_audit
        baseline_run_id = run_row.baseline_run_id
        focus_areas = list(run_row.focus_areas or [])
        allowed_third_party = set(env_row.allowed_third_party_origins or [])
        credits_reserved = run_row.credits_reserved
        is_verified = env_row.is_verified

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

    # Initialize LLM gateway & sync global DB spend cap
    gw = llm_gateway_override or LLMGateway()
    await gw.spend_tracker.sync_from_db(run_id_str)
    budget_cap = settings.max_instant_audit_cost_usd if is_instant else settings.max_run_cost_usd

    parsed_entry = urlparse(entry_url)
    primary_host = (
        f"{parsed_entry.hostname}:{parsed_entry.port}"
        if parsed_entry.port
        else (parsed_entry.hostname or "")
    ).lower()
    allowed_primary_hosts = {primary_host, (parsed_entry.hostname or "").lower()}

    await bus.publish(run_id_str, {"type": "phase", "phase": "discovery", "message": f"Exploring {entry_url}"})

    # 1. Shared Application Discovery & Intelligence
    discovery: DiscoveryResult = await discover_application(
        entry_url=entry_url,
        run_id=run_id_str,
        org_id=str(org_id),
        mode=mode,
        max_states=8 if is_instant else 20,
        llm_gateway=gw,
        state_cache=state_cache,
        auth_context_hash=auth_ctx_hash,
    )

    # Persist isolated state understanding cache entries & AppModel
    async with get_admin_session() as db:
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
                        understanding_json=u_dict,
                    )
                )
        app_model_row = AppModel(
            org_id=org_id,
            project_id=project_id,
            environment_id=env_id,
            version=1,
            brief_json=discovery.app_brief.model_dump(),
            graph_json=discovery.app_model,
            fingerprint_json=discovery.fingerprint,
        )
        db.add(app_model_row)
        await db.flush()
        run_row = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one()
        run_row.app_model_id = app_model_row.id

    await bus.publish(
        run_id_str,
        {
            "type": "app_model",
            "states": discovery.app_model["states"],
            "edges": discovery.app_model["edges"],
            "brief": discovery.app_brief.model_dump(),
        },
    )

    # 2. Coverage Map & Application-Agnostic Persona Generation (1..20)
    from backend.app.db.models import LoadAuthorization

    async with get_admin_session() as db:
        la_res = (
            await db.execute(
                select(LoadAuthorization).where(
                    LoadAuthorization.environment_id == env_id,
                    LoadAuthorization.revoked_at.is_(None),
                )
            )
        ).scalars().first()
        has_load_auth = bool(la_res and is_verified)

    requested_engines = focus_areas if focus_areas else None
    coverage_items = build_coverage_map(discovery, mode=mode, has_load_auth=has_load_auth, requested_engines=requested_engines)
    personas = await generate_persona_population(
        discovery=discovery,
        agent_count=agent_count,
        is_instant_audit=is_instant,
        llm_gateway=gw,
        run_id=run_id_str,
        org_id=str(org_id),
    )

    async with get_admin_session() as db:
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
                    mission_json=p.mission.model_dump(),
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

    async def _run_one_agent(p_idx: int, p: Any) -> AgentSessionOutcome:
        sess_uuid = uuid.uuid4()
        sess_id_str = str(sess_uuid)
        frame_counter = 0

        async def _on_step(step_rec: Any) -> None:
            await bus.publish(
                run_id_str,
                {
                    "type": "agent_step",
                    "session_id": sess_id_str,
                    "persona_id": p.id,
                    "persona_name": p.name,
                    "step_index": step_rec.step_index,
                    "state_signature": step_rec.state_signature,
                    "url": step_rec.url,
                    "action_type": step_rec.action_type,
                    "frustration": step_rec.frustration_after,
                    "think_aloud": step_rec.think_aloud,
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
            llm_gateway=gw,
            cancel_check=_check_cancel,
            step_callback=_on_step,
            screencast_callback=_on_frame if p_idx < 4 else None,
            max_run_budget_override=budget_cap,
        )

    await bus.publish(run_id_str, {"type": "phase", "phase": "agents", "message": f"Running {len(personas)} autonomous agents"})
    agent_outcomes: list[AgentSessionOutcome] = list(
        await asyncio.gather(*[_run_one_agent(idx, p) for idx, p in enumerate(personas)])
    )

    # Persist agent sessions, steps, HAR/trace/video artifacts
    extra_artifacts: list[StoredArtifact] = []
    har_dicts: list[dict[str, Any]] = []

    async with get_admin_session() as db:
        for o in agent_outcomes:
            trace_sha: str | None = None
            har_sha: str | None = None
            video_sha: str | None = None
            if o.har_path and Path(o.har_path).exists():
                raw_har_bytes = Path(o.har_path).read_bytes()
                with contextlib.suppress(Exception):
                    har_dicts.append(json.loads(raw_har_bytes.decode("utf-8")))
                art = store.put_bytes(org_id=str(org_id), run_id=run_id_str, kind="har", content_type="application/json", data=raw_har_bytes)
                extra_artifacts.append(art)
                har_sha = art.sha256
                db.add(Artifact(org_id=org_id, run_id=run_id, sha256=art.sha256, kind="har", content_type=art.content_type, byte_size=art.byte_size, storage_key=art.storage_key))
            if o.trace_path and Path(o.trace_path).exists():
                art = store.put_bytes(org_id=str(org_id), run_id=run_id_str, kind="trace", content_type="application/zip", data=Path(o.trace_path).read_bytes())
                extra_artifacts.append(art)
                trace_sha = art.sha256
                db.add(Artifact(org_id=org_id, run_id=run_id, sha256=art.sha256, kind="trace", content_type=art.content_type, byte_size=art.byte_size, storage_key=art.storage_key))
            if o.video_path and Path(o.video_path).exists():
                art = store.put_bytes(org_id=str(org_id), run_id=run_id_str, kind="video", content_type="video/webm", data=Path(o.video_path).read_bytes())
                extra_artifacts.append(art)
                video_sha = art.sha256
                db.add(Artifact(org_id=org_id, run_id=run_id, sha256=art.sha256, kind="video", content_type=art.content_type, byte_size=art.byte_size, storage_key=art.storage_key))

            sess_uuid = uuid.UUID(o.session_id)
            db.add(
                AgentSession(
                    id=sess_uuid,
                    org_id=org_id,
                    run_id=run_id,
                    persona_id=uuid.UUID(o.persona_id),
                    status=o.status,
                    outcome=o.outcome,
                    outcome_verified=o.outcome_verified,
                    frustration_score=o.frustration_score,
                    modeled_human_ms=o.modeled_human_ms,
                    measured_latency_ms=o.measured_latency_ms,
                    step_count=len(o.steps),
                    trace_artifact_sha256=trace_sha,
                    har_artifact_sha256=har_sha,
                    video_artifact_sha256=video_sha,
                    memory_json=o.memory,
                    abandonment_cause=o.abandonment_cause,
                )
            )
            await db.flush()
            for st in o.steps:
                shot_sha: str | None = None
                som_sha: str | None = None
                if st.screenshot_png:
                    sa = store.put_bytes(org_id=str(org_id), run_id=run_id_str, kind="step_screenshot", content_type="image/png", data=st.screenshot_png)
                    extra_artifacts.append(sa)
                    shot_sha = sa.sha256
                if st.som_screenshot_png:
                    sa2 = store.put_bytes(org_id=str(org_id), run_id=run_id_str, kind="step_som", content_type="image/png", data=st.som_screenshot_png)
                    extra_artifacts.append(sa2)
                    som_sha = sa2.sha256
                db.add(
                    AgentStep(
                        org_id=org_id,
                        run_id=run_id,
                        session_id=sess_uuid,
                        step_index=st.step_index,
                        state_signature=st.state_signature,
                        url=st.url,
                        action_type=st.action_type,
                        action_payload_json=st.action_payload,
                        locator_bundle_json=st.locator_bundle,
                        policy_decision_json=st.policy_decision,
                        think_aloud=st.think_aloud,
                        frustration_after=st.frustration_after,
                        klm_ms=st.klm_ms,
                        page_latency_ms=st.page_latency_ms,
                        is_mutating=st.is_mutating,
                        screenshot_sha256=shot_sha,
                        som_screenshot_sha256=som_sha,
                        detectors_triggered=st.detectors_triggered,
                    )
                )

    # 4. Run All Applicable Deterministic Quality Engines
    await bus.publish(run_id_str, {"type": "phase", "phase": "engines", "message": "Running deterministic testing engines"})
    cov_by_engine = {c.engine: c for c in coverage_items}
    all_candidates: list[CandidateFinding] = []
    states_list = discovery.app_model["states"]

    if cov_by_engine["functional"].status == "scheduled":
        all_candidates.extend(
            await run_functional_engine(
                run_id=run_id_str,
                entry_url=entry_url,
                discovered_states=states_list,
                agent_outcomes=agent_outcomes,
                mode=mode,
            )
        )

    usability_findings, journey_analytics = await run_usability_engine(
        run_id=run_id_str,
        org_id=str(org_id),
        app_model=discovery.app_model,
        agent_outcomes=agent_outcomes,
        llm_gateway=gw,
    )
    all_candidates.extend(usability_findings)

    a11y_findings, a11y_meta = await run_accessibility_engine(
        run_id=run_id_str,
        entry_url=entry_url,
        discovered_states=states_list,
        agent_outcomes=agent_outcomes,
    )
    all_candidates.extend(a11y_findings)

    resp_findings = await run_responsive_engine(
        run_id=run_id_str,
        entry_url=entry_url,
        discovered_states=states_list,
    )
    all_candidates.extend(resp_findings)

    xbr_meta: dict[str, Any] = {}
    if cov_by_engine["cross_browser"].status == "scheduled" and do_cross_browser and not is_instant:
        xbr_findings, xbr_meta = await run_cross_browser_engine(
            run_id=run_id_str, entry_url=entry_url, discovered_states=states_list
        )
        all_candidates.extend(xbr_findings)

    perf_findings, perf_meta = await run_performance_engine(
        run_id=run_id_str,
        entry_url=entry_url,
        discovered_states=states_list if do_lighthouse else states_list[:4],
    )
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

    sec_findings, sec_meta = await run_security_hygiene_engine(
        entry_url=entry_url,
        discovered_states=states_list,
        agent_outcomes=agent_outcomes,
    )
    all_candidates.extend(sec_findings)

    load_meta: dict[str, Any] = {}
    if cov_by_engine["load"].status == "scheduled" and har_dicts:
        try:
            k6_script = compile_har_to_k6(
                har_dicts=har_dicts,
                allowed_primary_hosts=allowed_primary_hosts,
                target_vus=15,
                duration_seconds=12,
            )
            load_findings, load_meta = await run_authorized_load_test(
                run_id=run_id_str,
                entry_url=entry_url,
                k6_script=k6_script,
                target_vus=15,
                duration_seconds=12,
                allowed_primary_hosts=allowed_primary_hosts,
                work_dir=settings.artifacts_path / str(org_id) / run_id_str / "load",
            )
            all_candidates.extend(load_findings)
            async with get_admin_session() as db:
                la = (await db.execute(select(LoadAuthorization).where(LoadAuthorization.environment_id == env_id))).scalars().first()
                if la:
                    db.add(
                        LoadTest(
                            org_id=org_id,
                            run_id=run_id,
                            authorization_id=la.id,
                            profile="load",
                            target_vus=15,
                            duration_seconds=12,
                            status=load_meta.get("status", "completed"),
                            k6_script_text=k6_script,
                            abort_reason=load_meta.get("aborted_reason"),
                            metrics_json=load_meta,
                        )
                    )
        except Exception as exc:
            load_meta = {"status": "skipped", "error": str(exc)}

    # 5. Evidence Verification, 3x Deterministic Replay, Dedupe & Severity Rubric
    await bus.publish(run_id_str, {"type": "phase", "phase": "verification", "message": "Verifying and deduplicating findings"})
    verified_findings, finding_artifacts = await verify_and_assemble_findings(
        run_id=run_id_str,
        org_id=str(org_id),
        entry_url=entry_url,
        candidates=all_candidates,
        total_personas=len(personas),
        allowed_primary_hosts=allowed_primary_hosts,
        store=store,
        llm_gateway=gw,
        do_live_replay=do_live_replay,
    )

    # Persist Spend Ledger entries to PostgreSQL
    for entry in gw.spend_tracker.entries:
        from backend.app.llm.gateway import LLMCallResult

        r_obj = LLMCallResult(
            text="",
            parsed=None,
            model=entry["model"],
            provider=entry["provider"],
            input_tokens=entry["input_tokens"],
            cache_write_tokens=entry["cache_write_tokens"],
            cache_read_tokens=entry["cache_read_tokens"],
            output_tokens=entry["output_tokens"],
            cost_usd=entry["cost_usd"],
            latency_ms=entry["latency_ms"],
            is_cached_replay=entry["is_cached_replay"],
        )
        await gw.spend_tracker.persist_spend_entry(
            org_id=entry["org_id"], run_id=entry["run_id"], bucket=entry["bucket"], result=r_obj
        )

    # Signed Run Manifest covering all stored SHA-256 artifacts
    all_stored = extra_artifacts + finding_artifacts
    manifest_payload = {
        "run_id": run_id_str,
        "org_id": str(org_id),
        "entry_url": entry_url,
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
        async with get_admin_session() as db:
            base_rows = (
                await db.execute(select(Finding, FindingCluster).join(FindingCluster).where(Finding.run_id == baseline_run_id))
            ).all()
            baseline_clusters_dicts = [{"cluster_signature": fc.signature} for _f, fc in base_rows]
    base_sig_set = {b["cluster_signature"] for b in baseline_clusters_dicts}

    # Persist findings, clusters, settle credits & finalize Run
    actual_cost_usd = round(gw.spend_tracker.per_run_usd.get(run_id_str, 0.0), 4)
    async with get_admin_session() as db:
        for art in finding_artifacts:
            db.add(
                Artifact(
                    org_id=org_id,
                    run_id=run_id,
                    sha256=art.sha256,
                    kind=art.kind,
                    content_type=art.content_type,
                    byte_size=art.byte_size,
                    storage_key=art.storage_key,
                )
            )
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
                credits_consumed=len(agent_outcomes),
            )

        run_row = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one()
        was_cancelled = run_row.cancel_requested
        run_row.status = "cancelled" if was_cancelled else "completed"
        run_row.completed_at = datetime.now(UTC)
        run_row.actual_cost_usd = actual_cost_usd
        run_row.credits_settled = settled
        run_row.manifest_json = manifest_payload
        run_row.manifest_signature = manifest_sig
        run_row.summary_json = {
            "journey_analytics": journey_analytics,
            "a11y_meta": a11y_meta,
            "performance_meta": perf_meta,
            "cross_browser_meta": xbr_meta,
            "payments_meta": pay_meta,
            "security_hygiene_meta": sec_meta,
            "load_meta": load_meta,
            "regression_diff": diff_summary,
            "finding_counts": {
                "total": len(verified_findings),
                "critical": sum(1 for v in verified_findings if v.severity == "critical"),
                "high": sum(1 for v in verified_findings if v.severity == "high"),
                "medium": sum(1 for v in verified_findings if v.severity == "medium"),
                "low": sum(1 for v in verified_findings if v.severity == "low"),
            },
        }

        # Dispatch outbound signed webhooks
        hooks = (await db.execute(select(OutboundWebhook).where(OutboundWebhook.org_id == org_id, OutboundWebhook.enabled.is_(True)))).scalars().all()
        for hook in hooks:
            if "run.completed" in hook.events:
                payload_bytes = json.dumps({"event": "run.completed", "run_id": run_id_str, "findings": len(verified_findings)}).encode("utf-8")
                with contextlib.suppress(Exception):
                    hsec = decrypt_secret(org_id, hook.secret_hmac).encode("utf-8")
                    hsig = hmac.new(hsec, payload_bytes, hashlib.sha256).hexdigest()
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        await client.post(hook.url, content=payload_bytes, headers={"X-CrowdLens-Signature": hsig, "Content-Type": "application/json"})

    await bus.publish(
        run_id_str,
        {
            "type": "completed",
            "status": "completed",
            "findings_count": len(verified_findings),
            "actual_cost_usd": actual_cost_usd,
        },
    )
    _ = get_browser_pool
    return {"run_id": run_id_str, "findings_count": len(verified_findings), "actual_cost_usd": actual_cost_usd}
