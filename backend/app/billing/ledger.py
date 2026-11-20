"""Atomic double-entry credit ledger & idempotent Whop webhook event processor."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.billing.provider import VerifiedWebhookEvent
from backend.app.config import get_settings
from backend.app.db.models import (
    AuditLog,
    BillingWebhookEvent,
    CreditLedgerEntry,
    Organization,
    Subscription,
    WhopAccountLink,
)


class InsufficientCreditsError(HTTPException):
    def __init__(self, needed: int, available: int) -> None:
        super().__init__(
            status_code=402,
            detail=f"Insufficient credits: run requires {needed} credit(s), workspace has {available}.",
        )


async def grant_credits(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    delta: int,
    entry_type: str,
    reference_id: str,
    description: str,
) -> int:
    """Atomically credit or debit an organization using SELECT FOR UPDATE row lock."""
    res = await db.execute(select(Organization).where(Organization.id == org_id).with_for_update())
    org = res.scalar_one()
    new_balance = max(0, org.credit_balance + delta)
    org.credit_balance = new_balance
    db.add(
        CreditLedgerEntry(
            org_id=org_id,
            entry_type=entry_type,
            delta=delta,
            balance_after=new_balance,
            reference_id=reference_id,
            description=description,
        )
    )
    return new_balance


async def reserve_credits_for_run(
    db: AsyncSession, *, org_id: uuid.UUID, run_id: uuid.UUID, credits_needed: int
) -> int:
    """Atomically reserve estimated credits prior to queuing a run."""
    if credits_needed <= 0:
        return 0
    res = await db.execute(select(Organization).where(Organization.id == org_id).with_for_update())
    org = res.scalar_one()
    if org.credit_balance < credits_needed:
        raise InsufficientCreditsError(credits_needed, org.credit_balance)
    org.credit_balance -= credits_needed
    org.reserved_credits += credits_needed
    db.add(
        CreditLedgerEntry(
            org_id=org_id,
            run_id=run_id,
            entry_type="reserve_run",
            delta=-credits_needed,
            balance_after=org.credit_balance,
            reference_id=str(run_id),
            description=f"Reserved {credits_needed} credits for run {run_id}",
        )
    )
    return org.credit_balance


async def settle_run_credits(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    credits_reserved: int,
    credits_consumed: int,
) -> int:
    """Settle actual agent credits used and refund unused reserved credits."""
    consumed = max(0, min(credits_consumed, credits_reserved))
    refund = max(0, credits_reserved - consumed)
    res = await db.execute(select(Organization).where(Organization.id == org_id).with_for_update())
    org = res.scalar_one()
    org.reserved_credits = max(0, org.reserved_credits - credits_reserved)
    if refund > 0:
        org.credit_balance += refund
        db.add(
            CreditLedgerEntry(
                org_id=org_id,
                run_id=run_id,
                entry_type="refund_unused",
                delta=refund,
                balance_after=org.credit_balance,
                reference_id=str(run_id),
                description=f"Refunded {refund} unused reserved credits for run {run_id}",
            )
        )
    db.add(
        CreditLedgerEntry(
            org_id=org_id,
            run_id=run_id,
            entry_type="settle_run",
            delta=0,
            balance_after=org.credit_balance,
            reference_id=str(run_id),
            description=f"Settled {consumed} actual credits consumed for run {run_id}",
        )
    )
    return consumed


def _resolve_plan_by_whop_id(whop_plan_id: str | None, fallback_slug: str | None) -> tuple[str, dict[str, Any]]:
    plans = get_settings().billing_plans
    if fallback_slug and fallback_slug in plans:
        return fallback_slug, plans[fallback_slug]
    if whop_plan_id:
        for slug, cfg in plans.items():
            if cfg.get("whop_plan_id") == whop_plan_id:
                return slug, cfg
    return "builder", plans["builder"]


async def process_whop_webhook_idempotently(
    db: AsyncSession, *, event: VerifiedWebhookEvent, raw_body: bytes
) -> dict[str, Any]:
    """Process a cryptographically verified Whop webhook exactly once using Postgres PK idempotency."""
    payload_hash = hashlib.sha256(raw_body).hexdigest()

    stmt = (
        insert(BillingWebhookEvent)
        .values(
            webhook_id=event.webhook_id,
            provider="whop",
            event_type=event.event_type,
            payload_hash=payload_hash,
            status="processing",
        )
        .on_conflict_do_nothing(index_elements=["webhook_id"])
    )
    ins_res = await db.execute(stmt)
    if ins_res.rowcount == 0:  # type: ignore[attr-defined]
        return {"processed": False, "duplicate": True, "webhook_id": event.webhook_id}

    data = event.data
    meta = dict(data.get("metadata") or {})
    org_id: uuid.UUID | None = None
    if meta.get("crowdlens_org_id"):
        org_id = uuid.UUID(str(meta["crowdlens_org_id"]))
    elif data.get("user", {}).get("id") or data.get("user_id"):
        whop_uid = str(data.get("user", {}).get("id") or data.get("user_id"))
        link_res = await db.execute(
            select(WhopAccountLink).where(WhopAccountLink.whop_user_id == whop_uid)
        )
        link = link_res.scalar_one_or_none()
        if link:
            org_id = link.org_id
    elif data.get("membership_id"):
        sub_res = await db.execute(
            select(Subscription).where(Subscription.external_membership_id == str(data["membership_id"]))
        )
        sub = sub_res.scalar_one_or_none()
        if sub:
            org_id = sub.org_id

    evt_row = (
        await db.execute(select(BillingWebhookEvent).where(BillingWebhookEvent.webhook_id == event.webhook_id))
    ).scalar_one()
    evt_row.org_id = org_id

    if org_id is None:
        evt_row.status = "ignored_unlinked_org"
        return {"processed": True, "duplicate": False, "status": "ignored_unlinked_org"}

    plan_id = str(data.get("plan_id") or data.get("plan", {}).get("id") or "")
    plan_slug, plan_cfg = _resolve_plan_by_whop_id(plan_id, meta.get("crowdlens_plan_slug"))
    credits_qty = int(plan_cfg.get("credits", 0))
    membership_id = str(data.get("membership_id") or data.get("id") or "")
    payment_id = str(data.get("payment_id") or (data.get("id") if "payment" in event.event_type.lower() else "") or "")

    etype = event.event_type.lower()
    if etype == "payment.succeeded":
        # Grant credits strictly once per unique Whop payment_id (prevents double-grant across paired membership events)
        pay_ref = f"whop_pay:{payment_id or event.webhook_id}"
        already_granted = (
            await db.execute(select(CreditLedgerEntry.id).where(CreditLedgerEntry.reference_id == pay_ref))
        ).scalar_one_or_none()
        if not already_granted and credits_qty > 0:
            entry_kind = "grant_topup" if plan_cfg.get("billing_period") == "one_time" else "grant_subscription"
            await grant_credits(
                db,
                org_id=org_id,
                delta=credits_qty,
                entry_type=entry_kind,
                reference_id=pay_ref,
                description=f"Whop payment succeeded ({plan_slug}: +{credits_qty} credits)",
            )
        if plan_cfg.get("billing_period") != "one_time":
            org_res = await db.execute(select(Organization).where(Organization.id == org_id).with_for_update())
            org = org_res.scalar_one()
            org.plan_slug = plan_slug
            if membership_id:
                s_res = await db.execute(
                    select(Subscription).where(Subscription.external_membership_id == membership_id)
                )
                sub = s_res.scalar_one_or_none()
                if sub is None:
                    db.add(
                        Subscription(
                            org_id=org_id,
                            provider="whop",
                            external_membership_id=membership_id,
                            external_plan_id=plan_id or plan_slug,
                            plan_slug=plan_slug,
                            status="active",
                            current_period_start=datetime.now(UTC),
                            metadata_json=meta,
                        )
                    )
                else:
                    sub.status = "active"
                    sub.plan_slug = plan_slug
                    sub.cancel_at_period_end = False

    elif etype in {"membership.activated", "membership.went_valid"}:
        # Update subscription/plan entitlement state ONLY (credits granted exclusively on payment.succeeded)
        if membership_id:
            s_res = await db.execute(
                select(Subscription).where(Subscription.external_membership_id == membership_id)
            )
            sub = s_res.scalar_one_or_none()
            if sub is None:
                db.add(
                    Subscription(
                        org_id=org_id,
                        provider="whop",
                        external_membership_id=membership_id,
                        external_plan_id=plan_id or plan_slug,
                        plan_slug=plan_slug,
                        status="active",
                        current_period_start=datetime.now(UTC),
                        metadata_json=meta,
                    )
                )
            else:
                sub.status = "active"
                sub.plan_slug = plan_slug
                sub.cancel_at_period_end = False
        org_res = await db.execute(select(Organization).where(Organization.id == org_id).with_for_update())
        org = org_res.scalar_one()
        org.plan_slug = plan_slug

    elif etype in {"membership.cancelled", "membership.cancel_at_period_end_changed"}:
        if membership_id:
            s_res = await db.execute(
                select(Subscription).where(Subscription.external_membership_id == membership_id)
            )
            sub = s_res.scalar_one_or_none()
            if sub:
                sub.cancel_at_period_end = True
                if etype == "membership.cancelled" and data.get("status") == "cancelled":
                    sub.status = "cancelled"

    elif etype in {"membership.deactivated", "membership.went_invalid", "payment.refunded", "dispute.created"}:
        revoke_credits = credits_qty
        if membership_id:
            s_res = await db.execute(
                select(Subscription).where(Subscription.external_membership_id == membership_id)
            )
            sub = s_res.scalar_one_or_none()
            if sub:
                sub.status = "revoked" if "refund" in etype or "dispute" in etype else "expired"
                plans = get_settings().billing_plans
                if sub.plan_slug in plans:
                    revoke_credits = int(plans[sub.plan_slug].get("credits", revoke_credits))
        if payment_id:
            orig_entry = (
                await db.execute(
                    select(CreditLedgerEntry).where(CreditLedgerEntry.reference_id == f"whop_pay:{payment_id}")
                )
            ).scalar_one_or_none()
            if orig_entry:
                revoke_credits = abs(orig_entry.delta)

        org_res = await db.execute(select(Organization).where(Organization.id == org_id).with_for_update())
        org = org_res.scalar_one()
        org.plan_slug = "instant_audit"
        if ("refund" in etype or "dispute" in etype) and revoke_credits > 0:
            await grant_credits(
                db,
                org_id=org_id,
                delta=-revoke_credits,
                entry_type="revoke_refund_dispute",
                reference_id=f"whop_rev:{event.webhook_id}",
                description=f"Revoked {revoke_credits} credits due to {etype}",
            )

    db.add(
        AuditLog(
            org_id=org_id,
            action=f"billing.webhook.{etype}",
            resource_type="subscription",
            resource_id=membership_id or event.webhook_id,
            details_json={"webhook_id": event.webhook_id, "plan_slug": plan_slug},
        )
    )
    evt_row.status = "processed"
    return {"processed": True, "duplicate": False, "org_id": str(org_id), "event_type": etype}
