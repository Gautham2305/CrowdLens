"""Browser observations and action history shared by the worker and usability evaluation."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import asdict, dataclass
from typing import Literal
from urllib.parse import urlsplit

EvidenceKind = Literal["unnamed_control", "ineffective_activation"]


def fingerprint(*values: object) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, ensure_ascii=True).encode()).hexdigest()[:24]


def page_context(url: str) -> str:
    parsed = urlsplit(url)
    # Keep route parameters and client-side routes distinct without retaining their raw values.
    return fingerprint(parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, parsed.fragment)


def element_identity(context: str, selector: str, role: str) -> str:
    return fingerprint(context, selector, role)


def defect_identity(kind: str, element: str) -> str:
    return fingerprint(kind, element)


@dataclass(frozen=True)
class Evidence:
    reference: str
    kind: EvidenceKind
    context: str
    element: str
    step: int
    label: str
    role: str

    @property
    def defect(self) -> str:
        return defect_identity(self.kind, self.element)


@dataclass(frozen=True)
class Action:
    step: int
    context: str
    before: str
    after: str
    intent: str
    element: str
    label: str
    outcome: Literal["changed", "unchanged", "failed", "blocked", "observed"]
    effect: Literal["navigation", "content", "focus", "viewport", "observation", "none"] | None = None
    result_context: str | None = None
    fragment_destination_context: str | None = None


class Journey:
    def __init__(self) -> None:
        self.actions: list[Action] = []
        self.evidence: dict[str, Evidence] = {}
        self._attempts: Counter[tuple[str, str, str]] = Counter()
        self._visits: Counter[str] = Counter()
        self._transitions: set[tuple[str, str, str, str]] = set()
        self.stalled_decisions = 0

    def record(self, action: Action) -> None:
        self.actions.append(action)
        # Track actual destinations rather than focus, scroll or changing helper IDs.
        transition = (action.context, action.element, action.result_context or action.context, action.after)
        if (action.outcome == "changed" and action.effect in {"content", "navigation"}
                and transition not in self._transitions):
            self._transitions.add(transition)
            self.stalled_decisions = 0
        elif action.intent == "inspect_text" and action.outcome == "observed":
            already_seen = any(previous.intent == action.intent and previous.context == action.context
                               and previous.label == action.label for previous in self.actions[:-1])
            self.stalled_decisions = self.stalled_decisions + 1 if already_seen else 0
        elif action.intent in {"activate", "back", "wait_for", "finish", "report_issue"} or action.outcome == "blocked":
            self.stalled_decisions += 1
        repeated_view_only = (action.intent == "activate" and action.before == action.after
                              and action.effect in {"focus", "viewport"})
        if action.outcome in {"failed", "unchanged"} or repeated_view_only:
            self._attempts[action.before, action.intent, action.element] += 1
        if action.outcome != "blocked":
            self._visits[action.before] += 1

    def exhausted(self, state: str, intent: str, element: str) -> bool:
        return self._attempts[state, intent, element] >= 2

    def watch(self, kind: EvidenceKind, *, context: str, element: str, step: int,
              label: str, role: str) -> Evidence:
        reference = "ev-" + defect_identity(kind, element)
        return self.evidence.setdefault(reference, Evidence(reference, kind, context, element, step, label, role))

    def find(self, reference: str | None, kind: EvidenceKind | None) -> Evidence | None:
        evidence = self.evidence.get(reference or "")
        return evidence if evidence and evidence.kind == kind else None

    def explored_sections(self) -> list[str]:
        return sorted({fingerprint(a.context, a.label.casefold().strip()) for a in self.actions
                       if a.intent == "inspect_text" and a.outcome == "observed"
                       and a.effect == "observation" and a.context == a.result_context and a.label.strip()})

    def planner_context(self, state: str, persona: str) -> dict:
        instructions = {
            "keyboard": "Try a different reachable control with the keyboard. Preserve focus and avoid pointer actions.",
            "novice": "Look for a plainly labeled alternative or help before repeating the failed action.",
            "power": "Look for a visible alternate route or an advertised shortcut. Avoid repeating the failed action.",
        }
        history = self.actions[-8:]
        recent_failures = [a for a in self.actions if a.before == state and self.exhausted(state, a.intent, a.element)]
        history = list({action.step: action for action in [*history, *recent_failures[-5:]]}.values())
        return {
            "history": [{"step": a.step, "page": a.context, "target": a.label, "action": a.intent,
                         "outcome": a.outcome, "effect": a.effect, "returned_to_same_state": a.before == a.after} for a in history],
            "recovery": instructions[persona] if self._visits[state] >= 2 or self.stalled_decisions >= 2 else None,
            "evidence": [asdict(e) for e in list(self.evidence.values())[-16:]],
        }

