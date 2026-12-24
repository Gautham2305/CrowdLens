"""Complete synthetic payment inventories, independent of the queried credit ledger."""
from uuid import uuid4

import pytest

from backend.app.billing.ledger import grant_credits
from backend.app.billing.reconciliation import reconcile_inventory, reconcile_workspace
from backend.app.db.models import Organization
from backend.app.db.session import get_admin_session, get_tenant_session
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401


@pytest.mark.asyncio
async def test_reconciliation_during_reserve_release_and_drift(workspaces):
    client, [(tenant, _, env, headers), (other, *_)] = workspaces
    snapshots = {tenant: frozenset({"pay_" + uuid4().hex}), other: frozenset()}
    async with get_admin_session() as db:
        for key, ids in snapshots.items():
            row = await db.get(Organization, key, with_for_update=True)
            # Replace this fixture's unledgered three-credit seed with an explicit opening event.
            assert row.credit_balance == 3
            row.credit_balance = 0
            await grant_credits(db, org_id=key, delta=3, entry_type="fixture_opening",
                                reference_id=uuid4().hex, description="Disposable fixture opening")
            for payment in ids:
                await grant_credits(db, org_id=key, delta=120, entry_type="grant_subscription",
                                    reference_id="whop_pay:" + payment, description="Synthetic receipt")
    reply = await client.post("/api/runs", headers=headers, json={"environment_id": str(env), "agent_count": 2})
    assert reply.status_code == 200
    expected = frozenset({tenant, other})
    async with get_admin_session() as db:
        result = await reconcile_inventory(db, expected, snapshots)
        assert set(result) == expected and all(check.complete_match for check in result.values())
    async with get_admin_session() as db:
        with pytest.raises(ValueError, match="Incomplete"):
            await reconcile_inventory(db, expected, {tenant: snapshots[tenant]})
        with pytest.raises(ValueError, match="multiple workspaces"):
            await reconcile_inventory(db, expected, {tenant: snapshots[tenant], other: snapshots[tenant]})
    for key, inventory in snapshots.items():
        async with get_tenant_session(key) as db:
            assert (await reconcile_workspace(db, key, inventory)).complete_match
            assert not (await reconcile_workspace(db, key)).complete_match
    async with get_tenant_session(tenant) as db:
        with pytest.raises(LookupError):
            await reconcile_workspace(db, other, snapshots[other])
        shifted = await reconcile_workspace(db, tenant, frozenset({"pay_unknown"}))
        assert shifted.local_match and shifted.unexpected_grants == shifted.missing_grants == 1
    assert (await client.post("/api/runs/" + reply.json()["id"] + "/cancel", headers=headers)).status_code == 200
    async with get_tenant_session(tenant) as db:
        assert (await reconcile_workspace(db, tenant, snapshots[tenant])).complete_match
    async with get_admin_session() as db:
        row = await db.get(Organization, tenant, with_for_update=True)
        row.credit_balance += 1
        row.reserved_credits += 1
        await db.flush()
        mismatch = await reconcile_workspace(db, tenant, snapshots[tenant])
        assert not mismatch.complete_match
        assert mismatch.reserved_difference == mismatch.net_difference == -1
