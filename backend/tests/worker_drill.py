"""A worker in its own process, so that a test can kill it the way a host does. It uses scripted model answers only.

python -m backend.tests.worker_drill <log file> <seat to die in, or 0>
"""
import asyncio
import json
import os
import signal
import sys
import tempfile
from pathlib import Path

from backend.app import main
from backend.app.appintel.intelligence import PRODUCTION_MASTER_PROMPT
from backend.app.browser.pool import get_browser_pool
from backend.app.config import get_settings
from backend.app.llm.gateway import CassetteAdapter, LLMGateway
from backend.app.orchestrator import customer_jobs, interviews, runner
from backend.app.orchestrator.queue import DurableJobQueue
from backend.evals.intelligence_pilot import _unwrap

INTERVIEWER = "You are explaining a recorded synthetic user session."
PAGES = {
    "/saas": "<h1>Parcel desk</h1><a href='/guide'>Collection guide</a>",
    "/guide": "<h1>Collection guide</h1><p>Parcel collection opens at 08:35.</p>",
}


def answers(log: Path, die_in: int):
    def cassette(model, system_prompt, user_text, image_png):
        if system_prompt == PRODUCTION_MASTER_PROMPT:
            intake = json.loads(_unwrap(user_text))
            goal = next(item for item in intake["objectives"] if item["label"] == "Collection guide")
            return {"category": "parcel desk", "purpose": "Share parcel collection information", "audience": [], "risks": [], "unknowns": [],
                    "source_states": [goal["source_state"]], "ranked_objective_ids": [goal["id"]], "claims": [],
                    "persona_assignments": [{"slot": slot, "objective_id": goal["id"], "complexity": "simple", "role": f"Parcel visitor {slot}",
                                             "motivation": "Read the guide before visiting."} for slot in range(1, len(intake["persona_slots"]) + 1)]}
        if system_prompt.startswith(INTERVIEWER):
            return {"answer": "I opened the collection guide first.", "cited_step_indices": [1, 99]}
        data = json.loads(_unwrap(user_text.split(" | ", 2)[2]))
        seat = int(data["persona"]["role"].rsplit(" ", 1)[1])
        with log.open("a") as out:
            out.write(f"{os.getpid()} {seat}\n")
        if seat == die_in:
            os.kill(os.getpid(), signal.SIGKILL)
        actions = data["actions"]
        choice = ("activate_focus" if "activate_focus" in actions else "tab" if "tab" in actions else
                  next(key for key, label in actions.items() if label == "Collection guide"))
        return {"choice": choice, "rationale": "Scripted decision from the observed catalog."}
    return cassette


async def drill(log: Path, die_in: int, *, customers: bool = False) -> None:
    settings = get_settings()
    if settings.app_env != "test" or settings.anthropic_api_key:
        raise SystemExit("The drill runs only against a test database and without a provider key.")
    type(settings).unified_intelligence = property(lambda _: True)
    gateway = LLMGateway(adapter=CassetteAdapter(Path(tempfile.mkdtemp()), handler=answers(log, die_in)))
    execute = runner.execute_full_run

    async def offline(run_id, *, org_id, coordination_mode):
        return await execute(run_id, org_id=org_id, coordination_mode=coordination_mode, llm_gateway_override=gateway,
                             do_cross_browser=False, do_lighthouse=False)

    main.execute_full_run = offline
    worker = DurableJobQueue(worker_id=f"drill-{os.getpid()}", lease_seconds=20)
    worker.register_handler("execute_run", main._handle_execute_run)
    if customers:
        interviews.LLMGateway = lambda: gateway
        for name, handler in customer_jobs.HANDLERS.items():
            worker.register_handler(name, handler)
    worker.start_background()
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    try:
        await worker.supervise(stop, log.with_suffix(".alive"))
    finally:
        await worker.stop_background(drain_seconds=5)
        await get_browser_pool().shutdown()


if __name__ == "__main__":
    asyncio.run(drill(Path(sys.argv[1]), int(sys.argv[2])))
