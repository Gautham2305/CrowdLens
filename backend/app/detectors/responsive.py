"""Engine 4: Mobile, Tablet & Desktop Responsiveness, Overflow & elementFromPoint Occlusion."""

from __future__ import annotations

import asyncio
from functools import partial
from typing import Any
from urllib.parse import urlparse

from playwright.async_api import Error as BrowserError

from backend.app.agent.journey import fingerprint, page_context
from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.detectors.accessibility import _find_axe_script, install_axe
from backend.app.detectors.semantic_states import SELECTOR_FUNCTION
from backend.app.detectors.states import LAYOUT, blocked_inputs, components, depends_on, located, open_state, state_key

VIEWPORTS: tuple[tuple[str, int, int, bool], ...] = (
    ("reflow_320", 320, 640, True),
    ("mobile_390", 390, 844, True),
    ("tablet_768", 768, 1024, True),
    ("desktop_1440", 1440, 900, False),
)

RESPONSIVE_AUDIT_JS = r"""
async (expectedVw) => {
  const select = (""" + SELECTOR_FUNCTION + r""");
  const still = () => Promise.race([
    Promise.allSettled(document.getAnimations().filter(a => a.effect?.getTiming().iterations !== Infinity).map(a => a.finished)),
    new Promise(done => setTimeout(done, 1200))]);
  await still();
  const vw = document.documentElement.clientWidth || window.innerWidth, vh = window.innerHeight;
  const scrollWidth = Math.max(document.documentElement.scrollWidth, document.body?.scrollWidth || 0);
  const overflowX = scrollWidth > vw + 2;
  const shown = el => el.checkVisibility ? el.checkVisibility({opacityProperty: true, visibilityProperty: true}) : !!el.getClientRects().length;

  // Name the outermost element that leaves the page. Its parent still fits, so it is where the width comes from.
  const culprits = [];
  if (overflowX) {
    const limit = vw - scrollX + 2;
    const clipped = el => { for (let up = el.parentElement; up && up !== document.documentElement; up = up.parentElement) {
      if (up === document.body) break;
      if (getComputedStyle(up).overflowX !== 'visible' && up.getBoundingClientRect().right <= limit) return true;
    } return false; };
    for (const el of document.querySelectorAll('body *')) {
      const box = el.getBoundingClientRect();
      if (culprits.length >= 5 || box.right <= limit || !box.width || !box.height || !shown(el) || clipped(el)) continue;
      const parent = el.parentElement.getBoundingClientRect();
      if (el.parentElement !== document.body && parent.right > limit) continue;
      culprits.push({selector: select(el), right: Math.round(box.right + scrollX), width: Math.round(box.width)});
    }
    culprits.sort((a, b) => b.right - a.right);
  }

  // An open dialog scrolls inside itself, so its content can be cut off while the page still fits.
  let container = null;
  for (const box of overflowX ? [] : document.querySelectorAll('dialog[open],[role=dialog],[role=alertdialog]')) {
    if (!shown(box) || box.scrollWidth <= box.clientWidth + 2) continue;
    const edge = box.getBoundingClientRect().left + box.clientLeft + box.clientWidth + 2;
    const wide = [...box.querySelectorAll('*')].filter(el => shown(el) && el.getBoundingClientRect().right > edge
        && (el.parentElement === box || el.parentElement.getBoundingClientRect().right <= edge));
    if (!wide.length) continue;
    container = {selector: select(box), scrollWidth: box.scrollWidth, clientWidth: box.clientWidth};
    culprits.push(...wide.slice(0, 5).map(el => ({selector: select(el), right: Math.round(el.getBoundingClientRect().right),
        width: Math.round(el.getBoundingClientRect().width)})));
    break;
  }

  const occluded = [], samples = [.1, .5, .9];
  const controls = [...document.querySelectorAll('a[href], button, input:not([type="hidden"]), select, textarea')].slice(0, 400);
  const startX = scrollX, startY = scrollY;
  let moves = 0;
  for (const [index, el] of controls.entries()) {
    const st = getComputedStyle(el);
    if (el.disabled || el.closest('[inert],[aria-hidden=true]') || st.pointerEvents === 'none' || !shown(el)) continue;
    let r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4 || r.right <= 0 || r.left >= vw) continue;
    const points = () => samples.flatMap(x => samples.map(y => [r.left + x * r.width, r.top + y * r.height]))
        .filter(([x, y]) => x >= 0 && y >= 0 && x < vw && y < vh);
    const strangers = () => points().map(([x, y]) => [x, y, document.elementFromPoint(x, y)])
        .filter(([, , hit]) => hit && hit !== el && !el.contains(hit) && !hit.contains(el) && !(el.labels && [...el.labels].some(l => l.contains(hit))));
    if (r.top < 0 || r.bottom > vh || strangers().length) {
      // A control that can be scrolled clear of a fixed bar is usable. Judge the best position it can reach.
      if (moves++ > 60) continue;
      el.scrollIntoView({block: 'center', behavior: 'instant'});
      r = el.getBoundingClientRect();
    }
    const covered = strangers(), total = points().length;
    if (total < 5 || covered.length / total < 0.5) continue;
    const over = covered.map(([, , hit]) => hit).find(hit => {
      for (let up = hit; up && !up.contains(el); up = up.parentElement) {
        const s = getComputedStyle(up);
        if (Number(s.opacity) > 0.2 && (s.backgroundImage !== 'none' || !/rgba\(.*, 0\)|transparent/.test(s.backgroundColor)
            || up.matches('img,video,canvas,svg,iframe'))) return true;
      } return false; });
    let holder = over || covered[0][2];
    // Name the whole bar and not one of its buttons, but never a wrapper that does not itself reach the covered control.
    const [px, py] = (covered.find(([, , hit]) => hit === holder) || covered[0]).slice(0, 2);
    const reaches = node => { const b = node.getBoundingClientRect(); return b.left <= px && px <= b.right && b.top <= py && py <= b.bottom; };
    while (holder.parentElement && !holder.parentElement.contains(el) && reaches(holder.parentElement)) holder = holder.parentElement;
    const position = [holder, over].filter(Boolean).map(node => getComputedStyle(node).position).find(p => ['fixed', 'sticky', 'absolute'].includes(p)) || 'static';
    const dialog = holder.closest('dialog,[role=dialog],[aria-modal=true]') || holder.querySelector('dialog,[role=dialog],[aria-modal=true]');
    const label = node => (node.innerText || node.getAttribute('aria-label') || node.id || node.tagName).trim().replace(/\s+/g, ' ').slice(0, 50);
    occluded.push({ target: label(el), target_index: index, selector: select(el), occluded_by: label(holder), occluder: select(holder),
      occluder_kind: dialog ? 'modal' : over ? position : 'transparent', covered_samples: covered.length, samples: total,
      cx: Math.round(r.left + r.width / 2), cy: Math.round(r.top + r.height / 2) });
  }
  scrollTo({left: startX, top: startY, behavior: 'instant'});
  return { overflowX, scrollWidth, vw, configuredWidth: expectedVw, culprits, container, occluded };
}
"""

TARGET_SIZE_JS = """async () => (await axe.run(document, {runOnly:{type:'rule',values:['target-size']}}))
  .violations.flatMap(rule => rule.nodes.map(node => ({ target: node.target, sample: node.html.slice(0,180) })))"""


async def run_responsive_engine(
    *,
    run_id: str,
    entry_url: str,
    discovered_states: list[dict[str, Any]],
    completed_urls: set[str] | None = None,
    coverage_limits: list[dict[str, Any]] | None = None,
) -> list[CandidateFinding]:
    """Audit Mobile, Tablet & Desktop viewports for overflow, occlusion, and touch-target failures."""
    parsed = urlparse(entry_url)
    primary_host = (
        f"{parsed.hostname}:{parsed.port}" if parsed.port else (parsed.hostname or "")
    ).lower()
    pool = get_browser_pool()
    axe_source = _find_axe_script()

    async def inspect(vp_name: str, width: int, height: int, is_mobile: bool):
        findings: list[CandidateFinding] = []
        limits: list[dict[str, Any]] = []
        observed_viewports: dict[str, set[int]] = {}
        spec = BrowserSessionSpec(
            run_id=run_id,
            session_id=f"det_resp_{vp_name}_{run_id[:6]}",
            viewport={"width": width, "height": height},
            has_touch=is_mobile,
            is_mobile=is_mobile,
            allowed_primary_hosts={primary_host, (parsed.hostname or "").lower()},
            record_har=False,
            record_video=False,
        )
        async with pool.open_session(spec) as sess:
            page = sess.page
            for st in _inspected(discovered_states):
                url, where, key = str(st["url"]), located(st), state_key(st)
                cursor = sess.resources.position
                if reason := await open_state(sess, st, limit_ms=15000):
                    limits.append({"url": url, "viewport": vp_name, **where, "reason": reason})
                    continue
                try:
                    res = await page.evaluate(RESPONSIVE_AUDIT_JS, width)
                    parts = await components(page, [row["selector"] for row in [*res["culprits"][:1], *res["occluded"][:6]]]
                                             + [row["occluder"] for row in res["occluded"][:6]])
                except BrowserError:
                    limits.append({"url": url, "viewport": vp_name, **where, "reason": "layout_probe_unavailable"})
                    continue
                if page.url == url:
                    observed_viewports.setdefault(key, set()).add(width)
                if abs(res["vw"] - width) > 2:
                    limits.append({"url": url, "viewport": vp_name, "configured_width": width,
                                   "css_viewport_width": res["vw"], "reason": "different_css_viewport"})
                limitation = depends_on(blocked_inputs(sess, cursor), *LAYOUT)
                if limitation:
                    limits.append({"url": url, "viewport": vp_name, **limitation})
                shot: bytes | None = None

                report = partial(_report, findings, vp_name, is_mobile, url, {**limitation, "viewport": vp_name, **where})

                if res["overflowX"] or res["container"]:
                    shot = await page.screenshot(type="png")
                    culprit, box = res["culprits"][0] if res["culprits"] else {}, res["container"] or {}
                    cause = f" The outermost element that leaves the page is {culprit['selector']}, {culprit['width']}px wide." if culprit else ""
                    report(f"Horizontal overflow at {width}px ({vp_name})",
                           f"{'The open dialog' if box else 'The page'} scrolls sideways: content is {box.get('scrollWidth', res['scrollWidth'])}px "
                           f"wide in {box.get('clientWidth', res['vw'])}px.{cause}",
                           {"root_cause": "horizontal_overflow", "scrollWidth": res["scrollWidth"], "css_viewport_width": res["vw"],
                            "selector": culprit.get("selector"), "culprit": culprit or None, "container": box.get("selector"), "component": parts[0] if culprit else None},
                           severity_hint="medium", confidence=0.95, screenshot_png=shot)

                offset = 1 if res["culprits"] else 0
                for position, occ in enumerate(res["occluded"][:6]):
                    if occ["occluder_kind"] in {"modal", "transparent"}:
                        # An open dialog is meant to cover the page. A see-through layer needs a person to judge its effect.
                        limits.append({"url": url, "viewport": vp_name, "reason": f"{occ['occluder_kind']}_layer_over_control"})
                        continue
                    shot = shot or await page.screenshot(type="png")
                    report(f"Control '{occ['target']}' is covered at {vp_name}",
                           f"'{occ['occluded_by']}' covers {occ['covered_samples']} of {occ['samples']} points on the control, "
                           "and scrolling does not clear it.",
                           {"root_cause": "control_occluded", **occ, "component": parts[offset + position],
                            "occluder_component": parts[offset + len(res["occluded"][:6]) + position]},
                           severity_hint="medium", confidence=0.7, screenshot_png=shot)

                if not is_mobile or width < 390:
                    continue
                try:
                    await install_axe(page, axe_source)
                    targets = await page.evaluate(TARGET_SIZE_JS)
                except BrowserError:
                    limits.append({"url": url, "viewport": vp_name, "reason": "target_size_probe_unavailable"})
                    continue
                if len(targets) > 32:
                    limits.append({"url": url, "viewport": vp_name, "reason": "target_size_evidence_limit", "remaining": len(targets) - 32})
                single = [row["target"][0] if len(row["target"]) == 1 and isinstance(row["target"][0], str) else None for row in targets[:32]]
                for row, selector, part in zip(targets, single, await components(page, single), strict=False):
                    report(f"Touch target size and spacing at {vp_name}",
                           "The automated rule flagged the cited target after checking dimensions and spacing. Review applicable exceptions.",
                           {"rule_id": "target-size", "selector": selector, "target_path": row["target"], "component": part},
                           severity_hint="low", confidence=0.90, standards=["wcag22aa", "wcag258"],
                           canonical_defect=fingerprint(page_context(url), vp_name, "target-size", row["target"], where or None))
        return findings, limits, observed_viewports

    # Four viewports are independent. Two at a time keeps the browser allowance for other work.
    observed: dict[str, set[int]] = {}
    slots = asyncio.Semaphore(2)

    async def bounded(viewport):
        async with slots:
            return await inspect(*viewport)

    all_findings: list[CandidateFinding] = []
    for rows, limits, widths in await asyncio.gather(*(bounded(viewport) for viewport in VIEWPORTS)):
        all_findings.extend(rows)
        if coverage_limits is not None:
            coverage_limits.extend(limits)
        for key, seen in widths.items():
            observed.setdefault(key, set()).update(seen)
    if completed_urls is not None:
        completed_urls.update(url for url, widths in observed.items() if len(widths) == len(VIEWPORTS))
    return all_findings


def _report(findings: list[CandidateFinding], vp_name: str, is_mobile: bool, url: str, context: dict[str, Any],
            title: str, summary: str, detail: dict[str, Any], **extra: Any) -> None:
    findings.append(CandidateFinding(
        category="responsive", engine="responsive", title=title, summary=summary, provenance="measured", url=url,
        step_index=None, persona_id=f"detector:responsive:{vp_name}", persona_name=f"Responsive Audit ({vp_name})",
        device_name=vp_name, modality="touch" if is_mobile else "pointer", evidence_detail={**detail, **context}, **extra))


def _inspected(states: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Share the allowance between addresses and states that only an interaction reaches."""
    recipes = [state for state in states if state.get("recipe")][:6]
    return [state for state in states if not state.get("recipe")][:12 - len(recipes)] + recipes
