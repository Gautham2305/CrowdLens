"""One database connection per process that wakes the readers of a run when the run changes."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import defaultdict
from collections.abc import Iterator

import asyncpg
from sqlalchemy.engine import make_url

from backend.app.config import get_settings

logger = logging.getLogger("crowdlens")
CHANNEL = "crowdlens_changes"


class Changes:
    """Readers look at the database again after a wake. A lost notice costs time and never data."""

    def __init__(self) -> None:
        self._waiting: dict[str, set[asyncio.Event]] = defaultdict(set)
        self._task: asyncio.Task[None] | None = None
        self.connected = False

    @contextlib.contextmanager
    def watch(self, *topics: str) -> Iterator[asyncio.Event]:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._listen())
        event = asyncio.Event()
        for topic in topics:
            self._waiting[topic].add(event)
        try:
            yield event
        finally:
            for topic in topics:
                self._waiting[topic].discard(event)
                if not self._waiting[topic]:
                    del self._waiting[topic]

    def _notice(self, _connection: object, _pid: int, _channel: str, topic: str) -> None:
        for event in self._waiting.get(topic, ()):
            event.set()

    def _wake_all(self) -> None:
        for events in self._waiting.values():
            for event in events:
                event.set()

    async def _listen(self) -> None:
        url, wait = make_url(get_settings().database_url), 0.5
        while True:
            try:
                connection = await asyncpg.connect(host=url.host, port=url.port, user=url.username, password=url.password,
                                                   database=url.database, timeout=5)
                closed = asyncio.Event()
                connection.add_termination_listener(lambda _, closed=closed: closed.set())
                try:
                    await connection.add_listener(CHANNEL, self._notice)
                    self.connected, wait = True, 0.5
                    # Changes from before the connection existed were not announced to it.
                    self._wake_all()
                    while not closed.is_set():
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(closed.wait(), 30)
                            break
                        await connection.execute("SELECT 1", timeout=5)
                finally:
                    self.connected = False
                    with contextlib.suppress(Exception):
                        await connection.close(timeout=2)
            except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, TimeoutError) as error:
                logger.warning("Change notices unavailable (%s)", type(error).__name__)
            await asyncio.sleep(wait)
            wait = min(wait * 2, 15)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


changes = Changes()
