"""Bound process admission using guest and container memory headroom."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path

import psutil

MIB = 2**20
_LOG = logging.getLogger(__name__)
CGROUP = Path("/sys/fs/cgroup")


class BrowserCapacityError(RuntimeError):
    pass


def available_memory() -> int:
    available = int(psutil.virtual_memory().available)
    try:
        maximum = (CGROUP / "memory.max").read_text().strip()
        if maximum.isdecimal():
            used = int((CGROUP / "memory.current").read_text())
            with contextlib.suppress(OSError, ValueError):
                # The kernel drops this file cache on demand. Counted as used, it would make a long-lived worker look full.
                counters = dict(line.split() for line in (CGROUP / "memory.stat").read_text().splitlines())
                used -= int(counters.get("inactive_file", 0))
            available = min(available, max(0, int(maximum) - used))
    except (OSError, ValueError):
        pass
    return available


class BrowserSlots:
    """Reduce new concurrent launches under pressure without evicting active contexts."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.active = 0
        self.lock = asyncio.Lock()

    async def acquire(self, *, wait_seconds: float = 45) -> None:
        deadline, noted = time.monotonic() + wait_seconds, False
        while True:
            async with self.lock:
                # Keep 512 MiB free and budget 448 MiB for each overlapping launch.
                capacity = max(0, (available_memory() - 512 * MIB) // (448 * MIB))
                if self.active < min(self.limit, capacity):
                    self.active += 1
                    return
            if capacity <= self.active < self.limit and not noted:
                noted = True
                _LOG.warning("A browser waits for memory: %d open, %d MiB free.", self.active, available_memory() // MIB)
            if time.monotonic() >= deadline:
                raise BrowserCapacityError("Browser capacity was unavailable before the admission deadline.")
            await asyncio.sleep(0.2)

    def release(self) -> None:
        self.active -= 1
