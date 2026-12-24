"""Local verified-fact adapters. No checkout, provider requests or real customer records."""
import asyncio
from dataclasses import replace
import json
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from backend.app.billing.ledger import grant_credits, process_whop_webhook_idempotently, reconcile_verified_dispute
from backend.app.billing.provider import VerifiedDisputeResolution, VerifiedWebhookEvent
from backend.app.config import get_settings
from backend.app.db.models import CreditLedgerEntry
from backend.app.db.session import get_admin_session, get_tenant_session
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["won", "lost"])
async def test_dispute_hold_finality_and_replay(workspaces, monkeypatch, outcome):
    client, [(org, _, env, headers), (peer, _, _, other)] = workspaces
    merchant = "synthetic_merchant"
    monkeypatch.setattr(get_settings(), "whop_company_id", merchant)
    payment = "pay_" + uuid4().hex
    case = "dp_" + uuid4().hex
    final = VerifiedDisputeResolution(merchant, payment, case, outcome)
    async with get_admin_session() as db:
        await grant_credits(db, org_id=org, delta=100, entry_type="grant_topup",
                            reference_id="whop_pay:" + payment, description="Synthetic funded wallet")
        await grant_credits(db, org_id=org, delta=-90, entry_type="synthetic_use",
                            reference_id="fixture:" + payment, description="Prior fixture spend")

    async def notice(kind):
        data = {"company_id": merchant, "payment_id": payment, "id": case, "status": "won"}
        event = VerifiedWebhookEvent(uuid4().hex, 1, kind, data)
        async with get_admin_session() as db:
            return await process_whop_webhook_idempotently(db, event=event, raw_body=json.dumps(data).encode())

    async def resolve(fact):
        async with get_admin_session() as db:
            return await reconcile_verified_dispute(db, fact)

    async def summary(auth):
        return (await client.get("/api/billing/summary", headers=auth)).raise_for_status().json()

    assert (await resolve(final))["status"] == "pending_reconciliation"
    opened = await asyncio.gather(notice("dispute.created"), notice("dispute.created"))
    assert sorted(r["status"] for r in opened) == ["duplicate_economic_event", "processed"]
    assert (await notice("dispute.won"))["status"] == "pending_reconciliation"
    assert (await resolve(replace(final, dispute_id=uuid4().hex)))["status"] == "pending_reconciliation"
    assert (await resolve(replace(final, company_id="other")))["status"] == "ignored_company_mismatch"
    wallet = await summary(headers)
    assert wallet["dispute_hold"] and wallet["credit_balance"] == 13 and wallet["spendable_credits"] == 0
    current = (await client.get("/api/auth/me", headers=headers)).raise_for_status().json()
    assert current["organization"]["spendable_credits"] == 0
    estimate = (await client.post("/api/runs/estimate", headers=headers, json={"agent_count": 1})).raise_for_status().json()
    assert estimate["available_credits"] == 0 and "dispute" in estimate["blocking_reason"]
    assert not (await summary(other))["dispute_hold"]
    async with get_tenant_session(peer) as db:
        assert not await db.scalar(text("SELECT EXISTS(SELECT 1 FROM billing_dispute_holds WHERE status='open')"))
    request = {"environment_id": str(env), "agent_count": 1}
    assert (await client.post("/api/runs", headers=headers, json=request)).status_code == 402
    results = await asyncio.gather(resolve(final), resolve(final))
    assert sum(bool(r["processed"]) for r in results) == 1
    assert (await notice("dispute.created"))["status"] == "duplicate_economic_event"
    conflict = replace(final, outcome="won" if outcome == "lost" else "lost")
    assert (await resolve(conflict))["status"] == "pending_reconciliation"
    wallet = await summary(headers)
    assert not wallet["dispute_hold"]
    assert (wallet["credit_balance"], wallet["credit_debt"]) == ((13, 0) if outcome == "won" else (0, 87))
    async with get_admin_session() as db:
        rows = list(await db.scalars(select(CreditLedgerEntry.delta).filter_by(
            org_id=org, reference_id="whop_rev:" + payment)))
        assert rows == ([] if outcome == "won" else [-100])
    assert (await client.post("/api/runs", headers=headers, json=request)).status_code == (200 if outcome == "won" else 402)
