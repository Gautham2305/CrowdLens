"""Exercise the billing boundary with no provider adapter or external database."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from backend.app.db.models import LLMSpendAttempt, Persona, Run
from backend.app.db.session import get_admin_session
from backend.app.llm.allocation import (
    COMPLEX,
    MASTER,
    MIN_DECISIONS,
    VERIFICATION,
    Allocation,
    check_wallet,
    commitments,
    month_start,
    persona_wallet,
)
from backend.app.llm.pricing import TARIFF_VERSION
from backend.tests.test_llm_spend_integration import scopes  # noqa: F401


@pytest.mark.asyncio
async def test_each_of_twenty_seats_has_independent_spend(scopes):
    _, accounts = scopes
    org, identity = accounts[0][0]
    ceiling = MASTER + VERIFICATION + 20 * MIN_DECISIONS * COMPLEX
    with pytest.raises(ValueError):
        Allocation(20, ceiling - 1)
    async with get_admin_session() as db:
        run = await db.get(Run, identity)
        run.status = "running"
        run.agent_count = run.credits_reserved = 20
        run.inference_ceiling_micros = ceiling
        seats = [uuid4() for _ in range(20)]
        for index, seat in enumerate(seats):  # noqa: B007
            db.add(Persona(id=seat, org_id=org, run_id=identity, name="Synthetic", segment_id=str(seat),
                           narrative_json={}, behavioral_profile_json={}, mission_json={}))
        await db.flush()
        with persona_wallet(str(uuid4())), pytest.raises(ValueError):
            await check_wallet(db, run, "inference", 1)
        for seat in seats:
            with persona_wallet(str(seat)):
                for _ in range(MIN_DECISIONS):
                    assert await check_wallet(db, run, "inference", COMPLEX) == seat
                    db.add(LLMSpendAttempt(
                        org_id=org, run_id=identity, persona_id=seat, model="claude-sonnet-5-5",
                        bucket="inference", tariff=TARIFF_VERSION, status="reserved", reserved_micros=COMPLEX,
                        max_input_tokens=16500, max_output_tokens=700,
                    ))
                    await db.flush()
                with pytest.raises(ValueError):
                    await check_wallet(db, run, "escalation", 1)
                if index == 1:
                    # Two exhausted seats cannot take a third seat's share, the master or judge.
                    for bucket in ("discovery", "judge", "inference"):
                        with pytest.raises(ValueError):
                            await check_wallet(db, run, bucket, 1)
                    with persona_wallet(str(seats[2])):
                        assert await check_wallet(db, run, "inference", COMPLEX) == seats[2]
        assert await check_wallet(db, run, "discovery", MASTER) is None
        assert await check_wallet(db, run, "judge", VERIFICATION) is None
        next_month = month_start(datetime.now(UTC) + timedelta(days=40))
        assert (await commitments(db, org, next_month))[1] == ceiling
        run.status = "failed"
        await db.flush()
        assert (await commitments(db, org, next_month))[1] == 20 * MIN_DECISIONS * COMPLEX


@pytest.mark.asyncio
async def test_thirty_days_period_rollover_preserves_open_exposure(scopes, monkeypatch):
    """Compare dispatch and admission on a disposable ledger across a UTC month boundary."""
    from decimal import Decimal

    from backend.app.db.models import LLMSpendLedger
    from backend.app.llm import spending

    settings, accounts = scopes
    from backend.app.llm.pricing import estimate_from_token_limits
    # Exercise the production calculation only. Keep the test DB and network fixtures unchanged.
    policy = settings.model_copy(update={"app_env": "production", "live_validation_admission": False,
                                         "max_workspace_cost_usd": 0.30, "max_run_cost_usd": 1.0,
                                         "max_experiment_budget_usd": 20.0})
    monkeypatch.setattr(spending, "get_settings", lambda: policy)
    org, closed = accounts[0][0]
    _, fresh = accounts[0][1]
    now = datetime(2026, 4, 1, 12, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(spending, "datetime", Clock)
    async with get_admin_session() as db:
        (await db.get(Run, closed)).status = "completed"
        db.add(LLMSpendAttempt(
            org_id=org, run_id=closed, model="claude-sonnet-5-5", bucket="inference",
            tariff=TARIFF_VERSION, status="ambiguous", reserved_micros=777,
            max_input_tokens=100, max_output_tokens=50, created_at=now,
        ))
        await db.flush()
        before = (await spending._exposure(db, org, fresh)).global_micros
        for day in range(1, 31):
            db.add(LLMSpendLedger(org_id=org, run_id=closed, provider="synthetic",
                                  model="fixture", bucket="inference", cost_usd=Decimal("0.010000"),
                                  created_at=now))
            await db.flush()
            total = await spending._exposure(db, org, fresh)
            assert total.global_micros == before + day * 10_000
            assert total.workspace_micros == 777 + day * 10_000
            assert (await commitments(db, org, month_start(now)))[1] == total.workspace_micros
            now += timedelta(days=1)
        assert now.month == 5
        after = await spending._exposure(db, org, fresh)
        assert (after.workspace_micros, after.run_micros) == (777, 0)
        assert (await commitments(db, org, month_start(now)))[1] == 777
        assert (await spending._exposure(db, org, closed)).run_micros == 300_777
        # Historical validation scopes retain cumulative exposure across the same date.
        policy.live_validation_admission = True
        assert (await spending._exposure(db, org, fresh)).workspace_micros == 300_777
        policy.live_validation_admission = False
        run = await db.get(Run, fresh)
        run.status = "running"
        run.agent_count = run.credits_reserved = 1
        run.inference_ceiling_micros = MASTER + VERIFICATION + MIN_DECISIONS * COMPLEX
    args = dict(org_id=str(org), run_id=str(fresh), model="claude-opus-5-5", bucket="discovery",
                estimate=estimate_from_token_limits("claude-opus-5-5", 1000, 100), run_budget_override=None)
    now -= timedelta(days=1)
    with pytest.raises(spending.BudgetExceededError, match="workspace"):
        await spending.reserve_attempt(**args)
    now += timedelta(days=1)
    attempt_id = await spending.reserve_attempt(**args)
    async with get_admin_session() as db:
        assert (await db.get(LLMSpendAttempt, attempt_id)).status == "reserved"
