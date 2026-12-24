"""Durable spending admission and reconciliation for priced provider attempts."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal
from typing import TYPE_CHECKING

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.config import get_settings
from backend.app.db.models import LLMSpendAttempt, LLMSpendLedger, Run
from backend.app.db.session import get_admin_session
from backend.app.llm.allocation import check_wallet, month_start
from backend.app.llm.pricing import MICROS_PER_DOLLAR, TARIFF_VERSION, RequestEstimate, usage_micros

if TYPE_CHECKING:
    from backend.app.llm.gateway import LLMCallResult

# One namespace-specific PostgreSQL lock covers admission, settlement and reconciliation.
SPEND_LOCK_ID = 616589919374863806
OPEN_STATUSES = ("reserved", "ambiguous")

class BudgetExceededError(RuntimeError):
    """Provider work is blocked before dispatch by a spending limit."""


def _cap_micros(cap: float) -> int:
    amount = Decimal(str(cap))
    if not amount.is_finite() or amount < 0:
        raise BudgetExceededError("A spending cap is invalid.")
    return int((amount * MICROS_PER_DOLLAR).to_integral_value(rounding=ROUND_FLOOR))


@dataclass(frozen=True)
class SpendingTotals:
    global_micros: int
    workspace_micros: int
    run_micros: int


async def _exposure(db: AsyncSession, org_id: uuid.UUID, run_id: uuid.UUID) -> SpendingTotals:
    actual = LLMSpendLedger.cost_usd
    reserved = LLMSpendAttempt.reserved_micros
    period = get_settings().unified_intelligence
    spent = (await db.execute(select(
        func.coalesce(func.sum(actual), 0),
        func.coalesce(func.sum(actual).filter(LLMSpendLedger.org_id == org_id), 0),
        func.coalesce(func.sum(actual).filter(LLMSpendLedger.run_id == run_id), 0),
    ).where((LLMSpendLedger.created_at >= month_start(datetime.now(UTC))) |
            (LLMSpendLedger.run_id == run_id) if period else True))).one()
    open_attempts = (await db.execute(select(
        func.coalesce(func.sum(reserved), 0),
        func.coalesce(func.sum(reserved).filter(LLMSpendAttempt.org_id == org_id), 0),
        func.coalesce(func.sum(reserved).filter(LLMSpendAttempt.run_id == run_id), 0),
    ).where(LLMSpendAttempt.status.in_(OPEN_STATUSES)))).one()
    return SpendingTotals(*(int(value * MICROS_PER_DOLLAR) + waiting for value, waiting in zip(spent, open_attempts, strict=True)))


async def reserve_attempt(
    *, org_id: str | None, run_id: str | None, model: str, bucket: str, estimate: RequestEstimate,
    run_budget_override: float | None,
) -> uuid.UUID:
    if org_id is None or run_id is None:
        raise BudgetExceededError("Billed requests require a persisted workspace and run.")
    org_uuid, run_uuid = uuid.UUID(org_id), uuid.UUID(run_id)
    settings = get_settings()
    async with get_admin_session() as db:
        await db.execute(select(func.pg_advisory_xact_lock(SPEND_LOCK_ID)))
        run = await db.scalar(select(Run).where(Run.id == run_uuid, Run.org_id == org_uuid))
        if run is None or run.cancel_requested or run.status in {"failed", "cancelled"}:
            raise BudgetExceededError("The workspace run is no longer eligible for billed work.")
        commercial = settings.unified_intelligence
        overrun = select(LLMSpendAttempt.id).where(LLMSpendAttempt.status == "overrun")
        if commercial:
            overrun = overrun.where(LLMSpendAttempt.org_id == org_uuid)
        if await db.scalar(overrun.limit(1)):
            raise BudgetExceededError("Provider usage exceeded its local reservation. Reconciliation is required.")
        run_cap = settings.max_instant_audit_cost_usd if run.is_instant_audit else settings.max_run_cost_usd
        run_cap_micros = _cap_micros(run_cap)
        if run_budget_override is not None:
            run_cap_micros = min(run_cap_micros, _cap_micros(run_budget_override))
        totals = await _exposure(db, org_uuid, run_uuid)
        limits = (
            ("global", totals.global_micros, _cap_micros(settings.max_experiment_budget_usd)),
            ("workspace", totals.workspace_micros, _cap_micros(settings.max_workspace_cost_usd)),
            ("run", totals.run_micros, run_cap_micros),
        )
        for scope, used, cap in limits:
            if used + estimate.micros > cap:
                raise BudgetExceededError(f"Insufficient {scope} spending headroom for the estimated request.")
        persona_id = None
        if commercial:
            try:
                persona_id = await check_wallet(db, run, bucket, estimate.micros)
            except ValueError as exc:
                raise BudgetExceededError(str(exc)) from exc
        attempt = LLMSpendAttempt(
            persona_id=persona_id,
            org_id=org_uuid, run_id=run_uuid, model=model, bucket=bucket, tariff=TARIFF_VERSION,
            status="reserved", reserved_micros=estimate.micros, max_input_tokens=estimate.input_tokens,
            max_output_tokens=estimate.output_tokens,
        )
        db.add(attempt)
        await db.flush()
        return attempt.id


async def mark_ambiguous(attempt_id: uuid.UUID, request_id: str | None) -> None:
    async with get_admin_session() as db:
        await db.execute(select(func.pg_advisory_xact_lock(SPEND_LOCK_ID)))
        attempt = await db.get(LLMSpendAttempt, attempt_id)
        if attempt is not None and attempt.status == "reserved":
            attempt.status = "ambiguous"
            attempt.provider_request_id = request_id[:128] if request_id else None


async def settle_attempt(attempt_id: uuid.UUID, result: LLMCallResult, *, reference: str | None = None) -> tuple[int, bool]:
    """Record the provider's usage exactly once, using the attempt ID as ledger ID."""
    async with get_admin_session() as db:
        await db.execute(select(func.pg_advisory_xact_lock(SPEND_LOCK_ID)))
        attempt = await db.get(LLMSpendAttempt, attempt_id)
        if attempt is None:
            raise ValueError("Spending attempt not found.")
        existing = await db.get(LLMSpendLedger, attempt_id)
        if existing is not None:
            return int(existing.cost_usd * MICROS_PER_DOLLAR), attempt.status == "overrun"
        if attempt.status not in OPEN_STATUSES or result.model != attempt.model or result.provider != "anthropic":
            raise ValueError("Provider response could not be matched to the admitted request.")
        if attempt.status == "ambiguous" and not reference:
            raise ValueError("External reconciliation requires a verified receipt reference.")
        if attempt.tariff != TARIFF_VERSION:
            raise ValueError("Reconcile using the original request's tariff version.")
        used = usage_micros(
            result.model, result.input_tokens, result.output_tokens, result.cache_write_tokens,
            result.cache_read_tokens, result.cache_write_1h_tokens,
        )
        total_input = result.input_tokens + result.cache_read_tokens + result.cache_write_tokens
        overrun = (used > attempt.reserved_micros or total_input > attempt.max_input_tokens
                   or result.output_tokens > attempt.max_output_tokens)
        attempt.status = "overrun" if overrun else "settled"
        if result.provider_request_id:
            attempt.provider_request_id = result.provider_request_id[:128]
        attempt.reconciliation_reference = reference[:200] if reference else None
        db.add(LLMSpendLedger(
            id=attempt.id, org_id=attempt.org_id, run_id=attempt.run_id, provider=result.provider,
            model=attempt.model, bucket=attempt.bucket, input_tokens=result.input_tokens,
            cache_write_tokens=result.cache_write_tokens, cache_read_tokens=result.cache_read_tokens,
            output_tokens=result.output_tokens, cost_usd=Decimal(used) / MICROS_PER_DOLLAR,
            latency_ms=result.latency_ms, is_cached_replay=False,
        ))
        await db.flush()
        total = select(func.coalesce(func.sum(LLMSpendLedger.cost_usd), 0)).where(
            LLMSpendLedger.org_id == attempt.org_id, LLMSpendLedger.run_id == attempt.run_id,
        ).scalar_subquery()
        await db.execute(update(Run).where(Run.org_id == attempt.org_id, Run.id == attempt.run_id).values(
            actual_cost_usd=func.greatest(Run.actual_cost_usd, total),
        ))
        return used, overrun


async def reconcile_no_charge(attempt_id: uuid.UUID, *, reference: str) -> None:
    """Release a held reservation only after confirming it incurred no charge."""
    if not reference.strip():
        raise ValueError("A verified no-charge reference is required.")
    async with get_admin_session() as db:
        await db.execute(select(func.pg_advisory_xact_lock(SPEND_LOCK_ID)))
        attempt = await db.get(LLMSpendAttempt, attempt_id)
        if attempt is None or attempt.status not in (*OPEN_STATUSES, "released"):
            raise ValueError("No unresolved reservation can be released.")
        if attempt.status != "released":
            attempt.status = "released"
            attempt.reconciliation_reference = reference[:200]


async def acknowledge_overrun(attempt_id: uuid.UUID, *, reference: str) -> None:
    """Resume admission after a verified overrun is investigated; keep the recorded usage."""
    if not reference.strip():
        raise ValueError("A verified reconciliation reference is required.")
    async with get_admin_session() as db:
        await db.execute(select(func.pg_advisory_xact_lock(SPEND_LOCK_ID)))
        attempt = await db.get(LLMSpendAttempt, attempt_id)
        if attempt is None or attempt.status not in {"overrun", "overrun_reviewed"}:
            raise ValueError("No recorded overrun can be reviewed.")
        if attempt.status == "overrun":
            attempt.status = "overrun_reviewed"
            attempt.reconciliation_reference = reference[:200]
