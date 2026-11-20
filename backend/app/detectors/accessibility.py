"""Engine 3: Accessibility & Keyboard Navigation (axe-core on every state + Keyboard Walker + AX-tree probe)."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from backend.app.agent.runtime import AgentSessionOutcome, CandidateFinding
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.config import get_settings

COVERAGE_DISCLOSURE = (
    "Automated axe-core checks + deterministic keyboard walking + AX-tree-only perception probing "
    "cover roughly ~57% of WCAG issue volume (~25-30% of WCAG 2.2 A/AA criteria). "
    "AX-tree-only perception is NOT a substitute for testing with real assistive technologies (NVDA/JAWS/VoiceOver) or disabled human participants."
)


def _find_axe_script() -> str:
    settings = get_settings()
    axe_path = Path(settings.node_engines_dir) / "node_modules" / "axe-core" / "axe.min.js"
    if not axe_path.exists():
        raise FileNotFoundError(f"axe-core bundle missing at {axe_path}")
    return axe_path.read_text(encoding="utf-8")


KEYBOARD_CHECK_JS = """
() => {
  const skip = document.querySelector('a[href^="#main"], a[href^="#content"], a.skip, a[class*="skip"]');
  const focusableCount = document.querySelectorAll('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])').length;
  return { has_skip_link: !!skip, focusable_count: focusableCount };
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
    key: `${el.tagName}#${el.id}.${Math.round(r.x)}.${Math.round(r.y)}`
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
                k = f"{cf.url}|{cf.title}"
                if k not in seen_keys:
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
    axe_violations_total = 0

    async with pool.open_session(spec) as sess:
        page = sess.page
        for st in discovered_states[:15]:
            url = str(st["url"])
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                with contextlib.suppress(Exception):
                    await page.wait_for_load_state("networkidle", timeout=2000)
            except Exception:
                continue

            states_scanned += 1
            await page.add_script_tag(content=axe_js)
            axe_res = await page.evaluate(
                """async () => await axe.run(document, { runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa', 'best-practice'] } })"""
            )
            shot = await page.screenshot(type="png")

            for v in axe_res.get("violations", []):
                axe_violations_total += 1
                rule_id = v["id"]
                impact = v.get("impact", "moderate")
                sev = "critical" if impact == "critical" else ("high" if impact == "serious" else "medium")
                k = f"axe|{url}|{rule_id}"
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                nodes_sample = [n.get("html", "")[:140] for n in v.get("nodes", [])[:3]]
                wcag_tags = [t for t in v.get("tags", []) if t.startswith("wcag")]
                findings.append(
                    CandidateFinding(
                        category="accessibility",
                        engine="accessibility",
                        title=f"WCAG / axe-core violation: {v.get('help', rule_id)}",
                        summary=f"[{rule_id}] {v.get('description', '')} Affected nodes: {len(v.get('nodes', []))}",
                        provenance="measured",
                        severity_hint=sev,
                        confidence=0.99,
                        url=url,
                        step_index=None,
                        persona_id="detector:axe-core",
                        persona_name="Accessibility Engine (axe-core 4.14)",
                        device_name="desktop_1440",
                        modality="keyboard_only",
                        screenshot_png=shot,
                        evidence_detail={"rule_id": rule_id, "helpUrl": v.get("helpUrl"), "nodes": nodes_sample},
                        standards=wcag_tags[:4] or [rule_id],
                    )
                )

            # Deterministic Keyboard Walker: check skip-link, focus visibility & focus traps
            kb_meta = await page.evaluate(KEYBOARD_CHECK_JS)
            if not kb_meta["has_skip_link"] and kb_meta["focusable_count"] >= 4:
                k = f"skip|{url}"
                if k not in seen_keys:
                    seen_keys.add(k)
                    findings.append(
                        CandidateFinding(
                            category="accessibility",
                            engine="accessibility",
                            title="Missing 'Skip to main content' keyboard navigation link",
                            summary=f"Page {url} has {kb_meta['focusable_count']} focusable elements without a skip link.",
                            provenance="measured",
                            severity_hint="medium",
                            confidence=0.95,
                            url=url,
                            step_index=None,
                            persona_id="detector:keyboard-walker",
                            persona_name="Keyboard Navigation Walker",
                            device_name="desktop_1440",
                            modality="keyboard_only",
                            screenshot_png=shot,
                            standards=["WCAG2.2:2.4.1"],
                        )
                    )

            # Walk Tab sequence & detect short focus traps or missing focus indicators
            focus_history: list[str] = []
            invisible_focus_els: list[str] = []
            trap_detected = False
            max_tabs = min(30, max(6, kb_meta["focusable_count"] + 4))
            for _ in range(max_tabs):
                await page.keyboard.press("Tab")
                info = await page.evaluate(ACTIVE_ELEMENT_FOCUS_JS)
                if info:
                    focus_history.append(info["key"])
                    if (info["outlineStyle"] == "none" or info["outlineWidth"] == "0px") and info["boxShadow"] == "none":
                        invisible_focus_els.append(info["key"])
                    # Trap detection: repeating identical small sub-cycle of length <= 3 over 9 consecutive tabs
                    if len(focus_history) >= 9:
                        tail = focus_history[-9:]
                        if len(set(tail)) <= 3 and kb_meta["focusable_count"] > 4:
                            trap_detected = True
                            break

            if trap_detected:
                k = f"trap|{url}"
                if k not in seen_keys:
                    seen_keys.add(k)
                    findings.append(
                        CandidateFinding(
                            category="accessibility",
                            engine="accessibility",
                            title="Keyboard focus trap detected during Tab traversal",
                            summary=f"Keyboard focus cycled repeatedly inside <=3 elements on {url}: {focus_history[-6:]}",
                            provenance="measured",
                            severity_hint="critical",
                            confidence=0.96,
                            url=url,
                            step_index=None,
                            persona_id="detector:keyboard-walker",
                            persona_name="Keyboard Navigation Walker",
                            device_name="desktop_1440",
                            modality="keyboard_only",
                            screenshot_png=await page.screenshot(type="png"),
                            evidence_detail={"cycle": focus_history[-6:]},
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
                            title="Invisible keyboard focus outline on interactive element(s)",
                            summary=f"Focus ring outline/shadow suppressed (`outline: none`) on {len(set(invisible_focus_els))} focused element(s) at {url}.",
                            provenance="measured",
                            severity_hint="medium",
                            confidence=0.94,
                            url=url,
                            step_index=None,
                            persona_id="detector:keyboard-walker",
                            persona_name="Keyboard Navigation Walker",
                            device_name="desktop_1440",
                            modality="keyboard_only",
                            screenshot_png=shot,
                            evidence_detail={"elements": sorted(set(invisible_focus_els))[:5]},
                            standards=["WCAG2.2:2.4.7"],
                        )
                    )

    meta = {
        "states_scanned": states_scanned,
        "axe_violations_total": axe_violations_total,
        "coverage_disclosure": COVERAGE_DISCLOSURE,
    }
    return findings, meta
