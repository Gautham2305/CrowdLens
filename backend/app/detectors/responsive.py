"""Engine 4: Mobile, Tablet & Desktop Responsiveness, Overflow & elementFromPoint Occlusion."""

from __future__ import annotations

import contextlib
from typing import Any
from urllib.parse import urlparse

from backend.app.agent.journey import fingerprint, page_context
from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.network import usable_document
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.detectors.accessibility import _find_axe_script, install_axe
from backend.app.detectors.semantic_states import open_native_disclosure

VIEWPORTS: tuple[tuple[str, int, int, bool], ...] = (
    ("mobile_390", 390, 844, True),
    ("tablet_768", 768, 1024, True),
    ("desktop_1440", 1440, 900, False),
)

RESPONSIVE_AUDIT_JS = """
(expectedVw) => {
  const vw = document.documentElement.clientWidth || window.innerWidth;
  const vh = window.innerHeight;
  const scrollWidth = Math.max(document.documentElement.scrollWidth, document.body?.scrollWidth || 0);
  const overflowX = scrollWidth > vw + 2;

  const offscreen = [];
  const occluded = [];

  const interactive = document.querySelectorAll('a[href], button, input:not([type="hidden"]), select, textarea');
  interactive.forEach((el, index) => {
    const st = window.getComputedStyle(el);
    if (el.disabled || el.closest("[inert]") || st.pointerEvents === "none") return;
    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) return;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) return;

    const label = (el.innerText || el.getAttribute('aria-label') || el.id || el.tagName).trim().slice(0, 50);

    // Horizontal clip / off-viewport
    if (r.right > vw + 4 || r.left < -4) {
      offscreen.push({ label, right: Math.round(r.right), vw });
    }

    // Center-point occlusion check via elementFromPoint (catches sticky banners covering CTAs!)
    if (r.top >= 0 && r.bottom <= vh && r.left >= 0 && r.right <= vw) {
      const cx = Math.round(r.left + r.width / 2);
      const cy = Math.round(r.top + r.height / 2);
      const hit = document.elementFromPoint(cx, cy);
      if (hit && hit !== el && !el.contains(hit) && !hit.contains(el)) {
        const hitLabel = (hit.innerText || hit.className || hit.tagName || '').toString().trim().slice(0, 50);
        const covered = [.2, .5, .8].flatMap(x => [.2, .5, .8].map(y =>
          document.elementFromPoint(r.left+x*r.width, r.top+y*r.height)
        )).filter(node => node && node !== el && !el.contains(node) && !node.contains(el)).length;
        occluded.push({ target: label, target_index:index, occluded_by: hitLabel, covered_samples:covered, cx, cy });
      }
    }
  });

  return { overflowX, scrollWidth, vw, configuredWidth: expectedVw, offscreen, occluded };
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
    findings: list[CandidateFinding] = []
    seen_keys: set[str] = set()
    observed_viewports: dict[str, set[int]] = {}
    axe_source = _find_axe_script()

    for vp_name, width, height, is_mobile in VIEWPORTS:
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
            for st in discovered_states[:10]:
                url = str(st["url"])
                disclosure = st.get("disclosure")
                cursor = sess.resources.position
                state_key = fingerprint(url, "native_disclosure", disclosure) if disclosure else url
                try:
                    if spec.action_documents is not None:
                        spec.action_documents = {url.split("#", 1)[0]}
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    if not usable_document(response, page.url, url):
                        continue
                    with contextlib.suppress(Exception):
                        await page.wait_for_load_state("networkidle", timeout=1500)
                    if disclosure and not await open_native_disclosure(page, disclosure, url, spec):
                        if coverage_limits is not None:
                            coverage_limits.append({"url": url, "viewport": vp_name, "disclosure": disclosure,
                                                    "reason": "interaction_state_unavailable"})
                        continue
                except Exception:
                    continue

                res = await page.evaluate(RESPONSIVE_AUDIT_JS, width)
                if page.url == url:
                    observed_viewports.setdefault(state_key, set()).add(width)
                shot: bytes | None = None
                if abs(res["vw"] - width) > 2 and coverage_limits is not None:
                    coverage_limits.append({"url": url, "viewport": vp_name, "configured_width": width,
                                            "css_viewport_width": res["vw"], "reason": "different_css_viewport"})

                limitation = sess.resources.layout_limitation(cursor)
                if limitation and coverage_limits is not None:
                    coverage_limits.append({"url": url, "viewport": vp_name, **limitation})
                if res["overflowX"]:
                    k = f"overflow|{vp_name}|{state_key}"
                    if k not in seen_keys:
                        seen_keys.add(k)
                        shot = shot or await page.screenshot(type="png")
                        findings.append(
                            CandidateFinding(
                                category="responsive",
                                engine="responsive",
                                title=f"Horizontal overflow at {width}px ({vp_name})",
                                summary=f"scrollWidth ({res['scrollWidth']}px) exceeds viewport ({res['vw']}px) on {url}.",
                                provenance="measured",
                                severity_hint="high",
                                confidence=0.99,
                                url=url,
                                step_index=None,
                                persona_id=f"detector:responsive:{vp_name}",
                                persona_name=f"Responsive Audit ({vp_name})",
                                device_name=vp_name,
                                modality="touch" if is_mobile else "pointer",
                                screenshot_png=shot,
                                evidence_detail={**limitation, "root_cause": "horizontal_overflow", "scrollWidth": res["scrollWidth"],
                                                 "css_viewport_width": res["vw"], "viewport": vp_name, "disclosure": disclosure},
                            )
                        )

                for occ in res.get("occluded", [])[:3]:
                    k = f"occ|{vp_name}|{state_key}|{occ['target_index']}"
                    if k not in seen_keys:
                        seen_keys.add(k)
                        shot = shot or await page.screenshot(type="png")
                        findings.append(
                            CandidateFinding(
                                category="responsive",
                                engine="responsive",
                                title=f"Interactive control '{occ['target']}' occluded at {vp_name}",
                                summary=f"Element '{occ['target']}' at ({occ['cx']},{occ['cy']}) is covered by '{occ['occluded_by']}' on {url}.",
                                provenance="measured",
                                severity_hint="medium",
                                confidence=0.7,
                                url=url,
                                step_index=None,
                                persona_id=f"detector:responsive:{vp_name}",
                                persona_name=f"Responsive Audit ({vp_name})",
                                device_name=vp_name,
                                modality="touch" if is_mobile else "pointer",
                                screenshot_png=shot,
                                evidence_detail={**occ, **limitation, "viewport": vp_name, "disclosure": disclosure},
                            )
                        )

                if not is_mobile:
                    continue
                try:
                    await install_axe(page, axe_source)
                    targets = await page.evaluate(TARGET_SIZE_JS)
                except Exception:
                    if coverage_limits is not None:
                        coverage_limits.append({"url": url, "viewport": vp_name, "reason": "target_size_probe_unavailable"})
                    continue
                if len(targets) > 32 and coverage_limits is not None:
                    coverage_limits.append({"url": url, "viewport": vp_name, "reason": "target_size_evidence_limit",
                                            "remaining": len(targets) - 32})
                for row in targets[:32]:
                    identity = fingerprint(page_context(url), vp_name, "target-size", row["target"], disclosure)
                    if identity in seen_keys:
                        continue
                    seen_keys.add(identity)
                    selector = row["target"][0] if len(row["target"]) == 1 and isinstance(row["target"][0], str) else None
                    findings.append(CandidateFinding(
                        category="responsive", engine="responsive", title=f"Touch target size and spacing at {vp_name}",
                        summary="The automated rule flagged the cited target after checking dimensions and spacing. Review applicable exceptions.",
                        provenance="measured", severity_hint="medium", confidence=0.90, url=url, step_index=None,
                        persona_id=f"detector:responsive:{vp_name}", persona_name=f"Responsive Audit ({vp_name})",
                        device_name=vp_name, modality="touch", canonical_defect=identity,
                        evidence_detail={**limitation, "rule_id": "target-size", "selector": selector, "target_path": row["target"],
                                         "viewport": vp_name, "disclosure": disclosure}, standards=["WCAG2.2:2.5.8"],
                    ))
    if completed_urls is not None:
        completed_urls.update(url for url, widths in observed_viewports.items() if len(widths) == len(VIEWPORTS))
    return findings
