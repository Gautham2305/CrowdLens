"""Transactional admission shared by interactive and scheduled runs."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.billing.entitlements import require_access
from backend.app.billing.ledger import reserve_credits_for_run, settle_run_credits
from backend.app.config import get_settings
from backend.app.db.models import (
    AgentSession,
    Artifact,
    CreditLedgerEntry,
    DurableJob,
    Environment,
    Organization,
    Project,
    Run,
)
from backend.app.evidence.store import EvidenceStore, sign_run_manifest
from backend.app.llm.allocation import Allocation
from backend.app.llm.spending import SPEND_LOCK_ID, _cap_micros
from backend.app.orchestrator.coordination import CoordinationMode
from backend.app.security.apg_diagnostic import (
    APG_PLAYGROUND_ADMISSION_KEY,
    APG_WIKI_ADMISSION_KEY,
    APG_WIKI_ENTRY,
    APG_WIKI_FAILED_RUN,
    configured_apg_stages,
)
from backend.app.security.validation_scope import VALIDATION_ENGINES
from backend.app.verification.service import has_current_authority


async def get_run_environment(
    db: AsyncSession, *, org_id: uuid.UUID, environment_id: uuid.UUID, project_id: uuid.UUID | None = None
) -> Environment:
    stmt = (
        select(Environment)
        .join(Project, Environment.project_id == Project.id)
        .where(Environment.id == environment_id, Environment.org_id == org_id, Project.org_id == org_id)
    )
    if project_id is not None:
        stmt = stmt.where(Project.id == project_id)
    env = (await db.execute(stmt)).scalar_one_or_none()
    if env is None:
        raise HTTPException(status_code=404, detail="Environment not found")
    if env.allowed_third_party_origins:
        raise HTTPException(status_code=403, detail="Third-party scope requires separate authorization.")
    settings = get_settings()
    require_proof = env.mode != "observe" or (settings.app_env == "production" and not settings.live_validation_admission)
    if require_proof and not await has_current_authority(db, env):
        raise HTTPException(status_code=403, detail="Current domain ownership verification required.")
    if env.mode in {"sandbox", "load"} and not env.is_sandbox_attested:
        raise HTTPException(status_code=403, detail="Sandbox attestation required for this environment.")
    return env


async def add_execution_job(db: AsyncSession, run: Run, *, fingerprint: str | None = None,
                            coordination: CoordinationMode = "legacy", scheduled: bool = False) -> None:
    payload: dict[str, str | bool] = {"run_id": str(run.id)}
    if scheduled:
        payload["scheduled"] = True
    if fingerprint is not None:
        payload["request_fingerprint"] = fingerprint
    if coordination != "legacy":
        payload["coordination"] = coordination
    db.add(DurableJob(id=run.id, org_id=run.org_id, run_id=run.id, job_type="execute_run", payload_json=payload))
    await db.flush()


async def admit_funded_run(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    environment_id: uuid.UUID,
    agent_count: int,
    concurrency: int,
    request_key: str | None,
    schedule_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    focus_areas: list[str] | None = None,
    baseline_run_id: uuid.UUID | None = None,
    coordination: CoordinationMode = "legacy",
    observe_only: bool = False,
) -> Run:
    if not 1 <= agent_count <= 20:
        raise HTTPException(status_code=422, detail="A funded run requires one to twenty agents.")

    # Serialize admission and ledger changes for this workspace. At READ COMMITTED a
    # concurrent retry checks the request only after the original transaction commits.
    locked_org = await db.scalar(select(Organization.id).where(Organization.id == org_id).with_for_update())
    if locked_org is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    run_id = uuid.uuid4()
    fingerprint = None
    if request_key is not None:
        scope = f"schedule:{schedule_id}" if schedule_id is not None else "interactive"
        run_id = uuid.uuid5(uuid.NAMESPACE_URL, f"urn:crowdlens:run:{org_id}:{scope}:{request_key}")
        request = [str(environment_id), agent_count, concurrency, focus_areas or [], str(baseline_run_id)]
        if coordination != "legacy":
            request.append(coordination)
        fingerprint = hashlib.sha256(json.dumps(request).encode()).hexdigest()
        previous = await db.get(Run, run_id)
        if previous is not None:
            job = await db.get(DurableJob, run_id)
            if (
                previous.org_id != org_id or job is None or job.org_id != org_id or job.run_id != run_id
                or job.payload_json.get("request_fingerprint") != fingerprint
            ):
                raise HTTPException(status_code=409, detail="Idempotency key was used for a different request.")
            return previous

    env = await get_run_environment(db, org_id=org_id, environment_id=environment_id, project_id=project_id)
    if observe_only and env.mode != "observe":
        raise HTTPException(403, "Environment no longer in token scope.")
    if coordination != "legacy" and env.mode != "observe":
        raise HTTPException(status_code=422, detail="Follow-up coordination requires Observe mode.")
    settings = get_settings()
    await require_access(db, org_id, agent_count, scheduled=schedule_id is not None)
    # Existing admissions remain retrievable while the tenant queue is saturated.
    # The organization lock serializes the capacity check with the reservation.
    active = (await db.scalars(select(Run.id).where(
        Run.org_id == org_id, Run.status.in_(("queued", "running")),
    ).limit(settings.max_workspace_open_runs))).all()
    if len(active) >= settings.max_workspace_open_runs:
        raise HTTPException(status_code=429, detail="Workspace execution queue is full. No credits reserved.",
                            headers={"Retry-After": "30"})
    if settings.validation_apg_profile and (
        not settings.live_validation_admission or settings.validation_heldout_profile or env.mode != "observe"
        or (env.base_url, agent_count) not in configured_apg_stages(settings)
        or (settings.validation_apg_playground_workload and request_key != APG_PLAYGROUND_ADMISSION_KEY)
        or concurrency != 1 or schedule_id is not None
        or set(focus_areas or ()) != VALIDATION_ENGINES or env.allowed_third_party_origins
        or baseline_run_id is not None
    ):
        raise HTTPException(status_code=422, detail="The run is outside the private APG diagnostic schedule.")
    if settings.validation_apg_profile:
        previous_runs = (await db.execute(select(Run.id, Run.status).join(
            Environment, Run.environment_id == Environment.id
        ).where(Run.org_id == org_id, Run.project_id == env.project_id, Run.agent_count == agent_count,
                Environment.base_url == env.base_url).limit(2))).all()
        if previous_runs:
            # One newly authorized identity can follow the exact discovery-only failure.
            authorized_stage = (
                settings.validation_apg_wiki_workload and env.base_url == APG_WIKI_ENTRY
                and request_key == APG_WIKI_ADMISSION_KEY
                and previous_runs == [(uuid.UUID(APG_WIKI_FAILED_RUN), "failed")]
                and not await db.scalar(select(AgentSession.id).where(
                    AgentSession.run_id == uuid.UUID(APG_WIKI_FAILED_RUN), AgentSession.org_id == org_id,
                ).limit(1))
            )
            if not authorized_stage:
                raise HTTPException(status_code=409, detail="This sealed APG stage has already been admitted.")
    if coordination == "sonnet" and (settings.unified_intelligence or not settings.enable_orchestration_adviser):
        raise HTTPException(status_code=403, detail="The orchestration adviser is disabled.")
    if settings.unified_intelligence and env.mode == "observe":
        coordination = "deterministic"
    if baseline_run_id is not None:
        baseline = await db.scalar(select(Run.id).where(
            Run.id == baseline_run_id, Run.org_id == org_id, Run.project_id == env.project_id,
        ))
        if baseline is None:
            raise HTTPException(status_code=404, detail="Baseline run not found")

    ceiling = 0
    if settings.app_env == "production" and settings.unified_intelligence and not settings.live_validation_admission:
        ceiling = min(agent_count * settings.inference_micros_per_credit, _cap_micros(settings.max_run_cost_usd))
        try:
            Allocation(agent_count, ceiling)
        except ValueError as exc:
            raise HTTPException(status_code=402, detail=str(exc)) from exc
        # Serialize the aggregate read through the commit of the tenant's funded run.
        await db.execute(select(func.pg_advisory_xact_lock(SPEND_LOCK_ID)))
        if not await db.scalar(select(func.public.cl_can_commit(
            org_id, ceiling, _cap_micros(settings.max_experiment_budget_usd),
            _cap_micros(settings.max_workspace_cost_usd),
        ))):
            raise HTTPException(status_code=402, detail="Insufficient period headroom to protect every seat.")

    run = Run(
        inference_ceiling_micros=ceiling,
        id=run_id, org_id=org_id, project_id=env.project_id, environment_id=env.id, baseline_run_id=baseline_run_id,
        status="queued", mode=env.mode, agent_count=agent_count,
        concurrency=1 if settings.unified_intelligence else min(concurrency, settings.max_concurrent_browsers),
        focus_areas=focus_areas or [], estimated_cost_usd=ceiling / 1_000_000,
        credits_reserved=agent_count,
    )
    db.add(run)
    await db.flush()
    await reserve_credits_for_run(db, org_id=org_id, run_id=run.id, credits_needed=agent_count)
    await add_execution_job(db, run, fingerprint=fingerprint, coordination=coordination, scheduled=schedule_id is not None)
    return run


async def lock_job_run(db: AsyncSession, job: DurableJob) -> Run | None:
    # Match the order used by settlement for every path that can release credits.
    await db.scalar(select(Organization.id).where(Organization.id == job.org_id).with_for_update())
    return await db.scalar(select(Run).where(Run.id == job.run_id, Run.org_id == job.org_id).with_for_update())


async def release_run(db: AsyncSession, run: Run, *, status: str) -> None:
    interrupted = run.status == "running"
    if run.credits_reserved:
        reservation = await db.scalar(select(CreditLedgerEntry.id).where(
            CreditLedgerEntry.org_id == run.org_id, CreditLedgerEntry.run_id == run.id,
            CreditLedgerEntry.entry_type == "reserve_run",
        ))
        # Historical runs may have a claimed reserve without any ledger entry.
        # They never had a debit to release.
        if reservation is not None:
            run.credits_settled = await settle_run_credits(
                db, org_id=run.org_id, run_id=run.id, credits_reserved=run.credits_reserved, credits_consumed=0,
            )
    run.status = status
    run.completed_at = datetime.now(UTC)
    if interrupted:
        await _recover_journey_checkpoints(db, run)


async def _recover_journey_checkpoints(db: AsyncSession, run: Run) -> None:
    checkpoints = (await db.scalars(select(Artifact).where(
        Artifact.org_id == run.org_id, Artifact.run_id == run.id,
        Artifact.kind.in_(("journey_checkpoint_json", "discovery_failure_json")),
    ).order_by(Artifact.sha256))).all()
    sessions = (await db.scalars(select(AgentSession).where(
        AgentSession.org_id == run.org_id, AgentSession.run_id == run.id,
    ))).all()
    try:
        store = EvidenceStore() if checkpoints else None
    except OSError:
        store = None
    verified = []
    for artifact in checkpoints:
        if store is None or artifact.storage_key != f"{run.org_id}/{run.id}/{artifact.sha256}":
            continue
        try:
            valid = store.verify_bytes(artifact.storage_key, artifact.sha256)
        except OSError:
            continue
        if valid:
            verified.append({"kind": artifact.kind, "storage_key": artifact.storage_key, "sha256": artifact.sha256,
                             "byte_size": artifact.byte_size})
    run.summary_json = {**(run.summary_json or {}), "interrupted": True,
                        "retained_sessions": len(sessions), "scheduled_sessions": run.agent_count,
                        "retained_verified_journeys": sum(session.outcome_verified for session in sessions),
                        "unavailable_checkpoints": sum(artifact.kind == "journey_checkpoint_json" for artifact in checkpoints)
                        - sum(artifact["kind"] == "journey_checkpoint_json" for artifact in verified)}
    if verified and not run.manifest_signature:
        manifest = {"run_id": str(run.id), "org_id": str(run.org_id), "completed_at": run.completed_at.isoformat(),
                    "partial": True, "artifacts": verified}
        run.manifest_json = manifest
        run.manifest_signature = sign_run_manifest(manifest)


async def has_execution_reservation(db: AsyncSession, run: Run) -> bool:
    if run.is_instant_audit:
        org_slug = await db.scalar(select(Organization.slug).where(Organization.id == run.org_id))
        return org_slug == "instant-audit-public" and run.credits_reserved == 0 and run.mode == "observe"
    if run.credits_reserved != run.agent_count:
        return False
    entries = (await db.scalars(select(CreditLedgerEntry).where(
        CreditLedgerEntry.org_id == run.org_id, CreditLedgerEntry.run_id == run.id,
        CreditLedgerEntry.entry_type.in_(("reserve_run", "settle_run")),
    ))).all()
    return len(entries) == 1 and entries[0].entry_type == "reserve_run" and entries[0].delta == -run.agent_count
