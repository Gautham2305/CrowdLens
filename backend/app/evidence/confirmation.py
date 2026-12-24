"""Customer-facing confirmation derived from independent browser checks."""

from __future__ import annotations

import re
from typing import Any

VERIFICATION_KEY = "independent_browser_verification"


def section_replay_verified(metrics: dict[str, Any]) -> bool:
    return (
        metrics.get("root_cause") == "missing_fragment_target"
        and metrics.get("route_check") == "unchanged"
        and metrics.get("distinct_fragment_transition") is True
        and metrics.get("independent_samples") == [1, 2]
        and bool(metrics.get("control") and metrics.get("target"))
    )


def evidence_status(provenance: str, category: str, metrics: dict[str, Any], refs: list | None = None) -> str:
    if provenance == "reproduced":
        proof = metrics.get(VERIFICATION_KEY)
        if isinstance(proof, dict) and proof.get("version") == 1:
            digest = proof.get("sha256")
            has_evidence = isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest) and any(
                isinstance(ref, dict) and ref.get("kind") == "evidence_json" and ref.get("sha256") == digest
                for ref in refs or []
            )
            kind = proof.get("kind")
            if has_evidence and (
                (kind == "section_transition_twice" and category == "functional" and section_replay_verified(metrics))
                or (kind == "unnamed_control_replay" and category == "accessibility"
                    and metrics.get("fresh_browser_replay") == "same_unnamed_control")
                or (kind == "visual_rating_replay" and category == "accessibility"
                    and metrics.get("root_cause") == "rating_missing_alternative"
                    and metrics.get("fresh_browser_replay") == "same_rating_indicator")
                or (kind == "functional_symptom_three_times" and category == "functional")
                or (kind == "exact_axe_target_replay" and bool(metrics.get("target_path"))
                    and (category == "accessibility" and bool(metrics.get("rule_id"))
                         or category == "responsive" and metrics.get("rule_id") == "target-size" and bool(metrics.get("viewport")))
                    and metrics.get("fresh_browser_replay") == "same_rule_and_target")
                or (kind == "target_size_layout_replay" and category in {"accessibility", "responsive"}
                    and metrics.get("rule_id") == "target-size" and bool(metrics.get("target_path"))
                    and bool(metrics.get("viewport"))
                    and metrics.get("fresh_browser_replay") == "same_target_in_page_and_fallback_font_layouts")
                or (kind == "keyboard_focus_drop_replay" and category == "accessibility"
                    and metrics.get("root_cause") == "keyboard_focus_dropped" and bool(metrics.get("selector"))
                    and metrics.get("fresh_browser_replay") == "same_keyboard_focus_drop")
                or (kind == "css_viewport_overflow_replay" and category == "responsive"
                    and metrics.get("root_cause") == "horizontal_overflow" and bool(metrics.get("viewport"))
                    and metrics.get("fresh_browser_replay") == "same_css_viewport_overflow")
            ):
                return "browser_reproduced"
    if provenance == "synthetic_behavioral":
        return "persona_observation"
    if provenance == "measured" and category == "accessibility" and metrics.get("rule_id"):
        return "automated_accessibility_check"
    return "measurement" if provenance == "measured" else "needs_review"


def published_provenance(provenance: str, category: str, metrics: dict[str, Any], refs: list | None = None) -> str:
    if provenance in {"reproduced", "human_validated"} and evidence_status(provenance, category, metrics, refs) == "needs_review":
        return "observed"
    return provenance


def finding_disposition(provenance: str, category: str, metrics: dict[str, Any], refs: list | None = None) -> str:
    status = evidence_status(provenance, category, metrics, refs)
    if status == "browser_reproduced":
        return "confirmed_defect"
    if metrics.get("testing_limitation"):
        return "testing_limitation"
    if status == "persona_observation" or metrics.get("qualitative_observation"):
        return "qualitative_observation"
    if status == "measurement" and (category in {"performance", "load"} or category == "security_hygiene" and any(key in metrics for key in ("missing_headers", "missing_flags", "missing"))):
        return "measurement"
    return "unconfirmed_candidate"

def publication_v2(provenance: str, category: str, metrics: dict[str, Any], refs: list) -> dict[str, Any]:
    """A detector replay is evidence of repeatability. Never trust a detector's own verdict."""
    status = evidence_status(provenance, category, metrics, refs)
    disposition = finding_disposition(provenance, category, metrics, refs)
    replay = "not_attempted"
    if status == "browser_reproduced":
        disposition, replay = "reproduced_candidate", "reproduced"
    elif metrics.get("fresh_browser_replay") == "unconfirmed":
        replay = "unconfirmed"
    if metrics.get("advisory"):
        disposition = "advisory"
    if metrics.get("testing_limitation") or metrics.get("policy_blocked") or metrics.get("policy_induced") or (
        "policy blocked" in str(metrics.get("verification_limit", "")).casefold()
    ):
        disposition = "testing_limitation"
    return {"contract_version": 2, "disposition": disposition, "replay_status": replay,
            "independent_verification": "not_attempted", "evidence_status": status,
            "provenance": published_provenance(provenance, category, metrics, refs),
            "evidence_refs": refs, "confidence": None, "severity": "unrated", "severity_breakdown": {}}


def summary_v2(summary: dict[str, Any] | None) -> dict[str, Any]:
    result = dict(summary or {})
    if "finding_counts" in result:
        result["finding_counts"] = {"total": (result.get("finding_counts") or {}).get("total")}
    stats = dict(result.get("finding_verification") or {})
    if "confirmed_defects" in stats:
        stats.setdefault("reproduced_candidates", stats.pop("confirmed_defects"))
    # The list endpoint does not open the signed manifest. Only detail can certify V2 counts.
    count = None if "native_contexts" in stats else 0
    result["finding_verification"] = {**stats, "confirmed_defects": count, "precision": None, "recall": None}
    return result
