"""Evidence Verification Pipeline: 3x zero-LLM deterministic replay, Judge, Dedupe & Severity Rubric."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.browser.replay import RecordedStepAction, replay_recorded_steps
from backend.app.evidence.store import EvidenceStore, StoredArtifact
from backend.app.llm.gateway import LLMGateway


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
    parsed = urlparse(cf.url)
    norm_path = re.sub(r"/\d+(?=/|$)", "/:id", parsed.path or "/")
    norm_title = re.sub(r"\d+", "N", cf.title.lower())[:60]
    raw = f"{cf.category}|{cf.engine}|{norm_path}|{norm_title}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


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
) -> tuple[int, int]:
    """Replay recorded functional steps 3x deterministically in fresh contexts (0 LLM tokens)."""
    if not steps:
        return 0, 0
    pool = get_browser_pool()
    successes = 0
    attempts = 3
    for i in range(attempts):
        spec = BrowserSessionSpec(
            run_id=run_id,
            session_id=f"repro_{run_id[:6]}_{i}",
            allowed_primary_hosts=set(allowed_primary_hosts),
            record_har=False,
            record_video=False,
        )
        try:
            async with pool.open_session(spec) as sess:
                res = await replay_recorded_steps(sess.page, entry_url, steps)
                if res.reproduced:
                    successes += 1
        except Exception:
            continue
    return successes, attempts


def deduplicate_candidates(candidates: list[CandidateFinding]) -> list[list[CandidateFinding]]:
    """Cluster duplicate findings via exact structural signature + TF-IDF cosine similarity."""
    by_sig: dict[str, list[CandidateFinding]] = {}
    for cf in candidates:
        sig = compute_cluster_signature(cf)
        by_sig.setdefault(sig, []).append(cf)

    groups = list(by_sig.values())
    if len(groups) <= 1:
        return groups

    # Merge synthetic/semantic near-duplicates with TF-IDF similarity >= 0.82 within same category+url
    titles = [f"{g[0].category} {urlparse(g[0].url).path} {g[0].title}" for g in groups]
    vec = TfidfVectorizer(stop_words="english").fit_transform(titles)
    sim = cosine_similarity(vec)

    merged: list[list[CandidateFinding]] = []
    used: set[int] = set()
    for i in range(len(groups)):
        if i in used:
            continue
        bucket = list(groups[i])
        used.add(i)
        for j in range(i + 1, len(groups)):
            if j in used:
                continue
            if (
                groups[i][0].category == groups[j][0].category
                and urlparse(groups[i][0].url).path == urlparse(groups[j][0].url).path
                and sim[i, j] >= 0.82
            ):
                bucket.extend(groups[j])
                used.add(j)
        merged.append(bucket)
    return merged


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
) -> tuple[list[VerifiedFinding], list[StoredArtifact]]:
    """Verify, deduplicate, replay 3x, score severity, and enforce >=1 evidence ref per finding."""
    clusters = deduplicate_candidates(candidates)
    verified_list: list[VerifiedFinding] = []
    all_artifacts: list[StoredArtifact] = []

    for group in clusters:
        primary = group[0]
        evidence_refs: list[dict[str, Any]] = []

        # Store captured screenshot bytes if available, otherwise store structured evidence JSON
        if primary.screenshot_png:
            art = store.put_bytes(
                org_id=org_id,
                run_id=run_id,
                kind="screenshot",
                content_type="image/png",
                data=primary.screenshot_png,
            )
            all_artifacts.append(art)
            evidence_refs.append({"sha256": art.sha256, "kind": "screenshot", "url": primary.url, "step_index": primary.step_index})

        import json

        detail_bytes = json.dumps(
            {
                "url": primary.url,
                "engine": primary.engine,
                "evidence_detail": primary.evidence_detail,
                "persona_ids": list({g.persona_id for g in group}),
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
        evidence_refs.append({"sha256": json_art.sha256, "kind": "evidence_json", "url": primary.url})

        # Schema rule: NEVER publish a finding without >=1 verifiable evidence ref
        if not evidence_refs:
            continue

        provenance = primary.provenance
        repro_block: dict[str, Any] | None = None

        # Run 3x zero-LLM deterministic replay on functional candidates with recorded steps
        if primary.category == "functional" and primary.recorded_steps_up_to_here and do_live_replay:
            succ, att = await run_three_x_replay(
                run_id=run_id,
                entry_url=entry_url,
                steps=primary.recorded_steps_up_to_here,
                allowed_primary_hosts=allowed_primary_hosts,
            )
            if succ == att and att > 0:
                provenance = "reproduced"
            elif succ > 0:
                provenance = "observed"
            repro_block = {
                "rate": f"{succ}/{att}",
                "steps": [
                    f"{s.step_index}. {s.action_type} ({s.locator_bundle.get('name') or s.locator_bundle.get('css') or s.input_value or ''})"
                    for s in primary.recorded_steps_up_to_here
                ],
                "recorded_actions": [
                    {
                        "action_type": s.action_type,
                        "locator_bundle": s.locator_bundle,
                        "input_value": s.input_value,
                    }
                    for s in primary.recorded_steps_up_to_here
                ],
            }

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
                user_text=f"Claim: {primary.title} — {primary.summary}\nEvidence: {detail_bytes.decode('utf-8')}",
                schema_model=JudgeVerdict,
                org_id=org_id,
                run_id=run_id,
                max_tokens=300,
            )
            if not verdict.supported_by_evidence:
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

        verified_list.append(
            VerifiedFinding(
                cluster_signature=compute_cluster_signature(primary),
                category=primary.category,
                engine=primary.engine,
                title=primary.title,
                summary=primary.summary,
                provenance=provenance,
                severity=sev,
                severity_breakdown=sev_breakdown,
                confidence=round(confidence, 3),
                reproduction=repro_block,
                evidence_refs=evidence_refs,
                metrics=primary.evidence_detail,
                affected={
                    "personas": affected_personas,
                    "devices": affected_devices,
                    "url": primary.url,
                },
                standards=list(primary.standards),
                recommendation=build_recommendation(primary),
            )
        )

    return verified_list, all_artifacts
