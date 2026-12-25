"""What survives when a worker process, its database or two workers at once go wrong."""
import asyncio
import contextlib
import os
import signal
import sys
import uuid
from pathlib import Path

import pytest
from backend.app.config import get_settings
from backend.app.db.models import AgentSession, CreditLedgerEntry, DurableJob, Environment, Organization, Run
from backend.app.db.session import get_admin_session
from backend.app.orchestrator.admission import lock_job_run, release_run
from backend.tests.test_read_guard import site  # noqa: F401
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from backend.tests.worker_drill import PAGES
from sqlalchemy import select
from sqlalchemy.engine import make_url

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
ROOT = Path(__file__).resolve().parents[2]


async def spawn(*arguments, **environment):
    return await asyncio.create_subprocess_exec(sys.executable, "-m", *arguments, cwd=ROOT, env={**os.environ, **environment},
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)


async def end(process):
    if process.returncode is None:
        process.kill()
    with contextlib.suppress(ProcessLookupError):
        await process.communicate()


async def test_a_killed_worker_loses_one_seat_and_its_replacement_finishes_the_run(workspaces, site, tmp_path):  # noqa: F811
    client, [(org_id, _, env_id, headers), _] = workspaces
    site.pages.update(PAGES)
    async with get_admin_session() as db:
        (await db.get(Organization, org_id)).credit_balance = 5
        env = await db.get(Environment, env_id)
        env.base_url, env.observe_read_paths = env.base_url.rsplit("/", 1)[0] + "/saas", ["/guide"]
    reply = await client.post("/api/runs", headers=headers, json={"environment_id": str(env_id), "agent_count": 5, "focus_areas": ["functional"]})
    assert reply.status_code == 200, reply.text
    run_id, log = uuid.UUID(reply.json()["id"]), tmp_path / "decisions"
    first = await spawn("backend.tests.worker_drill", str(log), "3")
    try:
        async with asyncio.timeout(100):
            output, _ = await first.communicate()
    finally:
        await end(first)
    assert first.returncode == -signal.SIGKILL, output.decode()[-3000:]
    async with get_admin_session() as db:
        run = await db.get(Run, run_id)
        assert run.status == "running" and (await db.get(Organization, org_id)).reserved_credits == 5
    second = await spawn("backend.tests.worker_drill", str(log), "0")
    try:
        async with asyncio.timeout(170):
            while True:
                await asyncio.sleep(1)
                assert second.returncode is None
                async with get_admin_session() as db:
                    run = await db.get(Run, run_id)
                    if run.status != "running":
                        break
        second.send_signal(signal.SIGTERM)
        async with asyncio.timeout(20):
            await second.communicate()
    finally:
        await end(second)
    seats = [tuple(map(int, line.split())) for line in log.read_text().splitlines()]
    assert {seat for pid, seat in seats if pid == first.pid} == {1, 2, 3} and {seat for pid, seat in seats if pid == second.pid} == {4, 5}, seats
    async with get_admin_session() as db:
        run, org = await db.get(Run, run_id), await db.get(Organization, org_id)
        assert run.status == "completed" and run.summary_json["recovered_observe_units"] is True, run.summary_json
        assert run.summary_json["cohort"]["terminations"] == {"goal_verified": 4, "interrupted": 1}, run.summary_json["cohort"]
        sessions = (await db.scalars(select(AgentSession).where(AgentSession.run_id == run_id))).all()
        assert len(sessions) == 5 and sum(row.outcome_verified for row in sessions) == 4
        entries = (await db.scalars(select(CreditLedgerEntry).where(CreditLedgerEntry.run_id == run_id))).all()
        assert sorted((row.entry_type, row.delta) for row in entries) == [("refund_unused", 1), ("reserve_run", -5), ("settle_run", 0)]
        assert (run.credits_settled, org.credit_balance, org.reserved_credits) == (4, 1, 0)


async def test_concurrent_recovery_settles_a_run_once(workspaces):  # noqa: F811
    client, [(org_id, _, env_id, headers), _] = workspaces
    reply = await client.post("/api/runs", headers=headers, json={"environment_id": str(env_id), "agent_count": 2})
    run_id = uuid.UUID(reply.json()["id"])

    async def recover(fails):
        async with get_admin_session() as db:
            job = await db.scalar(select(DurableJob).where(DurableJob.run_id == run_id))
            run = await lock_job_run(db, job)
            if run.status in {"queued", "running"}:
                await release_run(db, run, status="failed")
            await db.flush()
            if fails:
                # The connection breaks after every write and before the commit.
                raise ConnectionResetError("synthetic loss before commit")

    results = await asyncio.gather(recover(True), *(recover(False) for _ in range(5)), recover(True), return_exceptions=True)
    assert [type(row) for row in results if row is not None] == [ConnectionResetError] * 2, results
    async with get_admin_session() as db:
        entries = (await db.scalars(select(CreditLedgerEntry).where(CreditLedgerEntry.run_id == run_id))).all()
        assert sorted((row.entry_type, row.delta) for row in entries) == [("refund_unused", 2), ("reserve_run", -2), ("settle_run", 0)]
        org = await db.get(Organization, org_id)
        assert (org.credit_balance, org.reserved_credits) == (3, 0)


async def test_a_worker_without_its_database_exits_so_that_the_host_restarts_it(tmp_path):
    settings = get_settings()
    target = make_url(settings.database_admin_url)
    writers = []

    async def relay(reader, writer):
        upstream_reader, upstream = await asyncio.open_connection(target.host, target.port)
        writers.extend((writer, upstream))

        async def copy(source, sink):
            with contextlib.suppress(OSError):
                while data := await source.read(65536):
                    sink.write(data)
                    await sink.drain()
            sink.close()

        await asyncio.gather(copy(reader, upstream), copy(upstream_reader, writer))

    server = await asyncio.start_server(relay, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    urls = {name.upper(): make_url(getattr(settings, name)).set(host="127.0.0.1", port=port).render_as_string(hide_password=False)
            for name in ("database_url", "database_admin_url")}
    log = tmp_path / "idle"
    process = await spawn("backend.tests.worker_drill", str(log), "0", **urls)
    try:
        async with asyncio.timeout(40):
            while not log.with_suffix(".alive").exists():
                assert process.returncode is None, (await process.communicate())[0].decode()[-2000:]
                await asyncio.sleep(0.2)
        server.close()
        for writer in writers:
            writer.transport.abort()
        async with asyncio.timeout(60):
            output, _ = await process.communicate()
    finally:
        await end(process)
        server.close()
    assert process.returncode not in {0, -signal.SIGKILL}, output.decode()[-2000:]
    assert not log.with_suffix(".alive").exists() and b"required queue loop stopped" in output
