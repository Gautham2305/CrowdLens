"""CrowdLens FastAPI main application entry point."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from backend.app.api.admin_routes import router as admin_router
from backend.app.api.auth_routes import router as auth_router
from backend.app.api.billing_routes import router as billing_router
from backend.app.api.limits import RequestLimits
from backend.app.api.projects_routes import router as projects_router
from backend.app.api.runs_routes import router as runs_router
from backend.app.api.team_routes import router as team_router
from backend.app.auth.service import SESSION_COOKIE_NAME
from backend.app.billing.entitlements import require_access
from backend.app.browser.pool import get_browser_pool
from backend.app.config import get_settings
from backend.app.db.models import DurableJob, ScheduledRun
from backend.app.db.session import (
    UnsafeDatabaseRole,
    database_now,
    get_app_engine,
    get_service_session,
    get_tenant_session,
)
from backend.app.evidence.store import evidence_store
from backend.app.inbox.service import get_inbox_service
from backend.app.orchestrator import customer_jobs
from backend.app.orchestrator.admission import (
    admit_funded_run,
    get_run_environment,
    has_execution_reservation,
    lock_job_run,
    release_run,
)
from backend.app.orchestrator.changes import changes
from backend.app.orchestrator.maintenance import run_forever
from backend.app.orchestrator.queue import get_job_queue
from backend.app.orchestrator.recovery import KEY as UNITS_KEY
from backend.app.orchestrator.recovery import active_claim
from backend.app.orchestrator.runner import execute_full_run
from backend.app.security.egress_proxy import get_global_egress_proxy
from backend.app.telemetry import RequestMetrics, configure_logging, metrics_allowed
from backend.app.verification.service import has_current_authority

logger = logging.getLogger("crowdlens")


async def _service_ready(name: Any) -> None:
    async with get_service_session(name) as db:
        await db.execute(text("SELECT 1"))


async def _handle_execute_run(job: DurableJob) -> None:
    async with get_tenant_session(job.org_id) as db:
        current = await db.get(DurableJob, job.id, with_for_update=True)
        if (
            current is None or current.job_type != "execute_run" or current.status != "running"
            or current.locked_by != job.locked_by or not current.locked_by or current.attempts != job.attempts
            or current.org_id != job.org_id or current.run_id != job.run_id
            or current.lease_expires_at is None or current.lease_expires_at <= await database_now(db)
        ):
            return
        run = await lock_job_run(db, current)
        if run is None or run.status in {"completed", "failed", "cancelled"}:
            return
        if run.cancel_requested:
            current.payload_json = {k: v for k, v in current.payload_json.items() if k != UNITS_KEY}
            await release_run(db, run, status="cancelled")
            return
        try:
            # Only the authenticated Observe handoff may continue a previously dispatched run.
            resume = (run.status == "running" and current.attempts > 1 and run.mode == "observe"
                      and not run.is_instant_audit and bool(current.payload_json.get(UNITS_KEY)))
            if ((run.status != "queued" and not resume) or (not resume and UNITS_KEY in current.payload_json)
                    or not await has_execution_reservation(db, run)):
                raise HTTPException(status_code=409, detail="Run has no unstarted execution reservation.")
            env = await get_run_environment(db, org_id=run.org_id, environment_id=run.environment_id, project_id=run.project_id)
            await require_access(db, run.org_id, run.agent_count, scheduled=bool(current.payload_json.get("scheduled")))
            if env.mode != run.mode:
                raise HTTPException(status_code=409, detail="The environment changed after admission.")
            coordination = current.payload_json.get("coordination", "legacy")
            if coordination not in ("legacy", "deterministic", "sonnet") or (coordination != "legacy" and env.mode != "observe"):
                raise HTTPException(status_code=409, detail="The job coordination mode is no longer eligible.")
            settings = get_settings()
            verified = await has_current_authority(db, env)
            if coordination == "sonnet" and (settings.unified_intelligence or not settings.enable_orchestration_adviser):
                raise HTTPException(status_code=403, detail="The orchestration adviser is disabled.")
            if settings.unified_intelligence and env.mode == "observe":
                coordination = "deterministic"
        except HTTPException as exc:
            current.status = "failed"
            current.payload_json = {k: v for k, v in current.payload_json.items() if k != UNITS_KEY}
            current.last_error = str(exc.detail)
            current.lease_expires_at = None
            run.cancel_requested = True
            await release_run(db, run, status="failed")
            return
        run.status = "running"
        if not resume:
            run.started_at = datetime.now(UTC)
        run_id = run.id
    from backend.app.browser.capabilities import authorized_reads, run_scope
    grants = run_scope(env, verified=verified)
    with active_claim(current), authorized_reads(grants):
        if coordination == "legacy":
            await execute_full_run(run_id, org_id=job.org_id)
        else:
            await execute_full_run(run_id, org_id=job.org_id, coordination_mode=coordination)


async def _handle_scheduled_trigger(job: DurableJob) -> None:
    sched_id = uuid.UUID(str(job.payload_json["scheduled_run_id"]))
    async with get_tenant_session(job.org_id) as db:
        current = await db.get(DurableJob, job.id, with_for_update=True)
        if (
            current is None or current.job_type != "trigger_scheduled_run" or current.status != "running"
            or not current.locked_by or current.locked_by != job.locked_by or current.attempts != job.attempts
            or current.org_id != job.org_id or current.payload_json.get("scheduled_run_id") != str(sched_id)
            or current.lease_expires_at is None or current.lease_expires_at <= await database_now(db)
        ):
            return
        sched = await db.scalar(select(ScheduledRun).where(
            ScheduledRun.id == sched_id, ScheduledRun.org_id == job.org_id, ScheduledRun.enabled.is_(True),
        ).with_for_update())
        if sched is None:
            return
        settings = get_settings()
        coordination = "legacy"
        if settings.deterministic_observe_schedules:
            environment = await get_run_environment(
                db, org_id=sched.org_id, environment_id=sched.environment_id, project_id=sched.project_id,
            )
            if environment.mode == "observe":
                coordination = "deterministic"
        await admit_funded_run(
            db, org_id=sched.org_id, project_id=sched.project_id, environment_id=sched.environment_id,
            agent_count=sched.agent_count, concurrency=settings.max_concurrent_browsers,
            request_key=str(job.id), schedule_id=sched.id, coordination=coordination,
        )


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.app_env != "test":
        configure_logging("api")
    settings.validate_production_readiness()
    logger.info("CrowdLens API configuration %s", settings.fingerprint())
    if settings.service_role in {"worker", "maintenance"}:
        raise RuntimeError("This service role uses its dedicated entry point.")
    await get_global_egress_proxy()
    if settings.app_env != "test":
        get_inbox_service().start_smtp()
    halt, upkeep = asyncio.Event(), None
    q = get_job_queue()
    q.register_handler("execute_run", _handle_execute_run)
    q.register_handler("trigger_scheduled_run", _handle_scheduled_trigger)
    for name, handler in customer_jobs.HANDLERS.items():
        q.register_handler(name, handler)
    if settings.app_env != "test" and settings.service_role == "all":
        q.start_background()
        upkeep = asyncio.create_task(run_forever(halt))
    yield
    halt.set()
    if upkeep:
        await upkeep
    await q.stop_background()
    await changes.stop()
    get_inbox_service().stop_smtp()
    await get_browser_pool().shutdown()
    proxy = await get_global_egress_proxy()
    await proxy.stop()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="CrowdLens API",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.openapi_version = "3.1.0"

    trusted_origins = {settings.app_base_url.rstrip("/"), settings.api_base_url.rstrip("/")}
    if settings.app_env != "production":
        trusted_origins.update({"http://localhost:3000", "http://127.0.0.1:3000"})
    app.add_middleware(
        CORSMiddleware,
        allow_origins=sorted(trusted_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Added first, so it runs inside the layer below and every refusal carries the security headers too.
    app.add_middleware(RequestLimits)

    @app.middleware("http")
    async def _security_headers(request: Request, call_next: Any) -> Response:
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origins = request.headers.getlist("origin")
            referers = request.headers.getlist("referer")
            # Also protect session creation. CORS alone cannot stop a simple POST.
            trusted = len(origins) == 1 and origins[0] in trusted_origins
            if not origins and len(referers) == 1:
                try:
                    source = urlsplit(referers[0])
                    trusted = f"{source.scheme}://{source.netloc}" in trusted_origins
                except ValueError:
                    trusted = False
            if not trusted and (origins or referers or SESSION_COOKIE_NAME in request.cookies
                                or request.headers.get("sec-fetch-site") == "cross-site"):
                return _headers(JSONResponse(status_code=403, content={"detail": "Untrusted request origin."}))
        return _headers(await call_next(request))

    def _headers(resp: Response) -> Response:
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers.setdefault("Content-Security-Policy", "default-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return resp

    app.add_middleware(RequestMetrics)
    app.include_router(auth_router)
    app.include_router(projects_router)
    app.include_router(billing_router)
    app.include_router(runs_router)
    app.include_router(admin_router)
    app.include_router(team_router)

    @app.get("/readyz")
    async def ready() -> Response:
        try:
            async with asyncio.timeout(2):
                async with get_app_engine().connect() as conn:
                    role_ok = await conn.scalar(text(
                        "SELECT NOT rolsuper AND NOT rolbypassrls FROM pg_roles WHERE rolname = current_user"
                    ))
                    if not role_ok:
                        return Response(status_code=503)
                    await conn.execute(text("SELECT inference_ceiling_micros FROM runs LIMIT 0"))
                    await conn.execute(text("SELECT position FROM public.run_progress LIMIT 0"))
                    await conn.execute(text("SELECT status FROM public.billing_dispute_holds LIMIT 0"))
                    await conn.execute(text("SELECT session_id FROM public.cl_session(NULL)"))
                    if not await conn.scalar(text(
                        "SELECT has_function_privilege(current_user,'public.cl_logout(text,boolean)','EXECUTE')"
                    )):
                        return Response(status_code=503)
                if settings.app_env == "production":
                    await asyncio.gather(*(_service_ready(name) for name in ("auth", "billing", "platform")))
                await asyncio.to_thread(evidence_store().probe)
        except (SQLAlchemyError, OSError, TimeoutError, UnsafeDatabaseRole):
            return Response(status_code=503)
        return Response(status_code=204)

    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request) -> Response:
        if not metrics_allowed(request.headers.get("authorization")):
            return Response(status_code=404)
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/livez")
    async def live() -> Response:
        return Response(status_code=204)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "crowdlens-api", "env": settings.app_env}

    return app


app = create_app()
