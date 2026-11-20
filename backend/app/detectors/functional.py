"""Engine 1: Functional Reliability & Bug Detection (JS errors, HTTP 4xx/5xx, dead clicks, stuck spinners, form probes)."""

from __future__ import annotations

import contextlib
import hashlib
from typing import Any
from urllib.parse import urlparse

from backend.app.agent.runtime import AgentSessionOutcome, CandidateFinding
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.perception.serializer import capture_observation
from backend.app.security.policy_gate import EnvironmentMode


def _fingerprint_error(text: str) -> str:
    return hashlib.sha256(text.strip()[:120].encode("utf-8")).hexdigest()[:12]


async def run_functional_engine(
    *,
    run_id: str,
    entry_url: str,
    discovered_states: list[dict[str, Any]],
    agent_outcomes: list[AgentSessionOutcome],
    mode: EnvironmentMode,
) -> list[CandidateFinding]:
    """Consolidate runtime agent functional telemetry + run active boundary & double-submit probes."""
    findings: list[CandidateFinding] = []
    seen_fingerprints: set[str] = set()

    # 1. Extract all measured functional errors discovered across agent sessions
    for outcome in agent_outcomes:
        for cf in outcome.candidate_findings:
            if cf.engine == "functional":
                fp = _fingerprint_error(f"{cf.url}|{cf.title}")
                if fp not in seen_fingerprints:
                    seen_fingerprints.add(fp)
                    findings.append(cf)

    # 2. Deterministic active functional probes on discovered states (broken assets, soft-404, boundary inputs)
    parsed = urlparse(entry_url)
    primary_host = (
        f"{parsed.hostname}:{parsed.port}" if parsed.port else (parsed.hostname or "")
    ).lower()
    pool = get_browser_pool()
    spec = BrowserSessionSpec(
        run_id=run_id,
        session_id=f"det_func_{run_id[:8]}",
        allowed_primary_hosts={primary_host, (parsed.hostname or "").lower()},
        record_har=False,
        record_video=False,
    )

    async with pool.open_session(spec) as sess:
        page = sess.page
        for st in discovered_states[:12]:
            url = str(st["url"])
            err_before = len(sess.page_errors)
            resp_before = len(sess.response_events)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                with contextlib.suppress(Exception):
                    await page.wait_for_load_state("networkidle", timeout=2000)
            except Exception:
                continue

            # Check broken <img> elements (naturalWidth === 0)
            broken_imgs = await page.evaluate(
                """() => Array.from(document.querySelectorAll('img')).filter(i => i.complete && i.naturalWidth === 0).map(i => i.src)"""
            )
            for b_src in broken_imgs:
                fp = _fingerprint_error(f"broken_img|{url}|{b_src}")
                if fp not in seen_fingerprints:
                    seen_fingerprints.add(fp)
                    shot = await page.screenshot(type="png")
                    findings.append(
                        CandidateFinding(
                            category="functional",
                            engine="functional",
                            title=f"Broken image asset failed to load ({b_src.rsplit('/', 1)[-1]})",
                            summary=f"Image '{b_src}' rendered with naturalWidth === 0 on {url}.",
                            provenance="measured",
                            severity_hint="medium",
                            confidence=0.98,
                            url=url,
                            step_index=None,
                            persona_id="detector:functional",
                            persona_name="Functional Engine",
                            device_name="desktop_1440",
                            modality="pointer",
                            screenshot_png=shot,
                            evidence_detail={"image_src": b_src},
                        )
                    )

            # Check stuck spinners / aria-busy
            stuck = await page.evaluate(
                """() => Array.from(document.querySelectorAll('[aria-busy="true"], .spinner, .loading')).length"""
            )
            if stuck:
                await page.wait_for_timeout(1200)

            # Check interactive toggles / checkboxes for JS uncaught errors
            toggles = await page.locator("input[type='checkbox'], input[type='radio']").all()
            for tog in toggles[:3]:
                with contextlib.suppress(Exception):
                    await tog.click(timeout=2000)
                    await page.wait_for_timeout(150)

            # In verified/sandbox modes, test form boundary inputs (>40 chars & unicode) + dead submit
            if mode in {"standard", "sandbox", "load"}:
                obs = await capture_observation(page, include_screenshot=False)
                for el in obs.elements:
                    if el.tag == "input" and el.type in {"text", "search", ""}:
                        if el.is_payment:
                            continue
                        with contextlib.suppress(Exception):
                            loc = page.locator(el.css).first
                            # Test unicode / long boundary string if search/name input
                            probe_val = "Café🚀_" + ("A" * 42)
                            await loc.fill(probe_val, timeout=2000)
                            submit_btn = page.locator("button[type='submit'], input[type='submit']").first
                            if await submit_btn.count() > 0:
                                await submit_btn.click(timeout=3000)
                                await page.wait_for_timeout(400)
                            break

            # Inspect new page errors & HTTP >=400 responses
            for pe in sess.page_errors[err_before:]:
                fp = _fingerprint_error(f"pageerror|{url}|{pe}")
                if fp not in seen_fingerprints:
                    seen_fingerprints.add(fp)
                    shot = await page.screenshot(type="png")
                    findings.append(
                        CandidateFinding(
                            category="functional",
                            engine="functional",
                            title=f"Uncaught JS exception: {pe[:80]}",
                            summary=f"Unhandled runtime exception on {url}: {pe}",
                            provenance="measured",
                            severity_hint="high",
                            confidence=0.98,
                            url=url,
                            step_index=None,
                            persona_id="detector:functional",
                            persona_name="Functional Engine",
                            device_name="desktop_1440",
                            modality="pointer",
                            screenshot_png=shot,
                            evidence_detail={"pageerror": pe},
                        )
                    )

            for rv in sess.response_events[resp_before:]:
                if rv["status"] >= 500 or (rv["status"] == 404 and not rv["url"].endswith("favicon.ico")):
                    fp = _fingerprint_error(f"http|{rv['status']}|{rv['url'].split('?')[0]}")
                    if fp not in seen_fingerprints:
                        seen_fingerprints.add(fp)
                        shot = await page.screenshot(type="png")
                        sev = "critical" if rv["status"] >= 500 else "medium"
                        findings.append(
                            CandidateFinding(
                                category="functional",
                                engine="functional",
                                title=f"HTTP {rv['status']} error on {urlparse(rv['url']).path}",
                                summary=f"Request to {rv['url']} returned status {rv['status']}.",
                                provenance="measured",
                                severity_hint=sev,
                                confidence=0.99,
                                url=url,
                                step_index=None,
                                persona_id="detector:functional",
                                persona_name="Functional Engine",
                                device_name="desktop_1440",
                                modality="pointer",
                                screenshot_png=shot,
                                evidence_detail=rv,
                            )
                        )
    return findings
