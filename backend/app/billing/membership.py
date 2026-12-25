"""Project authenticated subscription observations. Delivery times never order membership changes."""
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.db.models import BillingWebhookEvent, Subscription

PERIODIC = {"membership.cancelled", "membership.cancel_at_period_end_changed"}
TERMINAL = {"membership.deactivated", "membership.went_invalid"}


def stamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or len(value) > 50:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def period(data: dict) -> tuple[datetime, datetime] | None:
    start = stamp(data.get("renewal_period_start"))
    end = stamp(data.get("renewal_period_end"))
    return (start, end) if start and end and start < end else None


def identity(merchant: str, membership: str) -> str:
    return sha256((merchant + "\0" + membership).encode()).hexdigest()


def transition(kind: str, data: dict, plan: str) -> dict | None:
    if kind not in PERIODIC | TERMINAL | {"membership.activated"}:
        return None
    when = stamp(data.get("updated_at"))
    if not when:
        return None
    cancel = data.get("cancel_at_period_end", kind == "membership.cancelled")
    if type(cancel) is not bool or (kind == "membership.cancel_at_period_end_changed"
                                    and "cancel_at_period_end" not in data):
        return None
    if kind == "membership.cancelled" and not cancel:
        return None  # Immediate cancellation requires an authoritative terminal status.
    facts = {"effective": when.isoformat(), "cancel": cancel, "plan": plan, "kind": kind}
    window = period(data)
    if window:
        facts["period"] = [x.isoformat() for x in window]
    return facts


def apply_transition(sub: Subscription, facts: dict) -> str:
    if facts["plan"] and facts["plan"] != sub.external_plan_id:
        return "pending_reconciliation"
    metadata = dict(sub.metadata_json or {})
    previous = metadata.get("last_transition")
    if previous:
        if facts["effective"] < previous["effective"]:
            return "ignored_stale_membership"
        if facts["effective"] == previous["effective"]:
            return "processed" if previous == facts else "pending_reconciliation"
    kind = facts["kind"]
    if sub.status == "revoked":
        return "pending_reconciliation"
    if kind in TERMINAL:
        sub.status = "expired"
    elif kind in PERIODIC:
        sub.cancel_at_period_end = facts["cancel"]
    elif kind == "membership.activated" and sub.status == "active" and facts.get("period"):
        start, end = map(stamp, facts["period"])
        # A membership event cannot grant credits or extend a different paid period.
        if start is None or end is None or sub.current_period_start != start:
            return "pending_reconciliation"
        sub.current_period_end = end
    else:
        return "pending_reconciliation"
    sub.metadata_json = {**metadata, "last_transition": facts}
    return "processed"


async def drain_pending(db: AsyncSession, merchant: str, sub: Subscription) -> None:
    """Run under the same advisory lock as settlement. Never persist raw payment details."""
    rows = await db.scalars(select(BillingWebhookEvent).where(
        BillingWebhookEvent.membership_digest == identity(merchant, sub.external_membership_id),
        func.lower(BillingWebhookEvent.event_type).in_(PERIODIC | TERMINAL | {"membership.activated"}),
        BillingWebhookEvent.status == "pending_reconciliation",
        BillingWebhookEvent.transition_json["effective"].astext.is_not(None),
    ).order_by(BillingWebhookEvent.received_at).limit(100).with_for_update())
    waiting = [(facts["effective"], row.received_at, row, facts) for row in rows if (facts := row.transition_json)]
    for _, _, row, facts in sorted(waiting, key=lambda item: item[:2]):
        if row.org_id is not None and row.org_id != sub.org_id:
            continue
        row.org_id = sub.org_id
        row.status = apply_transition(sub, facts)
