"""Fresh, bounded replay of exact read-only accessibility and responsive probes."""

import asyncio
from collections import defaultdict
from itertools import islice, zip_longest
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError

from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.browser.resources import BrowserCapacityError
from backend.app.detectors.accessibility import _find_axe_script, install_axe, reproduce_focus_drop
from backend.app.detectors.responsive import RESPONSIVE_AUDIT_JS, VIEWPORTS
from backend.app.detectors.states import located, open_state, state_key
from backend.app.security.http_client import http_origin
from backend.app.security.policy_gate import PolicyContext, ProposedAction, evaluate_action
from backend.app.security.redactor import redact_text
from backend.app.security.ssrf import SSRFBlockedError, destination_in_scope

_VIEWPORTS = {name: (width, height, mobile) for name, width, height, mobile in VIEWPORTS}
_AXE_RULES = """async rules => (await axe.run(document, {runOnly: {type:'rule', values:rules}}))
    .violations.flatMap(rule => rule.nodes.map(node => [rule.id, node.target]))"""
_FONT_READY = """() => Promise.race([
    document.fonts.ready.then(() => document.fonts.status === 'loaded'),
    new Promise(resolve => setTimeout(() => resolve(false), 1500)),
])"""
_FALLBACK_FONT = "html *, html *::before, html *::after { font-family: sans-serif !important; }"


def exact_probe_kind(candidate: CandidateFinding) -> str | None:
    detail = candidate.evidence_detail
    if candidate.persona_id == "detector:axe-core" and detail.get("rule_id") and detail.get("target_path"):
        return "exact_axe_target_replay"
    if candidate.persona_id == "detector:keyboard-walker" and detail.get("root_cause") == "keyboard_focus_dropped":
        return "keyboard_focus_drop_replay"
    if candidate.persona_id.startswith("detector:responsive:") and detail.get("viewport") in _VIEWPORTS:
        if detail.get("rule_id") == "target-size" and detail.get("target_path"):
            return "exact_axe_target_replay"
        if detail.get("root_cause") == "horizontal_overflow":
            return "css_viewport_overflow_replay"
    return None


async def replay_exact_probes(run_id: str, entry_url: str, hosts: set[str],
                              candidates: list[CandidateFinding]) -> tuple[dict[int, str], set[int], set[int]]:
    """Return proven candidate indexes, layout checks limited by blocked style assets, and every index that was tried."""
    scope = PolicyContext(mode="observe", allowed_origins=hosts, test_inbox_domains=set(),
                          payment_sandbox_verified=False, live_payment_detected=False)
    routes = defaultdict(lambda: defaultdict(list))
    for index, candidate in enumerate(candidates):
        if not (kind := exact_probe_kind(candidate)):
            continue
        url = candidate.url
        try:
            parsed = urlsplit(url)
            if (parsed.query or parsed.username or parsed.password or redact_text(url) != url
                    or http_origin(url) != http_origin(entry_url) or not destination_in_scope(url, hosts)
                    or not evaluate_action(ProposedAction(action_type="navigate", target_url=url), scope).allowed):
                continue
        except (ValueError, SSRFBlockedError):
            continue
        detail = candidate.evidence_detail
        state = {"url": url, **located(detail)}
        routes[url][detail.get("viewport", "desktop_1440"), state_key(state)].append((state, (index, kind, detail)))
    if not routes:
        return {}, set(), set()
    try:
        axe_source = _find_axe_script()
    except OSError:
        axe_source = None
    proved = {}
    restricted_layout, attempted = set(), set()
    sessions = (group for round_ in zip_longest(*(
        [(url, viewport, rows[0][0], [row[1] for row in rows]) for (viewport, _), rows in variants.items()]
        for url, variants in routes.items()
    )) for group in round_ if group is not None)
    try:
        async with asyncio.timeout(90):
            for number, (url, viewport, state, probes) in enumerate(islice(sessions, 36)):
                width, height, mobile = _VIEWPORTS[viewport]
                spec = BrowserSessionSpec(run_id=run_id, session_id=f"probe_replay_{number}",
                                          allowed_primary_hosts=hosts, read_only=True, record_har=False,
                                          record_video=False, viewport={"width": width, "height": height},
                                          is_mobile=mobile, has_touch=mobile)
                try:
                    async with get_browser_pool().open_session(spec) as session:
                        page = session.page
                        if await open_state(session, state, limit_ms=6000):
                            continue
                        attempted.update(index for index, _, _ in probes)
                        fonts_ready = await page.evaluate(_FONT_READY)
                        if any(event.resource_type in {"stylesheet", "font"}
                               and event.outcome in {"policy_rejected", "third_party_restricted"}
                               for event in session.resources.since(0)):
                            # Both replay layouts otherwise share the same
                            # missing stylesheet or font. Keep the observation
                            # without attributing that geometry to the site.
                            blocked = {index for index, kind, detail in probes
                                       if kind == "css_viewport_overflow_replay" or detail.get("rule_id") == "target-size"}
                            restricted_layout.update(blocked)
                            probes = [item for item in probes if item[0] not in blocked]
                        proved.update(await _match_probes(page, url, probes, width, axe_source, fonts_ready))
                except (BrowserCapacityError, BrowserError, TimeoutError):
                    continue
    except TimeoutError:
        pass
    return proved, restricted_layout, attempted


async def _match_probes(page, url, probes, width, axe_source, fonts_ready):
    rules = sorted({detail["rule_id"] for _, kind, detail in probes if kind == "exact_axe_target_replay"})
    selectors = {detail["selector"] for _, kind, detail in probes if kind == "keyboard_focus_drop_replay" and detail.get("selector")}
    try:
        if rules and axe_source is not None:
            await install_axe(page, axe_source)
            violations = await page.evaluate(_AXE_RULES, rules)
        else:
            violations = []
    except BrowserError:
        violations = []
    overflowing: set[str | None] = set()
    if any(kind == "css_viewport_overflow_replay" for _, kind, _ in probes):
        # The same element must cause it. Another element on the same page is another defect.
        audit = await page.evaluate(RESPONSIVE_AUDIT_JS, width)
        overflowing = {row["selector"] for row in audit["culprits"]} | ({None} if audit["overflowX"] else set())
    focus = await reproduce_focus_drop(page, selectors) if selectors else set()
    if page.url != url:
        return {}
    fallback = []
    if fonts_ready and any(rule == "target-size" for rule, _ in violations):
        # Font metrics can change both the control rectangle and the distance
        # to its neighbors. Use a second layout in the disposable replay page,
        # after every other probe, so size-only candidates cannot confirm on a
        # single local font configuration.
        try:
            await page.add_style_tag(content=_FALLBACK_FONT)
            if await page.evaluate(_FONT_READY):
                fallback = await page.evaluate(_AXE_RULES, ["target-size"])
        except BrowserError:
            pass
    if page.url != url:
        return {}
    result = {}
    for index, kind, detail in probes:
        match = [detail.get("rule_id"), detail.get("target_path")]
        if kind == "exact_axe_target_replay" and match in violations:
            if match[0] != "target-size":
                result[index] = kind
            elif match in fallback:
                result[index] = "target_size_layout_replay"
        elif (kind == "keyboard_focus_drop_replay" and detail.get("selector") in focus
              or kind == "css_viewport_overflow_replay" and detail.get("selector") in overflowing):
            result[index] = kind
    return result
