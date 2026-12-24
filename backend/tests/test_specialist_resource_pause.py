import asyncio
import time

import pytest

from backend.app.orchestrator.resource_pause import SpecialistResourcePause


@pytest.mark.asyncio
async def test_stale_telemetry_resumes_only_unfinished_read_only_work(tmp_path):
    stop = tmp_path / "stop"
    guard = SpecialistResourcePause(tmp_path, stop, interval=0.01)
    started = asyncio.Event()
    closed = asyncio.Event()
    events = []

    def lease():
        issued = time.time_ns() // 1_000_000
        for name in ("admit", "expiry"):
            (tmp_path / name).write_text(f"{issued} {issued + 6000}")

    async def first():
        events.append("first")
        return "retained"

    async def second():
        events.append("second")
        if events.count("second") == 1:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        return "resumed"

    lease()
    assert await guard.run(first) == "retained"
    async with asyncio.timeout(2):
        pending = asyncio.create_task(guard.run(second))
        await started.wait()
        (tmp_path / "expiry").write_text("0 0")
        await closed.wait()
        await asyncio.sleep(0.03)
        assert events == ["first", "second"]
        lease()
        assert await pending == "resumed"
    assert events == ["first", "second", "second"]
    assert guard.pauses == 1

    stop.touch()
    with pytest.raises(RuntimeError, match="was stopped"):
        await guard.run(first)
    assert events.count("first") == 1
