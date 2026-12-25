"""Founder Admin Console routes: users, LLM spend vs credit revenue margin, failed jobs & kill switch."""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.auth.service import AuthContext, require_admin
from backend.app.billing.economics import recent_costs
from backend.app.billing.ledger import grant_credits, reconcile_whop_payment_receipt
from backend.app.billing.whop import WhopBillingProvider
from backend.app.config import get_settings
from backend.app.db.models import (
    AuditLog,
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
                            "payment_id": r.payment_id, "workspace": r.org_id,
                            "webhook_id": r.webhook_id, "note": r.error_detail,
                            "amount_cents": r.amount_cents, "currency": r.currency} for r in rows[:50]],
                "next_offset": offset + 50 if len(rows) > 50 else None}


class ReceiptRequest(BaseModel):
    payment_id: str = Field(pattern=r"^pay_[A-Za-z0-9]{1,120}$")


class CloseEventRequest(BaseModel):
    webhook_id: str = Field(min_length=1, max_length=160)
    reason: str = Field(min_length=8, max_length=500)


class AdjustmentRequest(BaseModel):
    org_id: uuid.UUID
    delta: int = Field(ge=-100_000, le=100_000)
    reason: str = Field(min_length=8, max_length=500)
    reference: str = Field(min_length=3, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")


def _audit(admin: AuthContext, org_id: uuid.UUID, action: str, target: str, details: dict[str, Any]) -> AuditLog:
    return AuditLog(org_id=org_id, user_id=admin.user.id, action=action, resource_type="billing", resource_id=target,
                    details_json=details)


@router.post("/billing/reconcile")
async def reconcile_payment(body: ReceiptRequest, admin: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    """Read one payment from the provider and apply what the provider says. The operator supplies only its identity."""
    receipt = await WhopBillingProvider().retrieve_payment(body.payment_id)
    async with get_service_session("billing") as db:
        try:
            result = await reconcile_whop_payment_receipt(db, receipt=receipt)
        except (ValueError, KeyError) as exc:
            raise HTTPException(409, "The provider does not report a settled payment or refund.") from exc
        db.add(_audit(admin, admin.org.id, "admin.billing.reconcile", body.payment_id, {"status": result["status"]}))
    return result


@router.post("/billing/close-event")
async def close_pending_event(body: CloseEventRequest, admin: AuthContext = Depends(require_admin)) -> dict[str, bool]:
    """Record that a person has dealt with a pending event. This never moves credits."""
    async with get_service_session("billing") as db:
        event = await db.get(BillingWebhookEvent, body.webhook_id, with_for_update=True)
        if event is None or event.status != "pending_reconciliation":
            raise HTTPException(404, "No pending event has this identity.")
        event.status, event.error_detail = "closed_by_operator", body.reason
        db.add(_audit(admin, event.org_id or admin.org.id, "admin.billing.close_event", body.webhook_id, {"reason": body.reason}))
    return {"closed": True}


@router.get("/credits/adjustments")
async def list_adjustments(_admin: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    async with get_service_session("billing") as db:
        rows = await db.execute(text("""SELECT id, org_id, delta, reason, reference, status, requested_by, created_at
            FROM public.credit_adjustments ORDER BY status <> 'pending', created_at DESC LIMIT 100"""))
        return {"adjustments": [dict(row) for row in rows.mappings()], "solo_limit": get_settings().admin_adjustment_solo_limit}


@router.post("/credits/adjustments")
async def request_adjustment(body: AdjustmentRequest, admin: AuthContext = Depends(require_admin)) -> dict[str, Any]:
    if body.delta == 0:
        raise HTTPException(422, "The adjustment must change the balance.")
    async with get_service_session("billing") as db:
        if not await db.scalar(select(Organization.id).where(Organization.id == body.org_id).with_for_update()):
            raise HTTPException(404, "Workspace not found.")
        facts = {"org": body.org_id, "delta": body.delta, "reason": body.reason, "ref": body.reference, "by": admin.user.id}
        created = await db.scalar(text("""INSERT INTO public.credit_adjustments(org_id, delta, reason, reference, requested_by)
            VALUES (:org, :delta, :reason, :ref, :by) ON CONFLICT (reference) DO NOTHING RETURNING id"""), facts)
        if created is None:
            row = (await db.execute(text("SELECT id, org_id, delta, status FROM public.credit_adjustments WHERE reference = :ref"),
                                    facts)).one()
            if (row.org_id, row.delta) != (body.org_id, body.delta):
                raise HTTPException(409, "This reference belongs to a different adjustment.")
            return {"id": str(row.id), "status": row.status, "duplicate": True}
        db.add(_audit(admin, body.org_id, "admin.credits.requested", str(created), {"delta": body.delta, "reference": body.reference}))
        if abs(body.delta) <= get_settings().admin_adjustment_solo_limit:
            await _apply_adjustment(db, admin, created)
            return {"id": str(created), "status": "applied", "duplicate": False}
    return {"id": str(created), "status": "pending", "duplicate": False}


@router.post("/credits/adjustments/{adjustment_id}/{decision}")
async def decide_adjustment(
    adjustment_id: uuid.UUID, decision: Literal["approve", "reject"], admin: AuthContext = Depends(require_admin),
) -> dict[str, str]:
    async with get_service_session("billing") as db:
        row = (await db.execute(text("SELECT org_id, status, requested_by FROM public.credit_adjustments WHERE id = :id FOR UPDATE"),
                                {"id": adjustment_id})).one_or_none()
        if row is None or row.status != "pending":
            raise HTTPException(404, "No pending adjustment has this identity.")
        if decision == "reject":
            await db.execute(text("""UPDATE public.credit_adjustments SET status = 'rejected', decided_by = :by,
                decided_at = CURRENT_TIMESTAMP WHERE id = :id"""), {"by": admin.user.id, "id": adjustment_id})
            db.add(_audit(admin, row.org_id, "admin.credits.rejected", str(adjustment_id), {}))
            return {"status": "rejected"}
        if row.requested_by == admin.user.id:
            raise HTTPException(403, "A second administrator must approve an adjustment of this size.")
        await _apply_adjustment(db, admin, adjustment_id)
    return {"status": "applied"}


async def _apply_adjustment(db: AsyncSession, admin: AuthContext, identity: uuid.UUID) -> None:
    row = (await db.execute(text("""UPDATE public.credit_adjustments SET status = 'applied', decided_by = :by,
        decided_at = CURRENT_TIMESTAMP WHERE id = :id AND status = 'pending' RETURNING org_id, delta, reason"""),
        {"by": admin.user.id, "id": identity})).one()
    await grant_credits(db, org_id=row.org_id, delta=row.delta, entry_type="admin_adjustment",
                        reference_id=f"adjustment:{identity}", description=row.reason)
    db.add(_audit(admin, row.org_id, "admin.credits.applied", str(identity), {"delta": row.delta}))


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
        economics = await recent_costs(db, list(recent_runs))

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
