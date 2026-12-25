"""The one view of a run that the API, every export and the worker share."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import uuid
from collections.abc import Sequence
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.db.models import AgentSession, AppModel, CoverageItem, Finding, LoadTest, Persona, Run
from backend.app.evidence.confirmation import certify, publication_v2, summary_v2
from backend.app.evidence.native_review import apply_review
from backend.app.evidence.store import evidence_store, manifest_state
from backend.app.reporting.exporters import export_problem, generate_standalone_html_report
from backend.app.reporting.html_report import report_limits


def finding_labels(finding: Finding, signed_digests: set[tuple[str, str]]) -> dict[str, Any]:
    metrics = finding.metrics_json or {}
    refs = [ref for ref in finding.evidence_refs_json or []
            if (ref.get("kind"), ref.get("sha256")) in signed_digests]
    labels = publication_v2(finding.provenance, finding.category, metrics, refs)
    apply_review(labels, finding, signed_digests)
    certify(labels, finding, signed_digests)
    return labels


def signed_evidence_digests(run: Run, verified: bool) -> set[tuple[str, str]]:
    return {(item.get("kind"), item["sha256"]) for item in (run.manifest_json or {}).get("artifacts", [])} if verified else set()


async def manifest(run: Run, org_id: uuid.UUID, *, fresh: bool = False) -> tuple[bool, str]:
    return await asyncio.to_thread(manifest_state, run.manifest_json, run.manifest_signature, org_id=str(org_id), run_id=str(run.id), fresh=fresh)


_DISPOSITIONS = ("confirmed_defect", "reproduced_candidate", "unconfirmed_candidate", "advisory", "qualitative_observation",
                 "measurement", "testing_limitation")
_SEVERITIES = ("critical", "high", "medium", "low", "info", "unrated")


def by_weight(findings: Sequence[Finding], labels: dict[uuid.UUID, dict[str, Any]]) -> list[Finding]:
    """Confirmed and severe first, in an order that stays the same between pages."""
    return sorted(findings, key=lambda f: (_DISPOSITIONS.index(labels[f.id]["disposition"]), _SEVERITIES.index(labels[f.id]["severity"]),
                                           f.title, str(f.id)))


def finding_row(f: Finding, labels: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(f.id), "cluster_id": str(f.cluster_id), "category": f.category, "engine": f.engine, "title": f.title,
        "summary": f.summary, "confidence": f.confidence, "reproduction": f.reproduction_json, "metrics": f.metrics_json,
        "affected": f.affected_json, "standards": f.standards_json, "recommendation": f.recommendation_json,
        "status": f.status, "regression_state": f.regression_state, **labels,
    }


async def run_detail(run_id: uuid.UUID, org_id: uuid.UUID, db: AsyncSession, findings_limit: int | None) -> dict[str, Any]:
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    app_model = (
        (await db.execute(select(AppModel).where(AppModel.id == run.app_model_id))).scalar_one_or_none()
        if run.app_model_id
        else None
    )
    personas = (await db.execute(select(Persona).where(Persona.run_id == run_id))).scalars().all()
    sessions = (await db.execute(select(AgentSession).where(AgentSession.run_id == run_id))).scalars().all()
    findings = (await db.execute(select(Finding).where(Finding.run_id == run_id))).scalars().all()
    cov = (await db.execute(select(CoverageItem).where(CoverageItem.run_id == run_id))).scalars().all()
    load_tests = (await db.execute(select(LoadTest).where(LoadTest.run_id == run_id))).scalars().all()

    manifest_ok, manifest_msg = await manifest(run, org_id, fresh=findings_limit is None)
    signed_digests = signed_evidence_digests(run, manifest_ok)
    labels = {f.id: finding_labels(f, signed_digests) for f in findings}
    summary = summary_v2(run.summary_json)
    summary["finding_counts"] = {"total": len(labels), **{
        severity: sum(row["severity"] == severity for row in labels.values())
        for severity in ("critical", "high", "medium", "low", "info", "unrated")
    }}
    for disposition in ("confirmed_defect", "reproduced_candidate", "unconfirmed_candidate", "testing_limitation",
                        "qualitative_observation", "advisory", "measurement"):
        summary["finding_verification"]["advisories" if disposition == "advisory" else disposition + "s"] = sum(
            row["disposition"] == disposition for row in labels.values()
        )

    if run.evidence_expired_at:
        # The recorded totals outlive the evidence. Absent rows must not read as a clean result.
        summary["finding_counts"] = (run.summary_json or {}).get("finding_counts")

    return {
        "id": str(run.id),
        # The same sentences as in the exported report.
        "limitations": report_limits({"summary": summary}),
        "created_at": run.created_at.isoformat(),
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "project_id": str(run.project_id),
        "environment_id": str(run.environment_id),
        "status": run.status,
        "evidence_expired_at": run.evidence_expired_at.isoformat() if run.evidence_expired_at else None,
        "mode": run.mode,
        "agent_count": run.agent_count,
        "concurrency": run.concurrency,
        "actual_cost_usd": float(run.actual_cost_usd),
        "credits_reserved": run.credits_reserved,
        "credits_settled": run.credits_settled,
        "contract_version": 2,
        "manual_load_available": True,
        "summary": summary,
        "manifest_verified": manifest_ok,
        "manifest_status": manifest_msg,
        "manifest_scope": ("partial" if run.manifest_json.get("partial") else "complete") if run.manifest_signature else None,
        "app_brief": app_model.brief_json if app_model else None,
        "app_graph": app_model.graph_json if app_model else None,
        "fingerprint": app_model.fingerprint_json if app_model else None,
        "coverage_map": [{"engine": c.engine, "status": c.status, "reason": c.reason, **((run.summary_json or {}).get("engine_execution") or {}).get(c.engine, {})} for c in cov],
        "personas": [
            {
                "id": str(p.id),
                "name": p.name,
                "segment_id": p.segment_id,
                "narrative": p.narrative_json,
                "behavioral_profile": p.behavioral_profile_json,
                "domain_attributes": p.domain_attributes_json,
                "mission": p.mission_json,
            }
            for p in personas
        ],
        "sessions": [
            {
                "id": str(s.id),
                "persona_id": str(s.persona_id),
                "status": s.status,
                "outcome": s.outcome,
                "outcome_verified": s.outcome_verified,
                "frustration_score": s.frustration_score,
                "modeled_human_ms": s.modeled_human_ms,
                "measured_latency_ms": s.measured_latency_ms,
                "step_count": s.step_count,
                "abandonment_cause": s.abandonment_cause,
                "termination": (s.memory_json or {}).get("termination"),
                "ended_at": (s.memory_json or {}).get("ended_at"),
                "trace_artifact_sha256": s.trace_artifact_sha256,
                "har_artifact_sha256": s.har_artifact_sha256,
                "video_artifact_sha256": s.video_artifact_sha256,
            }
            for s in sessions
        ],
        "findings_total": len(findings),
        "findings": [finding_row(f, labels[f.id]) for f in by_weight(findings, labels)[:findings_limit]],
        "load_tests": [
            {
                "id": str(lt.id),
                "profile": lt.profile,
                "target_vus": lt.target_vus,
                "status": lt.status,
                "metrics": lt.metrics_json,
                "k6_script_text": lt.k6_script_text,
            }
            for lt in load_tests
        ],
    }


async def report_document(detail: dict[str, Any], org_id: uuid.UUID) -> str:
    """One self-contained page for a person who has no account. Every value is escaped by the exporter."""
    findings, run_id = detail["findings"], detail["id"]
    # These references were already checked against the signed manifest.
    crops = [ref["sha256"] for row in findings for ref in row["evidence_refs"] if ref.get("kind") == "element_crop"]
    pictures: dict[str, bytes] = {}
    for digest in crops[:60]:
        with contextlib.suppress(OSError):
            data = await asyncio.to_thread(evidence_store().read_bytes, f"{org_id}/{run_id}/{digest}")
            if hashlib.sha256(data).hexdigest() == digest:
                pictures[digest] = data
    return generate_standalone_html_report(
        pictures=pictures,
        problem=export_problem(detail),
        run_meta=detail,
        app_brief=detail.get("app_brief") or {},
        coverage_map=detail.get("coverage_map") or [],
        findings=findings,
        journey_analytics=(detail.get("summary") or {}).get("journey_analytics") or {},
    )
