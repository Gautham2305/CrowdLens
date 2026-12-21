"""Durable PostgreSQL job queue (FOR UPDATE SKIP LOCKED) with lease recovery & cron scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.db.models import DurableJob, Run, ScheduledRun
from backend.app.db.session import get_admin_session


def parse_simple_cron_next(cron_expr: str, now: datetime | None = None) -> datetime:
    """Compute next run UTC timestamp from standard 5-field cron (or @hourly/@daily/@weekly)."""
    base = (now or datetime.now(UTC)).replace(second=0, microsecond=0)
    expr = cron_expr.strip().lower()
    if expr == "@hourly":
        return base + timedelta(hours=1)
    if expr == "@daily":
        return base + timedelta(days=1)
    if expr == "@weekly":
        return base + timedelta(days=7)

    parts = expr.split()
    if len(parts) != 5:
        return base + timedelta(hours=24)
    min_part, hour_part, _dom, _mon, _dow = parts
    if min_part.startswith("*/"):
        interval = max(1, int(min_part[2:]))
        return base + timedelta(minutes=interval)
    if hour_part.startswith("*/"):
        interval_h = max(1, int(hour_part[2:]))
        return base + timedelta(hours=interval_h)
    return base + timedelta(days=1)


class DurableJobQueue:
    """PostgreSQL-backed durable execution queue without Temporal or Redis cluster overhead."""

    def __init__(self, worker_id: str | None = None, lease_seconds: int = 25) -> None:
        self.worker_id = worker_id or f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
        self.lease_seconds = lease_seconds
        self._handlers: dict[str, Callable[[DurableJob], Coroutine[Any, Any, None]]] = {}
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._cron_task: asyncio.Task[None] | None = None

    def register_handler(
        self, job_type: str, handler: Callable[[DurableJob], Coroutine[Any, Any, None]]
    ) -> None:
        self._handlers[job_type] = handler

    async def enqueue(
        self,
        *,
        org_id: uuid.UUID,
        run_id: uuid.UUID | None,
        job_type: str,
        payload: dict[str, Any],
    ) -> uuid.UUID:
        async with get_admin_session() as db:
            return await self.enqueue_in_session(
                db,
                org_id=org_id,
                run_id=run_id,
                job_type=job_type,
                payload=payload,
            )

    async def enqueue_in_session(
        self,
        db: AsyncSession,
        *,
        org_id: uuid.UUID,
        run_id: uuid.UUID | None,
        job_type: str,
        payload: dict[str, Any],
    ) -> uuid.UUID:
        job = DurableJob(
            org_id=org_id,
            run_id=run_id,
            job_type=job_type,
            payload_json=payload,
            status="pending",
            available_at=datetime.now(UTC),
        )
        db.add(job)
        await db.flush()
        return job.id

    async def claim_next_job(self) -> DurableJob | None:
        """Atomically claim one pending job or expired-lease crashed job using SKIP LOCKED."""
        now = datetime.now(UTC)
        async with get_admin_session() as db:
            stmt = (
                select(DurableJob)
                .where(
                    and_(
                        DurableJob.attempts < DurableJob.max_attempts,
                        or_(
                            and_(DurableJob.status == "pending", DurableJob.available_at <= now),
                            and_(
                                DurableJob.status == "running",
                                DurableJob.lease_expires_at.is_not(None),
                                DurableJob.lease_expires_at < now,
                            ),
                        ),
                    )
                )
                .order_by(DurableJob.available_at.asc())
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            res = await db.execute(stmt)
            job = res.scalar_one_or_none()
            if job is None:
                return None
            job.status = "running"
            job.attempts += 1
            job.locked_by = self.worker_id
            job.heartbeat_at = now
            job.lease_expires_at = now + timedelta(seconds=self.lease_seconds)
            return job

    async def heartbeat_job(self, job_id: uuid.UUID) -> None:
        now = datetime.now(UTC)
        async with get_admin_session() as db:
            await db.execute(
                update(DurableJob)
                .where(DurableJob.id == job_id, DurableJob.locked_by == self.worker_id)
                .values(
                    heartbeat_at=now,
                    lease_expires_at=now + timedelta(seconds=self.lease_seconds),
                )
            )

    async def complete_job(self, job_id: uuid.UUID) -> None:
        async with get_admin_session() as db:
            await db.execute(
                update(DurableJob)
                .where(DurableJob.id == job_id)
                .values(status="completed", lease_expires_at=None)
            )

    async def fail_job(self, job_id: uuid.UUID, error_msg: str) -> None:
        async with get_admin_session() as db:
            res = await db.execute(select(DurableJob).where(DurableJob.id == job_id))
            job = res.scalar_one_or_none()
            if not job:
                return
            job.last_error = error_msg[:2000]
            if job.attempts >= job.max_attempts:
                job.status = "failed"
            else:
                job.status = "pending"
                job.available_at = datetime.now(UTC) + timedelta(seconds=5 * job.attempts)
            job.lease_expires_at = None

    async def request_run_cancellation(self, run_id: uuid.UUID) -> None:
        async with get_admin_session() as db:
            await db.execute(
                update(Run).where(Run.id == run_id).values(cancel_requested=True)
            )

    async def is_run_cancelled(self, run_id: uuid.UUID) -> bool:
        async with get_admin_session() as db:
            res = await db.execute(select(Run.cancel_requested).where(Run.id == run_id))
            val = res.scalar_one_or_none()
            return bool(val)

    async def _run_worker_loop(self) -> None:
        while self._running:
            job = await self.claim_next_job()
            if job is None:
                await asyncio.sleep(0.5)
                continue

            handler = self._handlers.get(job.job_type)
            if handler is None:
                await self.fail_job(job.id, f"No registered handler for {job.job_type}")
                continue

            job_id = job.id
            stop_ev = asyncio.Event()

            async def _hb(jid: uuid.UUID = job_id, stop: asyncio.Event = stop_ev) -> None:
                while not stop.is_set():
                    await asyncio.sleep(max(2.0, self.lease_seconds / 4.0))
                    if not stop.is_set():
                        with contextlib.suppress(Exception):
                            await self.heartbeat_job(jid)

            hb_task = asyncio.create_task(_hb())
            try:
                await handler(job)
                await self.complete_job(job_id)
            except Exception as exc:
                await self.fail_job(job_id, str(exc))
            finally:
                stop_ev.set()
                hb_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hb_task

    async def _run_cron_loop(self) -> None:
        while self._running:
            with contextlib.suppress(Exception):
                now = datetime.now(UTC)
                async with get_admin_session() as db:
                    res = await db.execute(
                        select(ScheduledRun).where(
                            ScheduledRun.enabled.is_(True),
                            ScheduledRun.next_run_at <= now,
                        )
                    )
                    due_list = list(res.scalars().all())
                    for sched in due_list:
                        sched.last_run_at = now
                        sched.next_run_at = parse_simple_cron_next(sched.cron_expr, now)
                        db.add(
                            DurableJob(
                                org_id=sched.org_id,
                                job_type="trigger_scheduled_run",
                                payload_json={"scheduled_run_id": str(sched.id)},
                                status="pending",
                                available_at=now,
                            )
                        )
            await asyncio.sleep(15.0)

    def start_background(self) -> None:
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._run_worker_loop())
            self._cron_task = asyncio.create_task(self._run_cron_loop())

    async def stop_background(self) -> None:
        self._running = False
        for t in (self._task, self._cron_task):
            if t is not None:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t


_queue: DurableJobQueue | None = None


def get_job_queue() -> DurableJobQueue:
    global _queue
    if _queue is None:
        _queue = DurableJobQueue()
    return _queue
