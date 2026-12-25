"""Engine 3: Accessibility & Keyboard Navigation (axe-core on every state + Keyboard Walker + AX-tree probe)."""

from __future__ import annotations

import asyncio
import contextlib
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from playwright.async_api import Error as BrowserError

from backend.app.agent.journey import defect_identity, element_identity, fingerprint, page_context
from backend.app.agent.runtime import AgentSessionOutcome, CandidateFinding
from backend.app.browser.network import usable_document
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.config import get_settings
from backend.app.detectors.rating import unnamed_visual_ratings
from backend.app.detectors.semantic_states import (
    DISCLOSURES_JS,
    FOCUS_PROBE_JS,
    SELECTOR_FUNCTION,
    VISUAL_HEADING_JS,
    open_native_disclosure,
)
from backend.app.detectors.states import (
    blocked_inputs,
    components,
    depends_on,
    located,
    open_state,
    state_key,
)
from backend.app.perception.serializer import EXTRACT_ELEMENTS_JS

COVERAGE_DISCLOSURE = (
    "Automated axe-core checks + deterministic keyboard walking + AX-tree-only perception probing "
    "cover roughly ~57% of WCAG issue volume (~25-30% of WCAG 2.2 A/AA criteria). "
    "AX-tree-only perception is NOT a substitute for testing with real assistive technologies (NVDA/JAWS/VoiceOver) or disabled human participants."
)

_UNNAMED_ROLES = {"button-name": {"button"}, "link-name": {"link"},
                  "label": {"textbox", "radio", "checkbox", "combobox", "spinbutton", "slider"},
                  "aria-input-field-name": {"textbox", "combobox", "spinbutton", "slider", "listbox"},
                  "select-name": {"combobox", "listbox"}}
AXE_SCAN_JS = """async () => await axe.run(document, { runOnly: { type: 'tag',
    values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa', 'best-practice'] } })"""
MAX_NODES_PER_RULE = 64


async def _canonical_name_targets(page, nodes, rule):
    roles = _UNNAMED_ROLES.get(rule)
    if roles is None:
        return []
    observation = await page.evaluate(EXTRACT_ELEMENTS_JS)
    selectors = [[e["css"], e["role"]] for e in observation["elements"] if e["role"] in roles and e["css"]]
    targets = [node["target"][0] if len(node.get("target", [])) == 1 and isinstance(node["target"][0], str)
               else None for node in nodes]
    return await page.evaluate("""([targets, selectors]) => {
        const lookup = (selector) => { try {
            const nodes = document.querySelectorAll(selector);
            return nodes.length === 1 ? nodes[0] : null;
        } catch { return null; } };
        const canonical = new Map(selectors.map(([selector,role]) => [lookup(selector), [selector,role]]).filter(([node]) => node));
        return targets.map(selector => selector && (canonical.get(lookup(selector)) ?? null));
    }""", [targets, selectors])


WEAK_NAMES = {
    "symbol_only_name": ("A control is named only by a symbol", "Screen readers announce \"{text}\", which does not say what the control does.", "WCAG2.2:1.1.1"),
    "placeholder_only_label": ("A field has no label, only a placeholder", "The words \"{text}\" disappear as soon as someone types.", "WCAG2.2:3.3.2"),
}

# General accessibility rules pass both of these, because each has a name of some kind.
WEAK_NAMES_JS = r"""() => {
  const selector = """ + SELECTOR_FUNCTION + r""";
  const shown = el => el.getClientRects().length && el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
  const words = text => /[\p{L}\p{N}]/u.test(text || '');
  const stated = el => [el.getAttribute('aria-label'), el.title, el.getAttribute('aria-description'),
    ...(el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean).map(id => document.getElementById(id)?.textContent),
    ...[...el.querySelectorAll('img[alt],svg title,[aria-label]')].map(x => x.getAttribute('alt') || x.getAttribute('aria-label') || x.textContent)];
  const rows = [];
  for (const el of document.querySelectorAll('button,a[href],[role=button],[role=link]')) {
    const text = (el.textContent || '').trim();
    if (shown(el) && text && text.length <= 3 && !words(text) && !/^[+\-\u2212]$/.test(text) && !stated(el).some(words) && !el.closest('[aria-hidden=true]'))
      rows.push({root_cause: 'symbol_only_name', selector: selector(el), text});
  }
  for (const el of document.querySelectorAll('input:not([type=hidden],[type=button],[type=submit],[type=reset],[type=image],[type=checkbox],[type=radio]),textarea'))
    if (shown(el) && words(el.placeholder) && !(el.labels && el.labels.length) && !stated(el).some(words) && !el.closest('[aria-hidden=true]'))
      rows.push({root_cause: 'placeholder_only_label', selector: selector(el), text: el.placeholder.slice(0, 60)});
  return rows.slice(0, 20);
}"""


def _find_axe_script() -> str:
    settings = get_settings()
    axe_path = Path(settings.node_engines_dir) / "node_modules" / "axe-core" / "axe.min.js"
    if not axe_path.exists():
        raise FileNotFoundError(f"axe-core bundle missing at {axe_path}")
    return axe_path.read_text(encoding="utf-8")


async def install_axe(page, source: str) -> None:
    # Execute the pinned local bundle through Playwright. Do not add an inline script
    # element or disable the target's CSP to perform the passive local analysis.
    await page.evaluate(source)


async def exact_axe_findings(page, url, violations, *, disclosure=None, limited=None, state=None, viewport="desktop_1440", blocked=None):
    where = located(state) if state else {"disclosure": disclosure} if disclosure else {}
    findings = []
    for violation in violations:
        rule = violation["id"]
        nodes = violation.get("nodes", [])
        if len(nodes) > MAX_NODES_PER_RULE and limited is not None:
            limited.append({"url": url, "rule_id": rule, **where,
                            "reason": "node_evidence_limit", "remaining": len(nodes) - MAX_NODES_PER_RULE})
        selected = nodes[:MAX_NODES_PER_RULE]
        canonical = await _canonical_name_targets(page, selected, rule)
        single = [node["target"][0] if len(node.get("target") or []) == 1 and isinstance(node["target"][0], str) else None
                  for node in selected]
        parts = await components(page, single)
        standards = [tag for tag in violation.get("tags", []) if re.fullmatch(r"wcag\d{3,4}|wcag2\d?a{1,2}", tag)]
        criticality = violation.get("impact")
        severity = "critical" if criticality == "critical" else "high" if criticality == "serious" else "medium"
        for index, node in enumerate(selected):
            target_path = node.get("target") or []
            if not target_path:
                if limited is not None:
                    limited.append({"url": url, "rule_id": rule, "reason": "missing_exact_target"})
                continue
            named = canonical[index] if canonical else None
            selector = single[index]
            identity = fingerprint(page_context(url), rule, target_path, where or None)
            if named and not where:
                selector, role = named
                identity = defect_identity("unnamed_control", element_identity(page_context(url), selector, role))
            detail = {"advisory": not standards, "rule_id": rule, "selector": selector, "target_path": target_path,
                      "component": parts[index], "help": violation.get("help"), "help_url": violation.get("helpUrl"),
                      "failure_summary": (node.get("failureSummary") or "")[:400], **where}
            if rule in {"color-contrast", "target-size"}:
                detail.update(depends_on(blocked or {}, "stylesheet", "font", "image"))
            if rule == "target-size" or viewport != "desktop_1440":
                detail["viewport"] = viewport
            findings.append(CandidateFinding(
                category="accessibility", engine="accessibility", title=("axe-core accessibility rule" if standards else "axe-core best practice") + f" · {violation.get('help', rule)}",
                summary=f"[{rule}] {violation.get('description', '')}", provenance="measured",
                severity_hint=severity, confidence=0.92, url=url, step_index=None, persona_id="detector:axe-core",
                persona_name="Accessibility Engine (axe-core 4.14)", device_name=viewport,
                modality="touch" if viewport.startswith("mobile") else "keyboard_only",
                evidence_detail=detail, canonical_defect=identity,
                standards=standards[:4],
            ))
    return findings


async def _scan_states(run_id, hosts, states, axe_js, base, *, viewport, size, mobile, limits):
    """Scan states that the desktop pass did not cover and return only what is new in them."""
    findings, records = [], []
    spec = BrowserSessionSpec(run_id=run_id, session_id=f"det_a11y_{viewport}_{run_id[:8]}", allowed_primary_hosts=set(hosts),
                              viewport=size, is_mobile=mobile, has_touch=mobile, record_har=False, record_video=False)
    async with get_browser_pool().open_session(spec) as session:
        for state in states:
            url = str(state["url"])
            record = {"url": url, "state_id": state_key(state), "viewport": viewport, "status": "observed", **located(state)}
            records.append(record)
            cursor = session.resources.position
            if reason := await open_state(session, state):
                record["status"] = reason
                continue
            try:
                await install_axe(session.page, axe_js)
                violations = (await session.page.evaluate(AXE_SCAN_JS)).get("violations", [])
                fresh = [{**rule, "nodes": [node for node in rule.get("nodes", [])
                                            if (rule["id"], repr(node.get("target"))) not in base.get(url, set())]} for rule in violations]
                added = await exact_axe_findings(session.page, url, fresh, state=state, viewport=viewport, limited=limits,
                                                 blocked=blocked_inputs(session, cursor))
            except BrowserError:
                record["status"] = "probe_unavailable"
                continue
            record["new_candidates"] = len(added)
            findings.extend(added)
    return findings, records


def observed_semantic_candidate(url, kind, details):
    focus = kind == "keyboard_focus_dropped"
    selector = details["selector"]
    return CandidateFinding(
        category="accessibility", engine="accessibility",
        title="Keyboard focus immediately returned to the document" if focus else "Visual heading has no heading role",
        summary=("A Tab press focused the cited control briefly and browser focus immediately returned to the document."
                 if focus else "The cited visible title is styled as a heading but has no programmatic heading role. Review its intended structure."),
        provenance="observed", severity_hint="medium", confidence=0.85 if focus else 0.65, url=url, step_index=None,
        persona_id="detector:keyboard-walker" if focus else "detector:semantic-heading",
        persona_name="Keyboard Navigation Walker" if focus else "Semantic Heading Check", device_name="desktop_1440",
        modality="keyboard_only", evidence_detail={"root_cause": kind, **details},
        canonical_defect=fingerprint(page_context(url), kind, selector), standards=["WCAG2.2:2.1.1" if focus else "WCAG2.2:1.3.1"],
    )


async def reproduce_focus_drop(page, selectors: set[str], max_tabs: int = 64) -> set[str]:
    matched: set[str] = set()
    probe = await page.evaluate_handle(FOCUS_PROBE_JS)
    try:
        for _ in range(max_tabs):
            await page.keyboard.press("Tab")
            matched.update(row["selector"] for row in await probe.evaluate("tracker => tracker.read()") if row["selector"] in selectors)
            if matched == selectors:
                break
    finally:
        with contextlib.suppress(BrowserError):
            await probe.evaluate("tracker => tracker.close()")
            await probe.dispose()
    return matched


KEYBOARD_CHECK_JS = """
() => {
  const skip = document.querySelector('a[href^="#main"], a[href^="#content"], a.skip, a[class*="skip"]');
  const focusableCount = document.querySelectorAll('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])').length;
  return { has_skip_link: !!skip, has_main: !!document.querySelector("main,[role=main]"), focusable_count: focusableCount };
}
"""

ACTIVE_ELEMENT_FOCUS_JS = """
() => {
  const el = document.activeElement;
  if (!el || el === document.body || el === document.documentElement) return null;
  const st = window.getComputedStyle(el);
  const r = el.getBoundingClientRect();
  return {
    tag: el.tagName.toLowerCase(),
    id: el.id || '',
    text: (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 40),
    outlineStyle: st.outlineStyle,
    outlineWidth: st.outlineWidth,
    boxShadow: st.boxShadow,
    key: `${el.tagName}#${el.id}.${Math.round(r.x)}.${Math.round(r.y)}`,
    selector: (""" + SELECTOR_FUNCTION + """)(el)
  };
}
"""


async def run_accessibility_engine(
    *,
    run_id: str,
    entry_url: str,
    discovered_states: list[dict[str, Any]],
    agent_outcomes: list[AgentSessionOutcome],
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Run axe-core on every unique state + deterministic Tab focus-trap walker + aggregate AX-probe findings."""
    axe_js = _find_axe_script()
    parsed = urlparse(entry_url)
    primary_host = (
        f"{parsed.hostname}:{parsed.port}" if parsed.port else (parsed.hostname or "")
    ).lower()

    findings: list[CandidateFinding] = []
    seen_keys: set[str] = set()

    # Include AX-tree-only probe findings already recorded by agents
    for o in agent_outcomes:
        for cf in o.candidate_findings:
            if cf.engine == "accessibility":
                k = cf.browser_evidence.defect if cf.browser_evidence else f"{cf.url}|{cf.title}"
                if cf.browser_evidence or k not in seen_keys:
                    seen_keys.add(k)
                    findings.append(cf)

    pool = get_browser_pool()
    spec = BrowserSessionSpec(
        run_id=run_id,
        session_id=f"det_a11y_{run_id[:8]}",
        allowed_primary_hosts={primary_host, (parsed.hostname or "").lower()},
        record_har=False,
        record_video=False,
    )

    states_scanned = 0
    observed_urls: list[str] = []
    failed_states = 0
    axe_violations_total = 0
    coverage_limits: list[dict[str, Any]] = []
    interaction_states: list[dict[str, Any]] = []
    plain_states = [state for state in discovered_states if not state.get("recipe")]
    base_by_url: dict[str, set[tuple[str, str]]] = {}

    async with pool.open_session(spec) as sess:
        page = sess.page
        for st in plain_states[:15]:
            url = str(st["url"])
            cursor = sess.resources.position
            try:
                if spec.action_documents is not None:
                    spec.action_documents = {url.split("#", 1)[0]}
                response = await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                if not usable_document(response, page.url, url):
                    failed_states += 1
                    continue
                with contextlib.suppress(Exception):
                    await page.wait_for_load_state("networkidle", timeout=2000)
            except Exception:
                continue

            try:
                await install_axe(page, axe_js)
                axe_res = await page.evaluate(AXE_SCAN_JS)
            except BrowserError:
                failed_states += 1
                continue
            states_scanned += 1
            if page.url == url:
                observed_urls.append(url)
            shot = await page.screenshot(type="png")

            for rating in await unnamed_visual_ratings(page):
                signature = element_identity(page_context(url), rating["selector"], "visual_rating")
                if signature in seen_keys:
                    continue
                seen_keys.add(signature)
                findings.append(CandidateFinding(
                    category="accessibility", engine="accessibility",
                    title="Visual rating has no equivalent text",
                    summary="The visible rating indicator lacks a rating value in its text alternative or nearby text.",
                    provenance="observed", severity_hint="medium", confidence=0.85, url=url, step_index=None,
                    persona_id="detector:ratings", persona_name="Accessible rating check", device_name="desktop_1440",
                    modality="keyboard_only", canonical_defect=defect_identity("rating_missing_alternative", signature),
                    evidence_detail={"root_cause": "rating_missing_alternative", **rating},
                ))

            weak = [row for row in await page.evaluate(WEAK_NAMES_JS) if f"{row['root_cause']}|{url}|{row['selector']}" not in seen_keys]
            for row, component in zip(weak, await components(page, [row["selector"] for row in weak]), strict=True):
                seen_keys.add(f"{row['root_cause']}|{url}|{row['selector']}")
                title, summary, standard = WEAK_NAMES[row["root_cause"]]
                findings.append(CandidateFinding(
                    category="accessibility", engine="accessibility", title=title, summary=summary.format(text=row["text"]), provenance="measured",
                    severity_hint="medium", confidence=0.9, url=url, step_index=None, persona_id="detector:weak-names", persona_name="Name check",
                    device_name="desktop_1440", modality="screen_reader", screenshot_png=shot, standards=[standard],
                    evidence_detail={**row, "viewport": "desktop_1440", **({"component": component} if component else {})}))

            violations = axe_res.get("violations", [])
            axe_violations_total += len(violations)
            base_nodes = {(rule["id"], repr(node.get("target"))) for rule in violations for node in rule.get("nodes", [])}
            base_by_url[url] = base_nodes
            findings.extend(await exact_axe_findings(page, url, violations, limited=coverage_limits,
                                                     state={**st, "recipe": None, "disclosure": None}, blocked=blocked_inputs(sess, cursor)))
            findings.extend(observed_semantic_candidate(url, "visual_heading_no_role", row)
                            for row in await page.evaluate(VISUAL_HEADING_JS))
            pending_disclosures = await page.evaluate(DISCLOSURES_JS)

            # Deterministic Keyboard Walker: check skip-link, focus visibility & focus traps
            kb_meta = await page.evaluate(KEYBOARD_CHECK_JS)
            if not kb_meta["has_skip_link"] and not kb_meta["has_main"] and kb_meta["focusable_count"] >= 4:
                k = f"skip|{url}"
                if k not in seen_keys:
                    seen_keys.add(k)
                    findings.append(
                        CandidateFinding(
                            category="accessibility",
                            engine="accessibility",
                            title="No conventional skip-to-content link observed",
                            summary=f"The check found {kb_meta['focusable_count']} focusable elements without a conventional skip link. Review other bypass mechanisms.",
                            provenance="observed",
                            severity_hint="medium",
                            confidence=0.95,
                            url=url,
                            step_index=None,
                            persona_id="detector:keyboard-walker",
                            persona_name="Keyboard Navigation Walker",
                            device_name="desktop_1440",
                            modality="keyboard_only",
                            screenshot_png=shot,
                            evidence_detail=kb_meta,
                            standards=["WCAG2.2:2.4.1"],
                        )
                    )

            # Walk Tab sequence & detect short focus traps or missing focus indicators
            focus_history: list[str] = []
            invisible_focus_els: list[str] = []
            trapped_at: str | None = None
            max_tabs = min(64, max(6, kb_meta["focusable_count"] + 4))
            focus_probe = await page.evaluate_handle(FOCUS_PROBE_JS)
            try:
                for _ in range(max_tabs):
                    await page.keyboard.press("Tab")
                    for row in await focus_probe.evaluate("tracker => tracker.read()"):
                        if page.url != url:
                            break
                        focus_key = f"focus-drop|{url}|{row['selector']}"
                        if focus_key not in seen_keys:
                            seen_keys.add(focus_key)
                            findings.append(observed_semantic_candidate(url, "keyboard_focus_dropped", row))
                    info = await page.evaluate(ACTIVE_ELEMENT_FOCUS_JS)
                    if info:
                        focus_history.append(info["key"])
                        if (info["outlineStyle"] == "none" or info["outlineWidth"] == "0px") and info["boxShadow"] == "none":
                            invisible_focus_els.append(info["key"])
                        if len(focus_history) >= 9 and len(set(focus_history[-9:])) <= 3 and kb_meta["focusable_count"] > 4:
                            trapped_at = info["selector"]
                            break
            except BrowserError:
                coverage_limits.append({"url": url, "reason": "keyboard_probe_interrupted"})
            finally:
                with contextlib.suppress(BrowserError):
                    await focus_probe.evaluate("tracker => tracker.close()")
                    await focus_probe.dispose()

            if trapped_at:
                k = f"trap|{url}"
                if k not in seen_keys:
                    seen_keys.add(k)
                    findings.append(
                        CandidateFinding(
                            category="accessibility",
                            engine="accessibility",
                            title="Keyboard focus cannot leave a few controls",
                            summary=f"Nine Tab presses in a row reached only {len(set(focus_history[-9:]))} of the page's {kb_meta['focusable_count']} controls.",
                            provenance="observed",
                            severity_hint="medium",
                            confidence=0.65,
                            url=url,
                            step_index=None,
                            persona_id="detector:keyboard-walker",
                            persona_name="Keyboard Navigation Walker",
                            device_name="desktop_1440",
                            modality="keyboard_only",
                            screenshot_png=await page.screenshot(type="png"),
                            evidence_detail={"root_cause": "keyboard_focus_trap", "selector": trapped_at, "cycle": focus_history[-6:]},
                            standards=["WCAG2.2:2.1.2"],
                        )
                    )

            if invisible_focus_els:
                k = f"inv_focus|{url}"
                if k not in seen_keys:
                    seen_keys.add(k)
                    findings.append(
                        CandidateFinding(
                            category="accessibility",
                            engine="accessibility",
                            title="Focused controls without an outline or shadow",
                            summary="Computed styles lacked an outline and shadow. Other indicators such as borders, backgrounds or text decoration need visual review.",
                            provenance="observed",
                            severity_hint="info",
                            confidence=0.60,
                            url=url,
                            step_index=None,
                            persona_id="detector:keyboard-walker",
                            persona_name="Keyboard Navigation Walker",
                            device_name="desktop_1440",
                            modality="keyboard_only",
                            screenshot_png=shot,
                            evidence_detail={"elements": sorted(set(invisible_focus_els))[:8],
                                             "qualitative_observation": True, "root_cause": "focus_style_observation"},
                            standards=["WCAG2.2:2.4.7"],
                        )
                    )

            for selector in pending_disclosures:
                if len(interaction_states) >= 4:
                    coverage_limits.append({"url": url, "reason": "dynamic_state_limit"})
                    break
                record = {"url": url, "selector": selector, "state_id": fingerprint(url, "native_disclosure", selector),
                          "action": "open_native_disclosure", "status": "unavailable"}
                interaction_states.append(record)
                try:
                    if spec.action_documents is not None:
                        spec.action_documents = {url.split("#", 1)[0]}
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=10000)
                    if not usable_document(response, page.url, url) or not await open_native_disclosure(page, selector, url, spec):
                        continue
                    await install_axe(page, axe_js)
                    open_results = (await page.evaluate(AXE_SCAN_JS)).get("violations", [])
                    fresh = [{**violation, "nodes": [node for node in violation.get("nodes", [])
                                if (violation["id"], repr(node.get("target"))) not in base_nodes]} for violation in open_results]
                    additions = await exact_axe_findings(page, url, fresh, disclosure=selector, limited=coverage_limits)
                    findings.extend(additions)
                    record.update(status="observed", new_candidates=len(additions))
                except BrowserError:
                    continue

    # Dialogs, tab panels and wizard steps have no address, and some controls exist only on a small screen.
    recipes = [state for state in discovered_states if state.get("recipe")]
    mobile = [state for state in plain_states if str(state["url"]) in base_by_url][:8]
    hosts = {primary_host, (parsed.hostname or "").lower()}
    passes = []
    if recipes:
        passes.append(_scan_states(run_id, hosts, recipes, axe_js, base_by_url, viewport="desktop_1440",
                                   size={"width": 1440, "height": 900}, mobile=False, limits=coverage_limits))
    if mobile or recipes:
        passes.append(_scan_states(run_id, hosts, mobile + recipes, axe_js, base_by_url, viewport="mobile_390",
                                   size={"width": 390, "height": 844}, mobile=True, limits=coverage_limits))
    known = {(finding.evidence_detail.get("rule_id"), repr(finding.evidence_detail.get("target_path")), finding.url, None)
             for finding in findings}
    for added, records in await asyncio.gather(*passes):
        interaction_states.extend(record for record in records if record.get("recipe"))
        coverage_limits.extend({"url": record["url"], "viewport": record["viewport"], "reason": record["status"]}
                               for record in records if record["status"] != "observed")
        for finding in added:
            detail = finding.evidence_detail
            key = detail.get("rule_id"), repr(detail.get("target_path")), finding.url, (detail.get("recipe") or {}).get("id")
            if key not in known:
                known.add(key)
                findings.append(finding)

    meta = {
        "states_scanned": states_scanned,
        "failed_states": failed_states,
        "observed_urls": observed_urls,
        "axe_violations_total": axe_violations_total,
        "coverage_limits": coverage_limits,
        "interaction_states": interaction_states,
        "mobile_states_scanned": len(mobile),
        "coverage_disclosure": COVERAGE_DISCLOSURE,
    }
    return findings, meta
