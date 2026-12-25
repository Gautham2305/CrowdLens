"""Run commitments and isolated execution allowances, in integer microdollars."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.db.models import LLMSpendAttempt, LLMSpendLedger, Organization, Persona, Run
from backend.app.llm.pricing import MICROS_PER_DOLLAR, estimate_from_token_limits

# These are supported request sizes. Oversize work must fail explicitly, never trim inputs.
MASTER = estimate_from_token_limits("claude-opus-5-5", 60000, 4096, cache_ttl="5m").micros
COMPLEX = estimate_from_token_limits("claude-sonnet-5-5", 16500, 700, cache_ttl="5m").micros
MIN_DECISIONS = 4
VERIFICATION = COMPLEX
# Understanding the application and reviewing the findings cost the same for one persona as for twenty.
FIXED = MASTER + VERIFICATION
SEAT_MINIMUM = MIN_DECISIONS * COMPLEX
# Each finished run includes this many follow-up questions, answered by the routine model from the recorded trace.
INTERVIEW_QUESTIONS = 10
INTERVIEW_INPUT_TOKENS = 40_000
INTERVIEWS = INTERVIEW_QUESTIONS * estimate_from_token_limits("claude-haiku-5-5", INTERVIEW_INPUT_TOKENS, 450).micros
CURRENT_PERSONA: ContextVar[uuid.UUID | None] = ContextVar("current_persona", default=None)


@contextmanager
def persona_wallet(persona_id: str) -> Iterator[None]:
    token = CURRENT_PERSONA.set(uuid.UUID(persona_id))
    try:
        yield
    finally:
        CURRENT_PERSONA.reset(token)


@dataclass(frozen=True)
class Allocation:
    seats: int
    ceiling: int

    @property
    def per_persona(self) -> int:
        return (self.ceiling - FIXED) // self.seats

    def __post_init__(self) -> None:
        if not 1 <= self.seats <= 20 or self.per_persona < SEAT_MINIMUM:
            raise ValueError("The authorized credits cannot fund discovery, verification and four decisions per seat.")

    def limit(self, bucket: str, persona: uuid.UUID | None) -> int:
        if persona is None and bucket == "discovery":
            return MASTER
        if persona is None and bucket == "judge":
            # Keep indivisible microdollars in the protected verification partition.
            return self.ceiling - MASTER - self.seats * self.per_persona
        if persona is None and bucket == "interview":
            return INTERVIEWS
        if persona is not None and bucket in {"inference", "escalation"}:
            return self.per_persona
        raise ValueError("This operation has no funded allowance.")


def run_ceiling(seats: int, cap_micros: int, per_credit: int) -> int:
    """What one run may spend: a fixed part and a part for each credit. Without a price, only the cap per run applies."""
    return min(FIXED + seats * per_credit, cap_micros) if per_credit > 0 else cap_micros


def month_start(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def check_wallet(db: AsyncSession, run: Run, bucket: str, reserved: int) -> uuid.UUID | None:
    persona = CURRENT_PERSONA.get()
    allocation = Allocation(run.agent_count, run.inference_ceiling_micros)
    if run.status != ("completed" if bucket == "interview" else "running") or run.credits_reserved != run.agent_count:
        raise ValueError("Inference requires an active funded run.")
    cap = allocation.limit(bucket, persona)
    if persona and not await db.scalar(select(Persona.id).where(
        Persona.id == persona, Persona.run_id == run.id, Persona.org_id == run.org_id,
    )):
        raise ValueError("Persona outside this funded run.")
    scope = [LLMSpendAttempt.run_id == run.id, LLMSpendAttempt.org_id == run.org_id,
             LLMSpendAttempt.persona_id == persona]
    if persona is None:
        scope.append(LLMSpendAttempt.bucket == bucket)
    rows = (await db.execute(select(LLMSpendAttempt, LLMSpendLedger.cost_usd).outerjoin(
        LLMSpendLedger, LLMSpendLedger.id == LLMSpendAttempt.id,
    ).where(*scope, LLMSpendAttempt.status != "released"))).all()
    used = sum(int(cost * MICROS_PER_DOLLAR) if cost is not None else attempt.reserved_micros
               for attempt, cost in rows)
    if used + reserved > cap:
        raise ValueError("The request exceeds this execution unit's remaining allowance.")
    return persona


async def workspace_cap(db: AsyncSession, org_id: uuid.UUID, configured: int, per_credit: int) -> int:
    """The configured cap contains an anomaly. It never withholds inference that a workspace has already paid for,
    even if it spends each credit on a run of its own."""
    org = await db.get(Organization, org_id)
    if org is None or per_credit <= 0:
        return configured
    used = await db.scalar(select(func.sum(Run.credits_settled)).where(
        Run.org_id == org_id, Run.completed_at >= month_start(datetime.now(UTC))))
    return max(configured, (max(org.credit_balance, 0) + org.reserved_credits + int(used or 0)) * (FIXED + per_credit))


async def commitments(db: AsyncSession, org_id: uuid.UUID, since: datetime) -> tuple[int, int]:
    """Active work consumes its whole commitment. Closed work consumes settled usage plus all open holds."""
    active = select(Run.id).where(Run.status.in_(("queued", "running")), Run.inference_ceiling_micros > 0)
    amounts = select(Run.org_id.label("org"), Run.inference_ceiling_micros.label("amount")).where(
        Run.id.in_(active)
    ).union_all(
        select(LLMSpendLedger.org_id, LLMSpendLedger.cost_usd * MICROS_PER_DOLLAR).where(
            LLMSpendLedger.created_at >= since,
            (LLMSpendLedger.run_id.is_(None) | ~LLMSpendLedger.run_id.in_(active)),
        ),
        select(LLMSpendAttempt.org_id, LLMSpendAttempt.reserved_micros).where(
            LLMSpendAttempt.status.in_(("reserved", "ambiguous")), ~LLMSpendAttempt.run_id.in_(active),
        ),
    ).subquery()
    total, workspace = (await db.execute(select(
        func.coalesce(func.sum(amounts.c.amount), 0),
        func.coalesce(func.sum(amounts.c.amount).filter(amounts.c.org == org_id), 0),
    ))).one()
    return int(total), int(workspace)
