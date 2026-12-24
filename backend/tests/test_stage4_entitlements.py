"""Normalized synthetic membership observations. No external provider access."""
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.app.billing.entitlements import resolve_access
from backend.app.billing.ledger import process_whop_webhook_idempotently, reconcile_whop_payment_receipt
from backend.app.billing.provider import VerifiedWebhookEvent
from backend.app.config import get_settings
from backend.app.db.models import BillingCheckoutIntent, BillingWebhookEvent, Organization, Subscription
from backend.app.db.session import get_admin_session, get_tenant_session
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401


@pytest.mark.asyncio
async def test_membership_order_expiry_and_access(workspaces, monkeypatch):
    client, [(org, _, _, headers), (other, *_)] = workspaces
    company, plan, member = ("fixture_" + uuid4().hex for _ in range(3))
    settings = get_settings()
    monkeypatch.setattr(settings, "whop_company_id", company)
    monkeypatch.setattr(settings, "whop_plan_map_json", json.dumps({
        "builder": {"whop_plan_id": plan, "allow_schedules": True}
    }))
    nonce, checkout = uuid4().hex, uuid4().hex
    now = datetime.now(UTC)
    start, end = now - timedelta(days=1), now + timedelta(days=29)
    async with get_admin_session() as db:
        org_row = await db.get(Organization, org)
        db.add(BillingCheckoutIntent(nonce_digest=sha256(nonce.encode()).hexdigest(), org_id=org,
               user_id=org_row.owner_user_id, checkout_id=checkout, plan_id=plan, plan_slug="builder",
               expires_at=now + timedelta(minutes=5)))

    async def membership(kind, delivery, effective, cancel=False):
        event_id = uuid4().hex
        data = {"id": member, "company_id": company, "plan_id": plan,
                "updated_at": effective.isoformat(), "cancel_at_period_end": cancel}
        event = VerifiedWebhookEvent(event_id, delivery, kind, data)
        async with get_admin_session() as db:
            result = await process_whop_webhook_idempotently(db, event=event, raw_body=json.dumps(data).encode())
        return event_id, result["status"]

    event, state = await membership("membership.cancel_at_period_end_changed", 1, now, True)
    assert state == "pending_reconciliation"
    receipt = {"id": "pay_" + uuid4().hex, "status": "paid", "substatus": "succeeded",
               "company_id": company, "plan_id": plan, "membership_id": member,
               "currency": "usd", "subtotal": 49, "total": 57, "refunded_amount": 0,
               "paid_at": start.isoformat(), "checkout_configuration_id": checkout,
               "renewal_period_start": start.isoformat(), "renewal_period_end": end.isoformat(),
               "metadata": {"crowdlens_link_nonce": nonce}}
    async with get_admin_session() as db:
        assert (await reconcile_whop_payment_receipt(db, receipt=receipt))["processed"]
    async with get_admin_session() as db:
        assert (await db.get(BillingWebhookEvent, event)).status == "processed"
        assert (await db.get(Organization, org)).credit_balance == 123
    _, state = await membership("membership.cancel_at_period_end_changed", 500, now - timedelta(hours=1))
    assert state == "ignored_stale_membership"
    async with get_tenant_session(org) as db:
        assert (await db.scalar(select(Subscription).where(Subscription.org_id == org))).cancel_at_period_end
        active = await resolve_access(db, org)
        assert active.schedules and not active.reason(20, scheduled=True)
        expired = await resolve_access(db, org, now=end)
        assert expired.plan_slug == "instant_audit" and expired.reason(1, scheduled=True)
        assert not expired.reason(1) and expired.reason(20)
        assert not (await resolve_access(db, other)).schedules
    summary = (await client.get("/api/billing/summary", headers=headers)).json()
    assert summary["entitlements"] == {"max_agents": 20, "schedules": True}
    _, state = await membership("membership.deactivated", 2, now + timedelta(seconds=1))
    assert state == "processed"
    summary = (await client.get("/api/billing/summary", headers=headers)).json()
    assert summary["plan_slug"] == "instant_audit" and summary["credit_balance"] == 123
