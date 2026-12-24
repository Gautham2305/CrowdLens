"""Cross-process cancellation through the shared DB, using only the disposable loopback fixture."""
import asyncio
from uuid import UUID

import pytest

from backend.app import main
from backend.app.db.models import DurableJob, Run
from backend.app.db.session import get_admin_session
from backend.app.orchestrator.queue import DurableJobQueue
from backend.app.security.egress_proxy import EgressProxyServer, EgressScopePolicy, isolated_egress_proxy
from backend.tests.test_run_admission_integration import state, workspaces  # noqa: F401


@pytest.mark.asyncio
async def test_cancel_closes_private_worker_socket_and_settles_once(workspaces, monkeypatch):
    client, [(org, _, env, headers), (_, _, _, other_headers)] = workspaces
    response = await client.post("/api/runs", headers=headers, json={"environment_id": str(env), "agent_count": 1})
    run_id = UUID(response.json()["id"])
    started, disconnected, cleaned = asyncio.Event(), asyncio.Event(), asyncio.Event()
    network = EgressProxyServer()
    independent = EgressScopePolicy("other", set())
    network.register_run(independent)
    worker = DurableJobQueue(worker_id="worker-cancellation-test")
    endpoint = f"/api/runs/{run_id}/cancel"

    async def hold(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 4096\r\n\r\nfirst")
            await writer.drain()
            started.set()
            if not await reader.read():
                disconnected.set()
        finally:
            writer.close()

    async def waiting_specialist(run_id, *, org_id, **kwargs):
        async with isolated_egress_proxy(EgressScopePolicy("child", {"127.0.0.1:8765"})) as (_, path):
            reader, writer = await asyncio.open_unix_connection(str(path))
            try:
                writer.write(b"GET http://127.0.0.1:8765/fixture HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n\r\n")
                await writer.drain()
                await asyncio.Event().wait()
            finally:
                writer.close()
                with pytest.raises(RuntimeError, match="lease ended"):
                    network.register_run(EgressScopePolicy("late", set()))
                cleaned.set()

    monkeypatch.setattr(main, "execute_full_run", waiting_specialist)
    worker.register_handler("execute_run", main._handle_execute_run)
    server = await asyncio.start_server(hold, "127.0.0.1", 8765)
    async with server:
        worker.start_background()
        try:
            async with asyncio.timeout(15):
                await started.wait()
                assert (await client.post(endpoint, headers=other_headers)).status_code == 404
                await asyncio.sleep(1.2)
                assert not disconnected.is_set()
                assert (await client.post(endpoint, headers=headers)).status_code == 200
                await asyncio.wait_for(disconnected.wait(), timeout=2)
                await cleaned.wait()
                while True:
                    async with get_admin_session() as db:
                        job, run = await db.get(DurableJob, run_id), await db.get(Run, run_id)
                        if run.status == "cancelled":
                            assert job.status == "cancelled"
                            break
                    await asyncio.sleep(.1)
        finally:
            await worker.stop_background()
    assert not independent.aborted
    balance, reserved, _, entries, _ = await state(org)
    assert (balance, reserved) == (3, 0)
    assert sum(e.entry_type == "settle_run" for e in entries) == 1
