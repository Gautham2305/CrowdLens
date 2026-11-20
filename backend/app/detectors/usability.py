"""Engine 2: Usability, UX, Path Optimality, Journey Funnels & Grounded Heuristic Evaluation."""

from __future__ import annotations

from collections import deque
from typing import Any

from pydantic import BaseModel, Field

from backend.app.agent.runtime import AgentSessionOutcome, CandidateFinding
from backend.app.llm.gateway import LLMGateway


class HeuristicIssueItem(BaseModel):
    title: str
    heuristic_name: str
    summary: str
    severity: str
    cited_url: str
    cited_persona_id: str
    recommendation: str


class GroundedHeuristicBatch(BaseModel):
    issues: list[HeuristicIssueItem] = Field(default_factory=list)


def _shortest_path_length(app_model: dict[str, Any], start_sig: str, target_sig: str) -> int:
    if start_sig == target_sig:
        return 1
    adj: dict[str, list[str]] = {}
    for edge in app_model.get("edges", []):
        adj.setdefault(edge["from"], []).append(edge["to"])
    q = deque([(start_sig, 1)])
    seen = {start_sig}
    while q:
        cur, dist = q.popleft()
        for nxt in adj.get(cur, []):
            if nxt == target_sig:
                return dist + 1
            if nxt not in seen:
                seen.add(nxt)
                q.append((nxt, dist + 1))
    return 2


def compute_journey_analytics(
    app_model: dict[str, Any], outcomes: list[AgentSessionOutcome]
) -> dict[str, Any]:
    """Compute quantitative journey funnel, path optimality, backtrack & abandonment analytics."""
    step_funnel: dict[int, dict[str, int]] = {}
    abandon_hotspots: dict[str, int] = {}
    path_ratios: list[float] = []

    for o in outcomes:
        if o.steps:
            opt = _shortest_path_length(
                app_model, o.steps[0].state_signature, o.steps[-1].state_signature
            )
            path_ratios.append(round(min(1.0, opt / max(1, len(o.steps))), 3))
        for st in o.steps:
            bucket = step_funnel.setdefault(st.step_index, {"reached": 0, "frustrated": 0})
            bucket["reached"] += 1
            if st.frustration_after >= 0.6:
                bucket["frustrated"] += 1
        if o.status == "abandoned" and o.steps:
            last_url = o.steps[-1].url
            abandon_hotspots[last_url] = abandon_hotspots.get(last_url, 0) + 1

    return {
        "total_sessions": len(outcomes),
        "completed_verified": sum(1 for o in outcomes if o.outcome_verified),
        "abandoned_count": sum(1 for o in outcomes if o.status == "abandoned"),
        "avg_path_efficiency": round(sum(path_ratios) / len(path_ratios), 3) if path_ratios else 1.0,
        "avg_modeled_human_ms": int(sum(o.modeled_human_ms for o in outcomes) / max(1, len(outcomes))),
        "step_funnel": [{"step": k, **v} for k, v in sorted(step_funnel.items())],
        "abandon_hotspots": [{"url": k, "count": v} for k, v in abandon_hotspots.items()],
    }


async def run_usability_engine(
    *,
    run_id: str,
    org_id: str,
    app_model: dict[str, Any],
    agent_outcomes: list[AgentSessionOutcome],
    llm_gateway: LLMGateway | None = None,
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Aggregate behavioral friction findings + grounded Nielsen heuristic evaluation."""
    analytics = compute_journey_analytics(app_model, agent_outcomes)
    findings: list[CandidateFinding] = []

    for o in agent_outcomes:
        for cf in o.candidate_findings:
            if cf.engine == "usability":
                findings.append(cf)

    # Detect excessive friction / high frustration hotspots deterministically
    high_frustration_sessions = [o for o in agent_outcomes if o.frustration_score >= 0.7]
    if high_frustration_sessions:
        sample = high_frustration_sessions[0]
        last_step = sample.steps[-1] if sample.steps else None
        findings.append(
            CandidateFinding(
                category="usability",
                engine="usability",
                title=f"Elevated behavioral friction across {len(high_frustration_sessions)} persona session(s)",
                summary=(
                    f"{len(high_frustration_sessions)}/{len(agent_outcomes)} synthetic persona sessions experienced "
                    f"measured frustration >= 0.70 (dead clicks, errors, or backtracking)."
                ),
                provenance="synthetic_behavioral",
                severity_hint="medium",
                confidence=0.80,
                url=last_step.url if last_step else "",
                step_index=last_step.step_index if last_step else None,
                persona_id=sample.persona_id,
                persona_name=sample.persona_name,
                device_name="multi",
                modality="multi",
                screenshot_png=last_step.screenshot_png if last_step else None,
                evidence_detail=analytics,
            )
        )

    # Grounded LLM heuristic evaluation over recorded session traces
    if llm_gateway and llm_gateway.is_live_configured and agent_outcomes:
        compact_traces = [
            {
                "persona_id": o.persona_id,
                "persona_name": o.persona_name,
                "status": o.status,
                "frustration": o.frustration_score,
                "abandon_cause": o.abandonment_cause,
                "memory": o.memory.get("episodic", [])[-5:],
                "urls": [s.url for s in o.steps[-5:]],
            }
            for o in agent_outcomes[:10]
        ]
        known_urls = {s.url for o in agent_outcomes for s in o.steps}
        batch, _ = await llm_gateway.generate_structured(
            tier="smart",
            bucket="judge",
            system_prompt=(
                "Perform a Nielsen 10-Heuristic UX review strictly grounded in the recorded synthetic persona traces. "
                "Every cited_url MUST match one of the recorded URLs."
            ),
            user_text=f"Traces: {compact_traces}",
            schema_model=GroundedHeuristicBatch,
            org_id=org_id,
            run_id=run_id,
            max_tokens=1000,
        )
        from typing import Literal, cast

        for item in batch.issues:
            if item.cited_url in known_urls:
                sev_val: Literal["critical", "high", "medium", "low", "info"] = cast(
                    Literal["critical", "high", "medium", "low", "info"],
                    item.severity if item.severity in {"critical", "high", "medium", "low", "info"} else "medium",
                )
                findings.append(
                    CandidateFinding(
                        category="usability",
                        engine="usability",
                        title=item.title,
                        summary=f"[{item.heuristic_name}] {item.summary}",
                        provenance="synthetic_behavioral",
                        severity_hint=sev_val,
                        confidence=0.75,
                        url=item.cited_url,
                        step_index=None,
                        persona_id=item.cited_persona_id,
                        persona_name="UX Heuristic Analyst",
                        device_name="multi",
                        modality="multi",
                        evidence_detail={"recommendation": item.recommendation, "heuristic": item.heuristic_name},
                    )
                )

    return findings, analytics
