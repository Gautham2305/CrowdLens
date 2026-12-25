"""Private database queue and reservation fairness checks."""
from datetime import UTC, datetime, timedelta

import pytest
from backend.app.config import get_settings
from backend.app.db.models import DurableJob
from backend.app.db.session import get_admin_session
from backend.app.orchestrator.queue import DurableJobQueue
from backend.tests.test_run_admission_integration import state, workspaces  # noqa: F401


@pytest.mark.asyncio
async def test_full_workspace_does_not_reserve_twice(workspaces, monkeypatch):
    client, [(tenant, _, environment, headers), _] = workspaces
    monkeypatch.setattr(get_settings(), "max_workspace_open_runs", 1)

    async def submit(key):
        return await client.post("/api/runs", json={"environment_id": str(environment), "agent_count": 1},
                                 headers={**headers, "Idempotency-Key": key})

    first = await submit("first-request")
    assert first.status_code == 200
    second = await submit("second-request")
    assert second.status_code == 429 and second.headers["retry-after"] == "30"
    assert (await submit("first-request")).json()["id"] == first.json()["id"]
    balance, reserved, runs, ledger, jobs = await state(tenant)
    assert (balance, reserved, len(runs), len(ledger), len(jobs)) == (2, 1, 1, 1, 1)


@pytest.mark.asyncio
async def test_skip_occupied_tenant_and_rotate_waiting_work(workspaces):
    _, [(one, *_), (two, *_)] = workspaces
    a, b = DurableJobQueue(worker_id="one"), DurableJobQueue(worker_id="two")
    first = await a.enqueue(org_id=one, run_id=None, job_type="trigger_scheduled_run", payload={})
    second = await a.enqueue(org_id=one, run_id=None, job_type="trigger_scheduled_run", payload={})
    third = await a.enqueue(org_id=two, run_id=None, job_type="trigger_scheduled_run", payload={})
    first_job = await a.claim_next_job()
    assert first_job.id == first
    third_job = await b.claim_next_job()
    assert third_job.id == third
    assert await b.claim_next_job() is None
    await a.complete_job(first_job.id, first_job.attempts)
    other = await a.claim_next_job()
    assert other.id == second
    await a.complete_job(other.id, other.attempts)
    await b.complete_job(third_job.id, third_job.attempts)


@pytest.mark.asyncio
async def test_older_scheduled_work_eventually_precedes_new_runs(workspaces):
    _, [(one, *_), (two, *_)] = workspaces
    queue = DurableJobQueue(worker_id="queue")
    scheduled = await queue.enqueue(org_id=one, run_id=None, job_type="trigger_scheduled_run", payload={})
    paid = await queue.enqueue(org_id=two, run_id=None, job_type="execute_run", payload={})
    assert (await queue.claim_next_job()).id == paid
    async with get_admin_session() as db:
        (await db.get(DurableJob, scheduled)).available_at = datetime.now(UTC) - timedelta(minutes=3)
    await queue.complete_job(paid, 1)
    await queue.enqueue(org_id=two, run_id=None, job_type="execute_run", payload={})
    assert (await queue.claim_next_job()).id == scheduled


@pytest.mark.asyncio
async def test_a_crowded_queue_starts_paid_work_first_and_the_second_workspace_next(workspaces):
    _, [(one, *_), (two, *_)] = workspaces
    queue = DurableJobQueue(worker_id="crowd")
    background = [await queue.enqueue(org_id=one, run_id=None, job_type="trigger_scheduled_run", payload={}) for _ in range(20)]
    paid = [await queue.enqueue(org_id=one, run_id=None, job_type="execute_run", payload={}) for _ in range(10)]
    other = await queue.enqueue(org_id=two, run_id=None, job_type="execute_run", payload={})
    order = []
    for _ in range(12):
        job = await queue.claim_next_job()
        order.append(job.id)
        await queue.complete_job(job.id, job.attempts)
    assert order[0] == paid[0] and order[1] == other
    assert order[2:11] == paid[1:] and order[11] in background
