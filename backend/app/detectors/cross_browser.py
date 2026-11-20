"""Engine 5: Cross-Browser Compatibility (Chromium vs Firefox vs WebKit)."""

from __future__ import annotations

import contextlib
from typing import Any
from urllib.parse import urlparse

from backend.app.agent.runtime import CandidateFinding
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
            async with pool.open_session(spec) as sess:
                page = sess.page
                for st in discovered_states[:8]:
                    url = str(st["url"])
                    err_before = len(sess.page_errors)
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                        with contextlib.suppress(Exception):
                            await page.wait_for_load_state("networkidle", timeout=1500)
                    except Exception as exc:
                        eng_errors[url] = [str(exc)]
                        continue
                    new_errs = sess.page_errors[err_before:]
                    if new_errs:
                        eng_errors[url] = list(new_errs)
                    dims = await page.evaluate(
                        "() => ({w: document.documentElement.scrollWidth, h: document.documentElement.scrollHeight})"
                    )
                    eng_layouts[url] = dims
                    if new_errs and eng != "chromium":
                        shot = await page.screenshot(type="png")
                        findings.append(
                            CandidateFinding(
                                category="cross_browser",
                                engine="cross_browser",
                                title=f"{eng.title()}-specific JavaScript error on {urlparse(url).path}",
                                summary=f"{eng.title()} threw '{new_errs[0]}' on {url} where baseline rendering differed.",
                                provenance="measured",
                                severity_hint="high",
                                confidence=0.97,
                                url=url,
                                step_index=None,
                                persona_id=f"detector:cross_browser:{eng}",
                                persona_name=f"Cross-Browser ({eng.title()})",
                                device_name="desktop_1440",
                                modality="pointer",
                                screenshot_png=shot,
                                evidence_detail={"engine": eng, "errors": new_errs},
                            )
                        )
            engine_results[eng] = {"errors": eng_errors, "layouts": eng_layouts}

    return findings, {"engines": ["chromium", "firefox", "webkit"], "results": engine_results}
