"""Dedicated production worker entry point. It does not start an HTTP server."""

from __future__ import annotations

import asyncio
import logging
import signal
import uuid
from pathlib import Path

from backend.app.browser.driver import start_browser_driver
from backend.app.browser.pool import get_browser_pool
from backend.app.config import get_settings
from backend.app.inbox.service import get_inbox_service
from backend.app.main import _handle_execute_run, _handle_scheduled_trigger
from backend.app.orchestrator import customer_jobs, liveness
from backend.app.orchestrator.queue import get_job_queue
from backend.app.security.egress_proxy import EgressScopePolicy, isolated_egress_proxy
from backend.app.telemetry import configure_logging

logger = logging.getLogger("crowdlens")
HEARTBEAT = Path("/tmp/crowdlens-worker-alive")  # noqa: S108 - private container tmpfs


async def verify_worker_isolation() -> None:
    """Refuse to claim any jobs until the deployed kernel starts sandboxed Chromium."""
    async with asyncio.timeout(30):
        async with isolated_egress_proxy(EgressScopePolicy(run_id=uuid.uuid4().hex, primary_hosts=set())) as (_, path):
            driver = await start_browser_driver(path)
            try:
                browser = await driver.chromium.launch(headless=True, chromium_sandbox=True)
                await browser.close()
            finally:
                await driver.stop()


async def report() -> None:
    """Tell the database that this worker's loops run. The supervisor removes the file when they do not."""
    while True:
        try:
            if HEARTBEAT.exists():
                await liveness.beat("worker")
        except Exception as exc:
            logger.warning("Worker heartbeat not recorded (%s)", type(exc).__name__)
        await asyncio.sleep(10)


async def main() -> None:
    settings = get_settings()
    if settings.service_role != "worker":
        raise RuntimeError("Set SERVICE_ROLE=worker for the dedicated worker.")
    configure_logging("worker")
    settings.validate_production_readiness()
    logger.info("CrowdLens worker configuration %s", settings.fingerprint())
    await verify_worker_isolation()
    queue = get_job_queue()
    queue.register_handler("execute_run", _handle_execute_run)
    queue.register_handler("trigger_scheduled_run", _handle_scheduled_trigger)
    for name, handler in customer_jobs.HANDLERS.items():
        queue.register_handler(name, handler)
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown.set)
    queue.start_background()
    reporter = asyncio.create_task(report())
    try:
        await queue.supervise(shutdown, HEARTBEAT)
        await liveness.leave("worker")
    finally:
        reporter.cancel()
        await queue.stop_background(drain_seconds=120 if shutdown.is_set() else 0)
        get_inbox_service().stop_smtp()
        await get_browser_pool().shutdown()


if __name__ == "__main__":
    asyncio.run(main())
