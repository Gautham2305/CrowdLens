"""The start command for the first live run may not spend more than was approved, and may not touch the usual database."""
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from backend.app.config import Settings
from backend.app.db.models import LLMSpendAttempt
from backend.app.db.session import get_admin_session
from backend.app.llm import allocation
from backend.app.llm.allocation import Allocation, run_ceiling
from scripts import first_run


def test_the_approved_amount_is_the_limit_for_everything(monkeypatch):
    monkeypatch.setattr(os, "environ", dict(os.environ) | {
        "MAX_EXPERIMENT_BUDGET_USD": "500", "DATABASE_ADMIN_URL": "postgresql+asyncpg://admin:p%40ss@127.0.0.1:5433/crowdlens",
        "DATABASE_URL": "postgresql+asyncpg://app:other@127.0.0.1:5433/crowdlens"})
    assert first_run.prepare().endswith("/crowdlens")
    assert os.environ["DATABASE_ADMIN_URL"] == "postgresql+asyncpg://admin:p%40ss@127.0.0.1:5433/crowdlens_first_run"
    assert os.environ["DATABASE_URL"] == "postgresql+asyncpg://app:other@127.0.0.1:5433/crowdlens_first_run"
    settings = Settings.model_validate({name.lower(): value for name, value in first_run.FIXED.items()})
    assert settings.max_run_cost_usd == settings.max_workspace_cost_usd == settings.max_experiment_budget_usd == 1.03
    ceiling = run_ceiling(first_run.VISITORS, 1_030_000, settings.inference_micros_per_credit)
    assert ceiling == 1_030_000
    Allocation(first_run.VISITORS, ceiling)  # Enough for every visitor, or the run would be refused.


@pytest.mark.asyncio
async def test_a_new_month_does_not_open_the_limit_again(monkeypatch):
    async with get_admin_session() as db:
        db.add(LLMSpendAttempt(org_id=uuid.uuid4(), run_id=uuid.uuid4(), model="claude-haiku-5-5", bucket="persona", tariff="test",
                               status="settled", reserved_micros=1, max_input_tokens=1, max_output_tokens=1))
    monkeypatch.setattr(allocation, "month_start", lambda now: datetime.now(UTC) + timedelta(days=1))
    assert await first_run.spent_in_an_earlier_month()
    monkeypatch.setattr(allocation, "month_start", lambda now: datetime(2000, 1, 1, tzinfo=UTC))
    assert not await first_run.spent_in_an_earlier_month()
