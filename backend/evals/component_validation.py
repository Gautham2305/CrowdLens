"""Versioned diagnostic scoring. Load the evaluator's catalog outside the worker."""

from collections.abc import Iterable, Mapping
import re

from backend.app.agent.journey import page_context
from backend.app.agent.objectives import ObjectiveContract

RUBRIC = "component-diagnostic-v1"
_RATING_VALUE = re.compile(r"\b(?:\d+(?:[.,]\d+)?\s*(?:stars?\b|/\s*\d|out of\s+\d)|"
                           r"(?:one|two|three|four|five)\s+stars?\b|(?:rating|rated)\s*[:=]\s*\d+)", re.I)


def score_discovery(catalog: Iterable[ObjectiveContract], discovered: Iterable[Mapping],
                    assignments: Iterable[Mapping]) -> dict:
    """Measure objective generation support and allocation separately from navigation."""
    required = {goal.id: goal.destination_context for goal in catalog if goal.kind == "journey"}
    generated = {item.get("destination_context") for item in discovered if item.get("kind") == "journey"}
    assigned = {item.get("destination_context") for item in assignments if item.get("kind") == "journey"}
    return {"denominator": len(required), "generated": [key for key, context in required.items() if context in generated],
            "assigned": [key for key, context in required.items() if context in assigned]}


def score_execution(goal: ObjectiveContract, checkpoint: Mapping | None, *, manifest_verified: bool) -> str:
    """Absence of admissible, independently signed evidence is a nonpass."""
    if not manifest_verified or not checkpoint or goal.kind != "journey":
        return "missing_verified_evidence"
    if checkpoint.get("status") != "completed" or checkpoint.get("outcome_verified") is not True:
        return "execution_or_product_verifier_failed"
    memory = checkpoint.get("memory") or {}
    evidence = memory.get("completion_evidence") or {}
    expected = goal.destination_context
    if evidence.get("entry_context") != page_context(goal.start_url):
        return "wrong_starting_state"
    if evidence.get("result_context") != expected or not evidence.get("result_state"):
        return "wrong_destination"
    if not {condition.evidence_context for condition in goal.completion} <= set(evidence.get("condition_contexts") or []):
        return "completion_condition_unproven"
    if not any(action.get("outcome") == "changed" and action.get("effect") == "navigation"
               and action.get("intent") in {"activate", "navigate", "back"}
               and action.get("result_context") == expected for action in (memory.get("action_history") or [])):
        return "transition_unproven"
    return "pass"


def score_end_to_end(goal: ObjectiveContract, assignment: Mapping, checkpoint: Mapping | None,
                     *, manifest_verified: bool) -> str:
    if assignment.get("kind") != "journey" or assignment.get("destination_context") != goal.destination_context:
        return "assignment_mismatch"
    return score_execution(goal, checkpoint, manifest_verified=manifest_verified)


def score_precision(candidates: Iterable[str], confirmed: Iterable[str], independently_reviewed: Mapping[str, bool]) -> dict:
    """Both frozen census denominators survive unreviewed claims and publication decisions."""
    def tally(identities):
        identities = set(identities)
        reviewed = identities & independently_reviewed.keys()
        return {"supported": sum(independently_reviewed[key] is True for key in reviewed), "denominator": len(identities),
                "reviewed": len(reviewed), "unreviewed": len(identities - reviewed), "complete": identities == reviewed}
    candidates, confirmed = set(candidates), set(confirmed)
    if not confirmed <= candidates:
        raise ValueError("Published confirmations must appear in the signed candidate census.")
    return {"candidate_precision": tally(candidates), "confirmed_precision": tally(confirmed)}


async def review_visual_rating(page, selector: str, mechanism: str) -> str:
    """Review the cited rating observation without relying on the production detector's witness."""
    node = page.locator(selector)
    if await node.count() != 1 or not await node.is_visible():
        return "unresolved"
    proof = await node.evaluate(r"""node => {
        const fromReferences = key => (node.getAttribute(key) || '').trim().split(/\s+/)
            .map(id => document.getElementById(id)?.textContent || '').join(' ');
        const graphic = node instanceof HTMLImageElement && node.complete && node.naturalWidth > 0
            && /rating|stars?/i.test(new URL(node.currentSrc).pathname.split('/').at(-1));
        const stars = [...node.children].map(child => getComputedStyle(child, '::before').content)
            .filter(content => /[★☆⭐]/u.test(content) || /star/i.test(content)).length;
        const names = [node.getAttribute('aria-label'), node.getAttribute('title'), node.getAttribute('alt'),
            fromReferences('aria-labelledby'), fromReferences('aria-describedby'), node.innerText,
            node.previousElementSibling?.innerText, node.nextElementSibling?.innerText].filter(Boolean);
        const glyphs = (node.textContent || '').trim();
        const unicodeCount = /^[★☆⭐\s]{3,12}$/u.test(glyphs) ? [...glyphs.replace(/\s/g,'')].length : 0;
        const vectorCount = [...node.children].filter(el => el.localName === 'svg' &&
            /star/i.test(el.getAttribute('data-icon') || el.querySelector('use')?.getAttribute('href') || '')).length;
        names.push(node.closest('[role=img][aria-label],figure[aria-label]')?.getAttribute('aria-label') || '');
        return {graphic, stars: Math.max(stars, unicodeCount, vectorCount), names};
    }""")
    if mechanism == "asset" and not proof["graphic"] or mechanism == "stars" and proof["stars"] < 3:
        return "unresolved"
    if mechanism not in {"asset", "stars"}:
        return "unresolved"
    if any(_RATING_VALUE.search(name) for name in proof["names"]):
        return "contradicted"
    return "supported" if not any(any(char.isdigit() for char in name) for name in proof["names"]) else "unresolved"
