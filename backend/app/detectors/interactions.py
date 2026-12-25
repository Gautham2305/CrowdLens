"""Press each safe control once and compare what the visitor could perceive before and after.

A control that does nothing, throws, calls a failing endpoint or never stops loading is a product failure. A press that our own
boundary interfered with is not. Each press uses a fresh session, so one failure cannot explain the next.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from PIL import Image, ImageChops
from playwright.async_api import Error as BrowserError

from backend.app.agent.runtime import CandidateFinding
from backend.app.appintel.operators import offered
from backend.app.browser.capabilities import reads as observe_grants
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.browser.resources import BrowserCapacityError
from backend.app.detectors.states import components, located, open_state, state_key
from backend.app.perception.serializer import capture_observation
from backend.app.security.policy_gate import PolicyContext

MAX_PRESSES = 36
PER_STATE = 8
SECONDS = 110.0
BUSY_MS = 8000

# Record effects that leave no trace in the page, such as copying text. Without them a working control would look dead.
WATCH_JS = """() => {
  const seen = window.__clEffects = {count: 0};
  const wrap = (owner, name) => { const original = owner && owner[name]; if (typeof original !== 'function') return;
    try { owner[name] = function (...values) { seen.count++; return original.apply(this, values); }; } catch (e) { /* read-only */ } };
  wrap(window, 'print'); wrap(window, 'open'); wrap(window, 'scrollTo'); wrap(window, 'scroll'); wrap(window, 'alert'); wrap(window, 'confirm');
  wrap(Element.prototype, 'scrollIntoView'); wrap(Element.prototype, 'scrollTo'); wrap(HTMLInputElement.prototype, 'showPicker');
  wrap(HTMLInputElement.prototype, 'click'); wrap(HTMLAnchorElement.prototype, 'click'); wrap(Storage.prototype, 'setItem'); wrap(Storage.prototype, 'removeItem');
  wrap(HTMLMediaElement.prototype, 'play'); wrap(HTMLMediaElement.prototype, 'pause'); wrap(navigator.clipboard && Clipboard.prototype, 'writeText');
  wrap(navigator.clipboard && Clipboard.prototype, 'write'); wrap(window.Navigator && Navigator.prototype, 'share');
}"""

STATE_JS = """(selector) => {
  const path = node => { const parts = []; for (let el = node; el && el.nodeType === 1; el = el.parentElement) {
      if (el.id && document.querySelectorAll('#' + CSS.escape(el.id)).length === 1) { parts.unshift('#' + CSS.escape(el.id)); break; }
      const same = el.parentElement ? [...el.parentElement.children].filter(x => x.tagName === el.tagName) : [el];
      parts.unshift(el.tagName.toLowerCase() + (same.length > 1 ? `:nth-of-type(${same.indexOf(el) + 1})` : '')); }
    return parts.join(' > '); };
  const shown = el => { const box = el.getBoundingClientRect(); return box.width > 0 && box.height > 0
      && el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}); };
  const text = el => (el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 200);
  const target = selector && document.querySelector(selector);
  const active = document.activeElement;
  return {
    url: location.href,
    markup: document.documentElement.outerHTML,
    values: [...document.querySelectorAll('input,select,textarea')].map(el => el.type === 'password' ? el.value.length : [el.value, el.checked].join('|')).join('\\n'),
    dialogs: document.querySelectorAll('dialog[open],:popover-open').length,
    focus: active && active !== document.body && active !== target ? path(active) : '',
    scroll: [scrollX, scrollY], effects: window.__clEffects ? window.__clEffects.count : 0,
    busy: [...document.querySelectorAll('[aria-busy=true],[role=progressbar]:not([aria-valuenow])')].filter(shown).map(path),
    moving: document.getAnimations().filter(a => a.playState === 'running' && a.effect && a.effect.target
        && a.effect.getTiming().iterations === Infinity && shown(a.effect.target)).map(a => path(a.effect.target)),
    alerts: [...document.querySelectorAll('[role=alert]')].filter(shown).map(el => ({selector: path(el), text: text(el)})).filter(a => a.text),
    invalid: document.querySelectorAll('input:invalid,select:invalid,textarea:invalid,[aria-invalid=true]').length,
    box: target ? (box => [box.left, box.top, box.right, box.bottom])(target.getBoundingClientRect()) : null,
    settled: target ? ['aria-selected', 'aria-current', 'aria-pressed', 'aria-checked'].some(a => ['true', 'page', 'step'].includes(target.getAttribute(a))) : false,
  };
}"""


@dataclass
class Press:
    """What one activation did."""

    state: dict[str, Any]
    step: dict[str, str]
    component: str | None = None
    problem: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    screenshot: bytes | None = None


def step_recipe(state: dict[str, Any], step: dict[str, str] | None) -> dict[str, Any] | None:
    """The steps that lead to a state, with the press that caused a failure when there is one."""
    steps = [*(state.get("recipe") or {}).get("steps", []), *([step] if step else [])]
    if not steps:
        return None
    identity = hashlib.sha256("\n".join([state["url"], *(f"{s['role']}|{s['name']}|{s['css']}" for s in steps)]).encode()).hexdigest()[:12]
    return {"id": f"press-{identity}", "steps": steps, "reveals": [] if step else state["recipe"]["reveals"]}


def _moved_outside(before: bytes, after: bytes, box: list[float] | None) -> bool:
    """Pixels changed somewhere other than the control, where a focus ring or a pressed style is expected."""
    first, second = (Image.open(io.BytesIO(data)).convert("RGB") for data in (before, after))
    if first.size != second.size:
        return True
    changed = ImageChops.difference(first, second).point([255 if value > 8 else 0 for value in range(256)] * 3).getbbox()
    if changed is None:
        return False
    return box is None or changed[0] < box[0] - 8 or changed[1] < box[1] - 8 or changed[2] > box[2] + 8 or changed[3] > box[3] + 8


async def _press(session, press: Press) -> None:
    page, target = session.page, session.page.locator(press.step["css"])
    if await target.count() != 1:
        press.problem = "not_found"
        return
    press.component = (await components(page, [press.step["css"]]))[0]
    await target.scroll_into_view_if_needed(timeout=2000)
    await target.hover(timeout=2500)
    await page.wait_for_timeout(250)
    await page.evaluate(WATCH_JS)
    # A screenshot leaves a mark on text fields, so take it before the markup is read. Otherwise every press seems to change the page.
    picture = await page.screenshot(type="png", caret="hide")
    before = await page.evaluate(STATE_JS, press.step["css"])
    await page.wait_for_timeout(350)
    # A page that changes on its own cannot show that a press did nothing.
    restless = _moved_outside(picture, await page.screenshot(type="png", caret="hide"), before["box"])
    before = await page.evaluate(STATE_JS, press.step["css"])
    errors, events, requests = len(session.page_errors), session.resources.position, len(session.response_events)
    session.spec.action_documents = set()
    await target.click(timeout=3000)
    await session.settle(quiet=0.4, limit=4.0)
    await page.wait_for_timeout(300)
    after = await page.evaluate(STATE_JS, press.step["css"])

    def refused() -> list[str]:
        return sorted({f"{event.resource_type}:{event.reason}" for event in session.resources.since(events) if event.reason})

    waited = 0
    waiting = lambda state: [item for item in [*state["busy"], *state["moving"]] if item not in {*before["busy"], *before["moving"]}]  # noqa: E731
    while waiting(after) and not refused() and waited < BUSY_MS:
        await page.wait_for_timeout(500)
        waited += 500
        after = await page.evaluate(STATE_JS, press.step["css"])
    picture_after = await page.screenshot(type="png", caret="hide")
    if refused():
        press.problem, press.detail = "limited", {"refused": refused()}
        return
    failures = [row for row in session.response_events[requests:] if row.get("outcome") == "http_failure"
                and urlsplit(row["url"]).netloc == urlsplit(press.state["url"]).netloc and row["status"] not in {401, 403, 429}]
    thrown = [text for text in session.page_errors[errors:] if not session.resources.caused_by_refusal(text)]
    alerts = [row for row in after["alerts"] if row not in before["alerts"]]
    press.screenshot = picture_after
    if failures:
        press.problem, press.detail = "failed_request", {**failures[0], "alert": alerts[0]["text"] if alerts else None}
    elif thrown:
        press.problem, press.detail = "uncaught_exception", {"pageerror": thrown[0], "root_cause": "uncaught_exception"}
    elif still := waiting(after):
        # Endless motion alone can be decoration. Only a region that declares itself busy is a claim.
        if any(item in after["busy"] for item in still):
            press.problem, press.detail = "stuck_busy", {"root_cause": "stuck_busy", "waited_ms": waited,
                                                         "selector": next(item for item in still if item in after["busy"])}
    elif not before["settled"] and not restless and after["effects"] == before["effects"] and session.resources.position == events and all(
            after[key] == before[key] for key in ("url", "markup", "values", "dialogs", "focus", "scroll", "alerts")) and not _moved_outside(
            picture, picture_after, before["box"]):
        press.problem, press.detail = "unresponsive_control", {"root_cause": "unresponsive_control", "selector": press.step["css"]}


_TEXT = {
    "failed_request": ("{name} calls an endpoint that fails with HTTP {status}", "Pressing \"{name}\" requests {path}, which returns {status}.{alert}"),
    "uncaught_exception": ("{name} throws an error", "Pressing \"{name}\" raises an uncaught exception: {error}"),
    "stuck_busy": ("{name} never finishes loading", "After \"{name}\" is pressed, the page still reports that it is loading {seconds} seconds later."),
    "unresponsive_control": ("{name} does nothing", "Pressing \"{name}\" changed nothing that a visitor can perceive, sent no request and raised no error."),
}


def candidate(press: Press) -> CandidateFinding:
    detail, name = press.detail, press.step["name"]
    title, summary = _TEXT[str(press.problem)]
    values = {"name": name, "status": detail.get("status"), "path": urlsplit(str(detail.get("url") or "")).path,
              "error": str(detail.get("pageerror") or "")[:200], "seconds": BUSY_MS // 1000,
              "alert": f" The page then says \"{detail['alert']}\"." if detail.get("alert") else " The page says nothing about it."}
    # The state for a dead control ends before the press. For the others the press is part of reaching the failure.
    recipe = step_recipe(press.state, None if press.problem == "unresponsive_control" else press.step)
    place = {"recipe": recipe} if recipe else {}
    if press.state.get("disclosure"):
        place["disclosure"] = press.state["disclosure"]
    identified = {"component": press.component} if press.component and press.problem != "failed_request" else {}
    return CandidateFinding(
        category="functional", engine="functional", title=title.format(**values), summary=summary.format(**values), provenance="measured",
        severity_hint="medium", confidence=0.9, url=press.state["url"], step_index=None, persona_id="detector:interactions",
        persona_name="Interaction Probe", device_name="desktop_1440", modality="pointer", screenshot_png=press.screenshot,
        evidence_detail={**{key: value for key, value in detail.items() if value is not None}, "root_cause": detail.get("root_cause") or press.problem,
                         "trigger": press.step, "viewport": "desktop_1440", **identified, **place})


async def probe_interactions(
    *, run_id: str, hosts: set[str], states: list[dict[str, Any]], policy: PolicyContext, seconds: float = SECONDS, max_presses: int = MAX_PRESSES,
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Return product failures and say how much of the interface was pressed, limited or left out."""
    contained = observe_grants.get() is not None
    deadline, slots = time.monotonic() + seconds, asyncio.Semaphore(3)
    presses: list[Press] = []
    unopened: list[dict[str, str]] = []
    offered_count = 0

    def spec(label: str) -> BrowserSessionSpec:
        return BrowserSessionSpec(run_id=run_id, session_id=f"det_press_{label}", allowed_primary_hosts=set(hosts), read_only=True, record_har=False, record_video=False)

    async def survey(index: int, state: dict[str, Any]) -> list[Press]:
        async with slots, get_browser_pool().open_session(spec(f"look{index}")) as session:
            if reason := await open_state(session, state):
                unopened.append({"url": state["url"], "reason": reason})
                return []
            observed = await capture_observation(session.page, include_screenshot=False, reading_mode="thorough")
            return [Press(state, {"role": e.role, "name": " ".join(e.name.split()), "css": e.css})
                    for e in offered(observed, policy, contained=contained, tried=set(), limit=60)]

    async def run(index: int, press: Press) -> None:
        async with slots:
            if time.monotonic() > deadline:
                press.problem = "not_attempted"
                return
            try:
                async with asyncio.timeout(30), get_browser_pool().open_session(spec(str(index))) as session:
                    press.problem = "state_unavailable" if await open_state(session, press.state) else None
                    if press.problem is None:
                        await _press(session, press)
            except (BrowserError, BrowserCapacityError, TimeoutError):
                press.problem = "execution_failed"

    known: set[tuple[str, str, str]] = set()
    unique = list({state_key(state): state for state in states}.values())[:14]
    for found in await asyncio.gather(*(survey(index, state) for index, state in enumerate(unique))):
        offered_count += len(found)
        # The same header appears on every page. Press it once.
        fresh = [press for press in found if (press.step["role"], press.step["name"], press.step["css"]) not in known][:PER_STATE]
        known.update((press.step["role"], press.step["name"], press.step["css"]) for press in fresh)
        presses.extend(fresh)
    skipped = len(presses[max_presses:])
    presses = presses[:max_presses]
    await asyncio.gather(*(run(index, press) for index, press in enumerate(presses)))

    findings = [candidate(press) for press in presses if press.problem in _TEXT]
    limited = [press for press in presses if press.problem == "limited"]
    counts = {name: sum(press.problem == name for press in presses) for name in ("not_attempted", "execution_failed", "state_unavailable", "not_found")}
    with contextlib.suppress(KeyError):
        counts["not_attempted"] += skipped
    return findings, {
        "states": len(unique), "states_unavailable": unopened, "controls_offered": offered_count, "controls_pressed": sum(
            press.problem not in counts for press in presses), "failures": len(findings), **counts,
        "limitations": [{"url": press.state["url"], **located(press.state), "control": press.step["name"], "reason": "restricted_or_unknown_inputs",
                         "blocked": press.detail["refused"]} for press in limited]}
