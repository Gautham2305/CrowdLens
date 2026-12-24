"""Keyless concurrent webhook and delayed trusted-readback reconciliation."""
import asyncio
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from backend.app.billing.ledger import grant_credits, process_whop_webhook_idempotently, reconcile_whop_payment_receipt
from backend.app.billing.provider import VerifiedWebhookEvent
from backend.app.config import get_settings
from backend.app.db.models import BillingCheckoutIntent, BillingWebhookEvent, CreditLedgerEntry, Organization, Run
from backend.app.db.session import get_admin_session
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from sqlalchemy import select


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed", [False, True])
async def test_concurrent_settlement_late_readback_and_debt(workspaces, monkeypatch, delayed):
    client, [(org, _, env, headers), _] = workspaces
    company, plan, member, checkout, nonce = (uuid4().hex for _ in range(5))
    payment = "pay_" + uuid4().hex
    settings = get_settings()
    monkeypatch.setattr(settings, "whop_company_id", company)
    monkeypatch.setattr(settings, "whop_plan_map_json", json.dumps({"builder": {"whop_plan_id": plan}}))
    configured = settings.whop_plan_map_json
    if delayed:  # The plan was not yet mapped when these deliveries arrived.
        monkeypatch.setattr(settings, "whop_plan_map_json", "{}")
    now = datetime.now(UTC)
    async with get_admin_session() as db:
        owner = (await db.get(Organization, org)).owner_user_id
        db.add(BillingCheckoutIntent(nonce_digest=sha256(nonce.encode()).hexdigest(), org_id=org,
               user_id=owner, checkout_id=checkout, plan_id=plan, plan_slug="builder",
               expires_at=now + timedelta(minutes=-5 if delayed else 5)))
    receipt = {"id": payment, "status": "paid", "substatus": "succeeded", "paid_at": (now - timedelta(minutes=10)).isoformat(),
               "company_id": company, "plan_id": plan, "membership_id": member,
               "currency": "usd", "subtotal": 49, "tax_amount": 8, "total": 57, "refunded_amount": 0,
               "checkout_configuration_id": checkout, "metadata": {"crowdlens_link_nonce": nonce}}

    async def deliver():
        event = VerifiedWebhookEvent(uuid4().hex, int(now.timestamp()), "payment.succeeded", receipt)
        async with get_admin_session() as db:
            return await process_whop_webhook_idempotently(db, event=event, raw_body=json.dumps(receipt).encode())

    results = await asyncio.gather(*(deliver() for _ in range(5)))
    if delayed:
        assert all(r["status"] == "pending_reconciliation" for r in results)
        wrong = {**receipt, "subtotal": 48}
        conflict = VerifiedWebhookEvent(uuid4().hex, int(now.timestamp()), "payment.succeeded", wrong)
        async with get_admin_session() as db:
            outcome = await process_whop_webhook_idempotently(db, event=conflict, raw_body=json.dumps(wrong).encode())
            assert outcome["status"] == "pending_reconciliation"
    else:
        assert sum(r["status"] == "processed" for r in results) == 1
    if delayed:
        async with get_admin_session() as db:
            pending = await reconcile_whop_payment_receipt(db, receipt=receipt)
            assert pending["status"] == "pending_reconciliation"
        async with get_admin_session() as db:
            monkeypatch.setattr(settings, "whop_plan_map_json", configured)
            changed = await reconcile_whop_payment_receipt(db, receipt={**receipt, "subtotal": 48})
            assert changed["conflicting_payload"] and not changed["processed"]
    async with get_admin_session() as db:
        result = await reconcile_whop_payment_receipt(db, receipt=receipt)
        assert result["status"] == ("processed" if delayed else "duplicate_economic_event")
    async with get_admin_session() as db:
        if delayed:
            statuses = (await db.scalars(select(BillingWebhookEvent.status).where(
                BillingWebhookEvent.provider == "whop", BillingWebhookEvent.payment_id == payment))).all()
            assert statuses.count("reconciled_from_receipt") == 5
            assert statuses.count("pending_reconciliation") == 1
        rows = (await db.scalars(select(CreditLedgerEntry).where(CreditLedgerEntry.reference_id == "whop_pay:" + payment))).all()
        assert len(rows) == 1 and rows[0].org_id == org and rows[0].delta == 120
        await grant_credits(db, org_id=org, delta=-100, entry_type="synthetic_consumption",
                            reference_id="fixture_" + nonce, description="Synthetic consumed seats")
    response = await client.post("/api/runs", json={"environment_id": str(env), "agent_count": 1}, headers=headers)
    assert response.status_code == 200
    async with get_admin_session() as db:
        run = await db.scalar(select(Run).where(Run.org_id == org))
        run.status = "running"
    refund = {**receipt, "refunded_amount": 57, "substatus": "refunded", "refunded_at": now.isoformat()}
    async with get_admin_session() as db:
        assert (await reconcile_whop_payment_receipt(db, receipt=refund))["processed"]
    async with get_admin_session() as db:
        balance = await db.get(Organization, org)
        assert balance.credit_balance == 0 and balance.credit_debt == 98
        assert await db.scalar(select(CreditLedgerEntry.delta).where(
            CreditLedgerEntry.reference_id == "whop_rev:" + payment)) == -120
        assert (await db.scalar(select(Run).where(Run.org_id == org))).cancel_requested
    assert (await client.post("/api/runs", json={"environment_id": str(env), "agent_count": 1}, headers=headers)).status_code == 402
