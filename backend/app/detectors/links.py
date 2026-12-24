"""Read-only, independently reproduced section-link observations."""

from __future__ import annotations

import contextlib
from urllib.parse import urljoin

from playwright.async_api import Error as BrowserError

from backend.app.agent.journey import fingerprint
from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.security.http_client import http_origin

_SNAPSHOT = """() => Array.from(document.querySelectorAll('a[href^="#"]')).slice(0, 60).flatMap((link, index) => {
    if (!link.getClientRects().length) return [];
    const href = link.getAttribute('href');
    let target;
    try { target = decodeURIComponent(href.slice(1)); } catch { return []; }
    if (!target || target === 'top' || target.includes(':~:')) return [];
    const found = !!document.getElementById(target) || Array.from(document.getElementsByName(target))
        .some(node => node.tagName === 'A');
    const uniqueId = link.id && document.querySelectorAll(`#${CSS.escape(link.id)}`).length === 1;
    if (href.length > 300 || target.length > 100) return [];
    return [{control: uniqueId ? link.id : `link-${index}`, index, label: (link.innerText || '').trim().slice(0, 80),
        target, href, present: found}];
})"""


async def inspect_section_links(*, run_id: str, url: str, task_id: str) -> tuple[tuple[dict, ...], tuple[CandidateFinding, ...]]:
    _, host, port = http_origin(url)
    origin = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    pool = get_browser_pool()
    spec = BrowserSessionSpec(run_id=run_id, session_id=task_id, allowed_primary_hosts={origin},
                              read_only=True, record_har=False, record_video=False)

    async def capture() -> list[dict] | None:
        async with pool.open_session(spec) as session:
            page = session.page
            response = await page.goto(url, wait_until="domcontentloaded", timeout=8000)
            if response is None or response.status >= 400 or page.url != url:
                return None
            with contextlib.suppress(TimeoutError):
                await page.wait_for_load_state("networkidle", timeout=1500)
            if page.url != url:
                return None
            captures = await page.evaluate(_SNAPSHOT)
            missing = [entry for entry in captures if not entry["present"]]
            # A missing DOM ID is insufficient on a hash-routed application. Check a bounded
            # number of observed fragment transitions without activating arbitrary controls.
            for entry in missing[:6]:
                entry["route_check"] = "inconclusive"
                try:
                    spec.action_documents = None
                    await page.goto(url, wait_until="domcontentloaded", timeout=5000)
                    target_url = urljoin(url, entry["href"])
                    if page.url != url or page.url == target_url:
                        entry["route_check"] = "already_current"
                        continue
                    baseline = await page.locator("body").inner_text(timeout=2000)
                    anchor = page.locator('a[href^="#"]').nth(entry["index"])
                    if (await anchor.count() != 1 or await anchor.get_attribute("href") != entry["href"]
                            or await anchor.get_attribute("target") not in (None, "", "_self")):
                        continue
                    spec.action_documents = set()
                    await anchor.click(timeout=2000)
                    await page.wait_for_timeout(200)
                    if page.url == target_url:
                        final = await page.locator("body").inner_text(timeout=2000)
                        after = await page.evaluate(_SNAPSHOT)
                        found = any(item["target"] == entry["target"] and item["present"] for item in after)
                        entry["route_check"] = "changed" if found or final != baseline else "unchanged"
                    elif page.url == url and await page.locator("body").inner_text(timeout=2000) != baseline:
                        entry["route_check"] = "changed"
                except BrowserError:
                    continue
            return captures

    first = await capture()
    if first is None:
        return (), ()
    observations = [{"check": "section_links", "sample": 1, "controls": first}]
    broken = [entry for entry in first if not entry["present"] and entry.get("route_check") == "unchanged"]
    if not broken:
        return tuple(observations), ()
    second = await capture()
    if second is None:
        return tuple(observations), ()
    observations.append({"check": "section_links", "sample": 2, "controls": second})
    has_dynamic_routes = any(entry.get("route_check") == "changed" for entry in [*first, *second])
    findings = tuple(CandidateFinding(
        category="functional", engine="functional",
        title="Section link needs browser review" if has_dynamic_routes else "Section link has no destination on the page",
        summary=(f"Two hash navigations for '{entry['label']}' showed no new visible content. The application has other "
                 "dynamic fragment routes, so the detected condition needs a direct interaction review." if has_dynamic_routes else
                 f"Two fresh observations found no destination for the section link '{entry['label']}'."),
        provenance="observed" if has_dynamic_routes else "reproduced", severity_hint="medium",
        confidence=0.6 if has_dynamic_routes else 0.98, url=url, step_index=None,
        persona_id="detector:section-link", persona_name="Section link investigator", device_name="desktop_1440",
        modality="pointer", canonical_defect=fingerprint("missing_fragment_target", url, entry["control"], entry["target"]),
        evidence_detail={"root_cause": "missing_fragment_target", "control": entry["control"],
                         "target": entry["target"], "observations_agreed": 2, "route_check": "unchanged",
                         "distinct_fragment_transition": True, "independent_samples": [1, 2]},
    ) for entry in broken if entry in second)
    return tuple(observations), findings
