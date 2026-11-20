"""Engine 4: Mobile, Tablet & Desktop Responsiveness, Overflow & elementFromPoint Occlusion."""

from __future__ import annotations

import contextlib
from typing import Any
from urllib.parse import urlparse

from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool

VIEWPORTS: tuple[tuple[str, int, int, bool], ...] = (
    ("mobile_390", 390, 844, True),
    ("tablet_768", 768, 1024, True),
    ("desktop_1440", 1440, 900, False),
)

RESPONSIVE_AUDIT_JS = """
(expectedVw) => {
  const vw = expectedVw || window.innerWidth;
  const vh = window.innerHeight;
  const overflowX = document.documentElement.scrollWidth > vw + 2;

  const offscreen = [];
  const occluded = [];
  const tinyTargets = [];

  const interactive = document.querySelectorAll('a[href], button, input:not([type="hidden"]), select, textarea');
  interactive.forEach((el) => {
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) return;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) return;

    const label = (el.innerText || el.getAttribute('aria-label') || el.id || el.tagName).trim().slice(0, 50);

    // Horizontal clip / off-viewport
    if (r.right > vw + 4 || r.left < -4) {
      offscreen.push({ label, right: Math.round(r.right), vw });
    }

    // WCAG 2.5.8 minimum target size 24x24px
    if (r.width < 23.5 || r.height < 23.5) {
      tinyTargets.push({ label, width: Math.round(r.width), height: Math.round(r.height) });
    }

    // Center-point occlusion check via elementFromPoint (catches sticky banners covering CTAs!)
    if (r.top >= 0 && r.bottom <= vh && r.left >= 0 && r.right <= vw) {
      const cx = Math.round(r.left + r.width / 2);
      const cy = Math.round(r.top + r.height / 2);
      const hit = document.elementFromPoint(cx, cy);
      if (hit && hit !== el && !el.contains(hit) && !hit.contains(el)) {
        const hitLabel = (hit.innerText || hit.className || hit.tagName || '').toString().trim().slice(0, 50);
        occluded.push({ target: label, occluded_by: hitLabel, cx, cy });
      }
    }
  });

  return { overflowX, scrollWidth: document.documentElement.scrollWidth, vw, offscreen, occluded, tinyTargets };
}
"""


async def run_responsive_engine(
    *,
    run_id: str,
    entry_url: str,
    discovered_states: list[dict[str, Any]],
) -> list[CandidateFinding]:
    """Audit Mobile, Tablet & Desktop viewports for overflow, occlusion, and touch-target failures."""
    parsed = urlparse(entry_url)
    primary_host = (
        f"{parsed.hostname}:{parsed.port}" if parsed.port else (parsed.hostname or "")
    ).lower()
    pool = get_browser_pool()
    findings: list[CandidateFinding] = []
    seen_keys: set[str] = set()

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
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    with contextlib.suppress(Exception):
                        await page.wait_for_load_state("networkidle", timeout=1500)
                except Exception:
                    continue

                res = await page.evaluate(RESPONSIVE_AUDIT_JS, width)
                shot: bytes | None = None

                if res["overflowX"]:
                    k = f"overflow|{vp_name}|{url}"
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
                                evidence_detail=res,
                            )
                        )

                for occ in res.get("occluded", [])[:3]:
                    k = f"occ|{vp_name}|{url}|{occ['target']}"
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
                                severity_hint="critical",
                                confidence=0.97,
                                url=url,
                                step_index=None,
                                persona_id=f"detector:responsive:{vp_name}",
                                persona_name=f"Responsive Audit ({vp_name})",
                                device_name=vp_name,
                                modality="touch" if is_mobile else "pointer",
                                screenshot_png=shot,
                                evidence_detail=occ,
                            )
                        )

                if is_mobile and res.get("tinyTargets"):
                    k = f"tiny|{vp_name}|{url}"
                    if k not in seen_keys:
                        seen_keys.add(k)
                        shot = shot or await page.screenshot(type="png")
                        findings.append(
                            CandidateFinding(
                                category="responsive",
                                engine="responsive",
                                title=f"Undersized touch target(s) (<24x24px) at {vp_name}",
                                summary=f"{len(res['tinyTargets'])} interactive target(s) violate minimum 24x24px target sizing on {url}.",
                                provenance="measured",
                                severity_hint="medium",
                                confidence=0.96,
                                url=url,
                                step_index=None,
                                persona_id=f"detector:responsive:{vp_name}",
                                persona_name=f"Responsive Audit ({vp_name})",
                                device_name=vp_name,
                                modality="touch",
                                screenshot_png=shot,
                                evidence_detail={"targets": res["tinyTargets"][:5]},
                                standards=["WCAG2.2:2.5.8"],
                            )
                        )
    return findings
