"""Run-history keyset, ties and workspace boundaries."""
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from backend.app.db.models import Run
from backend.app.db.session import get_admin_session
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401


@pytest.mark.asyncio
async def test_all_120_runs_reachable_across_timestamp_ties(workspaces):
    client, [(org, project, env, owner), (_, _, _, peer)] = workspaces
    ids = sorted([uuid4() for _ in range(120)], reverse=True)
    instant = datetime.now(UTC)
    async with get_admin_session() as db:
        db.add_all([Run(id=rid, org_id=org, project_id=project, environment_id=env,
                        status="completed", created_at=instant) for rid in ids])
    endpoint = "/api/runs"
    for scoped in (False, True):
        query = {"project_id": str(project)} if scoped else {}
        result = []
        for expected in (50, 50, 20, 0):
            batch = (await client.get(endpoint, headers=owner, params=query)).raise_for_status().json()
            assert len(batch) == expected
            result.extend(row["id"] for row in batch)
            query["before"] = result[-1]
        assert result == list(map(str, ids))
    for headers, cursor in ((peer, ids[0]), (owner, uuid4())):
        assert (await client.get(endpoint, headers=headers, params={"before": str(cursor)})).status_code == 404
    assert (await client.get(endpoint, headers=owner, params={
        "project_id": str(uuid4()), "before": str(ids[0])})).status_code == 404
