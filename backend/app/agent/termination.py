"""Why each persona stopped. Every seat gets exactly one code, including seats that never made a decision."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import Any, Literal

Termination = Literal[
    "goal_verified", "exploration_finished", "unverified_finish", "step_limit", "no_progress", "patience_exhausted",
    "gave_up", "read_only_boundary", "bot_challenge", "start_state_changed", "entry_unreachable", "invalid_model_response",
    "allowance_exhausted", "browser_unavailable", "no_objective", "interrupted", "cancelled",
]

# The persona had its chance and the application's behaviour decided the result.
SITE_OUTCOMES = {"goal_verified", "exploration_finished", "unverified_finish", "step_limit", "no_progress",
                 "patience_exhausted", "gave_up"}


def seat_summary(outcomes: Iterable[Any], seats: int) -> dict:
    """Account for every funded seat, so that a starved cohort cannot read as a quiet one."""
    outcomes = list(outcomes)
    codes = Counter(outcome.termination for outcome in outcomes)
    decisions = [len(outcome.memory.get("model_routing") or outcome.steps) for outcome in outcomes]
    return {
        "seats": seats,
        "accounted": len(outcomes),
        "terminations": dict(sorted(codes.items())),
        "seats_without_decisions": sum(count == 0 for count in decisions),
        "decisions_per_seat": decisions,
        "tested_seats": sum(codes[code] for code in SITE_OUTCOMES),
        "untested_seats": seats - sum(codes[code] for code in SITE_OUTCOMES),
    }
