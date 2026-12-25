"""Follow-up questions about a recorded visit. The worker answers them, because only it holds the inference key."""
from __future__ import annotations

import json
import logging
import uuid

from sqlalchemy import select, text

from backend.app.agent.runtime import interview_persona
from backend.app.db.models import AgentSession, AgentStep, DurableJob, Persona
from backend.app.db.session import get_admin_session, get_tenant_session
from backend.app.llm.allocation import INTERVIEW_INPUT_TOKENS
from backend.app.llm.gateway import LLMGateway

logger = logging.getLogger("crowdlens")
JOB = "persona_interview"
_STEPS, _TEXT = 40, 160


async def answer(job: DurableJob) -> None:
    identity = uuid.UUID(job.payload_json["interview_id"])
    async with get_tenant_session(job.org_id) as db:
        row = (await db.execute(text("""SELECT run_id, session_id, question FROM public.persona_interviews
            WHERE id = :id AND status = 'pending'"""), {"id": identity})).one_or_none()
        if row is None:
            return
        session = await db.get(AgentSession, row.session_id)
        persona = await db.get(Persona, session.persona_id) if session else None
        steps = (await db.scalars(select(AgentStep).where(AgentStep.session_id == row.session_id)
                                  .order_by(AgentStep.step_index).limit(_STEPS))).all()
    status, reply = "failed", None
    gateway = LLMGateway()
    # Without a model there is no answer. A template must not stand in for one.
    if session and persona and gateway.is_live_configured:
        episodic = [str(item)[:_TEXT] for item in (session.memory_json or {}).get("episodic", [])[-_STEPS:]]
        summary = [{"step_index": s.step_index, "url": s.url[:_TEXT], "action": s.action_type,
                    "think_aloud": (s.think_aloud or "")[:_TEXT]} for s in steps]
        try:
            assert len(json.dumps([episodic, summary])) < INTERVIEW_INPUT_TOKENS
            result = await interview_persona(
                persona_name=persona.name, background=str(persona.narrative_json.get("background", ""))[:600],
                episodic_memory=episodic, steps_summary=summary, question=row.question, llm_gateway=gateway,
                org_id=str(job.org_id), run_id=str(row.run_id))
            # A citation must point at a recorded step. Anything else is dropped before a person reads it.
            known = {s.step_index for s in steps}
            result.cited_step_indices = [index for index in dict.fromkeys(result.cited_step_indices) if index in known]
            status, reply = "answered", result.model_dump_json()
        except Exception as exc:
            logger.warning("Interview %s was not answered (%s)", identity, type(exc).__name__)
    async with get_admin_session() as db:
        await db.execute(text("""UPDATE public.persona_interviews SET status = :status, answer_json = CAST(:reply AS jsonb)
            WHERE id = :id AND status = 'pending'"""), {"status": status, "reply": reply, "id": identity})
