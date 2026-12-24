"""Engine 5: Cross-Browser Compatibility (Chromium vs Firefox vs WebKit)."""

from __future__ import annotations

import contextlib
from typing import Any
from urllib.parse import urlparse

from playwright.async_api import Error as PlaywrightError

from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.network import usable_document
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool


async def run_cross_browser_engine(
    *,
    run_id: str,
    entry_url: str,
    discovered_states: list[dict[str, Any]],
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Run discovered critical states across Chromium, Firefox & WebKit and diff errors/layouts."""
    parsed = urlparse(entry_url)
    primary_host = (
        f"{parsed.hostname}:{parsed.port}" if parsed.port else (parsed.hostname or "")
    ).lower()
    pool = get_browser_pool()
    findings: list[CandidateFinding] = []
    engine_results: dict[str, dict[str, Any]] = {}
    unavailable: list[str] = []

    async with pool.heavy_task_slot():
        for eng in ("chromium", "firefox", "webkit"):
            eng_errors: dict[str, list[str]] = {}
            eng_layouts: dict[str, dict[str, int]] = {}
            spec = BrowserSessionSpec(
                run_id=run_id,
                session_id=f"det_xbr_{eng}_{run_id[:6]}",
                engine=eng,
                allowed_primary_hosts={primary_host, (parsed.hostname or "").lower()},
                record_har=False,
                record_video=False,
            )
            failed_routes: list[str] = []
            try:
                async with pool.open_session(spec) as sess:
                    page = sess.page
                    for st in discovered_states[:8]:
                        url = str(st["url"])
                        err_before = len(sess.page_errors)
                        resource_start = sess.resources.position
                        try:
                            response = await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                            with contextlib.suppress(PlaywrightError):
                                await page.wait_for_load_state("networkidle", timeout=1500)
                            if not usable_document(response, page.url, url) or any(
                                event.resource_type in {"script", "stylesheet", "document"}
                                and event.outcome != "response_ok" for event in sess.resources.since(resource_start)
                            ):
                                failed_routes.append(url)
                                continue
                            eng_layouts[url] = await page.evaluate(
                                "() => ({w: document.documentElement.scrollWidth, h: document.documentElement.scrollHeight})"
                            )
                            eng_errors[url] = list(sess.page_errors[err_before:])
                        except PlaywrightError:
                            failed_routes.append(url)
            except PlaywrightError:
                unavailable.append(eng)
                continue
            if not eng_layouts:
                unavailable.append(eng)
            engine_results[eng] = {"errors": eng_errors, "layouts": eng_layouts, "failed_routes": failed_routes}

    for eng, result in engine_results.items():
        for url, errors in result["errors"].items():
            peers = {peer: data["errors"][url] for peer, data in engine_results.items()
                     if peer != eng and url in data["errors"]}
            unique_errors = sorted(set(errors) - {error for seen in peers.values() for error in seen})
            if not peers or not unique_errors:
                continue
            findings.append(
                CandidateFinding(
                    category="cross_browser", engine="cross_browser",
                    title=f"{eng.title()} JavaScript error on {urlparse(url).path}",
                    summary=f"{eng.title()} threw '{unique_errors[0]}' while {', '.join(peers)} did not report that error.",
                    provenance="measured", severity_hint="high", confidence=0.97, url=url, step_index=None,
                    persona_id=f"detector:cross_browser:{eng}", persona_name=f"Cross-Browser ({eng.title()})",
                    device_name="desktop_1440", modality="pointer",
                    evidence_detail={"engine": eng, "compared_engines": list(peers), "errors": unique_errors},
                )
            )
    layout_differences = []
    for url in sorted({url for result in engine_results.values() for url in result["layouts"]}):
        sizes = {eng: result["layouts"][url] for eng, result in engine_results.items() if url in result["layouts"]}
        if len({(size["w"], size["h"]) for size in sizes.values()}) > 1:
            layout_differences.append({"url": url, "document_sizes": sizes})
    return findings, {
        "layout_measurements": layout_differences,
        "engines": ["chromium", "firefox", "webkit"], "verified_engines": [eng for eng, data in engine_results.items() if data["layouts"]],
        "unavailable_engines": unavailable, "results": engine_results,
    }
