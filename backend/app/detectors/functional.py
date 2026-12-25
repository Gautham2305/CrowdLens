"""Find what is broken: failed requests, uncaught errors, missing images and controls that do not work when pressed."""

from __future__ import annotations

import contextlib
import hashlib
from collections import Counter
from typing import Any
from urllib.parse import urlparse

from backend.app.agent.journey import fingerprint, page_context
from backend.app.agent.runtime import AgentSessionOutcome, CandidateFinding
from backend.app.browser.network import resource_identity, usable_document
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.detectors.interactions import probe_interactions
from backend.app.detectors.semantic_states import SELECTOR_FUNCTION
from backend.app.perception.serializer import capture_observation
from backend.app.security.policy_gate import EnvironmentMode, PolicyContext


def _fingerprint_error(text: str) -> str:
    return hashlib.sha256(text.strip()[:120].encode("utf-8")).hexdigest()[:12]


async def run_functional_engine(
    *,
    run_id: str,
    entry_url: str,
    discovered_states: list[dict[str, Any]],
    agent_outcomes: list[AgentSessionOutcome],
    mode: EnvironmentMode,
    stats: dict[str, Any] | None = None,
    policy: PolicyContext | None = None,
    recipes: list[dict[str, Any]] | None = None,
) -> list[CandidateFinding]:
    """Collect the failures that personas met, load each page once, then press each safe control once."""
    findings: list[CandidateFinding] = []
    seen_fingerprints: set[str] = set()
    coverage_limits: Counter[str] = Counter()
    examples: list[dict[str, str]] = []

    # 1. Extract all measured functional errors discovered across agent sessions
    for outcome in agent_outcomes:
        for cf in outcome.candidate_findings:
            if cf.engine == "functional":
                fp = cf.browser_evidence.defect if cf.browser_evidence else _fingerprint_error(f"{cf.url}|{cf.title}")
                if cf.browser_evidence or fp not in seen_fingerprints:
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
        read_only=mode == "observe",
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
            resource_start = sess.resources.position
            try:
                response = await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                with contextlib.suppress(Exception):
                    await page.wait_for_load_state("networkidle", timeout=2000)
            except Exception:
                continue

            document_loaded = usable_document(response, page.url, url)
            if not document_loaded:
                coverage_limits["document_unavailable"] += 1

            # Check broken <img> elements (naturalWidth === 0)
            broken_places: dict[str, str] = {}
            for src, css in await page.evaluate(f"""() => Array.from(document.images)
                .filter(i => i.complete && i.naturalWidth === 0 && (i.currentSrc || i.src))
                .map(i => [i.currentSrc || i.src, ({SELECTOR_FUNCTION})(i)])""") if document_loaded else []:
                broken_places.setdefault(src, css)
            broken_imgs = list(broken_places)
            asset_ids = {resource_identity(src) for src in broken_imgs}
            for b_src in broken_imgs:
                fp = fingerprint("broken_image", page_context(url), resource_identity(b_src))
                if fp not in seen_fingerprints:
                    seen_fingerprints.add(fp)
                    event = sess.resources.match(b_src, resource_start, "image")
                    if not event or not event.site_failure:
                        outcome = event.outcome if event and event.outcome != "response_ok" else "unverified"
                        coverage_limits[outcome] += 1
                        if event and len(examples) < 12:
                            examples.append({"resource": event.url, "outcome": outcome})
                        continue
                    shot = await page.screenshot(type="png")
                    findings.append(
                        CandidateFinding(
                            category="functional",
                            engine="functional",
                            title=f"Broken image asset failed to load ({event.url.rsplit('/', 1)[-1]})",
                            summary=f"The image request returned HTTP {event.status} and no image rendered on the observed page.",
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
                            canonical_defect=fp,
                            evidence_detail={"image_src": event.url, "root_cause": "broken_image_http_response",
                                             "selector": broken_places[b_src],
                                             "status": event.status, "attribution": event.outcome},
                        )
                    )

            # Check interactive toggles / checkboxes for JS uncaught errors
            if document_loaded and mode != "observe":
                toggles = await page.locator("input[type='checkbox'], input[type='radio']").all()
                for tog in toggles[:3]:
                    with contextlib.suppress(Exception):
                        await tog.click(timeout=2000)
                        await page.wait_for_timeout(150)

            # In verified/sandbox modes, test form boundary inputs (>40 chars & unicode) + dead submit
            if document_loaded and mode in {"standard", "sandbox", "load"}:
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

            dependency_restricted = not document_loaded or any(event.resource_type in {"script", "stylesheet", "document"}
                and event.outcome not in {"response_ok", "http_failure"} for event in sess.resources.since(resource_start))
            if dependency_restricted and sess.page_errors[err_before:]:
                coverage_limits["page_error_with_restricted_dependency"] += 1
            for pe in ([] if dependency_restricted else sess.page_errors[err_before:]):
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
                            evidence_detail={"pageerror": pe, "root_cause": "uncaught_exception"},
                        )
                    )

            for rv in sess.response_events[resp_before:]:
                if rv.get("resource_id") in asset_ids:
                    continue
                if rv.get("outcome") == "http_failure" and (rv["status"] >= 500 or (rv["status"] == 404 and not rv["url"].endswith("favicon.ico"))):
                    fp = fingerprint("http", page_context(url), rv.get("resource_id", rv["url"]), rv["status"], rv.get("resource_type"))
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
                                evidence_detail={**rv, "root_cause": "failed_request"},
                            )
                        )
    interactions: dict[str, Any] = {}
    if policy is not None and mode == "observe":
        pressed, interactions = await probe_interactions(
            run_id=run_id, hosts={primary_host}, states=[*discovered_states, *(recipes or [])], policy=policy)
        findings.extend(pressed)
    if stats is not None:
        stats.update(resource_observations=dict(coverage_limits), examples=examples, interactions=interactions)
    return findings
