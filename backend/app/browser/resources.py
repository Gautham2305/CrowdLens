"""Bound process admission using guest and container memory headroom."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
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


def memory_of(pid: int) -> int:
    """What a process and everything it started keep in memory. Shared pages count once for each process."""
    total = 0
    with contextlib.suppress(psutil.Error):
        root = psutil.Process(pid)
        for process in (root, *root.children(recursive=True)):
            with contextlib.suppress(psutil.Error):
                used = process.memory_info()
                total += used.rss - getattr(used, "shared", 0)
    return total


class SessionLimits:
    """End a visit whose page floods the worker with events or takes its memory.

    The worker looks at every request, console line and error of a page. A page that produces them without pause would
    keep the whole worker busy, and with it every other visit. A heavy but ordinary page stays far below the allowance.
    """

    BURST, PER_SECOND = 4000, 250
    MEMORY = 2048 * MIB

    def __init__(self, end: Callable[[str], None]) -> None:
        self.end = end
        self.left, self.at = float(self.BURST), time.monotonic()
        self.reached: str | None = None

    def stop(self, reason: str) -> None:
        if not self.reached:
            self.reached = reason
            _LOG.warning("A visit was ended because its page reached a limit: %s.", reason)
            self.end(reason)

    def allow(self) -> bool:
        """Count one event. After the limit every event is refused without work, until the browser is gone."""
        if self.reached:
            return False
        now = time.monotonic()
        self.left = min(self.BURST, self.left + (now - self.at) * self.PER_SECOND) - 1
        self.at = now
        if self.left < 0:
            self.stop("events")
        return not self.reached

    async def watch_memory(self, pid: int) -> None:
        while not self.reached:
            if await asyncio.to_thread(memory_of, pid) > self.MEMORY:
                self.stop("memory")
            await asyncio.sleep(0.5)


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
