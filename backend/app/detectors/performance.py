"""Engine 6: Performance Diagnostics (Live Web Vitals + Lighthouse CLI + Google CrUX Field Data)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.driver import browser_environment
from backend.app.browser.network import usable_document
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.config import get_settings

VITALS_OBS_JS = """
() => {
  window.__clVitals = { lcp: 0, cls: 0, inp: null, fcp: null, ttfb: null, blocking_ms: 0, long_tasks: 0,
    stalled_ms: 0 };
  try {
    let start = -Infinity, last = -Infinity, sum = 0;
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) window.__clVitals.lcp = Math.round(e.startTime);
    }).observe({ type: 'largest-contentful-paint', buffered: true });
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) if (!e.hadRecentInput) {
        if (e.startTime - last >= 1000 || e.startTime - start >= 5000) {
          start = e.startTime;
          sum = 0;
        }
        last = e.startTime;
        sum += e.value;
        window.__clVitals.cls = Math.max(window.__clVitals.cls, sum);
      }
    }).observe({ type: 'layout-shift', buffered: true });
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) if (e.duration > 50) { window.__clVitals.long_tasks++; window.__clVitals.blocking_ms += e.duration - 50; }
    }).observe({ type: 'longtask', buffered: true });
    // Chromium omits the longtask entry on some loads. A heartbeat cannot run while the main thread is
    // busy, so the delay between beats measures the same work without relying on that entry.
    let beat = performance.now();
    setInterval(() => {
      const now = performance.now(), late = now - beat - 50;
      beat = now;
      if (late > 50) window.__clVitals.stalled_ms += late - 50;
    }, 50);
  } catch (e) {}
}
"""


async def fetch_crux_field_data(origin: str) -> dict[str, Any] | None:
    """Query real-human Chrome UX Report field data for public origins if GOOGLE_CRUX_API_KEY is configured."""
    settings = get_settings()
    if not settings.google_crux_api_key:
        return None
    parsed = urlparse(origin)
    if parsed.hostname in {"127.0.0.1", "localhost"}:
        return None
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                "https://chromeuxreport.googleapis.com/v1/records:queryRecord",
                params={"key": settings.google_crux_api_key},
                json={"origin": f"{parsed.scheme}://{parsed.netloc}"},
            )
        if resp.status_code != 200:
            return None
        return resp.json()
    except Exception:
        return None


async def run_lighthouse_node(url: str, chrome_path: str | None) -> dict[str, Any] | None:
    from backend.app.security.http_client import http_origin
    from backend.app.security.ssrf import is_proving_ground_allowed

    settings = get_settings()
    _, host, port = http_origin(url)
    if settings.app_env != "test" or not is_proving_ground_allowed(host, port):
        # Standalone Chrome does not share the app browser's pinned egress policy.
        return None
    script = Path(settings.node_engines_dir) / "run_lighthouse.mjs"
    if not script.exists():
        return None
    cmd = ["node", str(script), "--url", url, "--formFactor", "mobile"]
    if chrome_path:
        cmd.extend(["--chrome-path", chrome_path])
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=browser_environment(),
        )
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=60.0)
        if proc.returncode == 0 and stdout:
            return json.loads(stdout.decode("utf-8"))
    except Exception:
        return None
    return None


async def run_performance_engine(
    *,
    run_id: str,
    entry_url: str,
    discovered_states: list[dict[str, Any]],
    include_external_checks: bool = True,
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Capture live Core Web Vitals, run programmatic Lighthouse, and query CrUX field telemetry."""
    parsed = urlparse(entry_url)
    primary_host = (
        f"{parsed.hostname}:{parsed.port}" if parsed.port else (parsed.hostname or "")
    ).lower()
    pool = get_browser_pool()
    findings: list[CandidateFinding] = []
    limitations: list[dict[str, str]] = []
    state_vitals: list[dict[str, Any]] = []
    lighthouse_reports: list[dict[str, Any]] = []

    spec = BrowserSessionSpec(
        run_id=run_id,
        session_id=f"det_perf_{run_id[:6]}",
        allowed_primary_hosts={primary_host, (parsed.hostname or "").lower()},
        record_har=False,
        record_video=False,
    )

    async with pool.open_session(spec) as sess:
        page = sess.page
        await page.add_init_script(f"({VITALS_OBS_JS})();")
        for st in discovered_states[:8]:
            url = str(st["url"])
            try:
                t0 = asyncio.get_event_loop().time()
                response = await page.goto(url, wait_until="load", timeout=20000)
                if response is None or not usable_document(response, page.url, url):
                    limitations.append({"url": url, "reason": "no_fresh_document"})
                    continue
                load_ms = int((asyncio.get_event_loop().time() - t0) * 1000)
                await page.wait_for_timeout(500)
            except Exception:
                limitations.append({"url": url, "reason": "navigation_failed"})
                continue

            vitals = await page.evaluate("""() => {
              const nav = performance.getEntriesByType('navigation')[0];
              const fcp = performance.getEntriesByName('first-contentful-paint')[0];
              const v = window.__clVitals || {};
              return {lcp:v.lcp, cls:v.cls, blocking_ms:Math.round(Math.max(v.blocking_ms, v.stalled_ms)), long_tasks:v.long_tasks,
                ttfb:nav?.responseStart ? Math.round(nav.responseStart) : null,
                fcp:fcp ? Math.round(fcp.startTime) : null, inp:null};
            }""")
            if any(type(vitals.get(k)) not in (int, float) or not 0 <= vitals[k] <= 1e8
                   for k in ("lcp", "cls", "blocking_ms", "long_tasks")):
                limitations.append({"url": url, "reason": "invalid_browser_metrics"})
                continue
            vitals["measurement_window"] = "navigation through load plus 500ms, no interaction sample"
            vitals["url"] = url
            vitals["load_ms"] = load_ms
            vitals["cls"] = round(float(vitals.get("cls", 0.0)), 3)
            state_vitals.append(vitals)

            if vitals.get("lcp", 0) > 2500 or vitals.get("blocking_ms", 0) > 200:
                shot = await page.screenshot(type="png")
                findings.append(
                    CandidateFinding(
                        category="performance",
                        engine="performance",
                        title=f"Slow rendering / main-thread blocking on {urlparse(url).path}",
                        summary=(
                            f"Lab telemetry measured LCP={vitals.get('lcp', 0)}ms, load={load_ms}ms, "
                            f"observed excess long-task time={vitals.get('blocking_ms', 0):.0f}ms (Google threshold: LCP <= 2500ms)."
                        ),
                        provenance="measured",
                        severity_hint="high" if load_ms > 2000 or vitals.get("lcp", 0) > 4000 else "medium",
                        confidence=0.96,
                        url=url,
                        step_index=None,
                        persona_id="detector:performance:vitals",
                        persona_name="Performance Web Vitals Probe",
                        device_name="desktop_1440",
                        modality="pointer",
                        screenshot_png=shot,
                        evidence_detail={"source": "lab_browser", **vitals},
                    )
                )

            if vitals.get("cls", 0.0) > 0.1:
                shot = await page.screenshot(type="png")
                findings.append(
                    CandidateFinding(
                        category="performance",
                        engine="performance",
                        title=f"Poor Cumulative Layout Shift (CLS={vitals['cls']}) on {urlparse(url).path}",
                        summary=f"Unexpected layout shift of {vitals['cls']} exceeds Google good threshold (<= 0.1).",
                        provenance="measured",
                        severity_hint="high" if vitals["cls"] > 0.25 else "medium",
                        confidence=0.98,
                        url=url,
                        step_index=None,
                        persona_id="detector:performance:vitals",
                        persona_name="Performance Web Vitals Probe",
                        device_name="desktop_1440",
                        modality="pointer",
                        screenshot_png=shot,
                        evidence_detail={"source": "lab_browser", **vitals},
                    )
                )

    # Programmatic Lighthouse run on entry URL (serialized for 16 GB RAM stability)
    crux = None
    if include_external_checks:
        async with pool.heavy_task_slot():
            pw = await pool._ensure_playwright()
            chrome_path = pw.chromium.executable_path if hasattr(pw, "chromium") else None
            lh = await run_lighthouse_node(entry_url, chrome_path)
            if lh:
                lighthouse_reports.append(lh)
        crux = await fetch_crux_field_data(entry_url)
    summary = {
        "lab_vitals": state_vitals,
        "limitations": limitations,
        "lighthouse": lighthouse_reports,
        "field_crux": {
            "available": crux is not None,
            "provenance": "human_validated" if crux else "unavailable",
            "data": crux,
        },
    }
    _ = sys.platform
    _ = contextlib.suppress
    return findings, summary
