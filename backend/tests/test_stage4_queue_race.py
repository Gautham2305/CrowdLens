"""Competing durable queue consumers on disposable PostgreSQL only."""
import asyncio
from collections import Counter
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.app.db.models import DurableJob
from backend.app.db.session import get_admin_session
from backend.app.orchestrator.queue import DurableJobQueue
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401


@pytest.mark.asyncio
async def test_two_worker_single_delivery_for_100_jobs(workspaces):
    _, identities = workspaces
    workers = [DurableJobQueue(worker_id=f"race-{uuid4().hex}") for _ in range(2)]
    expected, dispatches, consumers, active = {}, Counter(), set(), set()
    async with get_admin_session() as db:
        for i in range(100):
            job_id = uuid4()
            org = identities[i % 2][0]
            expected[job_id] = org
            db.add(DurableJob(id=job_id, org_id=org, job_type="local_receipt", payload_json={}, status="pending"))

    async def receive(job):
        dispatches[job.id] += 1
        consumers.add(job.locked_by)
        assert expected[job.id] == job.org_id and job.org_id not in active
        active.add(job.org_id)
        try:
            await asyncio.sleep(.02)
        finally:
            active.remove(job.org_id)

    for worker in workers:
        worker.register_handler("local_receipt", receive)
        worker.start_background()
    try:
        async with asyncio.timeout(60):
            while True:
                async with get_admin_session() as db:
                    jobs = list(await db.scalars(select(DurableJob).where(DurableJob.id.in_(list(expected)))))
                    assert len(jobs) == 100 and all(j.attempts <= 1 and j.status != "failed" for j in jobs)
                    if all(j.status == "completed" for j in jobs):
                        break
                await asyncio.sleep(.2)
    finally:
        await asyncio.gather(*(worker.stop_background() for worker in workers))
    assert dispatches == Counter(expected.keys())
    assert consumers == {worker.worker_id for worker in workers}
    assert not active
