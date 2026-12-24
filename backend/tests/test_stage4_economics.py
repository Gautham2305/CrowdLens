from types import SimpleNamespace

import pytest

from backend.app.billing.economics import cost_breakdown, recent_costs
from backend.app.db.session import get_admin_session
from backend.tests.test_run_admission_integration import state, workspaces  # noqa: F401


def test_absorption_excludes_open_reservations_and_reports_unknown():
    run = SimpleNamespace(status="completed", credits_settled=1)
    costs = [(None, "settled", 30, "0.000012"), ("paid", "settled", 50, "0.000033"),
             ("failed", "settled", 50, "0.000015"), ("unknown", "ambiguous", 50, None)]
    mixed = cost_breakdown(run, costs, {"paid"})
    assert mixed["uncredited_micros"] == 15
    assert mixed["settled_micros_per_charged_seat"] == "60" and mixed["shared_micros"] == 12
    assert mixed["open_reservation_micros"] == 50
    assert cost_breakdown(run, costs, set())["uncredited_micros"] is None
    run.status, run.credits_settled = "failed", 0
    failed = cost_breakdown(run, costs, set())
    assert failed["uncredited_micros"] == 60 and failed["settled_micros_per_charged_seat"] is None


@pytest.mark.asyncio
async def test_missing_attempts_have_no_claimed_unit_cost(workspaces):
    client, [(tenant, _, env, headers), _] = workspaces
    response = await client.post("/api/runs", json={"environment_id": str(env), "agent_count": 1}, headers=headers)
    assert response.status_code == 200
    runs = (await state(tenant))[2]
    async with get_admin_session() as db:
        assert await recent_costs(db, runs) == {}
