"""CrowdLens FastAPI main application entry point."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from backend.app.api.admin_routes import router as admin_router
from backend.app.api.auth_routes import router as auth_router
from backend.app.api.billing_routes import router as billing_router
from backend.app.api.projects_routes import router as projects_router
from backend.app.api.runs_routes import router as runs_router
from backend.app.browser.pool import get_browser_pool
from backend.app.config import get_settings
from backend.app.db.models import DurableJob, ScheduledRun
from backend.app.inbox.service import get_inbox_service
from backend.app.orchestrator.queue import get_job_queue
from backend.app.orchestrator.runner import execute_full_run
from backend.app.security.egress_proxy import get_global_egress_proxy


async def _handle_execute_run(job: DurableJob) -> None:
    run_id_str = str(job.payload_json.get("run_id") or job.run_id)
    await execute_full_run(uuid.UUID(run_id_str))


async def _handle_scheduled_trigger(job: DurableJob) -> None:
    from sqlalchemy import select

    from backend.app.db.models import Environment, Run
    from backend.app.db.session import get_admin_session

    sched_id = uuid.UUID(str(job.payload_json["scheduled_run_id"]))
    async with get_admin_session() as db:
        sched = (await db.execute(select(ScheduledRun).where(ScheduledRun.id == sched_id))).scalar_one_or_none()
        if not sched or not sched.enabled:
            return
        env = (await db.execute(select(Environment).where(Environment.id == sched.environment_id))).scalar_one()
        run = Run(
            org_id=sched.org_id,
            project_id=sched.project_id,
            environment_id=sched.environment_id,
            status="queued",
            mode=env.mode,
            agent_count=sched.agent_count,
            concurrency=get_settings().max_concurrent_browsers,
        )
        db.add(run)
        await db.flush()
        new_run_id = run.id
    await get_job_queue().enqueue(
        org_id=sched.org_id,
        run_id=new_run_id,
        job_type="execute_run",
        payload={"run_id": str(new_run_id)},
    )


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    settings.validate_production_readiness()
    await get_global_egress_proxy()
    if settings.app_env != "test":
        get_inbox_service().start_smtp()
    q = get_job_queue()
    q.register_handler("execute_run", _handle_execute_run)
    q.register_handler("trigger_scheduled_run", _handle_scheduled_trigger)
    if settings.app_env != "test":
        q.start_background()
    yield
    await q.stop_background()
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

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.app_base_url, "http://localhost:3000", "http://127.0.0.1:3000"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _security_headers(request: Request, call_next: Any) -> Response:
        resp: Response = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return resp

    app.include_router(auth_router)
    app.include_router(projects_router)
    app.include_router(billing_router)
    app.include_router(runs_router)
    app.include_router(admin_router)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "crowdlens-api", "env": settings.app_env}

    return app


app = create_app()
