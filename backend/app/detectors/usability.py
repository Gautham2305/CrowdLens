"""Engine 2: usability findings, path optimality, and journey funnels."""

from __future__ import annotations

from collections import deque
from typing import Any

from backend.app.agent.runtime import AgentSessionOutcome, CandidateFinding
from backend.app.llm.gateway import LLMGateway


def _shortest_path_length(app_model: dict[str, Any], start_sig: str, target_sig: str) -> int | None:
    if start_sig == target_sig:
        return 0
    adj: dict[str, list[str]] = {}
    for edge in app_model.get("edges", []):
        adj.setdefault(edge["from"], []).append(edge["to"])
    q = deque([(start_sig, 0)])
    seen = {start_sig}
    while q:
        cur, dist = q.popleft()
        for nxt in adj.get(cur, []):
            if nxt == target_sig:
                return dist + 1
            if nxt not in seen:
                seen.add(nxt)
                q.append((nxt, dist + 1))
    return None


def compute_journey_analytics(
    app_model: dict[str, Any], outcomes: list[AgentSessionOutcome]
) -> dict[str, Any]:
    """Compute quantitative journey funnel, path optimality, backtrack & abandonment analytics."""
    step_funnel: dict[int, dict[str, int]] = {}
    abandon_hotspots: dict[str, int] = {}
    path_ratios: list[float] = []

    for o in outcomes:
        if o.outcome_verified and len(o.steps) >= 2:
            opt = _shortest_path_length(
                app_model, o.steps[0].state_signature, o.steps[-1].state_signature
            )
            if opt and opt <= len(o.steps) - 1:
                path_ratios.append(round(opt / (len(o.steps) - 1), 3))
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
        "avg_path_efficiency": round(sum(path_ratios) / len(path_ratios), 3) if path_ratios else None,
        "path_efficiency_sample": len(path_ratios),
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
    """Aggregate observed findings and measured behavioral friction."""
    analytics = compute_journey_analytics(app_model, agent_outcomes)
    findings: list[CandidateFinding] = []

    for o in agent_outcomes:
        for cf in o.candidate_findings:
            if cf.engine == "usability":
                findings.append(cf)

    # Detect excessive friction / high frustration hotspots deterministically
    high_frustration_sessions = [o for o in agent_outcomes if o.frustration_score >= 0.7]
    for sample in high_frustration_sessions:
        last_step = sample.steps[-1] if sample.steps else None
        findings.append(
            CandidateFinding(
                category="usability",
                engine="usability",
                title="Elevated modeled friction during a persona journey",
                summary=f"Modeled frustration reached {sample.frustration_score:.2f}. Review this session before attributing a cause.",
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
                evidence_detail={"qualitative_observation": True, "step_count": len(sample.steps),
                                 "frustration": sample.frustration_score, "status": sample.status},
            )
        )

    return findings, analytics
