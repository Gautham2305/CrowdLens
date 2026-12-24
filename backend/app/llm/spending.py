"""Durable spending admission and reconciliation for priced provider attempts."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.config import get_settings
from backend.app.db.models import Environment, LLMSpendAttempt, LLMSpendLedger, Run
from backend.app.db.session import get_admin_session
from backend.app.llm.allocation import check_wallet, month_start
from backend.app.llm.pricing import MICROS_PER_DOLLAR, TARIFF_VERSION, RequestEstimate, usage_micros
from backend.app.orchestrator.apg_diagnostic import continuation_finance, verify_apg_financial_approval
from backend.app.security.apg_diagnostic import (
    APG_COMBINED_CAP_MICROS,
    APG_CONTINUATION_COMBINED,
    APG_CONTINUATION_COUNTS,
    APG_CONTINUATION_LIMITS,
    APG_CONTINUATION_MAX_NEW,
    APG_CONTINUATION_PRIOR_PAID,
    APG_CONTINUATION_PRIOR_RUNS,
    APG_HISTORICAL_MICROS,
    APG_LAYOUT_COMBINED,
    APG_LAYOUT_LIVE_RUN,
    APG_LAYOUT_PRIOR_MICROS,
    APG_MODEL_LIMITS,
    APG_PLAYGROUND_PERSONA_MICROS,
    APG_PROPOSED_SEAL_SHA256,
    APG_STAGES,
    APG_STOP_FILE,
    APG_SWITCH_COMBINED,
    APG_SWITCH_LIVE_RUN,
    APG_SWITCH_PRIOR_MICROS,
    APG_SWITCH_PRIOR_RUNS,
    APG_WIKI_COMBINED,
    APG_WIKI_FAILED_RUN,
    APG_WIKI_PERSONA_RESERVATION_MICROS,
    APG_WIKI_PRIOR_MICROS,
    configured_apg_stages,
    wiki_resilience_run_id,
)

if TYPE_CHECKING:
    from backend.app.llm.gateway import LLMCallResult

# One namespace-specific PostgreSQL lock covers admission, settlement and reconciliation.
SPEND_LOCK_ID = 616589919374863806
OPEN_STATUSES = ("reserved", "ambiguous")
VALIDATION_RUNS = 2
VALIDATION_PERSONAS_PER_RUN = 10
VALIDATION_STEPS_PER_PERSONA = 18
VALIDATION_MAX_DECISIONS = VALIDATION_PERSONAS_PER_RUN * VALIDATION_STEPS_PER_PERSONA
VALIDATION_LIMITS = {
    "claude-opus-5-5": (40000, 4096, frozenset({"discovery"})),
    "claude-sonnet-5-5": (16500, 700, frozenset({"inference", "escalation"})),
    "claude-haiku-5-5": (16500, 450, frozenset({"inference"})),
}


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
    period = get_settings().unified_intelligence and not get_settings().live_validation_admission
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


async def _check_validation_admission(
    db: AsyncSession, run: Run, model: str, bucket: str, estimate: RequestEstimate,
) -> None:
    if run.status != "running" or run.is_instant_audit or run.mode != "observe" or run.agent_count != VALIDATION_PERSONAS_PER_RUN:
        raise BudgetExceededError("Live validation requires a running, funded Observe run within its scheduled size.")
    limits = VALIDATION_LIMITS.get(model)
    if limits is None or bucket not in limits[2] or estimate.input_tokens > limits[0] or estimate.output_tokens > limits[1]:
        raise BudgetExceededError("Request is outside the sealed validation model, purpose or token limits.")
    if await db.scalar(select(LLMSpendAttempt.id).where(LLMSpendAttempt.status.in_(OPEN_STATUSES)).limit(1)):
        raise BudgetExceededError("The previous validation request requires settlement or reconciliation before dispatch.")
    this_run = LLMSpendAttempt.run_id == run.id
    discovery = LLMSpendAttempt.bucket == "discovery"
    masters, run_masters, settled_masters, decisions = (await db.execute(select(
        func.count().filter(discovery), func.count().filter(discovery, this_run),
        func.count().filter(discovery, this_run, LLMSpendAttempt.status == "settled"),
        func.count().filter(~discovery, this_run),
    ).select_from(LLMSpendAttempt))).one()
    if bucket == "discovery":
        if run_masters or masters >= VALIDATION_RUNS:
            raise BudgetExceededError("The sealed validation master request count has been reached.")
    elif settled_masters != 1 or decisions >= min(VALIDATION_MAX_DECISIONS, run.agent_count * VALIDATION_STEPS_PER_PERSONA):
        raise BudgetExceededError("The run requires one master request and must remain within its decision limit.")


async def _check_apg_admission(db: AsyncSession, run: Run, model: str, bucket: str, estimate: RequestEstimate) -> None:
    settings = get_settings()
    if (not settings.live_validation_admission or settings.validation_heldout_profile or not settings.isolate_target_processes
            or settings.max_concurrent_browsers != 1 or settings.live_validation_stop_file != str(APG_STOP_FILE)
            or settings.validation_historical_exposure_micros != APG_HISTORICAL_MICROS):
        raise BudgetExceededError("The private APG security, resource or historical exposure gate is closed.")
    try:
        verify_apg_financial_approval(APG_PROPOSED_SEAL_SHA256)
    except (ValueError, OSError) as exc:
        raise BudgetExceededError("The revised APG financial seal is not approved.") from exc
    entry = await db.scalar(select(Environment.base_url).where(
        Environment.id == run.environment_id, Environment.org_id == run.org_id, Environment.project_id == run.project_id,
    ))
    stage = APG_STAGES.get((entry, run.agent_count))
    if (not stage or run.mode != "observe" or run.status != "running" or run.is_instant_audit
            or run.concurrency != 1 or run.credits_reserved <= 0 or model not in APG_MODEL_LIMITS):
        raise BudgetExceededError("The APG run is outside its sealed stage.")
    allowed_bucket = {"claude-opus-5-5": {"discovery"}, "claude-haiku-5-5": {"inference"},
                      "claude-sonnet-5-5": {"inference", "escalation"}}[model]
    maximum, max_input, max_output, max_micros = APG_MODEL_LIMITS[model]
    if ((stage == "A") != (bucket == "discovery") or bucket not in allowed_bucket or
            not 0 < estimate.input_tokens <= max_input or not 0 < estimate.output_tokens <= max_output
            or not 0 < estimate.micros <= max_micros):
        raise BudgetExceededError("The APG request exceeded its sealed purpose or per-model envelope.")
    attempts = (await db.execute(select(LLMSpendAttempt, Run.agent_count, Run.project_id)
                                 .join(Run, Run.id == LLMSpendAttempt.run_id)
                                 .limit(sum(row[0] for row in APG_MODEL_LIMITS.values()) + 1))).all()
    if any(attempt.org_id != run.org_id or project_id != run.project_id or attempt.status != "settled"
           for attempt, _, project_id in attempts):
        raise BudgetExceededError("The APG ledger requires a fresh private cohort and settled previous attempts.")
    if len(attempts) >= sum(row[0] for row in APG_MODEL_LIMITS.values()):
        raise BudgetExceededError("The sealed APG cohort request count has been reached.")
    if any(seats == run.agent_count and attempt.run_id != run.id for attempt, seats, _ in attempts):
        raise BudgetExceededError("A different run already used this APG stage.")
    if sum(attempt.model == model for attempt, _, _ in attempts) >= maximum:
        raise BudgetExceededError("The sealed APG request count has been reached.")
    if stage != "A" and sum(attempt.model == "claude-opus-5-5" and seats == 6 for attempt, seats, _ in attempts) != 1:
        raise BudgetExceededError("The APG journeys require the original settled master request.")


async def _check_apg_continuation(db: AsyncSession, run: Run, model: str, bucket: str, estimate: RequestEstimate) -> None:
    settings = get_settings()
    if (not settings.live_validation_admission or settings.validation_heldout_profile
            or not settings.isolate_target_processes or not settings.validation_apg_resource_monitor
            or settings.max_concurrent_browsers != 1 or settings.live_validation_stop_file != str(APG_STOP_FILE)
            or settings.validation_historical_exposure_micros != APG_HISTORICAL_MICROS
            or run.status != "running" or run.mode != "observe" or run.is_instant_audit
            or run.concurrency != 1 or run.credits_reserved != run.agent_count):
        raise BudgetExceededError("The APG continuation security or funded-run gate is closed.")
    try:
        approval = continuation_finance()
    except (OSError, ValueError) as exc:
        raise BudgetExceededError("The APG continuation seal failed verification.") from exc
    entry = await db.scalar(select(Environment.base_url).where(
        Environment.id == run.environment_id, Environment.org_id == run.org_id, Environment.project_id == run.project_id))
    stage = configured_apg_stages(settings).get((entry, run.agent_count))
    if (stage is None or approval.get("stage") != stage or approval.get("run_id") != str(run.id)
            or approval.get("org_id") != str(run.org_id) or approval.get("project_id") != str(run.project_id)
            or settings.validation_apg_heldout_documents != (stage == "H") or model not in APG_CONTINUATION_LIMITS):
        raise BudgetExceededError("This run or provider model is outside the signed continuation stage.")
    max_input, max_output, max_cost = APG_CONTINUATION_LIMITS[model]
    allowed = {"claude-opus-5-5": {"discovery"}, "claude-sonnet-5-5": {"inference", "escalation"},
               "claude-haiku-5-5": {"inference"}}
    if (bucket not in allowed[model] or not 0 < estimate.input_tokens <= max_input
            or not 0 < estimate.output_tokens <= max_output or not 0 < estimate.micros <= max_cost):
        raise BudgetExceededError("The request is outside the sealed continuation envelope.")
    limit = APG_CONTINUATION_COUNTS[stage][tuple(APG_CONTINUATION_LIMITS).index(model)]
    if limit == 0:
        raise BudgetExceededError("This model is outside the continuation stage schedule.")
    prior = tuple(uuid.UUID(value) for value in APG_CONTINUATION_PRIOR_RUNS)
    if await db.scalar(select(LLMSpendAttempt.id).where(LLMSpendAttempt.status != "settled").limit(1)):
        raise BudgetExceededError("An unsettled request requires reconciliation before continuation.")
    original_count, original_spend = (await db.execute(select(
        func.count(), func.coalesce(func.sum(LLMSpendLedger.cost_usd), 0),
    ).where(LLMSpendLedger.run_id.in_(prior)))).one()
    if original_count != 7 or int(original_spend * MICROS_PER_DOLLAR) != APG_CONTINUATION_PRIOR_PAID:
        raise BudgetExceededError("The historical diagnostic ledger differs from the frozen carry-forward.")
    if stage in {"J", "K", "L", "M"}:
        history = (*prior, *(uuid.UUID(value) for value in APG_SWITCH_PRIOR_RUNS))
        expected_count, expected_spend = 20, APG_SWITCH_PRIOR_MICROS
        if stage in {"K", "L", "M"}:
            history = (*history, uuid.UUID(APG_SWITCH_LIVE_RUN))
            expected_count, expected_spend = 28, APG_LAYOUT_PRIOR_MICROS
        if stage in {"L", "M"}:
            history = (*history, uuid.UUID(APG_LAYOUT_LIVE_RUN), uuid.UUID(APG_WIKI_FAILED_RUN))
            expected_count, expected_spend = 41, APG_WIKI_PRIOR_MICROS
        prior_count, prior_spend = (await db.execute(select(
            func.count(), func.coalesce(func.sum(LLMSpendLedger.cost_usd), 0),
        ).where(LLMSpendLedger.run_id.in_(history)))).one()
        if prior_count != expected_count or int(prior_spend * MICROS_PER_DOLLAR) != expected_spend:
            raise BudgetExceededError("The holdout carry-forward differs from the sealed ledger.")
        if stage == "M":
            predecessor = await db.get(Run, wiki_resilience_run_id(run.org_id))
            if (predecessor is None or predecessor.status != "completed" or predecessor.org_id != run.org_id
                    or predecessor.project_id != run.project_id or not predecessor.manifest_signature
                    or predecessor.manifest_json.get("partial") is True):
                raise BudgetExceededError("The prior funded study has no complete signed terminal result.")
            latest_spend = await db.scalar(select(func.coalesce(func.sum(LLMSpendLedger.cost_usd), 0)).where(
                LLMSpendLedger.run_id == predecessor.id, LLMSpendLedger.org_id == run.org_id))
            if not latest_spend or expected_spend + int(latest_spend * MICROS_PER_DOLLAR) != approval["prior_paid_micros"]:
                raise BudgetExceededError("The latest workload receipt totals differ from the signed carry-forward.")
            history = (*history, predecessor.id)
        if await db.scalar(select(LLMSpendAttempt.id).where(
            ~LLMSpendAttempt.run_id.in_((*history, run.id))).limit(1)):
            raise BudgetExceededError("The holdout carry-forward contains an unauthorized run.")
    if await db.scalar(select(LLMSpendAttempt.id).join(Run, Run.id == LLMSpendAttempt.run_id).where(
        ~LLMSpendAttempt.run_id.in_(prior),
        (LLMSpendAttempt.org_id != run.org_id) | (Run.project_id != run.project_id),
    ).limit(1)):
        raise BudgetExceededError("An unrelated paid run is present in the private continuation ledger.")
    count, masters = (await db.execute(select(
        func.count().filter(LLMSpendAttempt.model == model),
        func.count().filter(LLMSpendAttempt.bucket == "discovery"),
    ).where(LLMSpendAttempt.run_id == run.id))).one()
    if count >= limit or (stage in {"H", "J", "K", "L", "M"} and bucket != "discovery" and masters != 1):
        raise BudgetExceededError("The continuation request count or master prerequisite is closed.")
    if stage in {"L", "M"} and bucket != "discovery":
        master_cost = await db.scalar(select(LLMSpendLedger.cost_usd).where(
            LLMSpendLedger.run_id == run.id, LLMSpendLedger.model == "claude-opus-5-5", LLMSpendLedger.bucket == "discovery",
        ))
        persona_cap = APG_WIKI_PERSONA_RESERVATION_MICROS if stage == "L" else APG_PLAYGROUND_PERSONA_MICROS
        if master_cost is None or int(master_cost * MICROS_PER_DOLLAR) + persona_cap > approval["new_micros"]:
            raise BudgetExceededError("Settled discovery leaves insufficient headroom for the full scheduled persona workload.")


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
        commercial = settings.unified_intelligence and not settings.live_validation_admission
        overrun = select(LLMSpendAttempt.id).where(LLMSpendAttempt.status == "overrun")
        if commercial:
            overrun = overrun.where(LLMSpendAttempt.org_id == org_uuid)
        if await db.scalar(overrun.limit(1)):
            raise BudgetExceededError("Provider usage exceeded its local reservation. Reconciliation is required.")
        if settings.live_validation_admission or settings.validation_apg_profile:
            if settings.live_validation_stop_file:
                marker = Path(settings.live_validation_stop_file)
                if not marker.parent.is_dir() or marker.exists():
                    raise BudgetExceededError("The live validation resource gate is closed.")
            if settings.validation_apg_profile:
                if settings.validation_apg_continuation:
                    await _check_apg_continuation(db, run, model, bucket, estimate)
                else:
                    await _check_apg_admission(db, run, model, bucket, estimate)
            else:
                await _check_validation_admission(db, run, model, bucket, estimate)
        run_cap = settings.max_instant_audit_cost_usd if run.is_instant_audit else settings.max_run_cost_usd
        run_cap_micros = _cap_micros(run_cap)
        if run_budget_override is not None:
            run_cap_micros = min(run_cap_micros, _cap_micros(run_budget_override))
        totals = await _exposure(db, org_uuid, run_uuid)
        historical = settings.validation_historical_exposure_micros if settings.live_validation_admission else 0
        global_cap = _cap_micros(settings.max_experiment_budget_usd)
        if settings.validation_apg_profile:
            private_cap = (min(APG_CONTINUATION_COMBINED, APG_HISTORICAL_MICROS + APG_CONTINUATION_PRIOR_PAID + APG_CONTINUATION_MAX_NEW)
                           if settings.validation_apg_continuation else APG_COMBINED_CAP_MICROS)
            if settings.validation_apg_switch_holdout:
                private_cap = min(private_cap, APG_SWITCH_COMBINED)
            if settings.validation_apg_layout_holdout:
                private_cap = min(private_cap, APG_LAYOUT_COMBINED)
            if settings.validation_apg_wiki_workload:
                private_cap = min(private_cap, APG_WIKI_COMBINED)
            if settings.validation_apg_playground_workload:
                private_cap = min(private_cap, continuation_finance()["combined_micros"])
            global_cap = min(global_cap, private_cap)
        limits = (
            ("global", historical + totals.global_micros, global_cap),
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
                   or result.output_tokens > attempt.max_output_tokens
                   or (get_settings().validation_apg_profile and bool(result.cache_read_tokens or result.cache_write_tokens)))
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
