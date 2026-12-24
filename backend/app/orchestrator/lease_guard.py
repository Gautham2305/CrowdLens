"""A bounded secondary lease heartbeat for a temporarily stalled browser loop."""
from __future__ import annotations

import asyncio
import threading
import time

import asyncpg

from backend.app.config import get_settings
from backend.app.db.models import DurableJob


class LeaseGuard:
    """Renew only while the main loop is silent, and never for an indefinite stall."""

    def __init__(self, job: DurableJob, seconds: int):
        self.scope = job.id, job.org_id, job.run_id, job.locked_by, job.attempts
        self.seconds = seconds
        self.last_tick = time.monotonic()
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.thread = threading.Thread(target=self._watch, name="crowdlens-lease", daemon=True)

    def tick(self):
        if self.lost.is_set():
            raise RuntimeError("Secondary heartbeat lost the execution claim.")
        self.last_tick = time.monotonic()

    async def _renew(self) -> bool:
        # Never share engines, transactions, event loops or control-plane authority.
        dsn = get_settings().database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
        connection = await asyncpg.connect(dsn, timeout=3, command_timeout=3)
        try:
            async with connection.transaction():
                if not await connection.fetchval(
                    "SELECT NOT rolsuper AND NOT rolbypassrls AND current_user=session_user "
                    "AND current_setting('row_security')='on' FROM pg_catalog.pg_roles WHERE rolname=current_user"
                ):
                    return False
                await connection.execute("SELECT set_config('app.current_org_id',$1,true)", str(self.scope[1]))
                if self.stop.is_set():
                    return True
                row = await connection.fetchval("""
                    UPDATE public.durable_jobs j
                       SET heartbeat_at=clock_timestamp(),
                           lease_expires_at=clock_timestamp()+make_interval(secs=>$6)
                     WHERE j.id=$1 AND j.org_id=$2 AND j.run_id=$3 AND j.locked_by=$4
                       AND j.attempts=$5 AND j.status='running' AND j.job_type='execute_run'
                       AND j.lease_expires_at>clock_timestamp()
                       AND EXISTS (SELECT 1 FROM public.runs r WHERE r.id=j.run_id
                                    AND r.org_id=j.org_id AND NOT r.cancel_requested
                                    AND r.status IN ('queued','running'))
                    RETURNING j.id
                """, *self.scope, float(self.seconds))
                return row is not None
        finally:
            await connection.close(timeout=2)

    def _watch(self) -> None:
        interval = min(5.0, self.seconds / 4)
        while not self.stop.wait(interval):
            silence = time.monotonic() - self.last_tick
            if silence < self.seconds / 3:
                continue
            if silence > 60:
                self.lost.set()
                return
            try:
                if asyncio.run(self._renew()):
                    continue
            except Exception:  # noqa: S110
                # Fail closed. Never propagate connection diagnostics or URLs.
                pass
            self.lost.set()
            return
