"""Resolve access independently of spendable credits and cached workspace labels."""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.config import get_settings
from backend.app.db.models import CreditLedgerEntry, Subscription


@dataclass(frozen=True)
class Access:
    plan_slug: str
    max_agents: int
    schedules: bool

    def reason(self, count: int, *, scheduled: bool = False) -> str | None:
        if scheduled and not self.schedules:
            return "The current subscription does not authorize scheduled runs."
        if count > self.max_agents:
            return f"The current plan permits up to {self.max_agents} personas per run."
        return None


async def resolve_access(db: AsyncSession, org_id: UUID, *, now: datetime | None = None) -> Access:
    settings = get_settings()
    plans = settings.billing_plans
    instant = now or datetime.now(UTC)
    grace = timedelta(days=settings.billing_grace_days)
    subscriptions = await db.scalars(select(Subscription).where(
        Subscription.org_id == org_id, Subscription.provider == "whop",
        Subscription.status.in_(("active", "past_due")),
    ).order_by(Subscription.current_period_start.desc().nullslast(), Subscription.id))
    for sub in subscriptions:
        plan = plans.get(sub.plan_slug, {})
        if (not plan.get("whop_plan_id") or sub.external_plan_id != plan["whop_plan_id"]
                or plan.get("billing_period") in {None, "free", "one_time"}
                or not sub.current_period_start or sub.current_period_start > instant
                or not sub.current_period_end
                or sub.current_period_end + (grace if sub.status == "past_due" else timedelta()) <= instant):
            continue
        limit = plan.get("max_agents")
        if type(limit) is int and 1 <= limit <= 20:
            return Access(sub.plan_slug, limit, plan.get("allow_schedules") is True)
    # Credits stay usable without a subscription. The size of a run follows what was paid for: a credit pack that was not
    # refunded in full gives the limit that it was sold with, and otherwise the base plan counts.
    limit = plans["instant_audit"]["max_agents"]
    undone = select(CreditLedgerEntry.reference_id).where(
        CreditLedgerEntry.org_id == org_id, CreditLedgerEntry.entry_type == "revoke_refund_dispute")
    pack = select(CreditLedgerEntry.id).where(
        CreditLedgerEntry.org_id == org_id, CreditLedgerEntry.entry_type == "grant_topup",
        func.replace(CreditLedgerEntry.reference_id, "whop_pay:", "whop_rev:").not_in(undone))
    if await db.scalar(pack.limit(1)):
        limit = max((plan.get("max_agents", 0) for plan in plans.values() if plan.get("billing_period") == "one_time"), default=limit)
    return Access("instant_audit", limit if type(limit) is int and 1 <= limit <= 20 else 0, False)


async def dispute_hold(db: AsyncSession, org_id: UUID) -> bool:
    return bool(await db.scalar(text("""
        SELECT EXISTS(SELECT 1 FROM public.billing_dispute_holds WHERE org_id=:org AND status='open')
    """), {"org": org_id}))


async def require_access(db: AsyncSession, org_id: UUID, count: int, *, scheduled: bool = False) -> None:
    if await dispute_hold(db, org_id):
        raise HTTPException(402, "New work is paused during payment dispute review.")
    settings = get_settings()
    if settings.app_env == "production":
        reason = (await resolve_access(db, org_id)).reason(count, scheduled=scheduled)
        if reason:
            raise HTTPException(status_code=403, detail=reason)
