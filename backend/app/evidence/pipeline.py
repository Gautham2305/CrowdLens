"""Evidence Verification Pipeline: 3x zero-LLM deterministic replay, Judge, Dedupe & Severity Rubric."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from itertools import islice, zip_longest
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

from playwright.async_api import Error as BrowserError
from pydantic import BaseModel, Field

from backend.app.agent.journey import element_identity, fingerprint, page_context
from backend.app.agent.observations import ObservedControl, unnamed_controls
from backend.app.agent.runtime import (
    CandidateFinding,
    activate_observed_control,
    effects_contained,
    operable,
)
from backend.app.browser.network import usable_document
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.browser.replay import RecordedStepAction, replay_recorded_steps
from backend.app.browser.resources import BrowserCapacityError
from backend.app.detectors.rating import unnamed_visual_ratings
from backend.app.evidence.confirmation import (
    VERIFICATION_KEY,
    finding_disposition,
    published_provenance,
    section_replay_verified,
)
from backend.app.evidence.native_review import KIND as REVIEW_KIND
from backend.app.evidence.native_review import NativeReview, receipt
from backend.app.evidence.probe_replay import exact_probe_kind, replay_exact_probes
from backend.app.evidence.store import EvidenceStore, StoredArtifact
from backend.app.llm.gateway import LLMGateway
from backend.app.perception.serializer import capture_observation
from backend.app.security.http_client import http_origin
from backend.app.security.policy_gate import PolicyContext, ProposedAction, evaluate_action
from backend.app.security.redactor import redact_evidence, redact_evidence_url, redact_text
from backend.app.security.ssrf import SSRFBlockedError


class JudgeVerdict(BaseModel):
    supported_by_evidence: bool
    reason: str
    cited_evidence_keys: list[str] = Field(default_factory=list)
    adjusted_confidence: float = Field(ge=0.0, le=1.0)


@dataclass
class VerifiedFinding:
    cluster_signature: str
    category: str
    engine: str
    title: str
    summary: str
    provenance: Literal["measured", "reproduced", "observed", "synthetic_behavioral", "human_validated"]
    severity: Literal["critical", "high", "medium", "low", "info"]
    severity_breakdown: dict[str, Any]
    confidence: float
    reproduction: dict[str, Any] | None
    evidence_refs: list[dict[str, Any]]
    metrics: dict[str, Any]
    affected: dict[str, Any]
    standards: list[str]
    recommendation: dict[str, Any]


def compute_cluster_signature(cf: CandidateFinding) -> str:
    if cf.browser_evidence:
        return cf.browser_evidence.defect
    detail = cf.evidence_detail
    if (cf.category == "responsive" and detail.get("root_cause") == "horizontal_overflow"
            and detail.get("viewport")):
        # Cold and follow-up probes can name the same state differently. Width
        # readings can vary without changing the affected document and viewport.
        return fingerprint(cf.category, page_context(cf.url), "horizontal_overflow", detail["viewport"], detail.get("disclosure"))
    if exact_probe_kind(cf) == "exact_axe_target_replay":
        return fingerprint("axe-rule", page_context(cf.url), detail["rule_id"], detail["target_path"],
                           detail.get("viewport", "desktop_1440"), detail.get("disclosure"))
    if cf.canonical_defect:
        return cf.canonical_defect
    cause = detail.get("root_cause") or detail.get("rule_id") or " ".join(cf.title.casefold().split())
    affected = {key: detail[key] for key in (
        "selector", "targets", "locator", "nodes", "elements", "url", "image_src", "map_url", "param", "cookie",
        "engine", "cycle", "error", "errors", "pageerror", "missing_headers", "snippet", "target_path", "viewport", "disclosure",
    ) if key in detail}
    for key in ("nodes", "elements", "missing_headers"):
        if isinstance(affected.get(key), list) and all(isinstance(item, str) for item in affected[key]):
            affected[key] = sorted(set(affected[key]))
    if detail.get("mechanism"):
        affected["mechanism"] = detail["mechanism"]
    return fingerprint(cf.category, cf.engine, page_context(cf.url), cause, affected or detail)


def _has_grounded_evidence(cf: CandidateFinding) -> bool:
    if cf.browser_evidence:
        evidence = cf.browser_evidence
        expected_category = "accessibility" if evidence.kind == "unnamed_control" else "functional"
        return (evidence.context == page_context(cf.url) and evidence.step == cf.step_index
                and evidence.reference == "ev-" + evidence.defect and cf.category == expected_category
                and bool(evidence.element))
    if cf.provenance == "synthetic_behavioral":
        # Aggregate friction is a measurement. An LLM recommendation plus a visited URL is not evidence.
        return bool(cf.evidence_detail.get("total_sessions") and cf.evidence_detail.get("step_funnel"))
    return bool(cf.evidence_detail or cf.screenshot_png)


def score_severity_rubric(
    *,
    severity_hint: str,
    reach_count: int,
    total_personas: int,
    category: str,
) -> tuple[Literal["critical", "high", "medium", "low", "info"], dict[str, Any]]:
    """Transparent, deterministic Impact x Reach x Criticality severity rubric (separate from confidence)."""
    impact_map = {"critical": 4, "high": 3, "medium": 2, "low": 1, "info": 0}
    impact = impact_map.get(severity_hint, 2)
    reach_ratio = min(1.0, reach_count / max(1, total_personas))
    journey_crit = 1.25 if category in {"functional", "payments", "accessibility"} else 1.0
    score = round(impact * (1.0 + 0.5 * reach_ratio) * journey_crit, 2)

    if score >= 5.2 or (impact == 4 and category in {"payments", "functional", "accessibility"}):
        sev: Literal["critical", "high", "medium", "low", "info"] = "critical"
    elif score >= 3.3:
        sev = "high"
    elif score >= 1.8:
        sev = "medium"
    elif score >= 0.8:
        sev = "low"
    else:
        sev = "info"

    return sev, {
        "rubric_version": "1.0",
        "impact": impact,
        "reach_count": reach_count,
        "reach_ratio": round(reach_ratio, 3),
        "journey_criticality": journey_crit,
        "composite_score": score,
    }


def build_recommendation(cf: CandidateFinding) -> dict[str, Any]:
    """Deterministic grounded remediation guidance mapped by category & standards."""
    base_refs = list(cf.standards)
    action_map = {
        "accessibility": "Add explicit accessible names/labels, preserve :focus-visible contrast >= 3:1, and ensure Escape/Tab escape paths in dialogs.",
        "functional": "Inspect client/server error handlers, add idempotent submit guards, and return actionable non-500 responses.",
        "responsive": "Eliminate fixed-width overflow with fluid CSS containers/grid and ensure fixed banners do not cover interactive CTAs.",
        "performance": "Defer blocking scripts, optimize LCP hero media priority, and reserve explicit aspect-ratio boxes to prevent CLS.",
        "payments": "Synchronize pricing metadata across UI and checkout API, render clear recovery prompts on card decline, and match cancel steps to subscribe steps.",
        "load": "Add caching/connection pooling on hot endpoints and enforce rate/backpressure handling prior to saturation.",
        "security_hygiene": "Configure strict CSP/HSTS/XFO headers, set HttpOnly+SameSite cookie flags, disable public source maps, and move tokens out of URLs.",
        "cross_browser": "Replace browser-specific APIs or add standard polyfills verified across Chromium, Firefox, and WebKit.",
        "usability": "Surface clear inline field errors, avoid demanding payment details before value clarity, and simplify multi-step flows.",
    }
    return {
        "summary": action_map.get(cf.category, "Investigate captured evidence and apply targeted fix."),
        "standards": base_refs,
        "effort_estimate": "small" if cf.severity_hint in {"low", "medium"} else "medium",
    }


async def run_three_x_replay(
    *,
    run_id: str,
    entry_url: str,
    steps: list[RecordedStepAction],
    allowed_primary_hosts: set[str],
    symptom: dict[str, Any],
) -> tuple[int, int]:
    """Replay recorded functional steps 3x deterministically in fresh contexts (0 LLM tokens)."""
    policy = PolicyContext("observe", allowed_primary_hosts, set(), False, False)
    if not evaluate_action(ProposedAction("navigate", entry_url), policy).allowed:
        return 0, 0
    if not steps or any(
        step.is_mutating or (
            step.action_type not in {"click", "navigate", "back", "scroll", "wait_for", "inspect_text"}
            and not (step.action_type == "press_key" and step.input_value in {"Tab", "Shift+Tab"})
        ) for step in steps
    ):
        return 0, 0
    if any(step.action_type == "navigate" and not evaluate_action(ProposedAction("navigate", step.input_value or ""), policy).allowed for step in steps):
        return 0, 0
    page_error = symptom.get("pageerror") or symptom.get("error")
    status = symptom.get("status")
    failed_route = symptom.get("url")
    if not isinstance(page_error, str) and not (isinstance(status, int) and isinstance(failed_route, str)):
        return 0, 0
    pool = get_browser_pool()
    successes = 0
    attempts = 3
    for i in range(attempts):
        spec = BrowserSessionSpec(
            run_id=run_id,
            session_id=f"repro_{run_id[:6]}_{i}",
            read_only=True,
            allowed_primary_hosts=set(allowed_primary_hosts),
            record_har=False,
            record_video=False,
        )
        try:
            async with pool.open_session(spec) as sess:
                async def replay_click(step):
                    if sess.page.url != step.url_before:
                        return False
                    observed = await capture_observation(sess.page, include_screenshot=False)
                    el = next((item for item in observed.elements if item.css == step.locator_bundle.get("css")), None)
                    if not el or el.disabled or el.is_sensitive or el.is_payment:
                        return False
                    link = urljoin(observed.url, el.href) if el.tag == "a" and el.href else None
                    if not link and not operable(el):
                        return False
                    if not evaluate_action(ProposedAction("click", link or observed.url, el.name, el.role,
                        target_is_external_link=bool(link), observed_panel_control=el.panel_control,
                        effects_contained=effects_contained(el)), policy).allowed:
                        return False
                    if link and link != step.expected_url_after:
                        return False
                    sess.spec.action_documents = set()
                    if link:
                        sess.spec.action_documents.add(link.split("#", 1)[0])
                    await activate_observed_control(sess.page, el, observed.url, link)
                    return not step.expected_url_after or sess.page.url == step.expected_url_after
                errors_before, responses_before = 0, 0

                def observe_final_step():
                    nonlocal errors_before, responses_before
                    errors_before = len(sess.page_errors)
                    responses_before = len(sess.response_events)

                res = await replay_recorded_steps(sess.page, entry_url, steps, authorized_click=replay_click,
                                                  before_last_step=observe_final_step)
                reobserved = (
                    page_error in sess.page_errors[errors_before:]
                    if isinstance(page_error, str) else
                    any(event["status"] == status and event["url"] == failed_route and event.get("outcome") == "http_failure" for event in sess.response_events[responses_before:])
                )
                if res.reproduced and reobserved:
                    successes += 1
        except Exception:
            continue
    return successes, attempts


def deduplicate_candidates(candidates: list[CandidateFinding]) -> list[list[CandidateFinding]]:
    """Group repeated observations of the same cause, affected elements and context."""
    by_sig: dict[str, list[CandidateFinding]] = {}
    for cf in candidates:
        sig = compute_cluster_signature(cf)
        by_sig.setdefault(sig, []).append(cf)

    return list(by_sig.values())


async def reproduce_ratings(run_id: str, entry_url: str, hosts: set[str],
                            candidates: list[CandidateFinding]) -> set[tuple[str, str, str]]:
    routes: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for candidate in candidates:
        detail = candidate.evidence_detail
        if (candidate.persona_id == "detector:ratings" and detail.get("root_cause") == "rating_missing_alternative"
                and http_origin(candidate.url) == http_origin(entry_url)):
            routes[candidate.url].add((detail["selector"], detail["mechanism"]))
    if not routes:
        return set()
    reproduced = set()
    spec = BrowserSessionSpec(run_id=run_id, session_id=f"ratings_{run_id[:8]}", allowed_primary_hosts=set(hosts),
                              read_only=True, record_har=False, record_video=False)
    try:
        async with asyncio.timeout(35), get_browser_pool().open_session(spec) as session:
            for url, anticipated in list(routes.items())[:6]:
                try:
                    response = await session.page.goto(url, wait_until="load", timeout=5000)
                    if not usable_document(response, session.page.url, url):
                        continue
                    for finding in await unnamed_visual_ratings(session.page):
                        key = (finding["selector"], finding["mechanism"])
                        if key in anticipated:
                            reproduced.add((url, *key))
                except BrowserError:
                    continue
    except (BrowserCapacityError, BrowserError, TimeoutError):
        pass
    return reproduced


async def reproduce_unnamed_controls(run_id: str, entry_url: str, hosts: set[str],
                                    candidates: list[CandidateFinding]) -> tuple[set[str], set[str]]:
    """Check a bounded set of exact control identities in fresh, credential-free browser contexts."""
    routes: dict[str, dict[str, list[CandidateFinding]]] = defaultdict(lambda: defaultdict(list))
    scope = PolicyContext(mode="observe", allowed_origins=hosts, test_inbox_domains=set(),
                          payment_sandbox_verified=False, live_payment_detected=False)
    origin = http_origin(entry_url)
    for candidate in candidates:
        evidence = candidate.browser_evidence
        if (evidence is None or evidence.kind != "unnamed_control" or not candidate.replay_view
                or redact_text(candidate.url) != candidate.url):
            continue
        try:
            same_origin = http_origin(candidate.url) == origin and not urlparse(candidate.url).query
        except (ValueError, SSRFBlockedError):
            continue
        if same_origin and evaluate_action(ProposedAction(action_type="navigate", target_url=candidate.url), scope).allowed:
            routes[candidate.url][fingerprint(candidate.replay_view)].append(candidate)

    # Give each route one viewport before spending the remaining slots on alternate views.
    round_robin = (group for round_ in zip_longest(*(route.values() for route in routes.values()))
                   for group in round_ if group is not None)
    checked, reproduced = set(), set()
    pool = get_browser_pool()
    try:
        async with asyncio.timeout(35):
            for index, members in enumerate(islice(round_robin, 8)):
                url = members[0].url
                spec = BrowserSessionSpec(run_id=run_id, session_id=f"unnamed_{index}", allowed_primary_hosts=hosts,
                                          read_only=True, record_har=False, record_video=False, **members[0].replay_view)
                try:
                    async with pool.open_session(spec) as session:
                        response = await session.page.goto(url, wait_until="domcontentloaded", timeout=5000)
                        if response is None or response.status >= 400 or session.page.url != url:
                            continue
                        with suppress(BrowserError):
                            await session.page.wait_for_load_state("networkidle", timeout=850)
                        if session.page.url != url:
                            continue
                        obs = await capture_observation(session.page, include_screenshot=False)
                        context = page_context(session.page.url)
                        controls = [ObservedControl(element_identity(context, el.css, el.role), el.css, el.role)
                                    for el in obs.elements[:60] if el.css]
                        unnamed = await unnamed_controls(session.page, controls)
                except (BrowserCapacityError, BrowserError, TimeoutError):
                    continue
                checked.update(member.browser_evidence.reference for member in members)
                reproduced.update(member.browser_evidence.reference for member in members
                                  if member.browser_evidence.context == context and member.browser_evidence.element in unnamed)
    except TimeoutError:
        pass
    return checked, reproduced


async def verify_and_assemble_findings(
    *,
    run_id: str,
    org_id: str,
    entry_url: str,
    candidates: list[CandidateFinding],
    total_personas: int,
    allowed_primary_hosts: set[str],
    store: EvidenceStore,
    llm_gateway: LLMGateway | None = None,
    do_live_replay: bool = True,
    allow_media: bool = True,
    extra_secrets: tuple[str, ...] = (),
    stats: dict[str, int] | None = None,
    verify_browser_controls: bool = False,
    report_version: int = 1,
) -> tuple[list[VerifiedFinding], list[StoredArtifact]]:
    """Verify, deduplicate, replay 3x, score severity, and enforce >=1 evidence ref per finding."""
    grounded = [candidate for candidate in candidates if _has_grounded_evidence(candidate)]
    clusters = deduplicate_candidates(grounded)
    checked_controls, reproduced_controls = await reproduce_unnamed_controls(
        run_id, entry_url, allowed_primary_hosts, grounded) if verify_browser_controls and not extra_secrets else (set(), set())
    reproduced_ratings = await reproduce_ratings(run_id, entry_url, allowed_primary_hosts, grounded) if (
        verify_browser_controls and not extra_secrets) else set()
    verified_probes, restricted_layout = await replay_exact_probes(run_id, entry_url, allowed_primary_hosts, grounded) if (
        verify_browser_controls and not extra_secrets) else ({}, set())
    probe_proofs = {id(grounded[index]): kind for index, kind in verified_probes.items()}
    layout_limited = {id(grounded[index]) for index in restricted_layout}
    native = NativeReview(run_id, allowed_primary_hosts)
    candidate_dispositions = {}
    if stats is not None:
        stats.update(candidates=len(candidates), rejected_without_evidence=len(candidates) - len(grounded),
                     duplicates=len(grounded) - len(clusters), rejected_by_judge=0,
                     unnamed_controls_replayed=len(checked_controls), unnamed_controls_reproduced=len(reproduced_controls),
                     visual_ratings_reproduced=len(reproduced_ratings), exact_probe_candidates=sum(
                         exact_probe_kind(candidate) is not None for candidate in grounded), exact_probes_reproduced=len(verified_probes),
                     layout_probes_with_restricted_assets=len(restricted_layout))
    verified_list: list[VerifiedFinding] = []
    all_artifacts: list[StoredArtifact] = []

    for group in clusters:
        primary = next((candidate for candidate in group if candidate.browser_evidence
                        and candidate.browser_evidence.reference in reproduced_controls), None)
        if primary is None:
            primary = next((candidate for candidate in group if id(candidate) in probe_proofs), group[0])
        evidence_refs: list[dict[str, Any]] = []
        evidence_url = redact_evidence_url(primary.url, extra_secrets)
        evidence_detail = redact_evidence(primary.evidence_detail, extra_secrets)
        evidence_detail.pop(VERIFICATION_KEY, None)
        browser_reference = primary.browser_evidence.reference if primary.browser_evidence else None
        verification_kind: str | None = None
        if browser_reference in checked_controls:
            evidence_detail["fresh_browser_replay"] = ("same_unnamed_control" if browser_reference in reproduced_controls
                                                       else "unconfirmed")
        if browser_reference in reproduced_controls:
            verification_kind = "unnamed_control_replay"
        if (primary.persona_id == "detector:ratings"
                and (primary.url, evidence_detail.get("selector"), evidence_detail.get("mechanism")) in reproduced_ratings):
            verification_kind = "visual_rating_replay"
            evidence_detail["fresh_browser_replay"] = "same_rating_indicator"
        if (primary.provenance == "reproduced" and primary.persona_id == "detector:section-link"
                and section_replay_verified(evidence_detail)):
            verification_kind = "section_transition_twice"
        if id(primary) in probe_proofs:
            verification_kind = probe_proofs[id(primary)]
            evidence_detail["fresh_browser_replay"] = {
                "exact_axe_target_replay": "same_rule_and_target", "keyboard_focus_drop_replay": "same_keyboard_focus_drop",
                "css_viewport_overflow_replay": "same_css_viewport_overflow",
                "target_size_layout_replay": "same_target_in_page_and_fallback_font_layouts",
            }[verification_kind]
        elif exact_probe_kind(primary):
            evidence_detail["fresh_browser_replay"] = "unconfirmed"
            if id(primary) in layout_limited:
                evidence_detail["verification_limit"] = "Browser policy blocked a stylesheet or font in the replay context."
            elif evidence_detail.get("rule_id") == "target-size":
                evidence_detail["verification_limit"] = "The target did not verify in both font layouts or replay could not complete."

        repro_block: dict[str, Any] | None = None
        if primary.category == "functional" and primary.recorded_steps_up_to_here and do_live_replay and not extra_secrets:
            succ, att = await run_three_x_replay(
                run_id=run_id, entry_url=entry_url, steps=primary.recorded_steps_up_to_here,
                allowed_primary_hosts=allowed_primary_hosts, symptom=evidence_detail,
            )
            if succ == att == 3:
                verification_kind = "functional_symptom_three_times"
            if att > 0:
                repro_block = {
                    "rate": f"{succ}/{att}",
                    "steps": [
                        f"{s.step_index}. {s.action_type} ({s.locator_bundle.get('name') or s.locator_bundle.get('css') or ''})"
                        for s in primary.recorded_steps_up_to_here
                    ],
                    "recorded_actions": [
                        {"action_type": s.action_type, "locator_bundle": s.locator_bundle}
                        for s in primary.recorded_steps_up_to_here
                    ],
                }

        if primary.control_geometry and not extra_secrets:
            from io import BytesIO

            from PIL import Image, ImageDraw
            width, height, x, y, w, h = primary.control_geometry
            if min(width, height, w, h) > 0 and x < width and y < height and x + w > 0 and y + h > 0:
                scale = min(480 / width, 360 / height)
                diagram = Image.new("RGB", (max(1, round(width * scale)), max(1, round(height * scale))), "white")
                ImageDraw.Draw(diagram).rectangle([int(max(0, x) * scale), int(max(0, y) * scale),
                    int(min(width, x + w) * scale), int(min(height, y + h) * scale)], outline="#253955", width=2)
                png = BytesIO()
                diagram.save(png, format="PNG")
                artifact = store.put_bytes(org_id=org_id, run_id=run_id, kind="control_location",
                    content_type="image/png", data=png.getvalue())
                all_artifacts.append(artifact)
                evidence_refs.append({"kind": "control_location", "sha256": artifact.sha256, "url": evidence_url,
                                      "step_index": primary.step_index})
        # Store captured screenshot bytes if available, otherwise store structured evidence JSON
        if allow_media and not extra_secrets and primary.screenshot_png:
            art = store.put_bytes(
                org_id=org_id,
                run_id=run_id,
                kind="screenshot",
                content_type="image/png",
                data=primary.screenshot_png,
            )
            all_artifacts.append(art)
            evidence_refs.append({"sha256": art.sha256, "kind": "screenshot", "url": evidence_url, "step_index": primary.step_index})

        detail_bytes = json.dumps(
            {
                "url": evidence_url,
                "engine": primary.engine,
                "evidence_detail": evidence_detail,
                "detector_replay": verification_kind, "report_version": report_version,
                "persona_ids": sorted({g.persona_id for g in group}),
                "observations": [{"persona_id": g.persona_id, "step_index": g.step_index,
                                  "evidence": redact_evidence(g.evidence_detail, extra_secrets)} for g in group],
            },
            sort_keys=True,
        ).encode("utf-8")
        json_art = store.put_bytes(
            org_id=org_id,
            run_id=run_id,
            kind="evidence_json",
            content_type="application/json",
            data=detail_bytes,
        )
        all_artifacts.append(json_art)
        evidence_refs.append({"sha256": json_art.sha256, "kind": "evidence_json", "url": evidence_url,
                              "reference": primary.browser_evidence.reference if primary.browser_evidence else None})

        # Schema rule: NEVER publish a finding without >=1 verifiable evidence ref
        if not evidence_refs:
            continue

        if verification_kind:
            evidence_detail[VERIFICATION_KEY] = {"version": 1, "kind": verification_kind, "sha256": json_art.sha256}
        provenance = published_provenance("reproduced" if verification_kind else primary.provenance,
                                         primary.category, evidence_detail, evidence_refs)

        confidence = primary.confidence
        # Independent evidence-only Judge check for synthetic behavioral claims
        if provenance == "synthetic_behavioral" and llm_gateway and llm_gateway.is_live_configured:
            verdict, _ = await llm_gateway.generate_structured(
                tier="smart",
                bucket="judge",
                system_prompt=(
                    "You are an independent Verification Judge. Reject any claim not directly supported by the provided evidence JSON. "
                    "Never approve ungrounded assumptions."
                ),
                user_text=f"Claim: {redact_evidence(primary.title, extra_secrets)} — "
                          f"{redact_evidence(primary.summary, extra_secrets)}\nEvidence: {detail_bytes.decode('utf-8')}",
                schema_model=JudgeVerdict,
                org_id=org_id,
                run_id=run_id,
                max_tokens=300,
            )
            if not verdict.supported_by_evidence:
                if stats is not None:
                    stats["rejected_by_judge"] += 1
                candidate_dispositions[compute_cluster_signature(primary)] = ("rejected_by_judge", json_art.sha256)
                continue
            confidence = verdict.adjusted_confidence

        affected_personas = sorted({g.persona_name for g in group})
        affected_devices = sorted({g.device_name for g in group})
        sev, sev_breakdown = score_severity_rubric(
            severity_hint=primary.severity_hint,
            reach_count=len(affected_personas),
            total_personas=total_personas,
            category=primary.category,
        )
        candidate_dispositions[compute_cluster_signature(primary)] = (
            finding_disposition(provenance, primary.category, evidence_detail, evidence_refs), json_art.sha256)

        if report_version == 2:
            from backend.app.evidence.confirmation import publication_v2
            labels = publication_v2(provenance, primary.category, evidence_detail, evidence_refs)
            if (verify_browser_controls and not extra_secrets and verification_kind == "exact_axe_target_replay"
                    and primary.engine == primary.category == "accessibility" and evidence_detail.get("rule_id") == "button-name"
                    and labels["disposition"] == "reproduced_candidate"):
                target = evidence_detail.get("target_path") or []
                if len(target) == 1 and isinstance(target[0], str) and evidence_detail.get("selector") == target[0]:
                    status = await native.inspect(primary.url, target[0], dynamic=bool(evidence_detail.get("disclosure")))
                    native.counts[status] += 1
                    proof = store.put_bytes(org_id=org_id, run_id=run_id, kind=REVIEW_KIND, content_type="application/json",
                        data=receipt(org_id, run_id, evidence_url, target[0], json_art.sha256, status))
                    all_artifacts.append(proof)
                    evidence_refs.append({"kind": REVIEW_KIND, "sha256": proof.sha256, "url": evidence_url})
                    if status == "independently_verified":
                        labels["disposition"] = "confirmed_defect"
                    elif status == "policy_blocked":
                        labels["disposition"] = "testing_limitation"
            candidate_dispositions[compute_cluster_signature(primary)] = (labels["disposition"], json_art.sha256)

        verified_list.append(
            VerifiedFinding(
                cluster_signature=compute_cluster_signature(primary),
                category=primary.category,
                engine=primary.engine,
                title=redact_evidence(primary.title, extra_secrets),
                summary=redact_evidence(primary.summary, extra_secrets),
                provenance=provenance,
                severity=sev,
                severity_breakdown=sev_breakdown,
                confidence=round(confidence, 3),
                reproduction=redact_evidence(repro_block, extra_secrets),
                evidence_refs=evidence_refs,
                metrics=evidence_detail,
                affected={
                    "personas": affected_personas,
                    "devices": affected_devices,
                    **{key: evidence_detail[key] for key in ("selector", "target_path", "viewport", "disclosure") if evidence_detail.get(key)},
                    "url": evidence_url,
                },
                standards=sorted({standard for candidate in group for standard in candidate.standards}),
                recommendation=build_recommendation(primary),
            )
        )

    if stats is not None:
        stats["native_contexts"] = native.contexts
        stats.update({"native_" + key: count for key, count in native.counts.items()})
        for disposition in ("confirmed_defect", "reproduced_candidate", "advisory", "unconfirmed_candidate", "qualitative_observation", "testing_limitation", "measurement"):
            stats["advisories" if disposition == "advisory" else disposition + "s"] = sum(result == disposition for result, _ in candidate_dispositions.values())
    reviewed = []
    for index, candidate in enumerate(candidates):
        identity = compute_cluster_signature(candidate)
        disposition, ref = (candidate_dispositions.get(identity, ("not_assembled", None)) if _has_grounded_evidence(candidate)
                                else ("rejected_without_evidence", None))
        candidate_class = finding_disposition(candidate.provenance, candidate.category, candidate.evidence_detail)
        reviewed.append({"candidate_index": index, "identity": identity, "engine": candidate.engine, "category": candidate.category,
                             "submitted_as": candidate_class, "source": candidate.persona_id, "title": redact_text(candidate.title, extra_secrets),
                             "route": redact_evidence_url(candidate.url, extra_secrets), "disposition": disposition,
                             "evidence_sha256": ref})
    all_artifacts.append(store.put_bytes(org_id=org_id, run_id=run_id, kind="candidate_assessment_json",
                           content_type="application/json", data=json.dumps(reviewed, sort_keys=True).encode()))
    return verified_list, all_artifacts
