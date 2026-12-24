"""Founder Admin Console routes: users, LLM spend vs credit revenue margin, failed jobs & kill switch."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select, text

from backend.app.auth.service import AuthContext, require_admin
from backend.app.billing.economics import recent_costs
from backend.app.config import get_settings
from backend.app.db.models import (
    BillingWebhookEvent,
    DurableJob,
    LLMSpendLedger,
    Organization,
    Run,
    Subscription,
    User,
)
from backend.app.db.session import get_service_session, get_tenant_session
from backend.app.orchestrator.queue import get_job_queue
from backend.app.security.egress_proxy import get_global_egress_proxy

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/billing/pending")
async def pending_events(_admin: AuthContext = Depends(require_admin), offset: int = 0) -> dict[str, Any]:
    if not 0 <= offset <= 1_000_000:
        raise HTTPException(422, "Invalid page offset")
    async with get_service_session("platform") as db:
        rows = list(await db.scalars(select(BillingWebhookEvent).where(
            BillingWebhookEvent.status == "pending_reconciliation"
        ).order_by(BillingWebhookEvent.received_at, BillingWebhookEvent.webhook_id).offset(offset).limit(51)))
        return {"events": [{"type": r.event_type, "received": r.received_at.isoformat(),
                            "payment_id": r.payment_id, "workspace": r.org_id} for r in rows[:50]],
                "next_offset": offset + 50 if len(rows) > 50 else None}


@router.get("/alerts")
async def operational_alerts(_admin: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    """Open conditions first, then the most recent resolved ones."""
    async with get_service_session("platform") as db:
        rows = (await db.execute(text("""
            SELECT code, scope, detail, first_seen_at, last_seen_at, resolved_at FROM public.operational_alerts
            ORDER BY resolved_at IS NOT NULL, last_seen_at DESC LIMIT 100"""))).mappings().all()
        closures = (await db.execute(text("""
            SELECT org_id, state, attempts, last_error, created_at, purge_after FROM public.workspace_closures
            WHERE state <> 'purged' ORDER BY created_at DESC LIMIT 100"""))).mappings().all()
    return {"alerts": [dict(row) for row in rows], "closures": [dict(row) for row in closures]}


@router.get("/overview")
async def admin_overview(_admin: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    settings = get_settings()
    async with get_service_session("platform") as db:
        users_count = (await db.execute(select(func.count(User.id)))).scalar() or 0
        orgs_count = (await db.execute(select(func.count(Organization.id)))).scalar() or 0
        active_subs = (
            await db.execute(select(func.count(Subscription.id)).where(Subscription.status == "active"))
        ).scalar() or 0
        runs_total = (await db.execute(select(func.count(Run.id)))).scalar() or 0
        runs_running = (
            await db.execute(select(func.count(Run.id)).where(Run.status.in_(["queued", "running"])))
        ).scalar() or 0

        total_llm_spend = float(
            (await db.execute(select(func.coalesce(func.sum(LLMSpendLedger.cost_usd), 0)))).scalar() or 0.0
        )
        spend_by_bucket_rows = (
            await db.execute(
                select(LLMSpendLedger.bucket, func.sum(LLMSpendLedger.cost_usd), func.count(LLMSpendLedger.id))
                .group_by(LLMSpendLedger.bucket)
            )
        ).all()
        failed_jobs = (
            await db.execute(
                select(DurableJob).where(DurableJob.status == "failed").order_by(DurableJob.created_at.desc()).limit(25)
            )
        ).scalars().all()
        recent_runs = (
            await db.execute(select(Run).order_by(Run.created_at.desc()).limit(25))
        ).scalars().all()
        economics = await recent_costs(db, recent_runs)

    return {
        "metrics": {
            "users_count": users_count,
            "orgs_count": orgs_count,
            "active_subscriptions": active_subs,
            "runs_total": runs_total,
            "runs_active": runs_running,
            "total_llm_spend_usd": round(total_llm_spend, 4),
            "experiment_budget_cap_usd": settings.max_experiment_budget_usd,
        },
        "spend_by_bucket": [
            {"bucket": row[0], "cost_usd": round(float(row[1] or 0), 5), "calls": int(row[2])}
            for row in spend_by_bucket_rows
        ],
        "failed_jobs": [
            {
                "id": str(j.id),
                "job_type": j.job_type,
                "run_id": str(j.run_id) if j.run_id else None,
                "attempts": j.attempts,
                "last_error": j.last_error,
                "created_at": j.created_at.isoformat(),
            }
            for j in failed_jobs
        ],
        "recent_runs": [
            {
                "id": str(r.id),
                "status": r.status,
                "mode": r.mode,
                "agent_count": r.agent_count,
                "actual_cost_usd": float(r.actual_cost_usd),
                "attempt_economics": economics.get(r.id),
                "created_at": r.created_at.isoformat(),
            }
            for r in recent_runs
        ],
    }


@router.post("/jobs/{job_id}/retry")
async def admin_retry_job(
    job_id: uuid.UUID, _admin: AuthContext = Depends(require_admin)
) -> dict[str, bool]:
    async with get_service_session("platform") as db:
        owner = await db.scalar(select(DurableJob.org_id).where(DurableJob.id == job_id))
    if owner is None:
        raise HTTPException(status_code=404, detail="Job not found")
    async with get_tenant_session(owner) as db:
        job = await db.get(DurableJob, job_id, with_for_update=True)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if job.status != "failed":
            raise HTTPException(status_code=409, detail="Only a failed job can be retried.")
        if job.job_type == "execute_run":
            raise HTTPException(status_code=409, detail="Submit a new funded run for another execution.")
        job.status = "pending"
        job.attempts = 0
        job.last_error = None
        job.locked_by = None
        job.lease_expires_at = None
    return {"requeued": True}


@router.post("/runs/{run_id}/emergency-kill")
async def admin_emergency_kill(
    run_id: uuid.UUID, _admin: AuthContext = Depends(require_admin)
) -> dict[str, bool]:
    async with get_service_session("platform") as db:
        owner = await db.scalar(select(Run.org_id).where(Run.id == run_id))
    result = await get_job_queue().request_run_cancellation(run_id, org_id=owner) if owner else "missing"
    if result == "missing":
        raise HTTPException(status_code=404, detail="Run not found")
    if result == "terminal":
        raise HTTPException(status_code=409, detail="Run already terminal")
    proxy = await get_global_egress_proxy()
    proxy.abort_run(str(run_id))
    return {"cancel_requested": True, "killed": result == "cancelled"}
