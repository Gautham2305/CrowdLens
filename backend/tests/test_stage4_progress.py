"""Production SSE contract on an isolated DB with distinct writer and reader connections."""
import asyncio
import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text


def test_step_effects_exclude_untrusted_fields():
    from backend.app.orchestrator.progress import project
    step = dict(type="agent_step", persona_id=str(uuid4()), session_id=str(uuid4()),
                step_index=1, action_type="click", frustration=0, state_signature="f"*32)
    for outcome, expected in [("unchanged","no_progress"), ("failed","failed"),
                              ("changed","state_changed"), ("observed","observed"),
                              ("blocked","blocked"), ("private-canary","unknown")]:
        _, projected = project({**step, "observed_outcome":outcome, "effect":"private-canary"})
        assert projected["progress"] == expected
        assert "private-canary" not in str(projected)

from backend.app.db.models import Run, UserSession
from backend.app.db.session import get_admin_session, get_tenant_session
from backend.app.orchestrator import progress
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401


def frames(response):
    assert response.status_code == 200
    assert response.headers["x-accel-buffering"] == "no"
    output = []
    for item in response.text.split("\n\n"):
        if item.startswith("id: "):
            first, data = item.splitlines()
            output.append((int(first[4:]), json.loads(data[6:])))
    return output


@pytest.mark.asyncio
async def test_stream_replay_commit_order_scope_and_revocation(workspaces):
    client, [(org, _, env, auth), (peer, _, _, foreign)] = workspaces
    started = await client.post("/api/runs", json={"environment_id": str(env), "agent_count": 1}, headers=auth)
    run = UUID(started.raise_for_status().json()["id"])
    endpoint = f"/api/runs/{run}/events"
    async with get_admin_session() as db:
        session = await db.scalar(select(UserSession).filter_by(active_org_id=org))
        (await db.get(Run, run)).status = "running"
    session_id, persona = uuid4(), uuid4()
    private_marker = "private-synthetic-canary"
    event = dict(type="agent_step", session_id=str(session_id), persona_id=str(persona),
                 persona_name=private_marker, state_signature="f" * 32, action_type="click",
                 frustration=.25, url=private_marker, think_aloud=private_marker)
    async def phase(name):
        await progress.publish(org, run, dict(type="phase", phase=name, message=private_marker))
    await asyncio.gather(phase("discovery"), phase("discovery"))
    await phase("agents")
    stream = progress.stream(org, run, session.id, session.user_id, 0)
    assert '"discovery"' in await anext(stream)
    assert '"agents"' in await anext(stream)
    assert '"running"' in await anext(stream)
    # Expiring a reader must stop an already-open stream before another batch.
    async with get_admin_session() as db:
        from datetime import UTC, datetime
        (await db.get(UserSession, session.id)).revoked_at = datetime.now(UTC)
    await progress.publish(org, run, dict(event, step_index=0))
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert (await client.get(endpoint, headers=auth)).status_code == 401
    from backend.app.db.models import User
    async with get_admin_session() as db:
        email = (await db.get(User, session.user_id)).email
    fresh = (await client.post("/api/auth/test-session", json={"email": email})).raise_for_status().json()
    client.cookies.clear()
    auth = {"Authorization": "Bearer " + fresh["token"]}
    for start in range(0, 70, 5):
        await asyncio.gather(*(progress.publish(org, run, dict(event, step_index=i))
                               for i in range(start, start + 5)))
    await phase("engines")
    await phase("verification")
    await progress.publish(org, run, {"type": "screencast_frame", "jpeg_b64": private_marker})
    async with get_admin_session() as db:
        (await db.get(Run, run)).status = "completed"
    await progress.publish(org, run, dict(event, step_index=71))
    async with get_tenant_session(peer) as db:
        assert await db.scalar(text("SELECT count(*) FROM run_progress WHERE run_id=:id"), {"id": run}) == 0
    assert (await client.get(endpoint, headers=foreign)).status_code == 404
    assert (await client.get(endpoint, headers=auth | {"Last-Event-ID": "-1"})).status_code == 400
    response = await client.get(endpoint, headers=auth)
    emitted = frames(response)
    assert private_marker not in response.text
    assert [id_ for id_, _ in emitted] == list(range(1, 75))
    assert [e["phase"] for _, e in emitted if e["type"] == "phase"] == ["discovery", "agents", "engines", "verification"]
    assert sorted(e["step_index"] for _, e in emitted if e["type"] == "agent_step") == list(range(70))
    for offset in (0, 23, 64, 74):
        replay = await client.get(endpoint, headers=auth | {"Last-Event-ID": str(offset)})
        assert frames(replay) == emitted[offset:]
        assert replay.text.count('"type": "completed"') == 1
