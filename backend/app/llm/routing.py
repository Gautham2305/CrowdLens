"""Deterministic persona model selection, independent of provider output."""

from dataclasses import dataclass
from typing import Literal

from backend.app.agent.journey import Action

FAST_MODEL = "claude-haiku-5-5"
REASONING_MODEL = "claude-sonnet-5-5"
HAIKU_DECISION_TOKENS = 450
SONNET_DECISION_TOKENS = 700
MAX_RECOVERY_DECISIONS = 2


def stalled_journey(actions: list[Action], step: int, state: str) -> bool:
    if not actions or actions[-1].step != step - 1:
        return False
    recent = actions[-4:]
    if len(recent) >= 2 and all(
        action.before == state and action.outcome in {"unchanged", "failed"}
        and action.intent in {"activate", "back", "finish", "scroll"} for action in recent[-2:]
    ):
        return True
    # Two returns through the same two-state cycle, using only meaningful successful effects.
    return len(recent) == 4 and recent[-1].after == state and all(
        action.outcome == "changed" and action.effect in {"navigation", "content"} for action in recent
    ) and [(a.before, a.after) for a in recent[:2]] == [(a.before, a.after) for a in recent[2:]]


@dataclass(frozen=True)
class PersonaRoute:
    model: str
    reason: Literal["routine", "complex_objective", "complex_surface", "recovery", "no_escalation_slots", "deescalated", "budget_headroom"]
    output_tokens: int


def route_production_persona(*, complexity: str | None, interaction: str | None, step: int, state: str,
                             actions: list[Action], recovery_decisions: int, last_model: str | None) -> PersonaRoute:
    if complexity == "complex" or interaction == "canvas":
        return PersonaRoute(REASONING_MODEL, "complex_objective", SONNET_DECISION_TOKENS)
    if interaction == "form" and complexity != "simple":
        return PersonaRoute(REASONING_MODEL, "complex_surface", SONNET_DECISION_TOKENS)
    if stalled_journey(actions, step, state) and last_model == FAST_MODEL and recovery_decisions < MAX_RECOVERY_DECISIONS:
        return PersonaRoute(REASONING_MODEL, "recovery", SONNET_DECISION_TOKENS)
    return PersonaRoute(FAST_MODEL, "routine", HAIKU_DECISION_TOKENS)


def choose_persona_model(*, interaction: str | None, step: int, state: str, actions: list[Action],
                         stronger_calls: int, last_model: str | None, remaining_hint_usd: float | None = None,
                         complex_controls: bool = False) -> PersonaRoute:
    if stronger_calls >= 2:
        return PersonaRoute(FAST_MODEL, "no_escalation_slots", 450)
    latest = actions[-2:]
    # Early steering only. The transactional reservation checks the exact request and all limits.
    if remaining_hint_usd is not None and remaining_hint_usd < 0.07:
        return PersonaRoute(FAST_MODEL, "budget_headroom", 450)
    if last_model == REASONING_MODEL:
        return PersonaRoute(FAST_MODEL, "deescalated", 450)
    if (len(latest) == 2 and all(action.before == state and action.outcome == "unchanged"
                                 and (action.intent == "activate" or action.intent == "back") for action in latest)):
        return PersonaRoute(REASONING_MODEL, "recovery", 600)
    if step == 1 and (interaction in {"form", "canvas"} or complex_controls):
        return PersonaRoute(REASONING_MODEL, "complex_surface", 600)
    return PersonaRoute(FAST_MODEL, "routine", 450)
