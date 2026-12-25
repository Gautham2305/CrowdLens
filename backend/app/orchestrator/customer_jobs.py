"""Work a customer asks for after a run. The API only writes the request, because it holds no browser, no k6 and no model key."""
from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select, text, update

from backend.app.browser.capabilities import authorized_reads, run_scope
from backend.app.db.models import AgentSession, Artifact, DurableJob, Environment, LoadAuthorization, LoadTest, Run
from backend.app.db.session import get_admin_session, get_tenant_session
from backend.app.detectors.load import compile_har_to_k6
from backend.app.evidence.store import evidence_store, index_artifact, sign_run_manifest
from backend.app.orchestrator import interviews
from backend.app.orchestrator.load_runs import run_supervised
from backend.app.reporting.exporters import render_pdf_report
from backend.app.reporting.run_view import report_document, run_detail
from backend.app.verification.service import has_current_authority, normalize_target_host, validate_load_dispatch

logger = logging.getLogger("crowdlens")
PDF_JOB, LOAD_JOB = "report_pdf", "load_test"


async def render_pdf(job: DurableJob) -> None:
    assert job.run_id is not None
    run_id, org = job.run_id, str(job.org_id)
    async with get_tenant_session(job.org_id) as db:
        detail = await run_detail(run_id, job.org_id, db, None)
        html = await report_document(detail, job.org_id)
        signature = await db.scalar(select(Run.manifest_signature).where(Run.id == run_id))
    if detail["evidence_expired_at"]:
        raise ValueError("The evidence of this run has expired.")
    pdf = await asyncio.wait_for(render_pdf_report(html), 90)
    stored = await asyncio.to_thread(
        evidence_store().put_bytes, org_id=org, run_id=str(run_id), kind="report_pdf", content_type="application/pdf", data=pdf)
    # The statement ties this document to the evidence it was made from.
    statement = {"kind": "report_pdf", "org_id": org, "run_id": str(run_id), "sha256": stored.sha256,
                 "run_manifest_signature": signature}
    async with get_admin_session() as db:
        await index_artifact(db, org_id=job.org_id, run_id=run_id, artifact=stored)
        await db.execute(text("""UPDATE public.report_exports SET status = 'ready', sha256 = :sha, byte_size = :size,
            statement_json = CAST(:statement AS jsonb), signature = :signature, completed_at = CURRENT_TIMESTAMP
            WHERE run_id = :run AND format = 'pdf' AND status = 'pending'"""), {
                "sha": stored.sha256, "size": stored.byte_size, "statement": json.dumps(statement),
                "signature": sign_run_manifest(statement), "run": run_id})


async def _recorded_reads(org_id: uuid.UUID, run_id: uuid.UUID, entry: str) -> list[dict[str, Any]]:
    async with get_tenant_session(org_id) as db:
        keys = (await db.scalars(select(Artifact.storage_key).where(Artifact.run_id == run_id, Artifact.kind == "har"))).all()
        memories = (await db.scalars(select(AgentSession.memory_json).where(AgentSession.run_id == run_id))).all()
    hars = [json.loads(await asyncio.to_thread(evidence_store().read_bytes, key)) for key in keys]
    documents = dict.fromkeys([entry, *(url for memory in memories for url in (memory or {}).get("load_documents", []))])
    return [*hars, {"log": {"entries": [{"request": {"method": "GET", "url": url}} for url in documents]}}]


async def run_load(job: DurableJob) -> None:
    identity = uuid.UUID(job.payload_json["load_test_id"])
    status, reason, script = "failed", "The worker stopped before the test finished.", ""
    metrics: dict[str, Any] = {}
    try:
        async with get_tenant_session(job.org_id) as db:
            test = await db.get(LoadTest, identity)
            if test is None or test.status != "queued" or test.abort_requested:
                status, reason = "aborted", "Withdrawn before it started."
                return
            run = await db.get(Run, test.run_id)
            env = await db.get(Environment, run.environment_id) if run else None
            grant = await db.get(LoadAuthorization, test.authorization_id)
            # The permission must still stand now, not only when the request was made.
            if run is None or env is None or grant is None or not await has_current_authority(db, env):
                raise ValueError("The load authorization is no longer valid.")
            validate_load_dispatch(env, grant, org_id=job.org_id, vus=test.target_vus, duration_seconds=test.duration_seconds)
            test.status = "running"
            entry, scope, window = env.base_url, run_scope(env, verified=True), grant.window_end
            run_id, vus, seconds = run.id, test.target_vus, test.duration_seconds
        hosts = {normalize_target_host(entry)}
        script = compile_har_to_k6(har_dicts=await _recorded_reads(job.org_id, run_id, entry), allowed_primary_hosts=hosts,
                                   target_vus=vus, duration_seconds=seconds)

        async def withdrawn() -> bool:
            async with get_tenant_session(job.org_id) as db:
                row = (await db.execute(select(LoadTest.abort_requested, LoadAuthorization.revoked_at).join(
                    LoadAuthorization, LoadAuthorization.id == LoadTest.authorization_id).where(LoadTest.id == identity))).one_or_none()
            return row is None or row.abort_requested or row.revoked_at is not None

        with tempfile.TemporaryDirectory(prefix="cl_load_") as folder, authorized_reads(scope):
            findings, metrics = await run_supervised(
                withdrawn, run_id=str(identity), entry_url=entry, k6_script=script, target_vus=vus, duration_seconds=seconds,
                allowed_primary_hosts=hosts, work_dir=Path(folder), window_end=window)
        metrics = {**{key: value for key, value in metrics.items() if key != "script_k6"},
                   "findings": [{"title": item.title, "summary": item.summary} for item in findings]}
        status, reason = metrics["status"], metrics.get("aborted_reason")
    except ValueError as exc:
        status, reason = "blocked", str(exc)[:300]
    except Exception:
        reason = "The load test could not run."
        raise
    finally:
        async with get_admin_session() as db:
            await db.execute(update(LoadTest).where(LoadTest.id == identity, LoadTest.status.in_(("queued", "running"))).values(
                status=status, abort_reason=reason, metrics_json=metrics, k6_script_text=script, updated_at=datetime.now(UTC)))


HANDLERS = {interviews.JOB: interviews.answer, PDF_JOB: render_pdf, LOAD_JOB: run_load}
