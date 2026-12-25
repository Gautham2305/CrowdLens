"""Small, replayable progress receipts. No raw page text, URLs, images or prompts."""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections import Counter
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select, text

from backend.app.db.models import Run
from backend.app.db.session import get_tenant_session
from backend.app.orchestrator.changes import changes
from backend.app.orchestrator.recovery import current_claim
from backend.app.telemetry import STREAMS

TERMINAL = {"completed", "failed", "cancelled"}
BATCH = 64
# One person may watch several runs in several tabs. More than that is a loop.
STREAMS_PER_USER = 8
STREAMS_PER_PROCESS = 2000
# Notices make a stream prompt. This pace alone still finds an ended session or a missed notice.
RECHECK_SECONDS = 10
_open: Counter[UUID] = Counter()
PHASES = {"discovery", "agents", "engines", "verification"}


def project(event: dict[str, Any]) -> tuple[str, dict] | None:
    kind = event["type"]
    if kind == "phase" and event["phase"] in PHASES:
        return "phase:" + event["phase"], {"type": kind, "phase": event["phase"]}
    if kind != "agent_step":
        return None
    session = str(UUID(str(event["session_id"])))
    persona = str(UUID(str(event["persona_id"])))
    index = int(event["step_index"])
    action = str(event["action_type"])
    state = str(event["state_signature"])
    # Avoid persisting untrusted page content or model-generated names.
    outcome = {"unchanged": "no_progress", "changed": "state_changed", "observed": "observed",
               "blocked": "blocked", "failed": "failed"}.get(str(event.get("observed_outcome")), "unknown")
    effect = event.get("effect")
    return f"step:{session}:{index}", dict(
        progress=outcome, policy_limited=event.get("policy_limited") is True,
        effect=effect if effect in ("navigation", "content", "focus", "viewport", "observation", "none") else "unknown",
        type=kind, session_id=session, persona_id=persona, persona_name="Persona " + persona[:8],
        step_index=index, frustration=round(float(event["frustration"]), 3),
        state_signature=state if re.fullmatch("[0-9a-f]{8,128}", state) else "",
        action_type=action if re.fullmatch("[a-z_]{1,32}", action) else "other",
    )


async def publish(org_id: UUID, run_id: UUID, event: dict[str, Any]) -> None:
    receipt = project(event)
    if receipt is None:
        return
    key, payload = receipt
    async with get_tenant_session(org_id) as db:
        claim = current_claim(org_id, run_id)
        if claim:
            await claim.lock(db)
        # Sequence allocation after the row lock orders commits across personas.
        row = await db.scalar(select(Run.id).where(
            Run.id == run_id, Run.org_id == org_id, Run.status == "running",
            Run.cancel_requested.is_(False)).with_for_update())
        if row is None:
            return
        await db.execute(text("""
            INSERT INTO public.run_progress(org_id,run_id,position,event_key,payload)
            SELECT :org, :run, coalesce(max(position),0)+1, :key, CAST(:payload AS jsonb)
              FROM public.run_progress WHERE org_id=:org AND run_id=:run
            ON CONFLICT (org_id,run_id,event_key) DO NOTHING
        """), dict(org=org_id, run=run_id, key=key, payload=json.dumps(payload, allow_nan=False)))


def cursor(value: str | None) -> int:
    if value is None:
        return 0
    if not re.fullmatch(r"[0-9]{1,18}", value):
        raise HTTPException(400, "Invalid progress cursor.")
    return int(value)


def reserve_stream(user_id: UUID) -> None:
    if _open[user_id] >= STREAMS_PER_USER or _open.total() >= STREAMS_PER_PROCESS:
        raise HTTPException(429, "Too many live views are open. Close one and try again.", headers={"Retry-After": "30"})


async def stream(org: UUID, run: UUID, session_id: UUID, user_id: UUID, after: int):
    _open[user_id] += 1
    STREAMS.inc()
    try:
        with changes.watch(f"run:{run}", f"session:{session_id}") as changed:
            async for frame in _frames(org, run, session_id, user_id, after, changed):
                yield frame
    finally:
        STREAMS.dec()
        _open[user_id] -= 1
        if _open[user_id] <= 0:
            del _open[user_id]


async def _frames(org: UUID, run: UUID, session_id: UUID, user_id: UUID, after: int, changed: asyncio.Event):
    """Never pin a database connection while waiting for a remote reader."""
    deadline = asyncio.get_running_loop().time() + 60
    last = None
    while asyncio.get_running_loop().time() < deadline:
        # Cleared before the read, so a change during the read causes another one.
        changed.clear()
        async with get_tenant_session(org) as db:
            if not await db.scalar(text("SELECT public.cl_stream_active(:session,:actor)"),
                                   dict(session=session_id, actor=user_id)):
                return
            # Status precedes the read. A terminal commit must not hide the final batch.
            status = await db.scalar(select(Run.status).where(Run.id == run, Run.org_id == org))
            if status is None:
                return
            rows = (await db.execute(text("""
                SELECT position,payload FROM public.run_progress
                WHERE org_id=:org AND run_id=:run AND position>:after ORDER BY position LIMIT :size
            """), dict(org=org, run=run, after=after, size=BATCH))).all()
        for after, payload in rows:
            yield f"id: {after}\ndata: {json.dumps(payload)}\n\n"
        if len(rows) == BATCH:
            continue
        if status in TERMINAL:
            yield "data: " + json.dumps({"type": "completed", "status": status}) + "\n\n"
            return
        if status != last:
            yield "data: " + json.dumps({"type": "status", "status": status}) + "\n\n"
            last = status
        elif not rows:
            yield ": keepalive\n\n"
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(changed.wait(), RECHECK_SECONDS if changes.connected else 2)
