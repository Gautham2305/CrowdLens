"""Durable PostgreSQL job queue (FOR UPDATE SKIP LOCKED) with lease recovery & cron scheduler."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
import traceback
import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from asyncpg import PostgresConnectionError
from sqlalchemy import CursorResult, and_, case, func, or_, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from backend.app.db.models import DurableJob, Organization, Run, ScheduledRun
from backend.app.db.session import database_now, get_admin_session, get_tenant_session
from backend.app.orchestrator.admission import lock_job_run, release_run
from backend.app.orchestrator.lease_guard import LeaseGuard
from backend.app.orchestrator.recovery import KEY as UNITS_KEY
from backend.app.security.egress_proxy import WorkerNetworkLease
from backend.app.stops import INTERNAL, RunStopped

_CRON_ALIASES = {
    "@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *",
}
_LOG = logging.getLogger(__name__)
# What a customer waits for. When the last attempt is lost, the request must say so instead of waiting for ever.
_ABANDONED = {
    "persona_interview": "UPDATE public.persona_interviews SET status = 'failed' WHERE id = CAST(:key AS uuid) AND status = 'pending'",
    "report_pdf": """UPDATE public.report_exports SET status = 'failed', completed_at = CURRENT_TIMESTAMP
                     WHERE run_id = CAST(:key AS uuid) AND status = 'pending'""",
    "load_test": """UPDATE public.load_tests SET status = 'failed', abort_reason = 'The worker stopped before the test finished.'
                    WHERE id = CAST(:key AS uuid) AND status IN ('queued','running')""",
}
_ABANDONED_KEY = {"persona_interview": "interview_id", "report_pdf": "run_id", "load_test": "load_test_id"}
_IDLE_RETRY_SECONDS = 8.0
_MONTHS: dict[str, int] = dict(zip("jan feb mar apr may jun jul aug sep oct nov dec".split(), range(1, 13), strict=True))
_WEEKDAYS: dict[str, int] = dict(zip("sun mon tue wed thu fri sat".split(), range(7), strict=True))


def _cron_field(value: str, low: int, high: int, labels: dict[str, int] | None = None) -> set[int]:
    def number(token: str) -> int:
        if labels and token in labels:
            return labels[token]
        if not token.isascii() or not token.isdecimal():
            raise ValueError("Cron fields must contain valid numbers or calendar names.")
        return int(token)

    values: set[int] = set()
    for item in value.split(","):
        span, slash, stride = item.partition("/")
        step = number(stride) if slash else 1
        if span == "*":
            start, stop = low, high
        else:
            first, dash, last = span.partition("-")
            start = number(first)
            stop = number(last) if dash else high if slash else start
        if not low <= start <= stop <= high or step < 1:
            raise ValueError("Cron field is outside its calendar range.")
        values.update(range(start, stop + 1, step))
    return values


def parse_simple_cron_next(cron_expr: str, now: datetime | None = None) -> datetime:
    """Return the next UTC cron occurrence strictly after the supplied time."""
    expr = cron_expr.strip().lower()
    fields = _CRON_ALIASES.get(expr, expr).split()
    if len(fields) != 5:
        raise ValueError("Expected a five-field UTC cron expression.")
    minute, hour, day, month, weekday = fields
    minutes = sorted(_cron_field(minute, 0, 59))
    hours = sorted(_cron_field(hour, 0, 23))
    days = _cron_field(day, 1, 31)
    months = _cron_field(month, 1, 12, _MONTHS)
    weekdays = {item % 7 for item in _cron_field(weekday, 0, 7, _WEEKDAYS)}
    now = now or datetime.now(UTC)
    now = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    current = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for offset in range(366 * 8):
        candidate_day = current + timedelta(days=offset)
        if candidate_day.month not in months:
            continue
        day_matches = candidate_day.day in days
        weekday_matches = (candidate_day.weekday() + 1) % 7 in weekdays
        if day == "*" or weekday == "*":
            calendar_match = day_matches and weekday_matches
        else:
            calendar_match = day_matches or weekday_matches
        if calendar_match:
            for scheduled_hour in hours:
                for scheduled_minute in minutes:
                    candidate = candidate_day.replace(hour=scheduled_hour, minute=scheduled_minute)
                    if candidate > now:
                        return candidate
    raise ValueError("Cron expression has no occurrence within eight years.")


class DurableJobQueue:
    """PostgreSQL-backed durable execution queue without Temporal or Redis cluster overhead."""

    def __init__(self, worker_id: str | None = None, lease_seconds: int = 25) -> None:
        self.worker_id = worker_id or f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
        self.lease_seconds = lease_seconds
        self._handlers: dict[str, Callable[[DurableJob], Coroutine[Any, Any, None]]] = {}
        self._running = False
        self.last_database_contact = 0.0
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
        """Reserve one tenant at a time, aging scheduled jobs to prevent starvation."""
        async with get_admin_session() as db:
            # Serialize just the selection transaction, never the browser work. SKIP LOCKED
            # still avoids racing finalization and cancellation of individual jobs.
            if not await db.scalar(select(func.pg_try_advisory_xact_lock(1129074261, 1))):
                return None
            now = await database_now(db)
            expired = (await db.scalars(select(DurableJob).where(
                DurableJob.status == "running", DurableJob.lease_expires_at < now,
                DurableJob.attempts >= DurableJob.max_attempts,
            ).limit(1).with_for_update(skip_locked=True))).first()
            if expired is not None:
                await self._mark_terminal_failure(db, expired, "Final attempt lease expired.")
            sibling = aliased(DurableJob)
            occupied = select(sibling.id).where(
                sibling.org_id == DurableJob.org_id, sibling.status == "running",
                sibling.lease_expires_at > now,
            ).exists()
            last_service = select(func.max(sibling.heartbeat_at)).where(
                sibling.org_id == DurableJob.org_id
            ).scalar_subquery()
            # A new workspace takes its arrival time as its initial service time.
            # A busy workspace moves behind tenants already waiting at its last claim.
            fair_time = func.greatest(DurableJob.available_at, last_service)
            priority = case((DurableJob.status == "running", 0),
                            (DurableJob.available_at <= now - timedelta(minutes=2), 1),
                            (DurableJob.job_type == "execute_run", 2), else_=3)
            stmt = (
                select(DurableJob)
                .where(~occupied)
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
                .order_by(priority, fair_time, DurableJob.available_at, DurableJob.id)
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

    async def heartbeat_job(self, job_id: uuid.UUID, attempt: int) -> None:
        async with get_admin_session() as db:
            now = await database_now(db)
            result = await db.execute(
                update(DurableJob)
                .where(DurableJob.id == job_id, DurableJob.locked_by == self.worker_id,
                       DurableJob.status == "running", DurableJob.attempts == attempt,
                       DurableJob.lease_expires_at > func.clock_timestamp())
                .values(
                    heartbeat_at=now,
                    lease_expires_at=now + timedelta(seconds=self.lease_seconds),
                )
            )

            if cast(CursorResult[Any], result).rowcount != 1:
                raise RuntimeError("Worker lease lost.")

    async def complete_job(self, job_id: uuid.UUID, attempt: int | None = None) -> None:
        async with get_admin_session() as db:
            stmt = update(DurableJob).where(
                DurableJob.id == job_id, DurableJob.status == "running", DurableJob.locked_by == self.worker_id,
                DurableJob.lease_expires_at > func.clock_timestamp(),
            )
            if attempt is not None:
                stmt = stmt.where(DurableJob.attempts == attempt)
            await db.execute(stmt.values(status="completed", lease_expires_at=None))

    async def fail_job(self, job_id: uuid.UUID, error_msg: str, attempt: int, told: str | None = None) -> None:
        async with get_admin_session() as db:
            res = await db.execute(select(DurableJob).where(
                DurableJob.id == job_id, DurableJob.status == "running",
                DurableJob.locked_by == self.worker_id, DurableJob.attempts == attempt,
                DurableJob.lease_expires_at > func.clock_timestamp(),
            ).with_for_update())
            job = res.scalar_one_or_none()
            if not job:
                return
            job.last_error = error_msg[:2000]
            run = await lock_job_run(db, job) if job.job_type == "execute_run" else None
            if run is not None and run.status in {"completed", "cancelled"}:
                job.status = run.status
            elif (run is not None and run.status == "running" and not run.cancel_requested and UNITS_KEY in job.payload_json
                    and job.attempts < job.max_attempts):
                # Finished seats and checks are saved. The next attempt continues after them and repeats none.
                job.status = "pending"
                job.available_at = datetime.now(UTC) + timedelta(seconds=5 * job.attempts)
            elif job.attempts >= job.max_attempts or (run is not None and run.status != "queued"):
                await self._mark_terminal_failure(db, job, error_msg, run=run, told=told)
            else:
                job.status = "pending"
                job.available_at = datetime.now(UTC) + timedelta(seconds=5 * job.attempts)
            job.lease_expires_at = None

    @staticmethod
    async def _mark_terminal_failure(db: AsyncSession, job: DurableJob, error_msg: str, *, run: Run | None = None,
                                     told: str | None = None) -> None:
        job.status = "failed"
        job.payload_json = {k: v for k, v in job.payload_json.items() if k != UNITS_KEY}
        job.last_error = error_msg[:2000]
        job.lease_expires_at = None
        if job.job_type in _ABANDONED:
            await db.execute(text(_ABANDONED[job.job_type]), {"key": job.payload_json[_ABANDONED_KEY[job.job_type]]})
        if job.job_type == "execute_run":
            run = run if run is not None else await lock_job_run(db, job)
            if run is not None and run.status in {"queued", "running"}:
                status = "cancelled" if run.cancel_requested else "failed"
                job.status = status
                run.cancel_requested = True
                await release_run(db, run, status=status)
                if status == "failed":
                    run.summary_json = {**(run.summary_json or {}), "stopped_reason": told or INTERNAL}

    async def request_run_cancellation(self, run_id: uuid.UUID, *, org_id: uuid.UUID) -> str:
        """Cancel inside the owning workspace. The caller has already resolved who owns the run."""
        owner = org_id
        async with get_tenant_session(org_id) as db:
            criteria = [Run.id == run_id, Run.org_id == org_id]
            # Workers lock the execution job before taking the tenant and run
            # locks. Keep that order so cancellation can fence a claimed job.
            jobs = (await db.scalars(select(DurableJob).where(
                DurableJob.run_id == run_id, DurableJob.org_id == owner, DurableJob.job_type == "execute_run",
            ).order_by(DurableJob.id).with_for_update())).all()
            await db.scalar(select(Organization.id).where(Organization.id == owner).with_for_update())
            run = await db.scalar(select(Run).where(*criteria).with_for_update())
            if run is None:
                return "missing"
            if run.status not in {"queued", "running"}:
                return "terminal"
            run.cancel_requested = True
            if run.status == "queued":
                await release_run(db, run, status="cancelled")
                for job in jobs:
                    if job.status in {"pending", "running"}:
                        job.status = "cancelled"
                        job.locked_by = None
                        job.lease_expires_at = None
                return "cancelled"
            return "requested"

    async def is_run_cancelled(self, run_id: uuid.UUID) -> bool:
        async with get_admin_session() as db:
            res = await db.execute(select(Run.cancel_requested).where(Run.id == run_id))
            val = res.scalar_one_or_none()
            return bool(val)

    async def _check_claim(self, job: DurableJob) -> None:
        """Reject a cancelled, replaced or expired execution even between heartbeats."""
        if job.job_type != "execute_run":
            return
        async with get_admin_session() as db:
            allowed = await db.scalar(select(Run.id).join(
                DurableJob, and_(DurableJob.run_id == Run.id, DurableJob.org_id == Run.org_id)
            ).where(
                Run.id == job.run_id, Run.org_id == job.org_id, Run.cancel_requested.is_(False),
                DurableJob.id == job.id, DurableJob.status == "running",
                DurableJob.locked_by == self.worker_id, DurableJob.attempts == job.attempts,
                DurableJob.lease_expires_at > func.clock_timestamp(),
            ))
            if allowed is None:
                raise RuntimeError("Worker claim revoked.")

    async def _poll(self, operation):
        # Retry only the idle transaction. Never retry a handler or provider call.
        for failure in range(1, 6):
            try:
                async with asyncio.timeout(5):
                    return await operation()
            except (DBAPIError, PostgresConnectionError, OSError, TimeoutError):
                self.last_database_contact = 0.0
                if failure == 5:
                    raise RuntimeError("Database unavailable after five queue polls.") from None
                _LOG.warning("Queue database unavailable (poll %d of 5).", failure)
                await asyncio.sleep(_IDLE_RETRY_SECONDS)
                if not self._running:
                    return None

    async def _run_worker_loop(self) -> None:
        while self._running:
            job = await self._poll(self.claim_next_job)
            self.last_database_contact = time.monotonic()
            if not self._running:
                if job:
                    async with get_admin_session() as db:
                        await db.execute(update(DurableJob).where(
                            DurableJob.id == job.id, DurableJob.locked_by == self.worker_id,
                            DurableJob.attempts == job.attempts, DurableJob.status == "running",
                        ).values(status="pending", locked_by=None, lease_expires_at=None,
                                 attempts=job.attempts - 1))
                return
            if job is None:
                await asyncio.sleep(0.5)
                continue

            handler = self._handlers.get(job.job_type)
            if handler is None:
                await self.fail_job(job.id, f"No registered handler for {job.job_type}", job.attempts)
                continue

            job_id = job.id
            stop_ev = asyncio.Event()
            network = WorkerNetworkLease()
            guard = LeaseGuard(job, self.lease_seconds) if job.job_type == "execute_run" else None

            async def _hb(
                jid: uuid.UUID = job_id, attempt: int = job.attempts, stop: asyncio.Event = stop_ev,
                claimed: DurableJob = job, guard: LeaseGuard | None = guard,
            ) -> None:
                interval = self.lease_seconds / 4.0
                renew = time.monotonic() + interval
                while not stop.is_set():
                    await asyncio.sleep(min(1.0, interval))
                    if stop.is_set():
                        return
                    if guard:
                        guard.tick()
                    async with asyncio.timeout(min(5.0, interval)):
                        await self._check_claim(claimed)
                        if time.monotonic() >= renew:
                            await self.heartbeat_job(jid, attempt)
                            renew = time.monotonic() + interval
                            self.last_database_contact = time.monotonic()

            hb_task = asyncio.create_task(_hb())
            try:
                if guard:
                    guard.thread.start()
                work = asyncio.create_task(network.run(handler, job))
                try:
                    await asyncio.wait({hb_task, work}, return_when=asyncio.FIRST_COMPLETED)
                    if hb_task.done():
                        await hb_task
                        raise RuntimeError("Heartbeat stopped during execution.")
                    await work
                    if guard:
                        guard.tick()
                finally:
                    network.revoke()
                    if not work.done():
                        work.cancel()
                        await asyncio.gather(work, return_exceptions=True)
                await self.complete_job(job_id, job.attempts)
            except Exception as exc:
                # Never include exception messages, target URLs, source lines or local variables.
                cause = exc.exceptions[0] if isinstance(exc, ExceptionGroup) else exc
                frames = traceback.extract_tb(cause.__traceback__)
                frame = next((frame for frame in reversed(frames) if "/backend/app/" in frame.filename.replace("\\", "/")), None)
                location = f" in {Path(frame.filename).name}:{frame.lineno}" if frame else ""
                await self.fail_job(job_id, f"Job execution failed ({type(cause).__name__}){location}.", job.attempts,
                                    str(cause) if isinstance(cause, RunStopped) else None)
            finally:
                stop_ev.set()
                if guard:
                    guard.stop.set()
                hb_task.cancel()
                await asyncio.gather(hb_task, return_exceptions=True)

    async def _run_cron_loop(self) -> None:
        while self._running:
            await self._poll(lambda: self.enqueue_due_schedules(datetime.now(UTC)))
            await asyncio.sleep(15.0)

    async def enqueue_due_schedules(self, now: datetime) -> None:
        async with get_admin_session() as db:
            due = (await db.scalars(select(ScheduledRun).where(
                ScheduledRun.enabled.is_(True), ScheduledRun.next_run_at <= now,
            ).order_by(ScheduledRun.next_run_at).limit(100).with_for_update(skip_locked=True))).all()
            for schedule in due:
                try:
                    next_run = parse_simple_cron_next(schedule.cron_expr, now)
                except ValueError:
                    schedule.next_run_at = now + timedelta(days=1)
                    _LOG.warning("Skipping an invalid stored schedule %s", schedule.id)
                    continue
                schedule.last_run_at = now
                schedule.next_run_at = next_run
                db.add(DurableJob(
                    org_id=schedule.org_id, job_type="trigger_scheduled_run",
                    payload_json={"scheduled_run_id": str(schedule.id)}, status="pending", available_at=now,
                ))

    def start_background(self) -> None:
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._run_worker_loop())
            self._cron_task = asyncio.create_task(self._run_cron_loop())

    async def supervise(self, shutdown: asyncio.Event, heartbeat: Path) -> None:
        """Fail the process on loop loss so the container restart policy can act."""
        if self._task is None or self._cron_task is None:
            raise RuntimeError("Queue was not started.")
        stop = asyncio.create_task(shutdown.wait())
        try:
            while True:
                done, _ = await asyncio.wait(
                    {self._task, self._cron_task, stop}, timeout=2, return_when=asyncio.FIRST_COMPLETED,
                )
                if self._task in done or self._cron_task in done:
                    raise RuntimeError("A required queue loop stopped.")
                if stop in done:
                    return
                if self.last_database_contact and time.monotonic() - self.last_database_contact < self.lease_seconds:
                    heartbeat.touch(mode=0o600)
                else:
                    heartbeat.unlink(missing_ok=True)
        finally:
            heartbeat.unlink(missing_ok=True)
            stop.cancel()
            await asyncio.gather(stop, return_exceptions=True)

    async def stop_background(self, *, drain_seconds: float = 0) -> None:
        self._running = False
        tasks = [task for task in (self._task, self._cron_task) if task is not None]
        if self._cron_task:
            self._cron_task.cancel()
        if self._task and drain_seconds:
            await asyncio.wait({self._task}, timeout=drain_seconds)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


_queue: DurableJobQueue | None = None


def get_job_queue() -> DurableJobQueue:
    global _queue
    if _queue is None:
        _queue = DurableJobQueue()
    return _queue
