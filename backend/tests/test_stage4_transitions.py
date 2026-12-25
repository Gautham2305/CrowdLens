"""Synthetic end-to-end database boundaries. The fixture rejects non-disposable databases."""

from uuid import uuid4

import pytest
from backend.app.billing.entitlements import resolve_access
from backend.app.billing.ledger import grant_credits, reconcile_whop_payment_receipt
from backend.app.config import get_settings
from backend.app.db.models import AuditLog, Organization
from backend.app.db.session import get_admin_session, get_tenant_session
from backend.app.detectors.usability import _shortest_path_length, compute_journey_analytics
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from sqlalchemy import select, text


@pytest.mark.asyncio
async def test_restricted_session_lookup_and_scoped_audit(workspaces, monkeypatch):
    client, actors = workspaces
    assert (await client.get("/readyz")).status_code == 204
    org, _, env, headers = actors[0]
    async with get_tenant_session(org) as db:
        assert not await db.scalar(text("SELECT has_table_privilege(current_user, 'user_sessions', 'SELECT')"))
        assert not await db.scalar(text("SELECT has_table_privilege(current_user, 'audit_logs', 'INSERT')"))
        assert not await db.scalar(text("SELECT session_id FROM public.cl_session('invalid')"))
    def forbidden():
        raise AssertionError("ordinary session lookup used privileged credentials")
    monkeypatch.setattr("backend.app.auth.service.get_service_session", forbidden)
    response = await client.post("/api/runs/estimate", headers=headers, json={"agent_count": 5})
    assert response.status_code == 200 and response.json()["blocking_reason"]
    url = f"/api/environments/{env}/verification"
    assert (await client.delete(url, headers=actors[1][3])).status_code == 404
    assert (await client.delete(url, headers=headers)).status_code == 200
    async with get_admin_session() as db:
        rows = list(await db.scalars(select(AuditLog).where(AuditLog.resource_id == str(env))))
        assert len(rows) == 1 and rows[0].org_id == org and rows[0].action == "environment.revoked"


@pytest.mark.asyncio
async def test_cumulative_partial_then_full_reversal(workspaces, monkeypatch):
    _, actors = workspaces
    org = actors[0][0]
    merchant, payment = "test_merchant", "pay_" + uuid4().hex
    monkeypatch.setattr(get_settings(), "whop_company_id", merchant)
    receipt = {"id": payment, "company_id": merchant, "status": "paid", "substatus": "partially_refunded",
               "refunded_at": "2026-01-01T01:00:00Z", "total": 110, "currency": "usd"}
    async with get_admin_session() as db:
        await grant_credits(db, org_id=org, delta=100, entry_type="grant_topup", reference_id="whop_pay:"+payment,
                            description="Synthetic local scenario")
    async with get_tenant_session(org) as db:
        # The pack is sold for runs with up to 20 personas, also without a subscription. It includes no schedule.
        assert not (await resolve_access(db, org)).reason(20) and (await resolve_access(db, org)).reason(1, scheduled=True)
        assert (await resolve_access(db, actors[1][0])).reason(20)
    for amount, expected in [(11, 93), (11, 93), (22, 83), (5, 83), (110, 3)]:
        async with get_admin_session() as db:
            event = {**receipt, "refunded_amount": amount}
            if amount == 110:
                event["substatus"] = "refunded"
            await reconcile_whop_payment_receipt(db, receipt=event)
            account = await db.get(Organization, org)
            assert account.credit_balance == expected and not account.credit_debt
        async with get_tenant_session(org) as db:
            assert bool((await resolve_access(db, org)).reason(20)) is (amount == 110)
    async with get_admin_session() as db:
        with pytest.raises(ValueError):
            await reconcile_whop_payment_receipt(db, receipt={**receipt, "refunded_amount": 115})


@pytest.mark.asyncio
async def test_unavailable_database_fails_readiness(monkeypatch):
    import httpx
    from backend.app import main

    def offline():
        raise ConnectionError("offline")

    monkeypatch.setattr(main, "get_app_engine", offline)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.create_app()), base_url="http://test") as client:
        assert (await client.get("/readyz")).status_code == 503
        assert (await client.get("/health")).status_code == 200


def test_unreachable_paths_never_report_perfect_efficiency():
    graph = {"edges": [{"from":"a", "to":"b"}]}
    assert _shortest_path_length(graph, "a", "b") == 1
    assert _shortest_path_length(graph, "a", "c") is None
    assert compute_journey_analytics(graph, [])["avg_path_efficiency"] is None
