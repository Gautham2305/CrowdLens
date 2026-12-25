"""Atomic double-entry credit ledger & idempotent Whop webhook event processor."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.billing.entitlements import dispute_hold
from backend.app.billing.membership import apply_transition, drain_pending, identity, period, stamp, transition
from backend.app.billing.provider import VerifiedDisputeResolution, VerifiedWebhookEvent
from backend.app.config import get_settings
from backend.app.db.models import (
    BillingCheckoutIntent,
    BillingWebhookEvent,
    CreditLedgerEntry,
    Organization,
    Run,
    Subscription,
)


class InsufficientCreditsError(HTTPException):
    def __init__(self, needed: int, available: int) -> None:
        super().__init__(
            status_code=402,
            detail=f"Insufficient credits: run requires {needed} credit(s), workspace has {available}.",
        )


def apply_credit_delta(org: Organization, delta: int) -> int:
    """Represent one signed economic balance as spendable credits and outstanding debt."""
    net = org.credit_balance - (org.credit_debt or 0) + delta
    org.credit_balance = max(0, net)
    org.credit_debt = max(0, -net)
    return net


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
    new_balance = apply_credit_delta(org, delta)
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
    existing = (await db.execute(select(CreditLedgerEntry).where(
        CreditLedgerEntry.org_id == org_id, CreditLedgerEntry.run_id == run_id,
        CreditLedgerEntry.entry_type == "reserve_run",
    ))).scalar_one_or_none()
    if existing is not None:
        if existing.delta != -credits_needed:
            raise ValueError("The run already has a reservation for a different amount.")
        return org.credit_balance
    if await dispute_hold(db, org_id):
        raise HTTPException(402, "Credits are on hold during dispute review.")
    if org.credit_debt or org.credit_balance < credits_needed:
        raise InsufficientCreditsError(credits_needed, org.credit_balance)
    run = (await db.execute(select(Run).where(Run.id == run_id, Run.org_id == org_id))).scalar_one()
    run.credits_reserved = credits_needed
    org.credit_balance -= credits_needed
    org.reserved_credits += credits_needed
    db.add(
        CreditLedgerEntry(
            org_id=org_id,
            run_id=run_id,
            entry_type="reserve_run",
            delta=-credits_needed,
            balance_after=org.credit_balance - org.credit_debt,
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
    if not 0 <= credits_consumed <= credits_reserved:
        raise ValueError("Consumption is outside the reservation.")
    consumed = credits_consumed
    refund = max(0, credits_reserved - consumed)
    res = await db.execute(select(Organization).where(Organization.id == org_id).with_for_update())
    org = res.scalar_one()
    run = (await db.execute(select(Run).where(Run.id == run_id, Run.org_id == org_id))).scalar_one()
    entries = (await db.scalars(select(CreditLedgerEntry).where(
        CreditLedgerEntry.org_id == org_id, CreditLedgerEntry.run_id == run_id,
        CreditLedgerEntry.entry_type.in_(("reserve_run", "settle_run")),
    ))).all()
    if any(entry.entry_type == "settle_run" for entry in entries):
        return run.credits_settled
    if (
        len(entries) != 1 or entries[0].delta != -credits_reserved
        or run.credits_reserved != credits_reserved or org.reserved_credits < credits_reserved
    ):
        raise ValueError("The run's credit reservation does not reconcile with the ledger.")
    org.reserved_credits -= credits_reserved
    run.credits_settled = consumed
    if refund > 0:
        apply_credit_delta(org, refund)
        db.add(
            CreditLedgerEntry(
                org_id=org_id,
                run_id=run_id,
                entry_type="refund_unused",
                delta=refund,
                balance_after=org.credit_balance - org.credit_debt,
                reference_id=str(run_id),
                description=f"Returned {refund} unused credits of run {run_id}",
            )
        )
    db.add(
        CreditLedgerEntry(
            org_id=org_id,
            run_id=run_id,
            entry_type="settle_run",
            delta=0,
            balance_after=org.credit_balance - org.credit_debt,
            reference_id=str(run_id),
            description=f"Used {consumed} of {credits_reserved} reserved credits in run {run_id}",
        )
    )
    return consumed


_BILLING_LOCK = 1824609816


def _identifier(value: Any) -> str:
    return value if isinstance(value, str) and len(value) <= 128 and value.isascii() else ""


def _nested(data: dict[str, Any], field: str) -> dict[str, Any]:
    return data[field] if isinstance(data.get(field), dict) else {}


def _consistent_id(*values: Any) -> str | None:
    observed = {_identifier(value) for value in values if value is not None}
    return next(iter(observed), "") if len(observed) <= 1 and "" not in observed else None


def _merchant_id(data: dict[str, Any]) -> str | None:
    return _consistent_id(data.get("account_id"), data.get("company_id"), _nested(data, "company").get("id"),
                          _nested(data, "account").get("id"))


def whop_refund_notification_payment(event: VerifiedWebhookEvent, merchant: str) -> str | None:
    if event.event_type.lower() not in {"refund.created", "refund.updated"} or not merchant or _merchant_id(event.data) != merchant:
        return None
    return _consistent_id(event.data.get("payment_id"), _nested(event.data, "payment").get("id")) or None


def _money(data: dict[str, Any], field: str) -> tuple[Decimal, str] | None:
    value = data.get(field)
    amount, currency = (value.get("amount"), value.get("currency")) if isinstance(value, dict) else (value, data.get("currency"))
    try:
        number = Decimal(str(amount))
        if number.is_finite() and isinstance(currency, str) and currency:
            return number, currency.lower()
    except InvalidOperation:
        pass
    return None


def _review_amount(data: dict[str, Any], cfg: dict[str, Any], max_discount_percent: int) -> str:
    """The provider plan decides the entitlement. The amount only decides whether a person must look first."""
    paid = _money(data, "subtotal")
    try:
        expected = Decimal(str(cfg.get("price_usd")))
    except InvalidOperation:
        return "unpriced_plan"
    if not expected.is_finite() or expected <= 0:
        return "unpriced_plan"
    if paid is None or paid[1] != "usd":
        return "currency_review"
    if paid[0] == expected:
        return ""
    return "amount_variance" if paid[0] * 100 >= expected * (100 - max_discount_percent) and paid[0] > 0 else "amount_review"


def recurring_plan(plans: dict[str, dict[str, Any]], plan_id: str) -> str | None:
    return next((slug for slug, cfg in plans.items() if plan_id and cfg.get("whop_plan_id") == plan_id
                 and cfg.get("billing_period") not in {None, "free", "one_time"}), None)


def whop_full_refund(data: dict[str, Any]) -> bool:
    """Use settled total in the same currency, including any separately reported tax."""
    total = _money(data, "total")
    refunded = _money(data, "refunded_amount")
    return bool(data.get("status") == "paid" and data.get("substatus") == "refunded"
                and total and total[0] > 0 and refunded == total)


def refund_fraction(receipt: dict[str, Any]) -> tuple[int, int] | None:
    """Cumulative posted gross refund, paired with original gross in the same currency."""
    amount, total = _money(receipt, "refunded_amount"), _money(receipt, "total")
    if (receipt.get("status") != "paid" or receipt.get("substatus") != "partially_refunded"
            or not amount or not total or amount[1] != total[1] or total[1] != "usd"
            or not 0 < amount[0] < total[0] <= 1_000_000
            or any(value != value.quantize(Decimal("0.01")) for value in (amount[0], total[0]))):
        return None
    return int(amount[0]*100), int(total[0]*100)


async def process_whop_webhook_idempotently(
    db: AsyncSession, *, event: VerifiedWebhookEvent, raw_body: bytes,
) -> dict[str, Any]:
    """Process signed deliveries and separately enforce one economic operation per payment."""
    return await _apply_whop_billing_observation(db, event=event, raw_body=raw_body, source="whop")


async def reconcile_verified_dispute(db: AsyncSession, result: VerifiedDisputeResolution) -> dict[str, Any]:
    """Settle only independently authenticated provider facts, never a webhook status hint."""
    if (result.outcome not in {"won", "lost"}
            or not all(_identifier(v) for v in (result.company_id, result.payment_id, result.dispute_id))
            or result.membership_id and not _identifier(result.membership_id)):
        raise ValueError("Incomplete dispute resolution")
    data = {"company_id": result.company_id, "payment_id": result.payment_id,
            "id": result.dispute_id, "outcome": result.outcome}
    if result.membership_id:
        data["membership_id"] = result.membership_id
    raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    event = VerifiedWebhookEvent("resolution_" + hashlib.sha256(raw).hexdigest(),
                                 int(datetime.now(UTC).timestamp()), "dispute." + result.outcome, data)
    return await _apply_whop_billing_observation(db, event=event, raw_body=raw, source="dispute_readback")


async def reconcile_whop_payment_receipt(db: AsyncSession, *, receipt: dict[str, Any]) -> dict[str, Any]:
    """Reconcile an authenticated receipt read by a trusted operator. No webhook delivery is implied."""
    fraction = refund_fraction(receipt)
    if not fraction and (receipt.get("status") != "paid" or receipt.get("substatus") not in {"succeeded", "refunded"}):
        raise ValueError("Whop receipt has no verified settlement.")
    is_refund = whop_full_refund(receipt) or bool(fraction)
    if receipt["substatus"] == "refunded" and not is_refund:
        raise ValueError("Whop receipt does not prove a full refund.")
    if not is_refund:
        refunded = _money(receipt, "refunded_amount")
        if refunded is None or refunded[0] != 0:
            raise ValueError("Whop receipt does not prove an unreversed payment.")
    payment = _identifier(receipt.get("id"))
    if not payment.startswith("pay_"):
        raise ValueError("Whop receipt has no supported payment identity.")
    timestamp = datetime.fromisoformat(receipt["refunded_at"] if is_refund else receipt["paid_at"])
    if timestamp.tzinfo is None:
        raise ValueError("Whop settlement timestamp must include a timezone.")
    kind = "payment.refunded" if is_refund else "payment.succeeded"
    data = {key: receipt[key] for key in ("id", "account_id", "company_id", "plan_id", "variant_id", "membership_id",
                                         "checkout_configuration_id", "subtotal", "currency", "paid_at",
                                         "renewal_period_start", "renewal_period_end") if key in receipt}
    for field in ("company", "account", "plan", "variant", "membership"):
        if identity := _nested(receipt, field).get("id"):
            data[field] = {"id": identity}
    data["metadata"] = {key: val for key, val in _nested(receipt, "metadata").items()
                        if key in {"crowdlens_link_nonce", "crowdlens_org_id", "crowdlens_user_id", "crowdlens_plan_slug"}}
    if is_refund:
        data["refund_status"] = "partial" if fraction else "full"
    if fraction:
        data["posted_cents"], data["original_cents"] = fraction
    suffix = f":{fraction[0]}:{fraction[1]}" if fraction else ""
    digest = hashlib.sha256(f"{kind}:{payment}{suffix}".encode()).hexdigest()
    event = VerifiedWebhookEvent(f"readback_{digest}", int(timestamp.timestamp()), kind, data)
    raw_body = json.dumps({"type": kind, "data": data}, sort_keys=True, separators=(",", ":")).encode()
    return await _apply_whop_billing_observation(db, event=event, raw_body=raw_body, source="whop_api", settled_at=timestamp)


async def _apply_whop_billing_observation(
    db: AsyncSession, *, event: VerifiedWebhookEvent, raw_body: bytes, source: str, settled_at: datetime | None = None,
) -> dict[str, Any]:
    payload_hash = hashlib.sha256(raw_body).hexdigest()
    inserted = await db.scalar(insert(BillingWebhookEvent).values(
        webhook_id=event.webhook_id, provider=source, event_type=event.event_type,
        payload_hash=payload_hash, status="processing",
    ).on_conflict_do_nothing(index_elements=["webhook_id"]).returning(BillingWebhookEvent.webhook_id))
    await db.execute(select(func.pg_advisory_xact_lock(_BILLING_LOCK)))
    row = await db.get(BillingWebhookEvent, event.webhook_id, with_for_update=True)
    assert row is not None
    if inserted is None:
        conflict = row.payload_hash != payload_hash or row.provider != source or row.event_type != event.event_type
        # Only a trusted, identical readback can re-evaluate a pending observation.
        if conflict or source not in {"whop_api", "dispute_readback"} or row.status != "pending_reconciliation":
            return {"processed": False, "duplicate": True, "webhook_id": event.webhook_id,
                    "conflicting_payload": conflict, "status": row.status}
    data = event.data
    meta = _nested(data, "metadata")
    kind = event.event_type.lower()
    settings = get_settings()

    def finish(status: str, note: str | None = None) -> dict[str, Any]:
        row.status = status
        row.error_detail = note
        return {"processed": status in {"processed", "duplicate_economic_event"}, "duplicate": False,
                "status": status, "event_type": kind}

    merchant = _merchant_id(data)
    if merchant is None or merchant != settings.whop_company_id:
        return finish("ignored_company_mismatch")

    payment_id = _consistent_id(data.get("payment_id"), _nested(data, "payment").get("id"),
                                data.get("id") if kind.startswith("payment.") else None)
    membership_id = _consistent_id(data.get("membership_id"), _nested(data, "membership").get("id"),
                                   data.get("id") if kind.startswith("membership.") else None)
    plan_id = _consistent_id(data.get("plan_id"), data.get("variant_id"), _nested(data, "plan").get("id"),
                             _nested(data, "variant").get("id"))
    if payment_id is None or membership_id is None or plan_id is None:
        return finish("ignored_conflicting_identifiers")
    row.payment_id = payment_id or None
    sub = await db.scalar(select(Subscription).where(
        Subscription.provider == "whop", Subscription.external_membership_id == membership_id,
    )) if membership_id else None

    # A created refund can still fail or be partial. Preserve it for reconciliation
    # and require authoritative full-refund evidence before reversing credits.
    if kind in {"refund.created", "refund.updated"}:
        if data.get("status") in {"failed", "canceled", "cancelled"}:
            return finish("ignored_failed_refund")
        return finish("pending_reconciliation")

    resolution = source == "dispute_readback" and kind in {"dispute.won", "dispute.lost"}
    if kind.startswith("dispute.") and kind != "dispute.created" and not resolution:
        return finish("pending_reconciliation")
    if kind in {"payment.refunded", "dispute.created"} or resolution:
        if not payment_id:
            return finish("pending_reconciliation")
        grant = await db.scalar(select(CreditLedgerEntry).where(CreditLedgerEntry.reference_id == f"whop_pay:{payment_id}"))
        if grant is None or (sub is not None and sub.org_id != grant.org_id):
            return finish("pending_reconciliation")
        row.org_id = grant.org_id
        if kind.startswith("dispute."):
            case = _consistent_id(data.get("id"), data.get("dispute_id"))
            if not case or (membership_id and sub is None):
                return finish("pending_reconciliation")
            digest = hashlib.sha256(json.dumps([merchant, case]).encode()).hexdigest()
            await db.scalar(select(Organization.id).where(Organization.id == grant.org_id).with_for_update())
            hold = (await db.execute(text("""
                SELECT org_id,payment_id,membership_id,status FROM public.billing_dispute_holds
                WHERE case_digest=:digest FOR UPDATE
            """), {"digest": digest})).mappings().one_or_none()
            if hold and (hold["org_id"], hold["payment_id"], hold["membership_id"]) != (
                grant.org_id, payment_id, membership_id
            ):
                return finish("pending_reconciliation")
            if kind == "dispute.created":
                if hold:
                    return finish("duplicate_economic_event")
                await db.execute(text("""
                    INSERT INTO public.billing_dispute_holds(case_digest,org_id,payment_id,membership_id,status)
                    VALUES(:digest,:org,:payment,:membership,'open')
                """), {"digest": digest, "org": grant.org_id, "payment": payment_id, "membership": membership_id})
                return finish("processed")
            if not hold:
                return finish("pending_reconciliation")
            if hold["status"] != "open":
                return finish("duplicate_economic_event" if hold["status"] == data["outcome"] else "pending_reconciliation")
            if grant.entry_type == "grant_subscription":
                if sub is None or not await db.scalar(select(BillingWebhookEvent.webhook_id).where(
                    BillingWebhookEvent.event_type == "payment.succeeded",
                    BillingWebhookEvent.payment_id == payment_id, BillingWebhookEvent.org_id == grant.org_id,
                    BillingWebhookEvent.status == "processed",
                    BillingWebhookEvent.membership_digest == identity(merchant, membership_id),
                ).limit(1)):
                    return finish("pending_reconciliation")
            elif membership_id or grant.entry_type != "grant_topup":
                return finish("pending_reconciliation")
            await db.execute(text("""
                UPDATE public.billing_dispute_holds SET status=:decision, resolved_at=CURRENT_TIMESTAMP
                WHERE case_digest=:digest AND status='open'
            """), {"decision": data["outcome"], "digest": digest})
            if kind == "dispute.won":
                return finish("processed")
        reversal = await db.scalar(select(CreditLedgerEntry.id).where(
            CreditLedgerEntry.reference_id == f"whop_rev:{payment_id}",
        ))
        if reversal is not None:
            return finish("duplicate_economic_event")
        partial = kind == "payment.refunded" and data.get("refund_status") == "partial" and source == "whop_api"
        if kind == "payment.refunded" and data.get("refund_status") != "full" and not partial:
            return finish("pending_reconciliation")
        prefix = "partial:" + hashlib.sha256(payment_id.encode()).hexdigest() + ":"
        reversed_credits = -int(await db.scalar(select(func.sum(CreditLedgerEntry.delta)).where(
            CreditLedgerEntry.org_id == grant.org_id, CreditLedgerEntry.entry_type == "partial_reversal",
            CreditLedgerEntry.reference_id.startswith(prefix),
        )) or 0)
        target = grant.delta
        if partial:
            gross = data["original_cents"]
            target = (grant.delta * data["posted_cents"] + gross - 1) // gross
            if target <= reversed_credits:
                return finish("duplicate_economic_event")
        if not 0 <= reversed_credits <= target <= grant.delta:
            raise ValueError("Reversal cannot reconcile with original grant")
        await grant_credits(
            db, org_id=grant.org_id, delta=reversed_credits - target,
            entry_type="partial_reversal" if partial else "revoke_refund_dispute",
            reference_id=f"{prefix}{target}" if partial else f"whop_rev:{payment_id}",
            description="Cumulative payment reversal, rounded up to whole credits.",
        )
        org = await db.get(Organization, grant.org_id)
        if org and org.credit_debt:
            for run in await db.scalars(select(Run).where(
                Run.org_id == grant.org_id, Run.status.in_(("queued", "running"))
            ).with_for_update()):
                run.cancel_requested = True
        if sub is not None and not partial:
            sub.status = "revoked"
            other_active = await db.scalar(select(Subscription.id).where(
                Subscription.org_id == sub.org_id, Subscription.id != sub.id, Subscription.status == "active",
            ).limit(1))
            if other_active is None:
                org = await db.get(Organization, grant.org_id)
                assert org is not None
                org.plan_slug = "instant_audit"
        return finish("processed")

    if kind == "payment.failed":
        if sub is None:
            nonce = _identifier(meta.get("crowdlens_link_nonce"))
            first = await db.get(BillingCheckoutIntent, hashlib.sha256(nonce.encode()).hexdigest()) if nonce else None
            if first is not None and first.used_payment_id is None:
                first.payment_failed_at = datetime.now(UTC)
            return finish("ignored_unpaid_checkout")  # A first charge that failed never created an entitlement.
        row.org_id = sub.org_id
        failed_at = stamp(data.get("updated_at") or data.get("created_at")) or datetime.fromtimestamp(event.timestamp, UTC)
        settled = payment_id and await db.scalar(select(CreditLedgerEntry.id).where(
            CreditLedgerEntry.reference_id == f"whop_pay:{payment_id}"))
        if settled or sub.current_period_start and failed_at < sub.current_period_start or sub.status not in {"active", "past_due"}:
            return finish("ignored_stale_payment_failure")
        # No clawback. The paid interval and a short grace period stand while the provider retries.
        sub.status = "past_due"
        sub.metadata_json = {**(sub.metadata_json or {}), "payment_followup": "required", "past_due_since": failed_at.isoformat()}
        return finish("processed")

    if kind != "payment.succeeded":
        facts = transition(kind, data, plan_id)
        if membership_id and facts:
            row.membership_digest = identity(merchant, membership_id)
            row.transition_json = facts
        if sub is None:
            return finish("pending_reconciliation")
        row.org_id = sub.org_id
        if plan_id and plan_id != sub.external_plan_id:
            return finish("pending_reconciliation")
        if kind == "membership.activated" and sub.status == "active" and not facts:
            # Acknowledges the already-linked state only. No extension or reactivation.
            return finish("processed")
        return finish(apply_transition(sub, facts) if facts else "pending_reconciliation")

    if not payment_id or not plan_id:
        return finish("pending_reconciliation")
    # Match delayed deliveries by the complete economic binding. Payment ID alone
    # is insufficient to reconcile conflicting plan, amount or checkout details.
    amount = _money(data, "subtotal")
    if amount:
        if abs(amount[0]) < 10_000_000:
            row.amount_cents, row.currency = int(amount[0] * 100), amount[1][:8]
        binding = [merchant, payment_id, membership_id, plan_id, data.get("checkout_configuration_id"),
                   str(amount[0].normalize()), amount[1],
                   *[meta.get(k) for k in ("crowdlens_link_nonce", "crowdlens_org_id",
                                           "crowdlens_user_id", "crowdlens_plan_slug")]]
        row.transition_json = {"payment_digest": hashlib.sha256(
            json.dumps(binding, separators=(",", ":"), sort_keys=True).encode()).hexdigest()}
    prior_grant = await db.scalar(select(CreditLedgerEntry).where(CreditLedgerEntry.reference_id == f"whop_pay:{payment_id}"))
    if prior_grant is not None:
        row.org_id = prior_grant.org_id
        return finish("duplicate_economic_event")
    pending_refund = await db.scalar(select(BillingWebhookEvent.webhook_id).where(
        BillingWebhookEvent.payment_id == payment_id,
        BillingWebhookEvent.event_type.in_(("refund.created", "refund.updated", "payment.refunded", "dispute.created")),
        BillingWebhookEvent.status == "pending_reconciliation",
    ).limit(1))
    if pending_refund is not None:
        return finish("pending_reconciliation")

    nonce = _identifier(meta.get("crowdlens_link_nonce"))
    intent = await db.get(BillingCheckoutIntent, hashlib.sha256(nonce.encode()).hexdigest()) if nonce else None
    external_checkout_id = _identifier(data.get("checkout_configuration_id"))
    if intent is not None and sub is not None and sub.org_id == intent.org_id and intent.used_payment_id:
        intent = None  # A renewal repeats its first checkout's metadata. The membership now carries the binding.
    if intent is not None and (
        intent.plan_id != plan_id or (external_checkout_id and intent.checkout_id != external_checkout_id)
        or (sub is not None and sub.org_id != intent.org_id)
        or meta.get("crowdlens_org_id", str(intent.org_id)) != str(intent.org_id)
        or meta.get("crowdlens_user_id", str(intent.user_id)) != str(intent.user_id)
        or meta.get("crowdlens_plan_slug", intent.plan_slug) != intent.plan_slug
    ):
        return finish("ignored_checkout_mismatch")
    if intent is not None:
        # The customer who waits on the billing page can see that the money arrived, whatever happens next.
        intent.payment_seen_at = intent.payment_seen_at or datetime.now(UTC)
    if sub is not None:
        if meta.get("crowdlens_org_id", str(sub.org_id)) != str(sub.org_id):
            return finish("ignored_plan_or_org_mismatch")
        row.org_id = sub.org_id
        slug = sub.plan_slug if sub.external_plan_id == plan_id else recurring_plan(settings.billing_plans, plan_id)
        if slug is None or sub.status == "revoked":
            return finish("pending_reconciliation", "unknown_plan" if slug is None else "revoked_membership")
        org_id, plan_slug = sub.org_id, slug
    elif intent is not None and not intent.used_payment_id and (
        # The provider's own checkout identity binds the payment for as long as the charge took to settle.
        external_checkout_id == intent.checkout_id
        and (settled_at or stamp(data.get("paid_at")) or datetime.now(UTC)) >= intent.expires_at - timedelta(days=2)
        or not external_checkout_id and (settled_at or datetime.now(UTC)) < intent.expires_at
    ):
        org_id, plan_slug = intent.org_id, intent.plan_slug
    else:
        return finish("pending_reconciliation" if intent else "ignored_unlinked_checkout")

    cfg = settings.billing_plans.get(plan_slug, {})
    credits = int(cfg.get("credits", 0))
    one_time = cfg.get("billing_period") == "one_time"
    if cfg.get("whop_plan_id") != plan_id or credits <= 0:
        return finish("pending_reconciliation", "unknown_plan")
    note = _review_amount(data, cfg, settings.billing_max_discount_percent)
    if note not in {"", "amount_variance"}:
        return finish("pending_reconciliation", note)
    if not one_time and not membership_id:
        return finish("pending_reconciliation")
    row.org_id = org_id
    if await db.scalar(select(Organization.status).where(Organization.id == org_id)) != "active":
        # Money arrived for a workspace that is closing. An operator decides whether to refund it.
        return finish("pending_reconciliation")
    await grant_credits(
        db, org_id=org_id, delta=credits, entry_type="grant_topup" if one_time else "grant_subscription",
        reference_id=f"whop_pay:{payment_id}", description=f"Verified Whop payment for {plan_slug}.",
    )
    if intent is not None and intent.used_payment_id is None:
        intent.used_payment_id = payment_id
    if not one_time:
        row.membership_digest = identity(merchant, membership_id)
        window = period(data) or period(_nested(data, "membership"))
        if sub is None:
            org = await db.get(Organization, org_id, with_for_update=True)
            assert org is not None
            org.plan_slug = plan_slug
            sub = Subscription(
                org_id=org_id, provider="whop", external_membership_id=membership_id, external_plan_id=plan_id,
                plan_slug=plan_slug, status="active", current_period_start=window[0] if window else stamp(data.get("paid_at")),
                current_period_end=window[1] if window else None, metadata_json={},
            )
            db.add(sub)
        elif not window or not sub.current_period_start or sub.current_period_start <= window[0]:
            history = {k: v for k, v in (sub.metadata_json or {}).items() if k != "past_due_since"}
            if sub.external_plan_id != plan_id:
                history["plan_history"] = [*history.get("plan_history", [])[-19:], {
                    "from": sub.plan_slug, "to": plan_slug, "payment": payment_id, "at": datetime.now(UTC).isoformat()}]
                sub.external_plan_id, sub.plan_slug = plan_id, plan_slug
            if window:
                sub.current_period_start, sub.current_period_end = window
            sub.status = "active"
            sub.metadata_json = {**history, "payment_followup": "settled"}
            org = await db.get(Organization, org_id, with_for_update=True)
            assert org is not None
            org.plan_slug = plan_slug
        await drain_pending(db, merchant, sub)
    if source == "whop_api" and row.transition_json:
        from sqlalchemy import update
        await db.execute(update(BillingWebhookEvent).where(
            BillingWebhookEvent.provider == "whop",
            BillingWebhookEvent.event_type == "payment.succeeded",
            BillingWebhookEvent.payment_id == payment_id,
            BillingWebhookEvent.transition_json == row.transition_json,
            BillingWebhookEvent.status == "pending_reconciliation",
            BillingWebhookEvent.org_id.is_(None) | (BillingWebhookEvent.org_id == org_id),
        ).values(status="reconciled_from_receipt", org_id=org_id))
    return finish("processed", note or None)
