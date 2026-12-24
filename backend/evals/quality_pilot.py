"""Seal and execute the next bounded quality experiment through the existing funded worker."""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import sqlite3
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

from PIL import Image

from backend.app.agent.journey import fingerprint
from backend.app.agent.runtime import ASSISTANCE_PROMPT, QUALITY_PERSONA_PROMPT, LegalActionChoice, ObservationHints
from backend.app.appintel.intelligence import QUALITY_MASTER_PROMPT, QualityInterpretation
from backend.app.browser.resources import MIB, available_memory
from backend.app.llm.gateway import AnthropicAdapter, LLMGateway
from backend.app.llm.pricing import estimate_request
from backend.app.security.redactor import redact_text
from backend.evals.controlled_anthropic import _read_anthropic_key
from backend.evals.hierarchy_carryover import verify_historical_hold
from backend.evals.hierarchy_checkpoint import StudyCheckpoint
from backend.evals.intelligence_pilot import (
    CAP,
    HAIKU,
    HOLD,
    OPUS,
    PERSONA_SLOT,
    SCORERS,
    SONNET,
    IntelligenceLedger,
    PilotGateway,
    PilotStop,
    _unwrap,
    fake_reply,
)
from backend.evals.launch_apps import verify_sources
from backend.evals.launch_product import ASSETS, AUDIT, CHEF, PROJECT, exchange
from backend.evals.quality_cases import CASES, GOALS
from backend.evals.reliability import monitor

PLAN = {"master": (OPUS, 32_000, 2000), "planner": (SONNET, 16_500, 700), "assist": (HAIKU, 12_000, 192)}
SCHEDULE = tuple(f"{case}/quality" for case in CASES)
LIMIT = 22
WORST_CASE = 1_769_984
EXPECTED_CARRYOVER = 73_594
SEAL = AUDIT / "quality-pilot-frozen.json"
PROOF = AUDIT / "quality-pilot-offline-proof.json"
RUBRIC = PROJECT / "audit/CROWDLENS_QUALITY_FIRST_RUBRIC_2026-12-06.md"
TRUSTED = (*SCORERS, "backend/evals/quality_cases.py", "backend/evals/quality_pilot.py",
           "backend/tests/test_quality_pilot_product.py", "backend/tests/test_quality_pilot.py",
           "backend/app/evidence/store.py", "backend/app/perception/serializer.py", "backend/app/appintel/explorer.py",
           "backend/app/personas/generator.py", "backend/app/llm/structured.py", "audit/remediation/run-launch-apps.sh")


class QualityLedger(IntelligenceLedger):
    rules = PLAN
    call_limit = LIMIT

    def validate_slot(self, cell, slot, role):
        if (cell not in SCHEDULE or role not in PLAN or type(slot) is not int
                or (slot != -1 if role == "master" else slot not in (0, 1))):
            raise PilotStop("Unsealed model role or persona slot.")

    def validate_slot_exposure(self, db, cell, slot, role):
        used = db.execute("SELECT count(*) FROM requests WHERE cell=? AND slot=? AND role=?", (cell, slot, role)).fetchone()[0]
        if used >= (4 if role == "planner" else 1):
            raise PilotStop("This role has no remaining request slots.")


class QualityGateway(PilotGateway):
    async def generate_structured(self, **options):
        return await LLMGateway.generate_structured(self, **options)

    async def complete(self, *, model, system_prompt, user_text, image_png, response_schema, max_tokens):
        from backend.app.llm.gateway import LLMCallResult

        reply = await exchange({"operation": "infer", "slot": PERSONA_SLOT.get(), "model": model, "system": system_prompt,
                                "user": user_text, "schema": response_schema, "output": max_tokens,
                                "image": base64.b64encode(image_png).decode("ascii") if image_png else None})
        return LLMCallResult(**reply["receipt"])


def verified_prior_exposure(state):
    historical = json.loads((AUDIT / "hierarchy-frozen.json").read_text(encoding="utf8"))
    verify_historical_hold(state / "hierarchy-v1.sqlite3", fingerprint(historical))
    earlier = state / "intelligence-paired-2026-12-06.sqlite3"
    with contextlib.closing(sqlite3.connect(earlier.as_uri() + "?mode=ro", uri=True)) as db:
        count, actual, pending = db.execute("SELECT count(*),sum(actual),sum(status!='settled') FROM requests").fetchone()
    if count != 17 or pending or actual + HOLD != EXPECTED_CARRYOVER:
        raise PilotStop("The original paid journal is not reconciled to the retained exposure.")
    return actual + HOLD


def fingerprints():
    return {name: hashlib.sha256((PROJECT / name).read_bytes()).hexdigest() for name in TRUSTED} | {
        str(RUBRIC.relative_to(PROJECT)): hashlib.sha256(RUBRIC.read_bytes()).hexdigest(),
    }


def validate_image(encoded):
    if encoded is None:
        return None
    if not isinstance(encoded, str) or len(encoded) > 120_000:
        raise PilotStop("Image is outside the layout map envelope.")
    image = base64.b64decode(encoded, validate=True)
    with Image.open(io.BytesIO(image)) as opened:
        if opened.format != "PNG" or opened.mode != "RGB" or opened.width > 480 or opened.height > 360 or opened.info:
            raise PilotStop("Image is outside the generated layout contract.")
        opened.verify()
    return image


def authorize(req):
    if set(req) != {"operation", "slot", "model", "system", "user", "schema", "output", "image"}:
        raise PilotStop("Unexpected inference envelope.")
    sys, user = req["system"], req["user"]
    if any(not isinstance(x, str) or redact_text(x) != x for x in (sys, user)):
        raise PilotStop("A prompt failed redaction.")
    if sys == QUALITY_MASTER_PROMPT and req["schema"] == QualityInterpretation.model_json_schema():
        role, payload = "master", json.loads(_unwrap(user))
        if not 1 <= len(payload.get("states", [])) <= 8 or len(payload.get("objectives", [])) > 12:
            raise PilotStop("Ungrounded master input.")
    elif sys == ASSISTANCE_PROMPT and req["schema"] == ObservationHints.model_json_schema() and req["image"] is None:
        role, payload = "assist", json.loads(_unwrap(user))
        if set(payload) != {"actions", "objective"} or not 8 <= len(payload["actions"]) <= 25:
            raise PilotStop("Unbounded helper task.")
    elif sys == QUALITY_PERSONA_PROMPT:
        prefix = re.match(r"^Step ([1-4])/4 \| URL: http://127\.0\.0\.1:8765/index\.html \| ", user)
        if not prefix:
            raise PilotStop("The planner observation escaped the approved local origin.")
        role, payload = "planner", json.loads(_unwrap(user[prefix.end():]))
        actions = payload["actions"]
        schema = LegalActionChoice.model_json_schema()
        schema["properties"]["choice"]["enum"] = list(actions)
        if (req["schema"] != schema or not 2 <= len(actions) <= 25 or
                not all(re.fullmatch(r"open_\d{1,3}|ev-[0-9a-f]{24}|finish|stop|back|scroll|tab|previous_focus", key) for key in actions)):
            raise PilotStop("The planner contract escaped the observed catalog.")
        payload["pilot_turn"] = int(prefix[1])
    else:
        raise PilotStop("Unapproved model role or structured schema.")
    model, _, output = PLAN[role]
    if req["model"] != model or type(req["output"]) is not int or not 1 <= req["output"] <= output:
        raise PilotStop("The request exceeded its approved model or output limit.")
    return role, payload, validate_image(req["image"])


def simulated(case, role, payload):
    reply = fake_reply("master" if role == "master" else "routine", payload, PLAN[role][0])
    if role == "master":
        reply.parsed["claims"] = []
        reply.parsed["purpose"] = f"Offline response for {case}."
    elif role == "assist":
        reply.parsed = {"relevant_action_ids": list(payload["actions"])[:2]}
    else:
        label = "control panel" if case == "tiddlywiki" else "completed"
        choices = [identity for identity, value in payload["actions"].items() if value.strip().casefold() == label]
        reply.parsed = {"choice": choices[0] if payload["pilot_turn"] == 1 and choices else "finish", "rationale": "Offline test decision."}
    return reply


async def execute(phase, tag, guard, state, carryover):
    eligibility, live = phase == "quality-eligibility", phase == "quality-live"
    seal = None if eligibility else json.loads(SEAL.read_text(encoding="utf8"))
    if seal and (seal["fingerprints"] != fingerprints() or seal["carryover"] != carryover or
                 seal["assets"] != {name: verify_sources(ASSETS, CHEF)[name] for name in CASES}):
        raise PilotStop("Frozen execution inputs changed.")
    identity = fingerprint(seal)
    if live:
        proof = json.loads(PROOF.read_text(encoding="utf8"))
        if not proof.get("live_gate") or proof.get("seal") != identity or proof.get("phase") != "quality-offline":
            raise PilotStop("The exact sealed workload has not passed the unpaid rehearsal.")
    with tempfile.TemporaryDirectory(prefix="cl-launch-") as directory:
        root = Path(directory)
        journals = state if live else root
        ledger_path = journals / "quality-first-2026-12-06.sqlite3"
        if live and ledger_path.exists():
            raise PilotStop("The live continuation already has a journal. No automatic replay is allowed.")
        ledger = QualityLedger(ledger_path, identity, carryover=carryover)
        checkpoint = StudyCheckpoint(journals / "quality-first-2026-12-06-cells.sqlite3", identity, SCHEDULE)
        adapter = AnthropicAdapter(_read_anthropic_key(PROJECT / ".env"), cache_system_prompt=False, strict_tool=True, timeout=30) if live else None
        active, halted, host_stop = None, False, False
        controls, peaks, sent = {}, {}, []
        sampler = asyncio.create_task(monitor(peaks))
        lock = asyncio.Lock()
        started = time.monotonic()

        async def receive(reader, writer):
            nonlocal active, halted, controls
            try:
                async with lock, asyncio.timeout(40):
                    req = json.loads(await reader.readline())
                    op = req.get("operation")
                    if op == "cohort":
                        answer = {"eligibility": eligibility, "seal": seal, "schedule": SCHEDULE}
                    elif op == "eligibility" and eligibility:
                        controls = req["controls"]
                        answer = {"saved": True}
                    elif op == "finish" and req.get("trial") == active and active:
                        report = req["report"]
                        checkpoint.finish(active, report)
                        halted = halted or not report["technical_pass"]
                        active = None
                        answer = {"saved": True, "halted": halted}
                    elif halted or eligibility or guard.exists():
                        raise PilotStop("A trial, resource or security gate stopped dispatch.")
                    elif op == "begin" and active is None and checkpoint.claim(req["trial"]):
                        active = req["trial"]
                        answer = {"accepted": True}
                    elif op == "infer" and active and checkpoint.permits_request(active):
                        role, payload, image = authorize(req)
                        if available_memory() < 960 * MIB:
                            raise PilotStop("The worker no longer has sufficient memory.")
                        schema = AnthropicAdapter.strict_schema(req["schema"])
                        estimate = estimate_request(req["model"], req["system"], req["user"], schema, image, req["output"])
                        attempt = ledger.reserve(active, req["slot"], role, estimate)
                        sent.append({"attempt": attempt, "image": image is not None, "reservation_micros": estimate.micros})
                        try:
                            result = (await adapter.complete(model=req["model"], system_prompt=req["system"], user_text=req["user"], image_png=image,
                                                             response_schema=req["schema"], max_tokens=req["output"])
                                      if adapter else simulated(active.partition("/")[0], role, payload))
                        except BaseException as exc:
                            ledger.settle(attempt, error=exc)
                            raise
                        ledger.settle(attempt, result)
                        answer = {"receipt": {**asdict(result), "text": ""}}
                    else:
                        raise PilotStop("Unexpected operation or inactive trial.")
                    writer.write(json.dumps(answer).encode() + b"\n")
                    await writer.drain()
            except Exception as exc:
                halted = True
                print(f"Quality gate stopped ({str(exc) if isinstance(exc, PilotStop) else type(exc).__name__}).", flush=True)
                with contextlib.suppress(OSError):
                    writer.write(b'{"error":"stopped"}\n')
                    await writer.drain()
            finally:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

        try:
            sock = root / "model.sock"
            async with await asyncio.start_unix_server(receive, path=sock, limit=8_388_608):
                with (AUDIT / f"{tag}-worker.txt").open("xb") as log:
                    worker = await asyncio.create_subprocess_exec("/bin/bash", str(AUDIT / "run-launch-isolated.sh"),
                                                                   str(sock), "quality", stdout=log, stderr=log)
                    while worker.returncode is None:
                        if guard.exists() or time.monotonic() - started > 1200:
                            host_stop = halted = True
                            worker.terminate()
                            break
                        await asyncio.sleep(0.5)
                    await worker.wait()
        finally:
            sampler.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sampler
            if adapter:
                await adapter.close()
        cells, costs = checkpoint.snapshot(), ledger.rows()
        output = {"seal": identity, "phase": phase, "controls": controls, "cells": cells, "receipts": costs, "sent": sent,
                  "halted": halted, "host_gate_stopped": host_stop, "prior_exposure_micros": carryover,
                  "live_gate": phase == "quality-offline" and worker.returncode == 0 and not halted
                  and all(cell["state"] == "completed" and cell["report"]["verified_completion_count"] == 2 for cell in cells),
                  "peak_bytes": peaks, "elapsed_ms": round(1000 * (time.monotonic() - started)), "worker_exit": worker.returncode}
        with (AUDIT / f"{tag}.json").open("x", encoding="utf8") as stream:
            json.dump(output, stream, indent=2)
        return int(worker.returncode != 0 or halted)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("quality-eligibility", "quality-offline", "quality-live", "seal"))
    parser.add_argument("--host-gate")
    parser.add_argument("--eligibility-proof", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    sources = verify_sources(ASSETS, CHEF)
    state = Path.home() / ".local/state/crowdlens"
    carryover = verified_prior_exposure(state)
    if carryover + WORST_CASE > CAP:
        raise PilotStop("The entire frozen workload no longer fits the existing ceiling.")
    if args.phase == "seal":
        proof = json.loads(args.eligibility_proof.read_text(encoding="utf8"))
        controls = proof["controls"]
        if (proof.get("phase") != "quality-eligibility" or proof["worker_exit"] or set(controls) != set(CASES)
                or not all(all(record.get(name) for name in ("positive", "baseline_negative", "wrong_action_negative"))
                           for case in controls.values() for record in case["checks"].values())):
            raise PilotStop("Independent application controls have not passed.")
        data = {"assets": {name: sources[name] for name in CASES}, "fingerprints": fingerprints(), "controls": controls,
                "schedule": SCHEDULE, "goals": GOALS, "carryover": carryover, "ceiling": CAP, "worst": WORST_CASE, "roles": PLAN}
        with SEAL.open("x", encoding="utf8") as output:
            json.dump(data, output, indent=2)
        return 0
    if (not args.host_gate or not re.fullmatch(rf"launch-apps-{args.phase}-\d{{8}}T\d{{6}}Z", args.host_gate)
            or available_memory() < 960 * MIB):
        raise PilotStop("The monitored Windows launcher and guest headroom are required.")
    with (state / "intelligence-paired-2026-12-06.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return asyncio.run(execute(args.phase, args.host_gate, AUDIT / f"{args.host_gate}.resource-stop", state, carryover))


if __name__ == "__main__":
    raise SystemExit(main())
