"""Measure loading and response times in the lab, with a fresh browser for each sample and the median of three.

Lab numbers describe this machine and this connection. They find slow pages, they do not predict what visitors with other
devices experience. Field data from the Chrome UX Report is shown beside them when it exists and never replaces them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from pathlib import Path
from statistics import median
from typing import Any
from urllib.parse import urldefrag, urlparse, urlsplit

import httpx
from playwright.async_api import Error as BrowserError

from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.driver import browser_environment
from backend.app.browser.network import usable_document
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.browser.resources import BrowserCapacityError
from backend.app.config import get_settings
from backend.app.detectors.states import blocked_inputs, depends_on, open_state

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
    // Event Timing reports the delay from input to the next paint. Rows without an interaction id are not presses.
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) if (e.interactionId) window.__clVitals.inp = Math.max(window.__clVitals.inp || 0, e.duration);
    }).observe({ type: 'event', durationThreshold: 16, buffered: true });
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
            start_new_session=True,
        )
        try:
            stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=60.0)
        finally:
            # Node starts its own Chrome. End the whole group on a timeout or a cancelled run.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
        if proc.returncode == 0 and stdout:
            return json.loads(stdout.decode("utf-8"))
    except Exception:
        return None
    return None


SAMPLES = 3
MAX_DOCUMENTS = 4
MAX_ROUTES = 4
MAX_INTERACTIONS = 5
# Lighthouse's mobile profile: a mid-range phone on a slow 4G connection.
PROFILES: dict[str, dict[str, Any]] = {
    "desktop": {"viewport": {"width": 1440, "height": 900}, "mobile": False, "cpu": 1, "network": None},
    "mobile_slow_4g": {"viewport": {"width": 390, "height": 844}, "mobile": True, "cpu": 4,
                       "network": {"offline": False, "latency": 150, "downloadThroughput": 1.6 * 1024 * 1024 / 8, "uploadThroughput": 750 * 1024 / 8}},
}
METRICS = {
    "lcp": ("slow_largest_paint", 2500, 4000, "ms", "The largest visible element appears late", "Largest Contentful Paint"),
    "cls": ("layout_shift", 0.1, 0.25, "", "Content moves while the page loads", "Cumulative Layout Shift"),
    "blocking_ms": ("main_thread_blocked", 200, 600, "ms", "Scripts keep the page from responding while it loads", "blocking time"),
    "inp": ("slow_interaction", 200, 500, "ms", "A press takes long to show a result", "Interaction to Next Paint"),
}
# Banners, advertisements and late data move a page after it has loaded, so the measurement ends when nothing changes any more.
QUIET_JS = """async () => {
  const start = performance.now(); let last = start;
  const watch = new MutationObserver(() => { last = performance.now(); });
  watch.observe(document.documentElement, {subtree: true, childList: true, characterData: true, attributes: true});
  await new Promise(done => { const poll = () => {
    const now = performance.now();
    now - start > 4000 || now - last > 600 && now - start > 1500 ? done() : setTimeout(poll, 100);
  }; setTimeout(poll, 100); });
  watch.disconnect();
}"""
LOAD_WINDOW = "navigation until the page is quiet for 0.6 s, between 1.5 and 4 s after load"
READ_JS = """() => {
  const nav = performance.getEntriesByType('navigation')[0], fcp = performance.getEntriesByName('first-contentful-paint')[0], v = window.__clVitals || {};
  return {lcp: v.lcp, cls: v.cls, blocking_ms: Math.round(Math.max(v.blocking_ms, v.stalled_ms)), long_tasks: v.long_tasks, inp: v.inp,
    ttfb: nav?.responseStart ? Math.round(nav.responseStart) : null, fcp: fcp ? Math.round(fcp.startTime) : null};
}"""


def _is_route(url: str) -> bool:
    """A hash that names a route in the application rather than a section of the page."""
    return urlsplit(url).fragment.startswith(("/", "!"))


def _median(samples: list[dict[str, Any]], key: str) -> float | None:
    values = [row[key] for row in samples if type(row.get(key)) in (int, float) and 0 <= row[key] <= 1e8]
    return round(median(values), 3) if values else None


def _slow(url: str, profile: str, measured: dict[str, Any], samples: list[dict[str, Any]], shot: bytes | None, **place: Any) -> list[CandidateFinding]:
    findings = []
    for key, (cause, good, poor, unit, title, name) in METRICS.items():
        value = measured.get(key)
        if value is None or value <= good:
            continue
        readings = [row[key] for row in samples if row.get(key) is not None]
        if sum(reading > good for reading in readings) * 2 <= len(readings):
            continue
        limits = {} if not place.get("blocked") else depends_on(place["blocked"], "stylesheet", "font", "image") if key == "cls" else {}
        action = (place.get("recipe") or {}).get("steps", [{}])[-1].get("name")
        findings.append(CandidateFinding(
            category="performance", engine="performance", title=title if not action else f"\"{action}\" takes long to show a result",
            summary=f"Median {name} was {value:g}{unit} over {len(readings)} fresh loads ({profile.replace('_', ' ')}). The recommended limit is {good:g}{unit}.",
            provenance="measured", severity_hint="high" if value > poor else "medium", confidence=0.9, url=url, step_index=None,
            persona_id="detector:performance:vitals", persona_name="Performance Probe", device_name=profile, modality="touch" if "mobile" in profile else "pointer",
            screenshot_png=shot, evidence_detail={"source": "lab_browser", "root_cause": cause, "metric": key, "profile": profile, "threshold": good,
                                                  "median": value, "samples": readings, **limits, **({"recipe": place["recipe"]} if place.get("recipe") else {})}))
    return findings


async def run_performance_engine(
    *,
    run_id: str,
    entry_url: str,
    discovered_states: list[dict[str, Any]],
    include_external_checks: bool = True,
    recipes: list[dict[str, Any]] | None = None,
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Measure each document three times per profile, each hash route by its own transition, and each recorded press."""
    pool, host = get_browser_pool(), urlsplit(entry_url).netloc.lower()
    findings: list[CandidateFinding] = []
    limitations: list[dict[str, str]] = []
    rows: list[dict[str, Any]] = []
    # Two at a time leaves a processor for each page. More would measure our own contention.
    slots = asyncio.Semaphore(2)

    documents: dict[str, str] = {}
    routes: dict[str, str] = {}
    for state in discovered_states:
        url = str(state["url"])
        base = urldefrag(url).url
        documents.setdefault(base, url if not _is_route(url) else base)
        if _is_route(url) and url not in routes and len(routes) < MAX_ROUTES:
            routes[url] = base

    async def visit(profile: str, label: str, work) -> dict[str, Any] | str:
        settings = PROFILES[profile]
        spec = BrowserSessionSpec(run_id=run_id, session_id=f"det_perf_{label}", allowed_primary_hosts={host}, record_har=False, record_video=False,
                                  viewport=settings["viewport"], is_mobile=settings["mobile"], has_touch=settings["mobile"])
        try:
            async with slots, asyncio.timeout(45), pool.open_session(spec) as session:
                await session.page.add_init_script(f"({VITALS_OBS_JS})();")
                if session.cdp is not None and settings["network"]:
                    await session.cdp.send("Network.enable")
                    await session.cdp.send("Network.emulateNetworkConditions", settings["network"])
                    await session.cdp.send("Emulation.setCPUThrottlingRate", {"rate": settings["cpu"]})
                return await work(session)
        except (BrowserError, BrowserCapacityError, TimeoutError):
            return "navigation_failed"

    async def load(session, url: str) -> dict[str, Any] | str:
        started = asyncio.get_running_loop().time()
        response = await session.page.goto(url, wait_until="load", timeout=30_000)
        if response is None or not usable_document(response, session.page.url, url):
            return "no_fresh_document"
        load_ms = int((asyncio.get_running_loop().time() - started) * 1000)
        await session.page.evaluate(QUIET_JS)
        reading = await session.page.evaluate(READ_JS)
        if any(type(reading.get(key)) not in (int, float) or not 0 <= reading[key] <= 1e8 for key in ("lcp", "cls", "blocking_ms", "long_tasks")):
            return "invalid_browser_metrics"
        return {**reading, "inp": None, "load_ms": load_ms, "blocked": blocked_inputs(session, 0), "shot": await session.page.screenshot(type="png")}

    async def change_route(session, url: str) -> dict[str, Any] | str:
        base = routes[url]
        response = await session.page.goto(base, wait_until="load", timeout=30_000)
        if response is None or response.status >= 400:
            return "no_fresh_document"
        await session.page.wait_for_timeout(500)
        # Start again from zero, so that the first load is not attributed to the route.
        measured = await session.page.evaluate("""async hash => {
          const v = window.__clVitals; v.blocking_ms = v.stalled_ms = v.long_tasks = 0; v.cls = 0;
          const start = performance.now(); let last = start;
          const watch = new MutationObserver(() => { last = performance.now(); });
          watch.observe(document.documentElement, {subtree: true, childList: true, characterData: true, attributes: true});
          location.hash = hash;
          await new Promise(done => { const poll = () => performance.now() - Math.max(last, start) > 600 || performance.now() - start > 8000 ? done() : setTimeout(poll, 100); setTimeout(poll, 100); });
          watch.disconnect();
          return {route_ms: Math.round(last - start), changed: last !== start, blocking_ms: Math.round(Math.max(v.blocking_ms, v.stalled_ms)), long_tasks: v.long_tasks, cls: v.cls};
        }""", "#" + urlsplit(url).fragment)
        if not measured.pop("changed"):
            return "not_separately_measurable"
        return {**measured, "lcp": None, "inp": None, "blocked": {}, "shot": await session.page.screenshot(type="png")}

    async def interact(session, state: dict[str, Any]) -> dict[str, Any] | str:
        if reason := await open_state(session, state):
            return reason
        await session.page.wait_for_timeout(400)
        reading = await session.page.evaluate("() => (window.__clVitals || {}).inp")
        # The browser reports nothing for an event faster than the 16 ms threshold.
        return {"inp": reading or 0, "lcp": None, "cls": None, "blocking_ms": None, "blocked": {}, "shot": None}

    async def measure(url: str, profile: str, label: str, work, window: str, **place: Any) -> None:
        results = await asyncio.gather(*(visit(profile, f"{label}_{number}", work) for number in range(SAMPLES)))
        samples = [result for result in results if isinstance(result, dict)]
        if len(samples) < SAMPLES:
            limitations.append({"url": url, "profile": profile, "reason": next(result for result in results if isinstance(result, str))})
        # One reading can be an accident of scheduling.
        if len(samples) < 2:
            return
        measured = {key: _median(samples, key) for key in ("lcp", "cls", "blocking_ms", "long_tasks", "fcp", "ttfb", "inp", "load_ms", "route_ms")}
        blocked = max((sample["blocked"] for sample in samples), key=len)
        shot = next((sample["shot"] for sample in samples if sample["shot"]), None)
        rows.append({"url": url, "profile": profile, "samples": len(samples), "measurement_window": window, **measured,
                     **({"interaction": place["recipe"]["steps"][-1]["name"]} if place.get("recipe") else {})})
        findings.extend(_slow(url, profile, measured, samples, shot, blocked=blocked, **place))

    jobs = []
    for index, url in enumerate(list(documents.values())[:MAX_DOCUMENTS]):
        jobs += [measure(url, profile, f"d{index}{profile[0]}", lambda session, url=url: load(session, url), LOAD_WINDOW)
                 for profile in PROFILES]
    jobs += [measure(url, "desktop", f"r{index}", lambda session, url=url: change_route(session, url), "route change until the page is quiet")
             for index, url in enumerate(routes)]
    jobs += [measure(state["url"], "desktop", f"i{index}", lambda session, state=state: interact(session, state), "the recorded presses", recipe=state["recipe"])
             for index, state in enumerate((recipes or [])[:MAX_INTERACTIONS])]
    await asyncio.gather(*jobs)

    crux, lighthouse_reports = None, []
    if include_external_checks:
        async with pool.heavy_task_slot():
            driver = await pool._ensure_playwright()
            report = await run_lighthouse_node(entry_url, driver.chromium.executable_path if hasattr(driver, "chromium") else None)
            if report:
                lighthouse_reports.append(report)
        crux = await fetch_crux_field_data(entry_url)
    order = {url: index for index, url in enumerate([*documents.values(), *routes])}
    return findings, {
        "lab_vitals": sorted(rows, key=lambda row: (order.get(row["url"], 99), row["profile"], row.get("interaction") or "")),
        "limitations": limitations,
        "documents_not_measured": max(0, len(documents) - MAX_DOCUMENTS),
        "lighthouse": lighthouse_reports,
        "field_crux": {"available": crux is not None, "provenance": "human_validated" if crux else "unavailable", "data": crux},
    }
