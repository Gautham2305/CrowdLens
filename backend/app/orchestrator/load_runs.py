"""Load is the one check that can hurt a site. Traffic stops when anybody withdraws it, or when nobody can tell."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from backend.app.agent.runtime import CandidateFinding
from backend.app.detectors.load import run_authorized_load_test

logger = logging.getLogger("crowdlens")


async def run_supervised(withdrawn: Callable[[], Awaitable[bool]], **profile: Any) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Ask twice a second whether the permission still stands. An unanswered question stops the traffic too."""
    stop = asyncio.Event()

    async def watch() -> None:
        try:
            while not await asyncio.wait_for(withdrawn(), 5):  # noqa: ASYNC110 - the answer changes in the database
                await asyncio.sleep(0.5)
        except Exception as exc:
            logger.warning("Load permission could not be read, so the load stops (%s)", type(exc).__name__)
        stop.set()

    if await withdrawn():
        return [], {"status": "aborted", "aborted_reason": "Withdrawn before it started."}
    watcher = asyncio.create_task(watch())
    try:
        return await run_authorized_load_test(**profile, abort_event=stop)
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
