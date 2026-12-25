"""Scheduled upkeep, in a process that never opens a customer page.

It holds the payment provider key and the control role, so it stays apart from the worker that runs untrusted content.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import text

from backend.app.billing import sync
from backend.app.config import get_settings
from backend.app.db.session import get_admin_session
from backend.app.evidence.store import evidence_store
from backend.app.orchestrator import health, lifecycle, liveness, webhooks
from backend.app.telemetry import configure_logging

logger = logging.getLogger("crowdlens")
_LOCK = 1129074262
HEARTBEAT = Path("/tmp/crowdlens-maintenance-alive")  # noqa: S108 - private container tmpfs


@dataclass
class Duty:
    name: str
    every: float
    work: Callable[[], Awaitable[object]]
    due: float = field(default=0.0)


def duties() -> list[Duty]:
    store = evidence_store()
    return [
        Duty("webhooks", 10, webhooks.deliver_due),
        Duty("closures", 60, lambda: lifecycle.advance_closures(store)),
        Duty("payments", 3600, sync.recent_payments),
        Duty("payments_month", 86400, lambda: sync.recent_payments(days=35)),
        Duty("health", 60, health.run_checks),
        Duty("tidy", 3600, liveness.tidy),
        Duty("expiry", 900, lambda: lifecycle.expire_evidence(store)),
        Duty("orphans", 6 * 3600, lambda: lifecycle.collect_orphans(store)),
    ]


async def perform(duty: Duty, slot: int) -> bool:
    """Run one duty in at most one process at a time. A failure is logged and retried on schedule."""
    async with get_admin_session() as gate:
        if not await gate.scalar(text("SELECT pg_try_advisory_xact_lock(:space, :slot)"), {"space": _LOCK, "slot": slot}):
            return False
        try:
            await duty.work()
        except Exception as exc:
            logger.exception("Maintenance duty %s failed (%s)", duty.name, type(exc).__name__)
            return False
    return True


async def run_forever(stop: asyncio.Event, heartbeat: Path | None = None) -> None:
    async def loop(duty: Duty, slot: int) -> None:
        while not stop.is_set():
            duty.due = time.monotonic() + duty.every
            try:
                await perform(duty, slot)
            except Exception as exc:  # The database is unavailable. Keep trying.
                logger.error("Maintenance could not reach the database (%s)", type(exc).__name__)
            else:
                if heartbeat:
                    heartbeat.touch(mode=0o600)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), max(0.0, duty.due - time.monotonic()))

    async with asyncio.TaskGroup() as group:
        for slot, duty in enumerate(duties()):
            group.create_task(loop(duty, slot))
        group.create_task(_report(stop))


async def _report(stop: asyncio.Event) -> None:
    """Every maintenance process reports itself and refreshes its own figures, whoever holds the duties."""
    store = evidence_store()
    while not stop.is_set():
        try:
            await liveness.beat("maintenance")
            await liveness.measure(store)
        except Exception as exc:
            logger.error("Operating figures are stale (%s)", type(exc).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), 15)


async def main() -> None:
    settings = get_settings()
    if settings.service_role != "maintenance":
        raise RuntimeError("Set SERVICE_ROLE=maintenance for the maintenance process.")
    configure_logging("maintenance")
    settings.validate_production_readiness()
    logger.info("CrowdLens maintenance configuration %s", settings.fingerprint())
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    liveness.serve_metrics()
    try:
        await run_forever(stop, HEARTBEAT)
        await liveness.leave("maintenance")
    finally:
        HEARTBEAT.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(main())
