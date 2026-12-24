"""Evidence Verification Pipeline: 3x zero-LLM deterministic replay, Judge, Dedupe & Severity Rubric."""

from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass, replace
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
from backend.app.detectors.states import open_state
from backend.app.evidence.confirmation import (
    VERIFICATION_KEY,
    finding_disposition,
    publication_v2,
    published_provenance,
    section_replay_verified,
)
from backend.app.evidence.guidance import cause_of, recommendation, reproduction_steps, severity_of
from backend.app.evidence.probe_replay import exact_probe_kind, replay_exact_probes
from backend.app.evidence.store import EvidenceStore, StoredArtifact
from backend.app.evidence.verifier import KIND as VERDICT_KIND
from backend.app.evidence.verifier import ORACLES, Claim, Verifier, claim_kind, error_identity, seal
from backend.app.evidence.verifier import STATUSES as VERDICT_STATUSES
from backend.app.llm.gateway import LLMGateway
from backend.app.perception.serializer import capture_observation, wrap_untrusted_content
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


def defect_signature(group: list[CandidateFinding]) -> str:
    """Name the defect rather than the place. The same component or the same failing request is one defect on any route."""
    detail = next((c.evidence_detail for c in group if c.evidence_detail.get("component")), group[0].evidence_detail)
    cause, category = cause_of(group[0].category, detail), group[0].category
    if detail.get("component"):
        return fingerprint("defect", cause, detail["component"])
    if category == "functional":
        if cause in {"failed_request", "broken_image_http_response"}:
            path = urlparse(str(detail.get("url") or detail.get("image_src") or "")).path
            status = int(detail.get("status") or 0)
            return fingerprint("defect", "http", re.sub(r"\d+|[0-9a-f-]{16,}", "#", path) if status >= 500 else path, status)
        if detail.get("pageerror"):
            return fingerprint("defect", "exception", error_identity(detail["pageerror"]))
        if cause == "missing_fragment_target":
            return fingerprint("defect", cause, detail.get("target"))
    return compute_cluster_signature(group[0])


def occurrence(candidate: CandidateFinding, secrets: tuple[str, ...]) -> dict[str, Any]:
    detail = candidate.evidence_detail
    recipe = detail.get("recipe") or {}
    row = {"url": redact_evidence_url(candidate.url, secrets), "selector": detail.get("selector"), "viewport": detail.get("viewport"),
           "state": " > ".join(step["name"] for step in recipe.get("steps", [])) or detail.get("disclosure"),
           "persona": None if candidate.persona_id.startswith("detector:") else candidate.persona_name}
    return redact_evidence({key: value for key, value in row.items() if value}, secrets)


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


REPLAY_NAMES = {
    "exact_axe_target_replay": "same_rule_and_target", "keyboard_focus_drop_replay": "same_keyboard_focus_drop",
    "css_viewport_overflow_replay": "same_css_viewport_overflow",
    "target_size_layout_replay": "same_target_in_page_and_fallback_font_layouts",
}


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
    routes_inspected: int = 0,
    journey_contexts: frozenset[str] = frozenset(),
) -> tuple[list[VerifiedFinding], list[StoredArtifact]]:
    """Group occurrences into defects, replay and independently check one or two of each, and publish what survives."""
    grounded = [candidate for candidate in candidates if _has_grounded_evidence(candidate)]
    places = deduplicate_candidates(grounded)
    defects: dict[str, list[CandidateFinding]] = {}
    for group in places:
        defects.setdefault(defect_signature(group), []).extend(group)
    # Verify a defect, not every place where it appears. Two places guard against one that is no longer reachable.
    samples = [candidate for members in defects.values() for candidate in _representatives(members)]
    checking = verify_browser_controls and not extra_secrets
    (checked_controls, reproduced_controls), reproduced_ratings, (verified_probes, restricted_layout, attempted) = (
        await asyncio.gather(
            reproduce_unnamed_controls(run_id, entry_url, allowed_primary_hosts, samples),
            reproduce_ratings(run_id, entry_url, allowed_primary_hosts, samples),
            replay_exact_probes(run_id, entry_url, allowed_primary_hosts, samples))
        if checking else ((set(), set()), set(), ({}, set(), set())))
    probe_proofs = {id(samples[index]): kind for index, kind in verified_probes.items()}
    layout_limited = {id(samples[index]) for index in restricted_layout}
    tried = {id(samples[index]) for index in attempted}

    verified_list: list[VerifiedFinding] = []
    all_artifacts: list[StoredArtifact] = []
    outcomes: dict[str, tuple[str, str | None]] = {}
    chosen: dict[str, CandidateFinding] = {}
    for signature, group in defects.items():
        picks = _representatives(group)
        chosen[signature] = next((c for c in picks if id(c) in probe_proofs or c.browser_evidence and c.browser_evidence.reference in reproduced_controls),
                                 picks[0])

    verdicts: dict[str, tuple[str, dict[str, Any], str | None]] = {}
    claims: dict[str, Claim] = {}
    if checking and report_version == 2:
        for signature, primary in chosen.items():
            kind = claim_kind(primary.category, primary.evidence_detail)
            if kind and not primary.evidence_detail.get("testing_limitation") and not primary.evidence_detail.get("advisory"):
                claims[signature] = Claim(signature, primary.url, kind, primary.engine, primary.evidence_detail)
        verifier = Verifier(run_id, allowed_primary_hosts, open_state)
        verdicts = await verifier.review(list(claims.values()))

    if stats is not None:
        stats.update(candidates=len(candidates), rejected_without_evidence=len(candidates) - len(grounded),
                     duplicates=len(grounded) - len(places), distinct_defects=len(defects), rejected_by_judge=0,
                     unnamed_controls_replayed=len(checked_controls), unnamed_controls_reproduced=len(reproduced_controls),
                     visual_ratings_reproduced=len(reproduced_ratings), exact_probe_candidates=sum(
                         exact_probe_kind(candidate) is not None for candidate in samples), exact_probes_reproduced=len(verified_probes),
                     layout_probes_with_restricted_assets=len(restricted_layout))
    total_routes = max(routes_inspected, len({page_context(candidate.url) for candidate in grounded}))

    for signature, group in defects.items():
        primary = chosen[signature]
        evidence_refs: list[dict[str, Any]] = []
        evidence_url = redact_evidence_url(primary.url, extra_secrets)
        evidence_detail = redact_evidence(primary.evidence_detail, extra_secrets)
        for reserved in (VERIFICATION_KEY, "fresh_browser_replay", "replay_status"):
            evidence_detail.pop(reserved, None)
        browser_reference = primary.browser_evidence.reference if primary.browser_evidence else None
        verification_kind: str | None = None
        replay = "not_attempted" if exact_probe_kind(primary) or primary.browser_evidence else "not_replayable"
        if browser_reference in checked_controls:
            replay = "reproduced" if browser_reference in reproduced_controls else "not_reproduced"
            evidence_detail["fresh_browser_replay"] = "same_unnamed_control" if replay == "reproduced" else "unconfirmed"
        if browser_reference in reproduced_controls:
            verification_kind = "unnamed_control_replay"
        if (primary.persona_id == "detector:ratings"
                and (primary.url, evidence_detail.get("selector"), evidence_detail.get("mechanism")) in reproduced_ratings):
            verification_kind, replay = "visual_rating_replay", "reproduced"
            evidence_detail["fresh_browser_replay"] = "same_rating_indicator"
        if primary.persona_id == "detector:section-link" and section_replay_verified(evidence_detail):
            verification_kind, replay = "section_transition_twice", "reproduced"
        if id(primary) in probe_proofs:
            verification_kind, replay = probe_proofs[id(primary)], "reproduced"
            evidence_detail["fresh_browser_replay"] = REPLAY_NAMES[verification_kind]
        elif exact_probe_kind(primary):
            evidence_detail["fresh_browser_replay"] = "unconfirmed"
            if id(primary) in layout_limited:
                replay = "policy_limited"
                evidence_detail["verification_limit"] = "Browser policy blocked a stylesheet or font in the replay context."
            elif id(primary) in tried:
                replay = "not_reproduced"
                if evidence_detail.get("rule_id") == "target-size":
                    evidence_detail["verification_limit"] = "The target did not verify in both font layouts or replay could not complete."

        repro_block: dict[str, Any] = {"steps": reproduction_steps(evidence_url, evidence_detail)}
        if primary.category == "functional" and primary.recorded_steps_up_to_here and do_live_replay and not extra_secrets:
            succ, att = await run_three_x_replay(
                run_id=run_id, entry_url=entry_url, steps=primary.recorded_steps_up_to_here,
                allowed_primary_hosts=allowed_primary_hosts, symptom=evidence_detail,
            )
            if succ == att == 3:
                verification_kind, replay = "functional_symptom_three_times", "reproduced"
            if att > 0:
                replay = replay if succ == 3 else "not_reproduced"
                actions = [{"action_type": s.action_type, "locator_bundle": s.locator_bundle} for s in primary.recorded_steps_up_to_here]
                repro_block = {"rate": f"{succ}/{att}", "steps": reproduction_steps(redact_evidence_url(entry_url, extra_secrets), {}, actions),
                               "recorded_actions": actions}
        evidence_detail["replay_status"] = replay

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
            art = store.put_bytes(org_id=org_id, run_id=run_id, kind="screenshot", content_type="image/png", data=primary.screenshot_png)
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
                                  "evidence": redact_evidence(g.evidence_detail, extra_secrets)} for g in group[:60]],
            },
            sort_keys=True,
        ).encode("utf-8")
        json_art = store.put_bytes(org_id=org_id, run_id=run_id, kind="evidence_json", content_type="application/json", data=detail_bytes)
        all_artifacts.append(json_art)
        evidence_refs.append({"sha256": json_art.sha256, "kind": "evidence_json", "url": evidence_url, "reference": browser_reference})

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
                user_text=wrap_untrusted_content(f"Claim: {redact_evidence(primary.title, extra_secrets)} — "
                          f"{redact_evidence(primary.summary, extra_secrets)}\nEvidence: {detail_bytes.decode('utf-8')}"),
                schema_model=JudgeVerdict,
                org_id=org_id,
                run_id=run_id,
                max_tokens=300,
            )
            if not verdict.supported_by_evidence:
                if stats is not None:
                    stats["rejected_by_judge"] += 1
                outcomes[signature] = ("rejected_by_judge", json_art.sha256)
                continue
            confidence = verdict.adjusted_confidence

        status = None
        if signature in verdicts:
            status, seen, session = verdicts[signature]
            shown = replace(claims[signature], url=evidence_url, detail=evidence_detail)
            body = seal(org_id, run_id, shown, claims[signature].kind, status, redact_evidence(seen, extra_secrets), session)
            proof = store.put_bytes(org_id=org_id, run_id=run_id, kind=VERDICT_KIND, content_type="application/json", data=body)
            all_artifacts.append(proof)
            evidence_refs.append({"kind": VERDICT_KIND, "sha256": proof.sha256, "url": evidence_url, "verdict": body.decode()})
            if status == "contradicted":
                # The independent check looked at the same element and disagreed. Keep the record and do not publish the claim.
                outcomes[signature] = ("contradicted", proof.sha256)
                continue
            if status == "policy_blocked":
                evidence_detail.update(testing_limitation=True, verification_limit="Our access boundary blocked something this check depends on.")

        confirmed = status == "independently_verified"
        contexts = {page_context(member.url) for member in group}
        severity, breakdown = severity_of(primary.category, evidence_detail, confirmed=confirmed or report_version == 1 and bool(verification_kind),
                                          spread=len(contexts), routes=total_routes, on_journey=bool(contexts & journey_contexts))
        disposition = finding_disposition(provenance, primary.category, evidence_detail, evidence_refs)
        if report_version == 2:
            disposition = publication_v2(provenance, primary.category, evidence_detail, evidence_refs)["disposition"]
            if confirmed and disposition not in {"testing_limitation", "advisory"}:
                disposition = "confirmed_defect"
        outcomes[signature] = (disposition, json_art.sha256)

        standards = sorted({standard for candidate in group for standard in candidate.standards})
        seen_places = list({json.dumps(row, sort_keys=True): row for row in (occurrence(member, extra_secrets) for member in group)}.values())
        verified_list.append(VerifiedFinding(
            cluster_signature=signature, category=primary.category, engine=primary.engine,
            title=redact_evidence(primary.title, extra_secrets), summary=redact_evidence(primary.summary, extra_secrets),
            provenance=provenance, severity=severity, severity_breakdown=breakdown, confidence=round(confidence, 3),
            reproduction=redact_evidence(repro_block, extra_secrets), evidence_refs=evidence_refs, metrics=evidence_detail,
            affected={
                "personas": sorted({member.persona_name for member in group if not member.persona_id.startswith("detector:")}),
                "devices": sorted({member.device_name for member in group}),
                **{key: evidence_detail[key] for key in ("selector", "target_path", "viewport", "disclosure", "recipe") if evidence_detail.get(key)},
                "url": evidence_url, "defect": signature, "occurrences": seen_places[:40], "occurrence_count": len(seen_places), "route_count": len(contexts),
            },
            standards=standards, recommendation=recommendation(primary.category, evidence_detail, standards),
        ))

    if stats is not None:
        if verdicts:
            stats["verifier_contexts"] = verifier.contexts
            stats.update({"verdict_" + key: verifier.counts.get(key, 0) for key in VERDICT_STATUSES})
        eligible = sum(claim.kind in ORACLES for claim in claims.values())
        stats.update(verification_eligible=eligible, verification_attempted=eligible - sum(
            verdicts[key][0] == "budget_exhausted" for key in claims if key in verdicts))
        for disposition in ("confirmed_defect", "reproduced_candidate", "advisory", "unconfirmed_candidate", "qualitative_observation", "testing_limitation", "measurement"):
            stats["advisories" if disposition == "advisory" else disposition + "s"] = sum(result == disposition for result, _ in outcomes.values())
    by_place = {compute_cluster_signature(member): signature for signature, group in defects.items() for member in group}
    reviewed = []
    for index, candidate in enumerate(candidates):
        identity = compute_cluster_signature(candidate)
        disposition, ref = (outcomes.get(by_place.get(identity, ""), ("not_assembled", None)) if _has_grounded_evidence(candidate)
                                else ("rejected_without_evidence", None))
        candidate_class = finding_disposition(candidate.provenance, candidate.category, candidate.evidence_detail)
        reviewed.append({"candidate_index": index, "identity": identity, "defect": by_place.get(identity), "engine": candidate.engine, "category": candidate.category,
                             "submitted_as": candidate_class, "source": candidate.persona_id, "title": redact_text(candidate.title, extra_secrets),
                             "route": redact_evidence_url(candidate.url, extra_secrets), "disposition": disposition,
                             "evidence_sha256": ref})
    all_artifacts.append(store.put_bytes(org_id=org_id, run_id=run_id, kind="candidate_assessment_json",
                           content_type="application/json", data=json.dumps(reviewed, sort_keys=True).encode()))
    return verified_list, all_artifacts


def _representatives(group: list[CandidateFinding]) -> list[CandidateFinding]:
    """Prefer a place with an exact element, no blocked input and no interaction before it. Then one on another route."""
    ranked = sorted(group, key=lambda c: (bool(c.evidence_detail.get("testing_limitation")), not c.evidence_detail.get("selector"),
                                          bool(c.evidence_detail.get("recipe") or c.evidence_detail.get("disclosure")), exact_probe_kind(c) is None))
    other = next((c for c in ranked[1:] if page_context(c.url) != page_context(ranked[0].url)), None)
    return ranked[:1] + ([other] if other else [])
