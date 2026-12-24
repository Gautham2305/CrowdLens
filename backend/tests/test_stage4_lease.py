"""One real event-loop pause and real SQL leases. No provider or browser is involved."""
import asyncio
import time
from datetime import datetime, timedelta
from uuid import UUID

import pytest
from backend.app.db.models import DurableJob
from backend.app.db.session import get_admin_session
from backend.app.orchestrator import queue
from backend.app.orchestrator.lease_guard import LeaseGuard
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from sqlalchemy import func, select


@pytest.mark.asyncio
async def test_worker_block_clock_skew_and_lease_loss(workspaces, monkeypatch):
    client, [(org, _, env, owner), _] = workspaces
    run = (await client.post("/api/runs", headers=owner, json={
        "environment_id": str(env), "agent_count": 1})).raise_for_status().json()
    rid = UUID(run["id"])
    first = queue.DurableJobQueue(worker_id="blocking-fixture")
    second = queue.DurableJobQueue(worker_id="skewed-fixture")
    job = await first.claim_next_job()
    assert job.id == rid and job.org_id == org

    class Skewed(datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(seconds=60)

    monkeypatch.setattr(queue, "datetime", Skewed)
    guard = LeaseGuard(job, first.lease_seconds)
    guard.thread.start()
    try:
        assert await second.claim_next_job() is None
        time.sleep(40)  # Intentional hard block longer than the 25-second claim.  # noqa: ASYNC251
        guard.tick()
        assert await second.claim_next_job() is None
        async with get_admin_session() as db:
            row = await db.get(DurableJob, rid, with_for_update=True)
            now = await db.scalar(select(func.clock_timestamp()))
            assert row.heartbeat_at > job.heartbeat_at and row.lease_expires_at > now and row.attempts == 1
            row.locked_by = "replacement"
            row.attempts += 1
        assert not await guard._renew()
        with pytest.raises(RuntimeError, match="revoked"):
            await first._check_claim(job)
        await first.complete_job(rid, job.attempts)
        async with get_admin_session() as db:
            assert (await db.get(DurableJob, rid)).status == "running"
    finally:
        guard.stop.set()
        await asyncio.to_thread(guard.thread.join, 10)
        assert not guard.thread.is_alive()
        await first.request_run_cancellation(rid, org_id=org)


@pytest.mark.asyncio
async def test_only_idle_poll_recovers_and_drain_finishes_active_job(workspaces, monkeypatch):
    _, [(org, *_), _] = workspaces
    worker = queue.DurableJobQueue(worker_id="transaction-recovery")
    job = await worker.enqueue(org_id=org, run_id=None, job_type="receipt", payload={})
    entered, finish = asyncio.Event(), asyncio.Event()
    claims = []
    calls = []
    original = worker.claim_next_job
    monkeypatch.setattr(queue, "_IDLE_RETRY_SECONDS", .02)

    async def recover():
        claims.append(1)
        if len(claims) <= 4:
            raise ConnectionError("synthetic outage")
        return await original()

    async def handle(current):
        calls.append(current.id)
        entered.set()
        await finish.wait()

    monkeypatch.setattr(worker, "claim_next_job", recover)
    worker.register_handler("receipt", handle)
    worker.start_background()
    try:
        await asyncio.wait_for(entered.wait(), 8)
        drain = asyncio.create_task(worker.stop_background(drain_seconds=120))
        await asyncio.sleep(.1)
        assert not drain.done()
        finish.set()
        await asyncio.wait_for(drain, 8)
        assert calls == [job] and len(claims) == 5
        async with get_admin_session() as db:
            receipt = await db.get(DurableJob, job)
            assert receipt.status == "completed" and receipt.attempts == 1
    finally:
        finish.set()
        await worker.stop_background()


@pytest.mark.asyncio
async def test_running_handler_aborts_within_one_heartbeat_on_owner_loss(workspaces):
    client, [(org, _, env, owner), _] = workspaces
    run = (await client.post("/api/runs", headers=owner, json={
        "environment_id": str(env), "agent_count": 1})).raise_for_status().json()
    rid = UUID(run["id"])
    worker = queue.DurableJobQueue(worker_id="old-execution")
    entered, interrupted = asyncio.Event(), asyncio.Event()

    async def active(job):
        assert job.id == rid and job.org_id == org
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            interrupted.set()
            raise

    worker.register_handler("execute_run", active)
    worker.start_background()
    try:
        await asyncio.wait_for(entered.wait(), 10)
        async with get_admin_session() as db:
            row = await db.get(DurableJob, rid, with_for_update=True)
            assert row.locked_by == worker.worker_id and row.attempts == 1
            row.locked_by, row.attempts = "successor", 2
        await asyncio.wait_for(interrupted.wait(), worker.lease_seconds / 4)
    finally:
        await worker.stop_background(drain_seconds=10)
    async with get_admin_session() as db:
        row = await db.get(DurableJob, rid)
        assert (row.locked_by, row.attempts, row.status) == ("successor", 2, "running")
    await worker.request_run_cancellation(rid, org_id=org)
