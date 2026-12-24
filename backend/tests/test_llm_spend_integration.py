"""Exercise pricing and admission through PostgreSQL with synthetic provider replies."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from backend.app.config import get_settings
from backend.app.db.models import Environment, LLMSpendAttempt, LLMSpendLedger, Organization, Project, Run, User
from backend.app.db.session import get_admin_engine, get_admin_session, reset_engines
from backend.app.llm.gateway import AnthropicAdapter, LLMCallResult, LLMGateway
from backend.app.llm.pricing import MICROS_PER_DOLLAR, estimate_request
from backend.app.llm.spending import (
    BudgetExceededError,
    acknowledge_overrun,
    reconcile_no_charge,
    reserve_attempt,
    settle_attempt,
)
from pydantic import BaseModel
from sqlalchemy import delete, select, text

pytestmark = pytest.mark.integration
MODEL = "claude-haiku-5-5"


class Reply(BaseModel):
    message: str


def fixture_reply(*, input_tokens: int = 1000, parsed: dict[str, str] | None = None) -> LLMCallResult:
    return LLMCallResult(
        text="", parsed={"message": "deterministic"} if parsed is None else parsed, model=MODEL, provider="anthropic",
        input_tokens=input_tokens, output_tokens=50, cache_write_tokens=100, cache_read_tokens=100, cost_usd=0,
        latency_ms=0, provider_request_id="synthetic-receipt",
    )


class ControlledAdapter:
    def __init__(self, *, reply: LLMCallResult | None = None, failure: Exception | None = None) -> None:
        self.calls = 0
        self.reply = reply or fixture_reply()
        self.failure = failure
        self.entered = asyncio.Event()
        self.allow_finish = asyncio.Event()
        self.allow_finish.set()

    async def complete(self, **_kwargs):
        self.calls += 1
        self.entered.set()
        await self.allow_finish.wait()
        if self.failure:
            raise self.failure
        return self.reply


def estimate():
    return estimate_request(MODEL, "fixture instructions", "fixture input", Reply.model_json_schema(), None, 100)


def dollars(micros: int) -> float:
    return micros / MICROS_PER_DOLLAR


async def call(gateway, scope, *, bucket="discovery", max_tokens=100, override=None):
    org_id, run_id = scope
    return await gateway.generate_structured(
        tier="fast", bucket=bucket, system_prompt="fixture instructions", user_text="fixture input",
        schema_model=Reply, org_id=str(org_id), run_id=str(run_id),
        max_tokens=max_tokens, max_run_budget_override=override,
    )


@pytest.fixture
async def scopes(monkeypatch):
    reset_engines()
    settings = get_settings()
    if settings.app_env != "test" or not settings.database_admin_url.endswith("@127.0.0.1:55439/phase0_crowdlens"):
        pytest.skip("Run only with the disposable PostgreSQL test launcher.")
    monkeypatch.setattr(settings, "anthropic_model_fast", MODEL)
    accounts = []
    user_ids = []
    async with get_admin_session() as db:
        assert await db.scalar(text("SELECT current_database()")) == "phase0_crowdlens"
        for _ in range(2):
            slug = uuid.uuid4().hex
            user = User(email=f"{slug}@example.test", name="Synthetic")
            db.add(user)
            await db.flush()
            user_ids.append(user.id)
            org = Organization(name="Test workspace", slug=slug, owner_user_id=user.id)
            db.add(org)
            await db.flush()
            url = "http://127.0.0.1:8765/saas"
            project = Project(name="Fixture", primary_url=url, org_id=org.id)
            db.add(project)
            await db.flush()
            env = Environment(name="Fixture", project_id=project.id, org_id=org.id, base_url=url, origin_host="127.0.0.1:8765")
            db.add(env)
            await db.flush()
            runs = [
                Run(org_id=org.id, project_id=project.id, environment_id=env.id, is_instant_audit=is_instant)
                for is_instant in (False, False, True)
            ]
            db.add_all(runs)
            await db.flush()
            accounts.append([(org.id, run.id) for run in runs])
    try:
        yield settings, accounts
    finally:
        org_ids = [account[0][0] for account in accounts]
        async with get_admin_session() as db:
            await db.execute(delete(LLMSpendAttempt).where(LLMSpendAttempt.org_id.in_(org_ids)))
            await db.execute(delete(LLMSpendLedger).where(LLMSpendLedger.org_id.in_(org_ids)))
            await db.execute(delete(User).where(User.id.in_(user_ids)))
        await get_admin_engine().dispose()
        reset_engines()


@pytest.mark.asyncio
async def test_global_allowance_denies_twenty_competing_gateways_before_dispatch(scopes, monkeypatch):
    settings, accounts = scopes
    cap = estimate().micros
    monkeypatch.setattr(settings, "max_experiment_budget_usd", dollars(cap))
    adapter = ControlledAdapter()
    adapter.allow_finish.clear()
    active = asyncio.create_task(call(LLMGateway(adapter=adapter), accounts[0][0]))
    try:
        await asyncio.wait_for(adapter.entered.wait(), 10)
        blocked = await asyncio.wait_for(asyncio.gather(*[
            call(LLMGateway(adapter=adapter), accounts[n % 2][0]) for n in range(20)
        ], return_exceptions=True), 20)
        assert all(isinstance(error, BudgetExceededError) and "global" in str(error) for error in blocked)
        assert adapter.calls == 1
        async with get_admin_session() as db:
            row = (await db.scalars(select(LLMSpendAttempt))).one()
            assert row.status == "reserved" and row.reserved_micros == cap
    finally:
        adapter.allow_finish.set()
        await active
    async with get_admin_session() as db:
        attempt = (await db.scalars(select(LLMSpendAttempt))).one()
        saved = await db.get(LLMSpendLedger, attempt.id)
        assert attempt.status == "settled" and saved.cost_usd == Decimal("0.000139")
    assert await settle_attempt(attempt.id, fixture_reply()) == (139, False)


@pytest.mark.asyncio
async def test_validation_serializes_and_reuses_only_receipted_headroom(scopes, monkeypatch, tmp_path):
    settings, accounts = scopes
    org_id, run_id = accounts[0][0]
    async with get_admin_session() as db:
        run = await db.get(Run, run_id)
        run.status = "running"
        run.agent_count = 10
    monkeypatch.setattr(settings, "live_validation_admission", True)
    master = "claude-opus-5-5"
    request = estimate_request(master, "fixture", "fixture", Reply.model_json_schema(), None, 100)
    decision = estimate()
    monkeypatch.setattr(settings, "max_experiment_budget_usd",
                        dollars(settings.validation_historical_exposure_micros + request.micros + decision.micros))
    scope = {"org_id": str(org_id), "run_id": str(run_id), "run_budget_override": None}

    async def propose(model=MODEL, bucket="inference", cost=decision):
        return await reserve_attempt(**scope, model=model, bucket=bucket, estimate=cost)

    marker = tmp_path / "stop"
    monkeypatch.setattr(settings, "live_validation_stop_file", str(marker))
    marker.touch()
    with pytest.raises(BudgetExceededError, match="resource gate is closed"):
        await propose(master, "discovery", request)
    marker.unlink()
    with pytest.raises(BudgetExceededError, match="one master"):
        await propose()
    op = await propose(master, "discovery", request)
    with pytest.raises(BudgetExceededError, match="requires settlement"):
        await propose()
    reply = fixture_reply()
    reply.model = master
    used, _ = await settle_attempt(op, reply)
    serial_cap = settings.validation_historical_exposure_micros + used + decision.micros
    assert serial_cap < settings.validation_historical_exposure_micros + request.micros + decision.micros
    monkeypatch.setattr(settings, "max_experiment_budget_usd", dollars(serial_cap - 1))
    with pytest.raises(BudgetExceededError, match="global"):
        await propose()
    monkeypatch.setattr(settings, "max_experiment_budget_usd", dollars(serial_cap))
    persona = await propose()
    from backend.app.llm.spending import mark_ambiguous
    await mark_ambiguous(persona, "req_synthetic_unresolved")
    with pytest.raises(BudgetExceededError, match="reconciliation"):
        await propose()
    with pytest.raises(BudgetExceededError, match="purpose or token"):
        await propose(MODEL, "orchestration", decision)
    await settle_attempt(persona, fixture_reply(), reference="verified synthetic usage receipt")
    with pytest.raises(BudgetExceededError, match="master request count"):
        await propose(master, "discovery", request)


@pytest.mark.asyncio
async def test_workspace_run_and_instant_caps_apply_to_discovery_interview_and_judge(scopes, monkeypatch):
    settings, accounts = scopes
    cap = estimate().micros
    monkeypatch.setattr(settings, "max_workspace_cost_usd", dollars(cap))
    monkeypatch.setattr(settings, "max_instant_audit_cost_usd", dollars(cap - 1))
    adapter = ControlledAdapter()
    await call(LLMGateway(adapter=adapter), accounts[0][0], bucket="discovery")
    with pytest.raises(BudgetExceededError, match="workspace"):
        await call(LLMGateway(adapter=adapter), accounts[0][1], bucket="interview")
    await call(LLMGateway(adapter=adapter), accounts[1][0], bucket="interview")
    monkeypatch.setattr(settings, "max_workspace_cost_usd", 1.0)
    with pytest.raises(BudgetExceededError, match="run"):
        await call(LLMGateway(adapter=adapter), accounts[1][2], bucket="judge", override=100.0)
    monkeypatch.setattr(settings, "max_run_cost_usd", dollars(cap - 1))
    with pytest.raises(BudgetExceededError, match="run"):
        await call(LLMGateway(adapter=adapter), accounts[1][1])
    assert adapter.calls == 2


@pytest.mark.asyncio
async def test_restart_keeps_unresolved_reservation_and_verified_receipt_settles_once(scopes, monkeypatch):
    settings, accounts = scopes
    org_id, run_id = accounts[0][0]
    cost = estimate()
    monkeypatch.setattr(settings, "max_experiment_budget_usd", dollars(cost.micros))
    crashed = await reserve_attempt(
        org_id=str(org_id), run_id=str(run_id), model=MODEL, bucket="discovery", estimate=cost, run_budget_override=None,
    )
    adapter = ControlledAdapter(failure=TimeoutError("synthetic provider timeout"))
    with pytest.raises(BudgetExceededError):
        await call(LLMGateway(adapter=adapter), accounts[0][0])
    assert adapter.calls == 0
    with pytest.raises(ValueError):
        await reconcile_no_charge(crashed, reference="")
    await reconcile_no_charge(crashed, reference="synthetic no-charge invoice confirmation")
    with pytest.raises(TimeoutError):
        await call(LLMGateway(adapter=adapter), accounts[0][0])
    with pytest.raises(BudgetExceededError):
        await call(LLMGateway(adapter=adapter), accounts[0][0])
    assert adapter.calls == 1
    async with get_admin_session() as db:
        held = (await db.scalars(select(LLMSpendAttempt).where(LLMSpendAttempt.status == "ambiguous"))).one()
    with pytest.raises(ValueError, match="receipt reference"):
        await settle_attempt(held.id, fixture_reply())
    assert await settle_attempt(held.id, fixture_reply(), reference="synthetic usage receipt") == (139, False)
    assert await settle_attempt(held.id, fixture_reply(), reference="synthetic usage receipt") == (139, False)


@pytest.mark.asyncio
async def test_unknown_tariff_output_limits_and_schema_failures(scopes, monkeypatch):
    settings, accounts = scopes
    adapter = ControlledAdapter(reply=fixture_reply(parsed={}))
    monkeypatch.setattr(settings, "anthropic_model_fast", "unknown-tariff")
    with pytest.raises(ValueError, match="No verified Anthropic tariff"):
        await call(LLMGateway(adapter=adapter), accounts[0][0])
    monkeypatch.setattr(settings, "anthropic_model_fast", MODEL)
    with pytest.raises(ValueError, match="cap output"):
        await call(LLMGateway(adapter=adapter), accounts[0][0], max_tokens=4097)
    assert adapter.calls == 0
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        await call(LLMGateway(adapter=adapter), accounts[0][0])
    async with get_admin_session() as db:
        assert (await db.scalars(select(LLMSpendAttempt))).one().status == "settled"
        assert (await db.scalars(select(LLMSpendLedger))).one().cost_usd == Decimal("0.000139")


@pytest.mark.asyncio
async def test_usage_beyond_estimate_is_recorded_and_halts_further_admission(scopes):
    _, accounts = scopes
    adapter = ControlledAdapter(reply=fixture_reply(input_tokens=estimate().input_tokens + 1))
    with pytest.raises(BudgetExceededError, match="exceeded the admitted"):
        await call(LLMGateway(adapter=adapter), accounts[0][0])
    with pytest.raises(BudgetExceededError, match="Reconciliation"):
        await call(LLMGateway(adapter=adapter), accounts[1][0])
    assert adapter.calls == 1
    async with get_admin_session() as db:
        attempt = (await db.scalars(select(LLMSpendAttempt))).one()
        assert attempt.status == "overrun"
        cost = (await db.scalars(select(LLMSpendLedger))).one().cost_usd
        assert cost > 0
    await acknowledge_overrun(attempt.id, reference="synthetic investigation")
    async with get_admin_session() as db:
        assert (await db.get(LLMSpendLedger, attempt.id)).cost_usd == cost
    await call(LLMGateway(adapter=ControlledAdapter()), accounts[1][0])


def test_anthropic_adapter_disables_sdk_retries(monkeypatch):
    from backend.app.llm import gateway

    captured = {}
    monkeypatch.setattr(gateway.anthropic, "AsyncAnthropic", lambda **kwargs: captured.update(kwargs))
    AnthropicAdapter("synthetic-fixture-value")
    assert captured["max_retries"] == 0
