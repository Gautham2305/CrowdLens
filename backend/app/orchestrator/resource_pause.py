"""Pause repeatable read-only specialist probes without replaying paid work."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar

_T = TypeVar("_T")
RESOURCE_LEASE_DIRECTORY = Path("/study-control/resources")


class SpecialistResourcePause:
    def __init__(self, leases: Path, stop: Path, *, interval: float = 0.25) -> None:
        self.leases = leases
        self.stop = stop
        self.interval = interval
        self.pauses = 0

    def _valid(self, name: str) -> bool:
        try:
            issued, expires = map(int, (self.leases / name).read_text().split())
        except (OSError, ValueError):
            return False
        now = time.time_ns() // 1_000_000
        return expires - issued == 6000 and issued - 500 <= now < expires - 500

    async def run(self, operation: Callable[[], Awaitable[_T]]) -> _T:
        # The outer worker still enforces the hard resource, cgroup and job limits.
        # Only callers that can safely discard an incomplete probe may use this guard.
        while not self.stop.exists():
            if not self._valid("admit") or not self._valid("expiry"):
                await asyncio.sleep(self.interval)
                continue
            task = asyncio.ensure_future(operation())
            try:
                while self._valid("expiry") and not self.stop.exists():
                    done, _ = await asyncio.wait({task}, timeout=self.interval)
                    if task in done:
                        return task.result()
            finally:
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            self.pauses += 1
        raise RuntimeError("Read-only specialist execution was stopped.")
