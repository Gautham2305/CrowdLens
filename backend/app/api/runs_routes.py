"""Run execution, Instant Audit, SSE Live Observatory stream, Findings, Exporters, Load & Human Companion APIs."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import secrets
import uuid
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.auth.capabilities import require_capability
from backend.app.auth.service import TENANT_DB, AuthContext, get_current_auth
from backend.app.billing.entitlements import dispute_hold, resolve_access
from backend.app.config import get_settings
from backend.app.db.models import (
    AgentSession,
    AgentStep,
    Artifact,
    DurableJob,
    Environment,
    Finding,
    HumanCompanionTask,
    LoadAuthorization,
    LoadTest,
    Persona,
    Run,
)
from backend.app.db.session import PUBLIC_DB, get_tenant_session
from backend.app.evidence.confirmation import summary_v2
from backend.app.evidence.store import (
    PICTURE_KINDS,
    UNVERIFIED_MEDIA_KINDS,
    evidence_store,
    manifest_public_key,
    verify_run_manifest,
)
from backend.app.llm.allocation import INTERVIEW_QUESTIONS, Allocation, run_ceiling
from backend.app.llm.spending import _cap_micros
from backend.app.orchestrator import customer_jobs, interviews, progress
from backend.app.orchestrator.admission import admit_funded_run
from backend.app.orchestrator.coordination import CoordinationMode
from backend.app.orchestrator.queue import get_job_queue
from backend.app.reporting.exporters import (
    export_problem,
    generate_csv_export,
    generate_junit_xml,
    generate_playwright_spec,
    generate_sarif_report,
)
from backend.app.reporting.run_view import by_weight, finding_row, manifest, report_document
from backend.app.reporting.run_view import finding_labels as _finding_labels
from backend.app.reporting.run_view import run_detail as _run_detail
from backend.app.reporting.run_view import signed_evidence_digests as _signed_evidence_digests
from backend.app.security.egress_proxy import get_global_egress_proxy
from backend.app.telemetry import ARTIFACT_ERRORS
from backend.app.verification.service import has_current_authority, validate_load_dispatch

router = APIRouter(tags=["runs"])


class EstimateRequest(BaseModel):
    agent_count: int = Field(ge=1, le=20, default=20)
    environment_id: uuid.UUID | None = None


Engine = Literal["functional", "usability", "accessibility", "responsive", "cross_browser", "performance", "payments", "load",
                 "security_hygiene"]


class CreateRunRequest(BaseModel):
    environment_id: uuid.UUID
    agent_count: int = Field(ge=1, le=20, default=20)
    concurrency: int = Field(ge=1, le=8, default=2)
    # Empty means every check that applies.
    focus_areas: list[Engine] = Field(default_factory=list, max_length=9)
    baseline_run_id: uuid.UUID | None = None
    coordination: CoordinationMode = "legacy"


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
    expires_in_days: int = Field(default=7, ge=1, le=30)


class CompanionSubmitRequest(BaseModel):
    participant_label: str = Field(min_length=1, max_length=80)
    completed: bool
    duration_seconds: int = Field(ge=1, le=3600)
    stuck_step_url: str | None = Field(default=None, max_length=2048)
    notes: str = Field(default="", max_length=1000)


async def _expected_wait(db: AsyncSession) -> int | None:
    """Minutes before a worker would start this run. None when nobody can tell."""
    row = (await db.execute(text("SELECT * FROM public.cl_queue_outlook()"))).one()
    ahead = row.waiting + row.running
    if not row.workers:
        return None
    if ahead < row.workers:
        return 0
    return math.ceil((ahead // row.workers) * row.typical_seconds / 60) if row.typical_seconds else None


@router.post("/api/runs/estimate")
async def estimate_run_cost(body: EstimateRequest, auth: AuthContext = Depends(require_capability("run.manage"))) -> dict[str, Any]:
    """Say what a real request would answer now, and what it could cost at most."""
    settings = get_settings()
    n = body.agent_count
    cap = run_ceiling(n, _cap_micros(settings.max_run_cost_usd), settings.inference_micros_per_credit)
    reason = mode = None
    async with get_tenant_session(auth.org.id) as db:
        held = await dispute_hold(db, auth.org.id)
        if settings.app_env == "production":
            reason = (await resolve_access(db, auth.org.id)).reason(n)
        if settings.unified_intelligence:
            try:
                Allocation(n, cap)
            except ValueError:
                reason = "This workload has no adequate inference allowance."
        if auth.org.credit_debt or auth.org.credit_balance < n:
            reason = "Insufficient spendable workspace credits."
        if held:
            reason = "Credits are on hold during payment dispute review."
        wait = await _expected_wait(db)
    if body.environment_id is not None and reason is None:
        # Ask the real admission, then take the answer back. A second copy of its rules would drift.
        try:
            async with get_tenant_session(auth.org.id) as db:
                trial = await admit_funded_run(db, org_id=auth.org.id, environment_id=body.environment_id, agent_count=n,
                                               concurrency=2, request_key=None)
                mode = trial.mode
                await db.rollback()
        except HTTPException as exc:
            reason = str(exc.detail)
    return {"agent_count": n, "credits_required": n, "estimated_variable_cost_usd": None,
            "max_budget_cap_usd": max(0, cap) / 1_000_000, "available_credits": 0 if held else auth.org.credit_balance,
            "mode": mode, "expected_wait_minutes": wait, "blocking_reason": reason}


@router.post("/api/runs")
async def create_run(
    body: CreateRunRequest,
    auth: AuthContext = Depends(require_capability("run.manage")),
    idempotency_key: str | None = Header(default=None, min_length=1, max_length=128, alias="Idempotency-Key"),
) -> dict[str, Any]:
    async with get_tenant_session(auth.org.id) as db:
        if auth.grant:
            if (body.environment_id != auth.grant.environment or body.agent_count != auth.grant.seats
                    or body.focus_areas or body.baseline_run_id or body.coordination != "legacy"
                    or body.concurrency != 2):
                raise HTTPException(403, "Run outside token scope.")
            idempotency_key = auth.grant.request_key
        run = await admit_funded_run(
            db, org_id=auth.org.id, environment_id=body.environment_id, agent_count=body.agent_count,
            concurrency=body.concurrency, request_key=idempotency_key, focus_areas=list(body.focus_areas),
            baseline_run_id=body.baseline_run_id, coordination=body.coordination, observe_only=bool(auth.grant),
        )
    return {"id": str(run.id), "status": run.status, "mode": run.mode, "credits_reserved": run.credits_reserved}


@router.get("/api/runs")
async def list_runs(
    project_id: uuid.UUID | None = None,
    before: uuid.UUID | None = None,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = TENANT_DB,
) -> list[dict[str, Any]]:
    stmt = select(Run).order_by(Run.created_at.desc(), Run.id.desc()).limit(50)
    if project_id:
        stmt = stmt.where(Run.project_id == project_id)
    if before:
        anchor = await db.get(Run, before)
        if anchor is None or anchor.org_id != auth.org.id or (project_id and anchor.project_id != project_id):
            raise HTTPException(404, "Run cursor unavailable.")
        stmt = stmt.where(tuple_(Run.created_at, Run.id) < tuple_(anchor.created_at, anchor.id))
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
            "summary": summary_v2(r.summary_json),
            "created_at": r.created_at.isoformat(),
            "completed_at": r.completed_at.isoformat() if r.completed_at else None,
        }
        for r in rows
    ]


@router.get("/api/runs/{run_id}")
async def get_run_detail(
    run_id: uuid.UUID,
    findings_limit: int = Query(200, ge=0, le=500),
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    """The run with its most important findings. `findings_total` tells whether the findings endpoint has more."""
    return await _run_detail(run_id, auth.org.id, db, findings_limit)


@router.post("/api/runs/{run_id}/cancel")
async def cancel_run(
    run_id: uuid.UUID,
    auth: AuthContext = Depends(require_capability("run.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, bool]:
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    proxy = await get_global_egress_proxy()
    proxy.abort_run(str(run_id))
    await get_job_queue().request_run_cancellation(run_id, org_id=auth.org.id)
    return {"cancel_requested": True}


@router.get("/api/runs/{run_id}/events")
async def stream_run_events(
    run_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = TENANT_DB,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    after = progress.cursor(last_event_id)
    progress.reserve_stream(auth.user.id)
    await db.commit()
    return StreamingResponse(
        progress.stream(auth.org.id, run_id, auth.session_id, auth.user.id, after),
        media_type="text/event-stream", headers={"X-Accel-Buffering": "no"},
    )


@router.get("/api/runs/{run_id}/agents/{session_id}")
async def get_agent_session_detail(
    run_id: uuid.UUID,
    session_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = TENANT_DB,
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
        "interview_available": await db.scalar(select(Run.status).where(Run.id == run_id)) == "completed",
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


@router.post("/api/runs/{run_id}/agents/{session_id}/interview", status_code=202)
async def interview_run_persona(
    run_id: uuid.UUID,
    session_id: uuid.UUID,
    body: InterviewRequest,
    auth: AuthContext = Depends(require_capability("persona.interview")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    """Queue one question. Each finished run includes a fixed number of them."""
    run = await db.scalar(select(Run).where(Run.id == run_id, Run.org_id == auth.org.id).with_for_update())
    session = await db.scalar(select(AgentSession.id).where(AgentSession.id == session_id, AgentSession.run_id == run_id))
    if run is None or session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if run.status != "completed":
        raise HTTPException(status_code=409, detail="Interviews open when the run has finished.")
    used = await db.scalar(text("SELECT count(*) FROM public.persona_interviews WHERE run_id = :run AND status <> 'failed'"),
                           {"run": run_id})
    if used >= INTERVIEW_QUESTIONS:
        raise HTTPException(status_code=402, detail=f"This run's {INTERVIEW_QUESTIONS} included questions have been used.")
    identity = uuid.uuid4()
    await db.execute(text("""INSERT INTO public.persona_interviews(id, org_id, run_id, session_id, question)
        VALUES (:id, :org, :run, :session, :question)"""),
        {"id": identity, "org": auth.org.id, "run": run_id, "session": session_id, "question": body.question})
    db.add(DurableJob(org_id=auth.org.id, run_id=run_id, job_type=interviews.JOB, max_attempts=1,
                      payload_json={"interview_id": str(identity)}))
    return {"id": str(identity), "status": "pending", "remaining": INTERVIEW_QUESTIONS - used - 1}


@router.get("/api/runs/{run_id}/agents/{session_id}/interview")
async def list_interview_answers(
    run_id: uuid.UUID, session_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    rows = (await db.execute(text("""SELECT id, session_id, question, status, answer_json FROM public.persona_interviews
        WHERE run_id = :run ORDER BY created_at"""), {"run": run_id})).all()
    return {"remaining": max(0, INTERVIEW_QUESTIONS - sum(row.status != "failed" for row in rows)),
            "messages": [{"id": str(row.id), "question": row.question, "status": row.status, "answer": row.answer_json}
                         for row in rows if row.session_id == session_id]}


async def _findings_of(run_id: uuid.UUID, auth: AuthContext, db: AsyncSession, only: uuid.UUID | None = None
                       ) -> tuple[dict[str, Any], Sequence[Finding], dict[uuid.UUID, dict[str, Any]]]:
    run = await db.scalar(select(Run).where(Run.id == run_id))
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    verified, _ = await manifest(run, auth.org.id)
    digests = _signed_evidence_digests(run, verified)
    query = select(Finding).where(Finding.run_id == run_id)
    rows = (await db.scalars(query if only is None else query.where(Finding.id == only))).all()
    return {"contract_version": 2, "manifest_verified": verified}, rows, {f.id: _finding_labels(f, digests) for f in rows}


@router.get("/api/runs/{run_id}/findings")
async def list_findings(
    run_id: uuid.UUID,
    limit: int = Query(40, ge=1, le=200), offset: int = Query(0, ge=0),
    severity: Literal["critical", "high", "medium", "low", "info", "unrated"] | None = None,
    engine: str | None = Query(None, max_length=64), disposition: str | None = Query(None, max_length=64),
    auth: AuthContext = Depends(get_current_auth), db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    """One page of findings, confirmed and severe first. The counts describe the whole run, whatever the filters are."""
    contract, rows, labels = await _findings_of(run_id, auth, db)
    chosen = [f for f in rows if (severity is None or labels[f.id]["severity"] == severity) and (engine is None or f.engine == engine)
              and (disposition is None or labels[f.id]["disposition"] == disposition)]
    return {**contract, "total": len(chosen), "offset": offset, "limit": limit,
            "counts": {"all": len(rows), "engine": Counter(f.engine for f in rows),
                       "disposition": Counter(row["disposition"] for row in labels.values()),
                       "severity": Counter(row["severity"] for row in labels.values())},
            "findings": [finding_row(f, labels[f.id]) for f in by_weight(chosen, labels)[offset:offset + limit]]}


@router.get("/api/runs/{run_id}/findings/{finding_id}")
async def get_finding(
    run_id: uuid.UUID, finding_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth), db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    contract, rows, labels = await _findings_of(run_id, auth, db, finding_id)
    if not rows:
        raise HTTPException(status_code=404, detail="Finding not found")
    run = await db.get(Run, run_id)
    assert run is not None
    return {**contract, "finding": finding_row(rows[0], labels[finding_id]), "picture": _picture_state(run, rows[0])}


def _picture_state(run: Run, finding: Finding) -> str:
    """Why a finding does or does not have a picture. A reader must not take a rule of ours for a gap in the evidence."""
    if run.evidence_expired_at:
        return "expired_by_retention"
    refs = finding.evidence_refs_json if isinstance(finding.evidence_refs_json, list) else []
    if any(ref.get("kind") in PICTURE_KINDS for ref in refs):
        return "stored"
    return "none" if (run.summary_json or {}).get("evidence_pictures") else "withheld_by_policy"


@router.patch("/api/runs/{run_id}/findings/{finding_id}")
async def triage_finding(
    run_id: uuid.UUID,
    finding_id: uuid.UUID,
    body: FindingUpdateRequest,
    auth: AuthContext = Depends(require_capability("finding.triage")),
    db: AsyncSession = TENANT_DB,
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
    db: AsyncSession = TENANT_DB,
) -> Response:
    art = (
        await db.execute(select(Artifact).where(Artifact.run_id == run_id, Artifact.sha256 == sha256))
    ).scalars().first()
    if not art or (get_settings().app_env == "production" and art.kind in UNVERIFIED_MEDIA_KINDS):
        raise HTTPException(status_code=404, detail="Artifact not found")
    if art.storage_key != f"{auth.org.id}/{run_id}/{art.sha256}":
        raise HTTPException(status_code=404, detail="Artifact not found")
    store = evidence_store()
    run = await db.get(Run, run_id)
    manifest = run.manifest_json if run else None
    if (run is None or not manifest or not run.manifest_signature or manifest.get("org_id") != str(auth.org.id)
            or manifest.get("run_id") != str(run_id) or not verify_run_manifest(manifest, run.manifest_signature)[0]
            or not any(item.get("storage_key") == art.storage_key and item.get("sha256") == sha256
                       and item.get("kind") == art.kind for item in manifest.get("artifacts", []))):
        raise HTTPException(status_code=404, detail="Artifact has no signed membership.")
    try:
        data = await asyncio.to_thread(store.read_bytes, art.storage_key)
    except FileNotFoundError as exc:
        ARTIFACT_ERRORS.labels("missing").inc()
        raise HTTPException(status_code=404, detail="Artifact unavailable.") from exc
    except OSError as exc:
        ARTIFACT_ERRORS.labels("storage").inc()
        raise HTTPException(status_code=503, detail="Evidence storage is unavailable. Try again shortly.") from exc
    if hashlib.sha256(data).hexdigest() != art.sha256:
        ARTIFACT_ERRORS.labels("mismatch").inc()
        raise HTTPException(status_code=404, detail="Artifact is unavailable.")
    return Response(content=data, media_type=art.content_type, headers={
        "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'none'",
        "Cache-Control": "private, no-store",
        "Content-Disposition": "inline" if art.content_type in {"image/png", "image/jpeg"} else "attachment",
    })


@router.get("/api/runs/{run_id}/export/{fmt}")
async def export_run_report(
    run_id: uuid.UUID,
    fmt: Literal["json", "csv", "sarif", "junit", "playwright", "k6", "html", "pdf"],
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = TENANT_DB,
) -> Response:
    if fmt == "pdf":
        return await _pdf_response(run_id, auth.org.id, db)
    detail = await _run_detail(run_id, auth.org.id, db, None)  # An export is never cut short.
    if detail["evidence_expired_at"]:
        raise HTTPException(status_code=410, detail="The evidence of this run has expired under the workspace's retention setting.")
    if detail["status"] in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="The run has not finished.")
    env = (await db.execute(select(Environment).where(Environment.id == uuid.UUID(detail["environment_id"])))).scalar_one()
    entry_url = env.base_url
    findings, problem = detail["findings"], export_problem(detail)

    if fmt == "json":
        steps = defaultdict(list)
        for st in await db.scalars(select(AgentStep).where(AgentStep.run_id == run_id).order_by(AgentStep.session_id, AgentStep.step_index)):
            payload, control = st.action_payload_json or {}, st.locator_bundle_json or {}
            steps[str(st.session_id)].append({"url": st.url, "action": st.action_type, "key": payload.get("key"), "outcome": payload.get("observed_outcome"),
                                              "target": " ".join(filter(None, (control.get("role"), control.get("name")))) or None})
        for session in detail["sessions"]:
            session["steps"] = steps[session["id"]]
        return Response(content=json.dumps(detail, indent=2), media_type="application/json")
    if fmt == "csv":
        return PlainTextResponse(generate_csv_export(findings), media_type="text/csv")  # Each row names its disposition.
    if fmt == "sarif":
        return Response(content=json.dumps(generate_sarif_report(str(run_id), entry_url, findings, problem), indent=2), media_type="application/sarif+json")
    if fmt == "junit":
        return Response(content=generate_junit_xml(str(run_id), findings, problem), media_type="application/xml")
    if fmt == "playwright":
        return PlainTextResponse(generate_playwright_spec(findings, problem), media_type="text/typescript")
    if fmt == "k6":
        lts = detail.get("load_tests") or []
        script = next((row["k6_script_text"] for row in lts if row["k6_script_text"]), None) or "// No load test was run."
        return PlainTextResponse(script, media_type="application/javascript")

    html_doc = await report_document(detail, auth.org.id)
    return Response(content=html_doc, media_type="text/html", headers={
        "Content-Disposition": f'attachment; filename="report-{run_id}.html"',
        "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'none'",
    })


async def _pdf_response(run_id: uuid.UUID, org_id: uuid.UUID, db: AsyncSession) -> Response:
    row = (await db.execute(text("""SELECT status, sha256, statement_json, signature FROM public.report_exports
        WHERE run_id = :run AND format = 'pdf'"""), {"run": run_id})).one_or_none()
    if row is None or row.status != "ready":
        raise HTTPException(status_code=409, detail="Request the PDF first. The report page shows when it is ready."
                            if row is None or row.status == "failed" else "The PDF is being prepared.")
    statement = row.statement_json
    if (statement.get("sha256") != row.sha256 or statement.get("run_id") != str(run_id) or statement.get("org_id") != str(org_id)
            or not verify_run_manifest(statement, row.signature)[0]):
        raise HTTPException(status_code=404, detail="The PDF does not match its signature. Request a new one.")
    try:
        data = await asyncio.to_thread(evidence_store().read_bytes, f"{org_id}/{run_id}/{row.sha256}")
    except FileNotFoundError as exc:
        ARTIFACT_ERRORS.labels("missing").inc()
        raise HTTPException(status_code=404, detail="The PDF is no longer stored. Request a new one.") from exc
    except OSError as exc:
        ARTIFACT_ERRORS.labels("storage").inc()
        raise HTTPException(status_code=503, detail="Evidence storage is unavailable. Try again shortly.") from exc
    if hashlib.sha256(data).hexdigest() != row.sha256:
        ARTIFACT_ERRORS.labels("mismatch").inc()
        raise HTTPException(status_code=404, detail="The PDF does not match its signature. Request a new one.")
    return Response(content=data, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="report-{run_id}.pdf"', "Cache-Control": "private, no-store"})


@router.get("/api/runs/{run_id}/exports")
async def list_exports(
    run_id: uuid.UUID, auth: AuthContext = Depends(get_current_auth), db: AsyncSession = TENANT_DB,
) -> list[dict[str, Any]]:
    """What can be downloaded now, and why something cannot."""
    run = await db.get(Run, run_id)
    if run is None or run.org_id != auth.org.id:
        raise HTTPException(status_code=404, detail="Run not found")
    blocked = ("The evidence of this run has expired." if run.evidence_expired_at
               else "The run has not finished." if run.status in {"queued", "running"} else None)
    script = await db.scalar(select(LoadTest.id).where(LoadTest.run_id == run_id, LoadTest.k6_script_text != "").limit(1))
    pdf = (await db.execute(text("SELECT status, completed_at FROM public.report_exports WHERE run_id = :run"),
                            {"run": run_id})).one_or_none()
    rows = [{"format": fmt, "status": "unavailable" if blocked else "ready", "reason": blocked}
            for fmt in ("html", "json", "csv", "sarif", "junit", "playwright")]
    rows.append({"format": "k6", "status": "unavailable" if blocked or not script else "ready",
                 "reason": blocked or (None if script else "No load test was run.")})
    status = "unavailable" if blocked else "on_request" if pdf is None else {"pending": "queued"}.get(str(pdf.status), str(pdf.status))
    rows.insert(1, {"format": "pdf", "status": status, "reason": blocked or {
        "queued": "A worker is preparing the document.", "failed": "The document could not be made. You can try again.",
        "on_request": "Made when you ask for it."}.get(status),
        "completed_at": pdf.completed_at.isoformat() if pdf and pdf.completed_at else None})
    return rows


@router.post("/api/runs/{run_id}/exports/pdf", status_code=202)
async def request_pdf(
    run_id: uuid.UUID, auth: AuthContext = Depends(require_capability("report.export")), db: AsyncSession = TENANT_DB,
) -> dict[str, str]:
    run = await db.get(Run, run_id)
    if run is not None and (run.evidence_expired_at or run.status in {"queued", "running"}):
        raise HTTPException(status_code=409, detail="A PDF needs a finished run whose evidence is still kept.")
    result = await db.scalar(text("SELECT public.cl_request_export(:run)"), {"run": run_id})
    if result == "missing":
        raise HTTPException(status_code=404, detail="Run not found")
    if result == "queued":
        db.add(DurableJob(org_id=auth.org.id, run_id=run_id, job_type=customer_jobs.PDF_JOB, max_attempts=2,
                          payload_json={"run_id": str(run_id)}))
    return {"format": "pdf", "status": "queued"}


@router.post("/api/runs/{run_id}/load", status_code=202)
async def request_load_test(
    run_id: uuid.UUID,
    body: RunLoadRequest,
    auth: AuthContext = Depends(require_capability("load.dispatch")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    """Queue one authorized load test. The worker checks the permission again when it starts."""
    run = await db.scalar(select(Run).where(Run.id == run_id, Run.org_id == auth.org.id).with_for_update())
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    if run.status in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="A load test needs a finished run, whose pages it reads.")
    env = (await db.execute(select(Environment).where(Environment.id == run.environment_id))).scalar_one()
    if not env.is_sandbox_attested or not await has_current_authority(db, env):
        raise HTTPException(status_code=403, detail="Load tests require a verified domain and a confirmed non-production environment.")
    grant = await db.scalar(select(LoadAuthorization).where(
        LoadAuthorization.id == body.authorization_id, LoadAuthorization.environment_id == env.id))
    if not grant:
        raise HTTPException(status_code=403, detail="Missing load authorization.")
    try:
        validate_load_dispatch(env, grant, org_id=auth.org.id, vus=body.target_vus, duration_seconds=body.duration_seconds)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if body.custom_k6_script is not None:
        raise HTTPException(status_code=422, detail="Load tests use server-generated workloads from recorded evidence.")
    if await db.scalar(select(LoadTest.id).where(LoadTest.run_id == run_id, LoadTest.status.in_(("queued", "running"))).limit(1)):
        raise HTTPException(status_code=409, detail="A load test is already active for this run.")
    test = LoadTest(org_id=auth.org.id, run_id=run_id, authorization_id=grant.id, profile="recorded", target_vus=body.target_vus,
                    duration_seconds=body.duration_seconds, status="queued", k6_script_text="", metrics_json={})
    db.add(test)
    await db.flush()
    # One attempt. Traffic that was interrupted is never repeated without a new decision.
    db.add(DurableJob(org_id=auth.org.id, run_id=run_id, job_type=customer_jobs.LOAD_JOB, max_attempts=1,
                      payload_json={"load_test_id": str(test.id)}))
    return {"id": str(test.id), "status": "queued"}


@router.post("/api/runs/{run_id}/load/abort")
async def emergency_abort_load(
    run_id: uuid.UUID,
    auth: AuthContext = Depends(require_capability("load.dispatch")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, bool]:
    owned = await db.scalar(select(Run.id).where(Run.id == run_id, Run.org_id == auth.org.id))
    if owned is None:
        raise HTTPException(status_code=404, detail="Run not found")
    # The worker reads this twice a second, wherever it runs.
    stopped = await db.execute(update(LoadTest).where(
        LoadTest.run_id == run_id, LoadTest.status.in_(("queued", "running"))).values(abort_requested=True).returning(LoadTest.id))
    return {"aborted": stopped.first() is not None}


@router.post("/api/runs/{run_id}/human-companion")
async def create_human_companion_task(
    run_id: uuid.UUID,
    body: CompanionCreateRequest,
    auth: AuthContext = Depends(require_capability("companion.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, str]:
    owned = await db.scalar(select(Run.id).where(Run.id == run_id, Run.org_id == auth.org.id))
    if owned is None:
        raise HTTPException(status_code=404, detail="Run not found")
    token = secrets.token_urlsafe(24)
    expires_at = datetime.now(UTC) + timedelta(days=body.expires_in_days)
    task = HumanCompanionTask(
        org_id=auth.org.id,
        run_id=run_id,
        share_token=token,
        task_title=body.task_title,
        task_instructions=body.task_instructions,
        expires_at=expires_at,
    )
    db.add(task)
    await db.flush()
    return {"id": str(task.id), "share_token": token, "share_url": f"{get_settings().app_base_url}/companion/{token}",
            "expires_at": expires_at.isoformat()}


@router.get("/api/runs/{run_id}/human-companion")
async def list_human_companion_tasks(
    run_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = TENANT_DB,
) -> list[dict[str, Any]]:
    """What volunteers reported. This is human testimony and stays separate from measured findings."""
    tasks = (await db.scalars(select(HumanCompanionTask).where(
        HumanCompanionTask.run_id == run_id, HumanCompanionTask.org_id == auth.org.id,
    ).order_by(HumanCompanionTask.created_at.desc()).limit(50))).all()
    rows = (await db.execute(text("""SELECT task_id, payload, created_at FROM public.companion_submissions
        WHERE task_id = ANY(:tasks) ORDER BY created_at"""), {"tasks": [task.id for task in tasks]})).all()
    now = datetime.now(UTC)
    return [{
        "id": str(task.id), "task_title": task.task_title, "task_instructions": task.task_instructions,
        "expires_at": task.expires_at.isoformat() if task.expires_at else None,
        "open": task.revoked_at is None and task.expires_at is not None and task.expires_at > now,
        "submissions": [{**payload, "submitted_at": created.isoformat()} for owner, payload, created in rows if owner == task.id],
    } for task in tasks]


@router.delete("/api/runs/{run_id}/human-companion/{task_id}")
async def revoke_human_companion_task(
    run_id: uuid.UUID, task_id: uuid.UUID, auth: AuthContext = Depends(require_capability("companion.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, bool]:
    task = await db.get(HumanCompanionTask, task_id, with_for_update=True)
    if not task or task.org_id != auth.org.id or task.run_id != run_id:
        raise HTTPException(status_code=404, detail="Companion task not found")
    task.revoked_at = task.revoked_at or datetime.now(UTC)
    return {"revoked": True}


# The link itself is the permission: it opens one task, expires, can be revoked and accepts bounded rows only.
@router.get("/api/public/evidence-key")
async def evidence_key(key_id: Annotated[str | None, Query(max_length=32)] = None) -> dict[str, str]:
    """Publish the key that signs run manifests, so that a report can be checked without trusting this service."""
    try:
        chosen, public = manifest_public_key(key_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unknown signing key.") from None
    return {"key_id": chosen, "algorithm": "Ed25519", "public_key_hex": public,
            "message": "envelope prefix (empty for the legacy key), then the manifest as JSON with sorted keys and no spaces"}


@router.get("/api/public/companion/{share_token}")
async def get_human_companion_task(share_token: str, db: AsyncSession = PUBLIC_DB) -> dict[str, Any]:
    row = (await db.execute(text("SELECT * FROM public.cl_companion(:token)"), {"token": share_token[:96]})).mappings().one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Companion task not found")
    return {"task_title": row["title"], "task_instructions": row["instructions"], "submissions_count": row["submissions"]}


@router.post("/api/public/companion/{share_token}/submit")
async def submit_human_companion_task(
    share_token: str, body: CompanionSubmitRequest, request: Request, db: AsyncSession = PUBLIC_DB,
) -> dict[str, Any]:
    # A keyed daily digest limits one source without storing its address.
    source = f"{datetime.now(UTC):%Y-%m-%d}:{request.client.host if request.client else ''}"
    digest = hmac.new(get_settings().session_secret.encode(), source.encode(), hashlib.sha256).hexdigest()
    result = await db.scalar(text("SELECT public.cl_companion_submit(:token, :source, CAST(:payload AS jsonb))"), {
        "token": share_token[:96], "source": digest, "payload": body.model_dump_json()})
    if result in {"full", "throttled"}:
        raise HTTPException(status_code=429, detail="This companion task is not accepting more submissions now.")
    if result != "recorded":
        raise HTTPException(status_code=404, detail="Companion task not found")
    return {"recorded": True}
