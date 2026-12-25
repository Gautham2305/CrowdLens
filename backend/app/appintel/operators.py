"""Press safe controls on observed pages and record what each one reveals.

Links alone describe a document tree. Most applications also have menus, dialogs, tabs and tools that no link reaches.
A result counts only when a second fresh page shows the same thing, so a rotating banner cannot become an objective.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import re
import time
from collections.abc import Callable
from urllib.parse import urldefrag, urlsplit

from playwright.async_api import Error as BrowserError
from pydantic import BaseModel, ConfigDict, Field

from backend.app.agent.completion import normalize_visible_text
from backend.app.browser.network import origin_response
from backend.app.perception.serializer import LOCAL_CONTROL_JS, PRESSABLE_JS, PageObservation, capture_observation
from backend.app.security.policy_gate import PolicyContext, ProposedAction, evaluate_action
from backend.app.security.redactor import redact_text

MAX_PRESSES = 32
MAX_DOCUMENTS = 8
MAX_DEPTH = 2
PRESSES_PER_PAGE = 8
SECONDS = 80.0
_LOADING = re.compile(r"load|wait|progress|spinner|please", re.IGNORECASE)


class OperatorStep(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    role: str
    name: str
    css: str


class Operator(BaseModel):
    """A reproducible way to reach a state that has no address of its own."""

    model_config = ConfigDict(extra="forbid")
    id: str
    source_state: str
    url: str
    steps: list[OperatorStep] = Field(min_length=1, max_length=MAX_DEPTH)
    reveals: list[str] = Field(default_factory=list, max_length=4)
    destination_url: str | None = None
    kind: str = "content"


def reveal_items(observation: PageObservation) -> dict[str, str]:
    """Name what a visitor can perceive now, as `kind|text`, keyed by its normalized form."""
    items: dict[str, str] = {}
    for heading in observation.headings:
        items.setdefault("heading|" + normalize_visible_text(heading), f"heading|{heading}")
    for element in observation.elements:
        if element.name and not element.is_sensitive:
            items.setdefault(f"{element.role}|{normalize_visible_text(element.name)}", f"{element.role}|{element.name}")
    for line in observation.visible_text.splitlines():
        text = re.sub(r"^\[\w+\] ", "", line).strip()
        items.setdefault("text|" + normalize_visible_text(text), f"text|{text}")
    return items


def shows(observation: PageObservation, reveal: str) -> bool:
    kind, _, name = reveal.partition("|")
    return f"{kind}|{normalize_visible_text(name)}" in reveal_items(observation)


def _usable(reveal: str) -> bool:
    kind, _, name = reveal.partition("|")
    if not 2 <= len(name) <= 100 or "|" in name or "\n" in name or redact_text(name) != name or _LOADING.search(name):
        return False
    # Free text with digits is often a clock, a counter or a price that changes between visits.
    # Persona reading modes shorten a block after twelve words.
    return kind != "text" or (12 <= len(name) and len(name.split()) <= 12 and not re.search(r"\d", name))


def _rank(reveal: str) -> tuple[int, int]:
    kind, _, name = reveal.partition("|")
    order = {"heading": 0, "textbox": 1, "searchbox": 1, "combobox": 2, "link": 4, "text": 5}
    return order.get(kind, 3), len(name)


def offered(observation: PageObservation, policy: PolicyContext, *, contained: bool, tried: set[tuple[str, str]], limit: int = PRESSES_PER_PAGE) -> list:
    """The controls that policy allows us to press, the most promising first."""
    chosen = []
    for element in observation.elements:
        name = " ".join(element.name.split())
        if (not (element.panel_control or contained and element.pressable) or element.disabled or element.is_sensitive or element.is_payment
                or not 1 <= len(name) <= 100 or "|" in name or (element.role, normalize_visible_text(name)) in tried):
            continue
        proposed = ProposedAction("click", observation.url, name, element.role, observed_panel_control=element.panel_control,
                                  effects_contained=contained and element.pressable, is_form_submit=element.type == "submit")
        if evaluate_action(proposed, policy).allowed:
            chosen.append(element)
    # Controls that announce hidden content come first, then the main region, then the rest.
    return sorted(chosen, key=lambda e: (not (e.expanded == "false" or e.role in {"tab", "summary", "menuitem"}),
                                         e.landmark != "main", not e.in_viewport))[:limit]


async def replay(session, page, url: str, steps: list[OperatorStep], *, contained: bool, limit_ms: float = 8000) -> bool:
    """Open the address and press the recorded controls in order. Stop at the first one that no longer matches."""
    response = await page.goto(url, wait_until="domcontentloaded", timeout=limit_ms)
    if response is not None and origin_response(response.url, response.status) != "response_ok":
        return False
    with contextlib.suppress(BrowserError):
        await page.wait_for_load_state("networkidle", timeout=1500)
    for step in steps:
        target = page.locator(step.css)
        if await target.count() != 1:
            target = page.get_by_role(step.role, name=step.name, exact=True)
            if await target.count() != 1:
                return False
        predicate = PRESSABLE_JS if contained else LOCAL_CONTROL_JS
        if not await target.evaluate("el => (" + predicate + ")(el)" + (" || (" + LOCAL_CONTROL_JS + ")(el)" if contained else "")):
            return False
        # The request gate refuses every document that this press was not expected to open.
        session.spec.action_documents = set()
        await target.click(timeout=2500)
        await session.settle(quiet=0.25, limit=2.0)
        await page.wait_for_timeout(120)
    return True


async def explore_operators(
    open_session: Callable, states: list[dict], policy: PolicyContext, *, contained: bool, extra_secrets: tuple[str, ...] = (),
    seconds: float = SECONDS,
) -> tuple[list[Operator], dict]:
    """Search breadth first over documents, then one level into whatever the first press revealed."""
    deadline = time.monotonic() + seconds
    documents: dict[str, dict] = {}
    for state in states:
        documents.setdefault(state["url"] if urlsplit(state["url"]).fragment.startswith(("/", "!")) else urldefrag(state["url"]).url, state)
    frontier: list[tuple[dict, str, list[OperatorStep]]] = [(state, url, []) for url, state in list(documents.items())[:MAX_DOCUMENTS]]
    known = set(documents) | {state["url"] for state in states}
    tried: set[tuple[str, str]] = set()
    found: list[Operator] = []
    presses = inert = unstable = 0
    seen_reveals: set[str] = set()

    async def look(url: str, steps: list[OperatorStep]) -> PageObservation | None:
        async with open_session() as session:
            try:
                if not await replay(session, session.page, url, steps, contained=contained):
                    return None
                return await capture_observation(session.page, include_screenshot=False, reading_mode="thorough", extra_secrets=extra_secrets)
            except BrowserError:
                return None

    while frontier and presses < MAX_PRESSES and time.monotonic() < deadline:
        state, url, path = frontier.pop(0)
        before, again = await asyncio.gather(look(url, path), look(url, path))
        if before is None or again is None:
            continue
        if not path:
            stable = {normalize_visible_text(h) for h in again.headings}
            state["stable_headings"] = [h for h in before.headings if normalize_visible_text(h) in stable]
        baseline = reveal_items(before) | reveal_items(again)
        for element in offered(before, policy, contained=contained, tried=tried):
            if presses >= MAX_PRESSES or time.monotonic() >= deadline:
                break
            name = " ".join(element.name.split())
            tried.add((element.role, normalize_visible_text(name)))
            steps = [*path, OperatorStep(role=element.role, name=name, css=element.css)]
            presses += 1
            first, second = await asyncio.gather(look(url, steps), look(url, steps))
            if first is None or second is None:
                continue
            identity = hashlib.sha256("\n".join([url, *(f"{s.role}|{s.name}|{s.css}" for s in steps)]).encode()).hexdigest()[:12]
            record = Operator(id=f"operator-{identity}", source_state=state["state_signature"], url=url, steps=steps)
            if first.url != before.url:
                same_site = urlsplit(first.url)[:2] == urlsplit(url)[:2]
                if first.url == second.url and same_site and first.url not in known:
                    known.add(first.url)
                    both = reveal_items(first).keys() & reveal_items(second).keys()
                    fresh = sorted((v for k, v in reveal_items(first).items() if k in both and k not in baseline and _usable(v)), key=_rank)
                    named = [value for value in fresh if not value.startswith("text|")]
                    if named:
                        found.append(record.model_copy(update={"destination_url": first.url, "kind": "navigation", "reveals": named[:4]}))
                continue
            both = reveal_items(first).keys() & reveal_items(second).keys()
            fresh = sorted((value for key, value in reveal_items(first).items() if key in both and key not in baseline and _usable(value)),
                           key=_rank)
            if not fresh:
                changed = reveal_items(first).keys() - baseline.keys()
                unstable, inert = unstable + bool(changed), inert + (not changed)
                continue
            if fresh[0] in seen_reveals:
                continue
            seen_reveals.update(fresh[:4])
            found.append(record.model_copy(update={"reveals": fresh[:4]}))
            if len(steps) < MAX_DEPTH:
                frontier.append((state, url, steps))
    return found, {"presses": presses, "revealed": len(found), "inert": inert, "unstable": unstable,
                   "documents": min(len(documents), MAX_DOCUMENTS), "stopped_early": bool(frontier) and presses < MAX_PRESSES}
