"""Open the state that a specialist should inspect.

A state is an address, optionally followed by the presses that discovery proved repeatable. Dialogs, tab panels and
wizard steps have no address, so a specialist that only receives URLs never sees them.
"""

from __future__ import annotations

import contextlib
from collections import defaultdict
from itertools import zip_longest
from typing import Any

from playwright.async_api import Error as BrowserError
from pydantic import ValidationError

from backend.app.agent.journey import fingerprint
from backend.app.appintel.operators import OperatorStep, replay, shows
from backend.app.browser.capabilities import reads as observe_grants
from backend.app.browser.network import usable_document
from backend.app.detectors.semantic_states import SELECTOR_FUNCTION, open_native_disclosure
from backend.app.perception.serializer import capture_observation

MAX_RECIPES = 8

# Describe the component rather than its position. A shared header that is rendered on ten routes keeps one description,
# and two controls with different markup keep two. Text is left out, except for the attributes that identify a control.
COMPONENTS_JS = f"""selectors => {{
  const place = ({SELECTOR_FUNCTION});
  const plain = value => String(value || '').replace(/[0-9a-f]{{8,}}|\\d+/gi, '#').trim().split(/\\s+/).sort().join('.').slice(0, 160);
  const shape = (node, depth) => node.localName + '[' + ['id', 'class', 'role', 'type', 'name', 'data-testid']
      .map(key => plain(node.getAttribute(key))).join('|') + ']' + (node.localName === 'path' ? (node.getAttribute('d') || '').slice(0, 80) : '')
      + (depth ? [...node.children].slice(0, 8).map(child => shape(child, depth - 1)).join(',') : '');
  return selectors.map(selector => {{
    let node;
    try {{ const all = document.querySelectorAll(selector); node = all.length === 1 ? all[0] : null; }} catch {{ return null; }}
    if (!node) return null;
    const chain = [];
    for (let up = node.parentElement; up && up !== document.body && chain.length < 5; up = up.parentElement) {{
      chain.push(up.localName + '.' + plain(up.id) + '.' + plain(up.className?.baseVal ?? up.className));
      if (up.matches('header,nav,main,footer,aside,dialog,[role=dialog]')) break;
    }}
    return {{shape: shape(node, 3), chain: chain.join('<'), place: place(node)}};
  }});
}}"""


async def components(page, selectors: list[str | None]) -> list[str | None]:
    """Return a route-independent identity for each selector that matches exactly one element."""
    try:
        rows = await page.evaluate(COMPONENTS_JS, [selector or ":not(*)" for selector in selectors])
    except BrowserError:
        return [None] * len(selectors)
    return [fingerprint("component", row["shape"], row["chain"]) if row else None for row in rows]


def state_key(state: dict[str, Any]) -> str:
    if state.get("recipe"):
        return fingerprint(state["url"], "recipe", state["recipe"]["id"])
    if state.get("disclosure"):
        return fingerprint(state["url"], "native_disclosure", state["disclosure"])
    return str(state["url"])


def located(state: dict[str, Any]) -> dict[str, Any]:
    """The part of a state that a report needs in order to reach it again."""
    return {key: state[key] for key in ("disclosure", "recipe") if state.get(key)}


def recipe_states(operators: list[dict[str, Any]], limit: int = MAX_RECIPES) -> list[dict[str, Any]]:
    """Turn proven operators into inspectable states and spread the allowance over documents."""
    by_document: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for operator in operators:
        if operator.get("kind") == "content" and operator.get("reveals"):
            by_document[operator["url"]].append({"url": operator["url"], "recipe": {
                "id": operator["id"], "steps": operator["steps"], "reveals": operator["reveals"][:2]}})
    turns = zip_longest(*by_document.values())
    return [state for turn in turns for state in turn if state is not None][:limit]


async def open_state(session, state: dict[str, Any], *, limit_ms: float = 10_000) -> str | None:
    """Reach the state in the given session. Return None when it is ready, or the reason that it is not."""
    page, spec, url = session.page, session.spec, str(state["url"])
    recipe = state.get("recipe")
    spec.action_documents = None
    if recipe:
        try:
            steps = [OperatorStep(**step) for step in recipe["steps"]]
            await page.goto("about:blank")
            if not await replay(session, page, url, steps, contained=observe_grants.get() is not None, limit_ms=limit_ms):
                return "interaction_state_unavailable"
            observed = await capture_observation(page, include_screenshot=False, reading_mode="thorough")
        except (BrowserError, ValidationError):
            return "interaction_state_unavailable"
        # A recipe without a reveal ends with the press that a finding is about.
        return None if not recipe["reveals"] or any(shows(observed, reveal) for reveal in recipe["reveals"]) else "interaction_state_changed"
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=limit_ms)
        if not usable_document(response, page.url, url):
            return "document_unavailable"
        with contextlib.suppress(BrowserError):
            await page.wait_for_load_state("networkidle", timeout=1500)
        if state.get("disclosure") and not await open_native_disclosure(page, state["disclosure"], url, spec):
            return "interaction_state_unavailable"
    except BrowserError:
        return "document_unavailable"
    return None


def blocked_inputs(session, after: int) -> dict[str, int]:
    """Count what this visit could not load for a reason that is ours or unknown, by resource type."""
    events = session.resources.since(after)
    counts: dict[str, int] = {}
    for event in events:
        if event.outcome not in {"response_ok", "http_failure", "browser_cancelled"}:
            counts[event.resource_type] = counts.get(event.resource_type, 0) + 1
    if session.resources.position - after != len(events):
        counts["journal_truncated"] = 1
    return counts


def depends_on(blocked: dict[str, int], *needs: str) -> dict[str, Any]:
    """Mark a candidate as a testing limitation when its evidence rests on an input that never arrived."""
    missing = sorted(kind for kind in blocked if kind in needs or kind == "journal_truncated")
    return {"testing_limitation": True, "reason": "restricted_or_unknown_inputs", "blocked_inputs": missing} if missing else {}


LAYOUT = ("stylesheet", "font", "image", "script")
SCRIPTED = ("script", "fetch", "xhr", "document")
