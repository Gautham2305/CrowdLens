"""Run execution, Instant Audit, SSE Live Observatory stream, Findings, Exporters, Load & Human Companion APIs."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.agent.runtime import interview_persona
from backend.app.auth.service import AuthContext, get_current_auth, get_tenant_db_for_auth
from backend.app.billing.ledger import reserve_credits_for_run
from backend.app.config import get_settings
from backend.app.db.models import (
    AgentSession,
    AgentStep,
    AppModel,
    Artifact,
    CoverageItem,
    DurableJob,
    Environment,
    Finding,
    HumanCompanionTask,
    LoadAuthorization,
    LoadTest,
    Organization,
    Persona,
    Project,
    Run,
    User,
)
from backend.app.db.session import get_admin_session
from backend.app.detectors.load import compile_har_to_k6, run_authorized_load_test
from backend.app.evidence.store import EvidenceStore, verify_run_manifest
from backend.app.llm.gateway import LLMGateway
from backend.app.orchestrator.queue import get_job_queue
from backend.app.orchestrator.runner import get_run_event_bus
from backend.app.reporting.exporters import (
    generate_csv_export,
    generate_junit_xml,
    generate_playwright_spec,
    generate_sarif_report,
    generate_standalone_html_report,
    render_pdf_report,
)
from backend.app.security.egress_proxy import get_global_egress_proxy
from backend.app.security.ssrf import SSRFBlockedError, validate_and_pin_url
from backend.app.verification.service import normalize_target_host, verify_load_authorization_window

router = APIRouter(tags=["runs"])

_instant_audit_ip_bucket: dict[str, list[float]] = {}
_instant_audit_cache: dict[str, tuple[float, uuid.UUID]] = {}
_active_load_aborts: dict[str, asyncio.Event] = {}


class EstimateRequest(BaseModel):
    agent_count: int = Field(ge=1, le=20, default=20)
    include_cross_browser: bool = True
    include_lighthouse: bool = True


class CreateRunRequest(BaseModel):
    environment_id: uuid.UUID
    agent_count: int = Field(ge=1, le=20, default=20)
    concurrency: int = Field(ge=1, le=8, default=2)
    focus_areas: list[str] = Field(default_factory=list)
    baseline_run_id: uuid.UUID | None = None


class InstantAuditRequest(BaseModel):
    url: str


class FindingUpdateRequest(BaseModel):
    status: Literal["open", "accepted", "false_positive", "wont_fix", "fixed"]


class InterviewRequest(BaseModel):
    question: str = Field(min_length=2, max_length=600)


class RunLoadRequest(BaseModel):
    authorization_id: uuid.UUID
    target_vus: int = Field(ge=1, le=200, default=20)
    duration_seconds: int = Field(ge=10, le=300, default=20)
    custom_k6_script: str | None = None


class CompanionCreateRequest(BaseModel):
    task_title: str = Field(min_length=3, max_length=240)
    task_instructions: str = Field(min_length=10, max_length=2000)


class CompanionSubmitRequest(BaseModel):
    participant_label: str = Field(min_length=1, max_length=80)
    completed: bool
    duration_seconds: int = Field(ge=1, le=3600)
    stuck_step_url: str | None = None
    notes: str = Field(default="", max_length=1000)


@router.post("/api/runs/estimate")
async def estimate_run_cost(body: EstimateRequest) -> dict[str, Any]:
    # Empirically calibrated estimates (Claude Haiku 5.5 default + 15% Sonnet 5.5 escalation + shared discovery)
    est_usd = round(0.18 + body.agent_count * 0.095, 2)
    return {
        "agent_count": body.agent_count,
        "credits_required": body.agent_count,
        "estimated_variable_cost_usd": est_usd,
        "max_budget_cap_usd": get_settings().max_run_cost_usd,
    }


@router.post("/api/runs/instant-audit")
async def launch_instant_audit(body: InstantAuditRequest, request: Request) -> dict[str, Any]:
    """Safe, inexpensive Instant Audit (Observe mode, 2 dynamic app-specific personas, cached 24h)."""
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()
    recent = [t for t in _instant_audit_ip_bucket.get(client_ip, []) if now - t < 3600]
    if len(recent) >= 10:
        raise HTTPException(status_code=429, detail="Instant Audit hourly rate limit reached. Sign in for full runs.")
    recent.append(now)
    _instant_audit_ip_bucket[client_ip] = recent

    try:
        validate_and_pin_url(body.url)
        host = normalize_target_host(body.url)
    except (SSRFBlockedError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    cached = _instant_audit_cache.get(body.url.strip())
    if cached and (now - cached[0]) < 86400:
        return {"run_id": str(cached[1]), "cached": True, "url": body.url}

    async with get_admin_session() as db:
        sys_email = "instant-audit@crowdlens.local"
        sys_user = (await db.execute(select(User).where(User.email == sys_email))).scalar_one_or_none()
        if sys_user is None:
            sys_user = User(email=sys_email, name="Instant Audit Public", role="system")
            db.add(sys_user)
            await db.flush()
        sys_org = (await db.execute(select(Organization).where(Organization.slug == "instant-audit-public"))).scalar_one_or_none()
        if sys_org is None:
            sys_org = Organization(name="Instant Audit Public", slug="instant-audit-public", plan_slug="instant_audit", owner_user_id=sys_user.id)
            db.add(sys_org)
            await db.flush()

        proj = Project(org_id=sys_org.id, name=f"Audit {host}", primary_url=body.url.strip())
        db.add(proj)
        await db.flush()
        env = Environment(org_id=sys_org.id, project_id=proj.id, name="Public Observe", base_url=body.url.strip(), origin_host=host, mode="observe")
        db.add(env)
        await db.flush()
        run = Run(
            org_id=sys_org.id,
            project_id=proj.id,
            environment_id=env.id,
            is_instant_audit=True,
            status="queued",
            mode="observe",
            agent_count=2,
            concurrency=2,
            estimated_cost_usd=0.08,
            credits_reserved=0,
        )
        db.add(run)
        await db.flush()
        run_id = run.id
        org_id = sys_org.id

    _instant_audit_cache[body.url.strip()] = (now, run_id)
    await get_job_queue().enqueue(org_id=org_id, run_id=run_id, job_type="execute_run", payload={"run_id": str(run_id)})
    return {"run_id": str(run_id), "cached": False, "status": "queued"}


@router.get("/api/audit/{run_id}")
async def get_public_instant_audit(run_id: uuid.UUID) -> dict[str, Any]:
    """Read-only public view strictly limited to is_instant_audit=True runs."""
    async with get_admin_session() as db:
        run = (await db.execute(select(Run).where(Run.id == run_id, Run.is_instant_audit.is_(True)))).scalar_one_or_none()
        if not run:
            raise HTTPException(status_code=404, detail="Instant Audit not found")
        findings = (await db.execute(select(Finding).where(Finding.run_id == run_id))).scalars().all()
        cov = (await db.execute(select(CoverageItem).where(CoverageItem.run_id == run_id))).scalars().all()
        app_model = (
            (await db.execute(select(AppModel).where(AppModel.id == run.app_model_id))).scalar_one_or_none()
            if run.app_model_id
            else None
        )
        personas = (await db.execute(select(Persona).where(Persona.run_id == run_id))).scalars().all()

    return {
        "id": str(run.id),
        "status": run.status,
        "mode": run.mode,
        "agent_count": run.agent_count,
        "summary": run.summary_json,
        "app_brief": app_model.brief_json if app_model else None,
        "personas": [{"id": str(p.id), "name": p.name, "domain_attributes": p.domain_attributes_json} for p in personas],
        "coverage_map": [{"engine": c.engine, "status": c.status, "reason": c.reason} for c in cov],
        "findings": [
            {
                "id": str(f.id),
                "category": f.category,
                "engine": f.engine,
                "title": f.title,
                "summary": f.summary,
                "provenance": f.provenance,
                "severity": f.severity,
                "confidence": f.confidence,
                "affected": f.affected_json,
                "recommendation": f.recommendation_json,
            }
            for f in findings
        ],
    }


@router.post("/api/runs")
async def create_run(
    body: CreateRunRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    env = (await db.execute(select(Environment).where(Environment.id == body.environment_id))).scalar_one_or_none()
    if not env:
        raise HTTPException(status_code=404, detail="Environment not found")

    # Enforce verification rules for non-observe modes
    if env.mode != "observe" and not env.is_verified:
        raise HTTPException(status_code=403, detail="Domain ownership verification required for non-observe runs.")

    if body.baseline_run_id is not None:
        baseline = (await db.execute(select(Run.id).where(Run.id == body.baseline_run_id))).scalar_one_or_none()
        if baseline is None:
            raise HTTPException(status_code=404, detail="Baseline run not found")

    run_id = uuid.uuid4()
    est_usd = round(0.18 + body.agent_count * 0.095, 2)

    async with get_admin_session() as adb:
        # Keep run insertion, credit reservation, and durable enqueue in one transaction so
        # a later constraint failure cannot strand reserved credits without an executable run.
        run = Run(
            id=run_id,
            org_id=auth.org.id,
            project_id=env.project_id,
            environment_id=env.id,
            baseline_run_id=body.baseline_run_id,
            status="queued",
            mode=env.mode,
            agent_count=body.agent_count,
            concurrency=min(body.concurrency, get_settings().max_concurrent_browsers),
            focus_areas=body.focus_areas,
            estimated_cost_usd=est_usd,
            credits_reserved=body.agent_count,
        )
        adb.add(run)
        await adb.flush()
        await reserve_credits_for_run(adb, org_id=auth.org.id, run_id=run_id, credits_needed=body.agent_count)
        adb.add(
            DurableJob(
                org_id=auth.org.id,
                run_id=run_id,
                job_type="execute_run",
                payload_json={"run_id": str(run_id)},
                status="pending",
                available_at=datetime.now(UTC),
            )
        )
    return {"id": str(run_id), "status": "queued", "mode": env.mode, "credits_reserved": body.agent_count}


@router.get("/api/runs")
async def list_runs(
    project_id: uuid.UUID | None = None,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> list[dict[str, Any]]:
    stmt = select(Run).order_by(Run.created_at.desc()).limit(50)
    if project_id:
        stmt = stmt.where(Run.project_id == project_id)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": str(r.id),
            "project_id": str(r.project_id),
            "environment_id": str(r.environment_id),
            "status": r.status,
            "mode": r.mode,
            "agent_count": r.agent_count,
            "actual_cost_usd": float(r.actual_cost_usd),
            "summary": r.summary_json,
            "created_at": r.created_at.isoformat(),
            "completed_at": r.completed_at.isoformat() if r.completed_at else None,
        }
        for r in rows
    ]


@router.get("/api/runs/{run_id}")
async def get_run_detail(
    run_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    app_model = (
        (await db.execute(select(AppModel).where(AppModel.id == run.app_model_id))).scalar_one_or_none()
        if run.app_model_id
        else None
    )
    personas = (await db.execute(select(Persona).where(Persona.run_id == run_id))).scalars().all()
    sessions = (await db.execute(select(AgentSession).where(AgentSession.run_id == run_id))).scalars().all()
    findings = (await db.execute(select(Finding).where(Finding.run_id == run_id))).scalars().all()
    cov = (await db.execute(select(CoverageItem).where(CoverageItem.run_id == run_id))).scalars().all()
    load_tests = (await db.execute(select(LoadTest).where(LoadTest.run_id == run_id))).scalars().all()

    manifest_ok, manifest_msg = (
        verify_run_manifest(run.manifest_json, run.manifest_signature, EvidenceStore())
        if run.manifest_json and run.manifest_signature
        else (False, "Pending")
    )

    return {
        "id": str(run.id),
        "project_id": str(run.project_id),
        "environment_id": str(run.environment_id),
        "status": run.status,
        "mode": run.mode,
        "agent_count": run.agent_count,
        "concurrency": run.concurrency,
        "actual_cost_usd": float(run.actual_cost_usd),
        "credits_reserved": run.credits_reserved,
        "credits_settled": run.credits_settled,
        "summary": run.summary_json,
        "manifest_verified": manifest_ok,
        "manifest_status": manifest_msg,
        "app_brief": app_model.brief_json if app_model else None,
        "app_graph": app_model.graph_json if app_model else None,
        "fingerprint": app_model.fingerprint_json if app_model else None,
        "coverage_map": [{"engine": c.engine, "status": c.status, "reason": c.reason} for c in cov],
        "personas": [
            {
                "id": str(p.id),
                "name": p.name,
                "segment_id": p.segment_id,
                "narrative": p.narrative_json,
                "behavioral_profile": p.behavioral_profile_json,
                "domain_attributes": p.domain_attributes_json,
                "mission": p.mission_json,
            }
            for p in personas
        ],
        "sessions": [
            {
                "id": str(s.id),
                "persona_id": str(s.persona_id),
                "status": s.status,
                "outcome": s.outcome,
                "outcome_verified": s.outcome_verified,
                "frustration_score": s.frustration_score,
                "modeled_human_ms": s.modeled_human_ms,
                "measured_latency_ms": s.measured_latency_ms,
                "step_count": s.step_count,
                "abandonment_cause": s.abandonment_cause,
                "trace_artifact_sha256": s.trace_artifact_sha256,
                "har_artifact_sha256": s.har_artifact_sha256,
                "video_artifact_sha256": s.video_artifact_sha256,
            }
            for s in sessions
        ],
        "findings": [
            {
                "id": str(f.id),
                "cluster_id": str(f.cluster_id),
                "category": f.category,
                "engine": f.engine,
                "title": f.title,
                "summary": f.summary,
                "provenance": f.provenance,
                "severity": f.severity,
                "severity_breakdown": f.severity_breakdown_json,
                "confidence": f.confidence,
                "reproduction": f.reproduction_json,
                "evidence_refs": f.evidence_refs_json,
                "metrics": f.metrics_json,
                "affected": f.affected_json,
                "standards": f.standards_json,
                "recommendation": f.recommendation_json,
                "status": f.status,
                "regression_state": f.regression_state,
            }
            for f in findings
        ],
        "load_tests": [
            {
                "id": str(lt.id),
                "profile": lt.profile,
                "target_vus": lt.target_vus,
                "status": lt.status,
                "metrics": lt.metrics_json,
                "k6_script_text": lt.k6_script_text,
            }
            for lt in load_tests
        ],
    }


@router.post("/api/runs/{run_id}/cancel")
async def cancel_run(
    run_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, bool]:
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    proxy = await get_global_egress_proxy()
    proxy.abort_run(str(run_id))
    await get_job_queue().request_run_cancellation(run_id)
    return {"cancel_requested": True}


@router.get("/api/runs/{run_id}/events")
async def stream_run_events(
    run_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> StreamingResponse:
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    bus = get_run_event_bus()
    queue = bus.subscribe(str(run_id))

    async def _gen():
        try:
            yield f"data: {json.dumps({'type': 'connected', 'run_id': str(run_id), 'status': run.status})}\n\n"
            while True:
                try:
                    evt = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {json.dumps(evt)}\n\n"
                    if evt.get("type") == "completed":
                        break
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            bus.unsubscribe(str(run_id), queue)

    return StreamingResponse(_gen(), media_type="text/event-stream")


@router.get("/api/runs/{run_id}/agents/{session_id}")
async def get_agent_session_detail(
    run_id: uuid.UUID,
    session_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    sess = (
        await db.execute(select(AgentSession).where(AgentSession.id == session_id, AgentSession.run_id == run_id))
    ).scalar_one_or_none()
    if not sess:
        raise HTTPException(status_code=404, detail="Agent session not found")
    persona = (await db.execute(select(Persona).where(Persona.id == sess.persona_id))).scalar_one()
    steps = (
        await db.execute(
            select(AgentStep).where(AgentStep.session_id == session_id).order_by(AgentStep.step_index.asc())
        )
    ).scalars().all()
    return {
        "session": {
            "id": str(sess.id),
            "status": sess.status,
            "outcome": sess.outcome,
            "outcome_verified": sess.outcome_verified,
            "frustration_score": sess.frustration_score,
            "modeled_human_ms": sess.modeled_human_ms,
            "measured_latency_ms": sess.measured_latency_ms,
            "memory": sess.memory_json,
            "abandonment_cause": sess.abandonment_cause,
            "trace_artifact_sha256": sess.trace_artifact_sha256,
            "har_artifact_sha256": sess.har_artifact_sha256,
            "video_artifact_sha256": sess.video_artifact_sha256,
        },
        "persona": {
            "id": str(persona.id),
            "name": persona.name,
            "narrative": persona.narrative_json,
            "behavioral_profile": persona.behavioral_profile_json,
        },
        "steps": [
            {
                "step_index": st.step_index,
                "url": st.url,
                "state_signature": st.state_signature,
                "action_type": st.action_type,
                "action_payload": st.action_payload_json,
                "locator_bundle": st.locator_bundle_json,
                "policy_decision": st.policy_decision_json,
                "think_aloud": st.think_aloud,
                "frustration_after": st.frustration_after,
                "klm_ms": st.klm_ms,
                "page_latency_ms": st.page_latency_ms,
                "screenshot_sha256": st.screenshot_sha256,
                "som_screenshot_sha256": st.som_screenshot_sha256,
                "detectors_triggered": st.detectors_triggered,
            }
            for st in steps
        ],
    }


@router.post("/api/runs/{run_id}/agents/{session_id}/interview")
async def interview_run_persona(
    run_id: uuid.UUID,
    session_id: uuid.UUID,
    body: InterviewRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    sess = (
        await db.execute(select(AgentSession).where(AgentSession.id == session_id, AgentSession.run_id == run_id))
    ).scalar_one_or_none()
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    persona = (await db.execute(select(Persona).where(Persona.id == sess.persona_id))).scalar_one()
    steps = (
        await db.execute(select(AgentStep).where(AgentStep.session_id == session_id).order_by(AgentStep.step_index.asc()))
    ).scalars().all()
    reply = await interview_persona(
        persona_name=persona.name,
        background=str(persona.narrative_json.get("background", "")),
        episodic_memory=list(sess.memory_json.get("episodic", [])),
        steps_summary=[{"step_index": s.step_index, "url": s.url, "action": s.action_type, "think_aloud": s.think_aloud} for s in steps],
        question=body.question,
        llm_gateway=LLMGateway(),
        org_id=str(auth.org.id),
        run_id=str(run_id),
    )
    return reply.model_dump()


@router.patch("/api/runs/{run_id}/findings/{finding_id}")
async def triage_finding(
    run_id: uuid.UUID,
    finding_id: uuid.UUID,
    body: FindingUpdateRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    f = (await db.execute(select(Finding).where(Finding.id == finding_id, Finding.run_id == run_id))).scalar_one_or_none()
    if not f:
        raise HTTPException(status_code=404, detail="Finding not found")
    f.status = body.status
    return {"id": str(f.id), "status": f.status}


@router.get("/api/runs/{run_id}/artifacts/{sha256}")
async def get_artifact(
    run_id: uuid.UUID,
    sha256: str,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> Response:
    art = (
        await db.execute(select(Artifact).where(Artifact.run_id == run_id, Artifact.sha256 == sha256))
    ).scalars().first()
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    data = EvidenceStore().read_bytes(art.storage_key)
    return Response(content=data, media_type=art.content_type)


@router.get("/api/runs/{run_id}/export/{fmt}")
async def export_run_report(
    run_id: uuid.UUID,
    fmt: Literal["json", "csv", "sarif", "junit", "playwright", "k6", "html", "pdf"],
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> Response:
    detail = await get_run_detail(run_id=run_id, auth=auth, db=db)
    env = (await db.execute(select(Environment).where(Environment.id == uuid.UUID(detail["environment_id"])))).scalar_one()
    entry_url = env.base_url
    findings = detail["findings"]

    if fmt == "json":
        return Response(content=json.dumps(detail, indent=2), media_type="application/json")
    if fmt == "csv":
        return PlainTextResponse(generate_csv_export(findings), media_type="text/csv")
    if fmt == "sarif":
        return Response(content=json.dumps(generate_sarif_report(str(run_id), entry_url, findings), indent=2), media_type="application/sarif+json")
    if fmt == "junit":
        return Response(content=generate_junit_xml(str(run_id), findings), media_type="application/xml")
    if fmt == "playwright":
        return PlainTextResponse(generate_playwright_spec(entry_url, findings), media_type="text/typescript")
    if fmt == "k6":
        lts = detail.get("load_tests") or []
        script = lts[0]["k6_script_text"] if lts else "// Run an authorized load test or record HARs first."
        return PlainTextResponse(script, media_type="application/javascript")

    html_doc = generate_standalone_html_report(
        run_meta=detail,
        app_brief=detail.get("app_brief") or {},
        coverage_map=detail.get("coverage_map") or [],
        findings=findings,
        journey_analytics=(detail.get("summary") or {}).get("journey_analytics") or {},
    )
    if fmt == "html":
        return Response(content=html_doc, media_type="text/html")
    pdf_bytes = await render_pdf_report(html_doc)
    return Response(content=pdf_bytes, media_type="application/pdf")


@router.post("/api/runs/{run_id}/load")
async def trigger_authorized_load(
    run_id: uuid.UUID,
    body: RunLoadRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    env = (await db.execute(select(Environment).where(Environment.id == run.environment_id))).scalar_one()
    if not env.is_verified or not env.is_sandbox_attested:
        raise HTTPException(status_code=403, detail="Authorized load testing requires Domain Verification & Sandbox Attestation.")

    la = (
        await db.execute(
            select(LoadAuthorization).where(LoadAuthorization.id == body.authorization_id, LoadAuthorization.environment_id == env.id)
        )
    ).scalar_one_or_none()
    if not la:
        raise HTTPException(status_code=403, detail="Missing LoadAuthorization record.")
    ok, msg = verify_load_authorization_window(
        org_id=auth.org.id,
        environment_id=env.id,
        owner_name=la.owner_name,
        max_vus=la.max_vus,
        max_duration_seconds=la.max_duration_seconds,
        window_start=la.window_start,
        window_end=la.window_end,
        signature=la.signature,
        revoked_at=la.revoked_at,
    )
    if not ok:
        raise HTTPException(status_code=403, detail=msg)
    if body.target_vus > la.max_vus or body.duration_seconds > la.max_duration_seconds:
        raise HTTPException(status_code=403, detail="Requested load exceeds authorized VU/duration ceiling.")

    script = body.custom_k6_script
    if not script:
        # Compile from run's HAR artifacts
        arts = (await db.execute(select(Artifact).where(Artifact.run_id == run_id, Artifact.kind == "har"))).scalars().all()
        store = EvidenceStore()
        hars = [json.loads(store.read_bytes(a.storage_key).decode("utf-8")) for a in arts]
        script = compile_har_to_k6(
            har_dicts=hars,
            allowed_primary_hosts={env.origin_host},
            target_vus=body.target_vus,
            duration_seconds=body.duration_seconds,
        )

    abort_ev = asyncio.Event()
    _active_load_aborts[str(run_id)] = abort_ev
    try:
        findings, metrics = await run_authorized_load_test(
            run_id=str(run_id),
            entry_url=env.base_url,
            k6_script=script,
            target_vus=body.target_vus,
            duration_seconds=body.duration_seconds,
            allowed_primary_hosts={env.origin_host},
            work_dir=get_settings().artifacts_path / str(auth.org.id) / str(run_id) / "load_manual",
            abort_event=abort_ev,
        )
    finally:
        _active_load_aborts.pop(str(run_id), None)

    lt = LoadTest(
        org_id=auth.org.id,
        run_id=run_id,
        authorization_id=la.id,
        profile="custom",
        target_vus=body.target_vus,
        duration_seconds=body.duration_seconds,
        status=metrics.get("status", "completed"),
        k6_script_text=script,
        abort_reason=metrics.get("aborted_reason"),
        metrics_json=metrics,
    )
    db.add(lt)
    return {"load_test_status": lt.status, "metrics": metrics, "new_findings": len(findings)}


@router.post("/api/runs/{run_id}/load/abort")
async def emergency_abort_load(
    run_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth)
) -> dict[str, bool]:
    ev = _active_load_aborts.get(str(run_id))
    if ev:
        ev.set()
    proxy = await get_global_egress_proxy()
    proxy.abort_run(str(run_id))
    return {"aborted": True}


@router.post("/api/runs/{run_id}/human-companion")
async def create_human_companion_task(
    run_id: uuid.UUID,
    body: CompanionCreateRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, str]:
    token = secrets.token_urlsafe(24)
    task = HumanCompanionTask(
        org_id=auth.org.id,
        run_id=run_id,
        share_token=token,
        task_title=body.task_title,
        task_instructions=body.task_instructions,
    )
    db.add(task)
    await db.flush()
    return {"share_token": token, "share_url": f"{get_settings().app_base_url}/companion/{token}"}


@router.get("/api/public/companion/{share_token}")
async def get_human_companion_task(share_token: str) -> dict[str, Any]:
    async with get_admin_session() as db:
        t = (await db.execute(select(HumanCompanionTask).where(HumanCompanionTask.share_token == share_token))).scalar_one_or_none()
        if not t:
            raise HTTPException(status_code=404, detail="Companion task not found")
        return {
            "task_title": t.task_title,
            "task_instructions": t.task_instructions,
            "submissions_count": len(t.submissions_json),
        }


@router.post("/api/public/companion/{share_token}/submit")
async def submit_human_companion_task(share_token: str, body: CompanionSubmitRequest) -> dict[str, Any]:
    async with get_admin_session() as db:
        t = (await db.execute(select(HumanCompanionTask).where(HumanCompanionTask.share_token == share_token))).scalar_one_or_none()
        if not t:
            raise HTTPException(status_code=404, detail="Companion task not found")
        subs = list(t.submissions_json)
        subs.append(
            {
                "participant_label": body.participant_label,
                "completed": body.completed,
                "duration_seconds": body.duration_seconds,
                "stuck_step_url": body.stuck_step_url,
                "notes": body.notes,
                "submitted_at": datetime.now(UTC).isoformat(),
            }
        )
        t.submissions_json = subs
        return {"recorded": True, "submissions_count": len(subs)}
