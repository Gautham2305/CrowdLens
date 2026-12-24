"""Attribute settled inference and outstanding risk without equating credits to revenue."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.db.models import AgentSession, LLMSpendAttempt, LLMSpendLedger, Run


def cost_breakdown(run, attempts, charged) -> dict:
    costs = defaultdict(int)
    pending = 0
    attempted = set()
    for seat, status, reservation, cost in attempts:
        if seat is not None:
            attempted.add(seat)
        if status in {"ambiguous", "reserved"}:
            pending += reservation
            continue
        if cost is not None:
            costs[seat] += int(Decimal(str(cost)) * 1_000_000)
    total = sum(costs.values())
    attributed = sum(amount for seat, amount in costs.items() if seat in charged)
    terminal = run.status in {"completed", "cancelled", "failed"}
    matched = len(charged) == run.credits_settled
    uncredited = None
    if terminal and matched:
        uncredited = total - attributed - (costs[None] if charged else 0)
    return {"settled_attempt_micros": total, "shared_micros": costs[None],
            "open_reservation_micros": pending, "attributed_seats": len(attempted),
            "uncredited_micros": uncredited, "charged_seats": run.credits_settled,
            "settled_micros_per_charged_seat": str(Decimal(total) / len(charged))
            if terminal and matched and charged else None}


async def recent_costs(db: AsyncSession, runs: list[Run]) -> dict:
    """Read canonical attempt/ledger pairs only. A historical ledger may lack attempt attribution."""
    run_ids = [r.id for r in runs]
    attempts = defaultdict(list)
    charged = defaultdict(set)
    a, ledger = LLMSpendAttempt, LLMSpendLedger
    rows = await db.execute(select(a.org_id, a.run_id, a.persona_id, a.status, a.reserved_micros, ledger.cost_usd)
                            .outerjoin(ledger, and_(a.id == ledger.id, a.org_id == ledger.org_id, a.run_id == ledger.run_id))
                            .where(a.run_id.in_(run_ids)))
    for org, run, *attempt in rows:
        attempts[org, run].append(attempt)
    for org, run, seat in await db.execute(
        select(AgentSession.org_id, AgentSession.run_id, AgentSession.persona_id).where(
            AgentSession.run_id.in_(run_ids), AgentSession.status.in_(("completed", "abandoned")))):
        charged[org, run].add(seat)
    return {r.id: cost_breakdown(r, attempts[r.org_id, r.id],
                                charged[r.org_id, r.id] if r.credits_settled else set())
            for r in runs if (r.org_id, r.id) in attempts}
