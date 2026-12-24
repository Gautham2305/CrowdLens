"""Trusted, manifest-bound relay for the paired application intelligence pilot."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
from contextvars import ContextVar
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from backend.app.agent.journey import fingerprint
from backend.app.agent.runtime import LegalActionChoice
from backend.app.appintel.intelligence import MASTER_SYSTEM_PROMPT, ApplicationInterpretation
from backend.app.browser.resources import MIB, available_memory
from backend.app.llm.gateway import AnthropicAdapter, LLMCallResult, LLMGateway
from backend.app.llm.pricing import estimate_request, usage_micros
from backend.app.llm.structured import StructuredOutputError, validate_output
from backend.app.security.redactor import redact_text
from backend.evals.controlled_anthropic import _read_anthropic_key
from backend.evals.hierarchy_carryover import verify_historical_hold
from backend.evals.hierarchy_checkpoint import StudyCheckpoint
from backend.evals.intelligence_validation import ARMS, PERSONAS, SECTION_GOAL, STEPS
from backend.evals.launch_apps import verify_sources
from backend.evals.launch_product import ASSETS, AUDIT, CHEF, PROJECT, exchange
from backend.evals.reliability import monitor

HAIKU, SONNET, OPUS = "claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"
CAP = 2_250_000
HOLD = 28_880
CALL_LIMIT = 27
RULES = {"master": (SONNET, 32_000, 1600), "shadow": (OPUS, 32_000, 1600),
         "routine": (HAIKU, 16_000, 450), "complex": (SONNET, 16_000, 600)}
SCORERS = ("backend/evals/intelligence_validation.py", "backend/evals/intelligence_pilot.py",
           "backend/tests/test_intelligence_pilot_product.py", "backend/tests/test_intelligence_pilot.py", "backend/app/agent/runtime.py",
           "backend/app/appintel/intelligence.py", "backend/app/llm/gateway.py", "backend/app/llm/pricing.py",
           "backend/app/llm/routing.py", "backend/app/orchestrator/runner.py", "backend/evals/launch_apps.py",
           "backend/tests/test_launch_product.py", "audit/remediation/run-launch-isolated.sh",
           "audit/remediation/inside.sh", "audit/remediation/measure-launch-apps.ps1")
MANIFEST = AUDIT / "intelligence-pilot-frozen.json"
PERSONA_SLOT = ContextVar("pilot_persona_slot", default=-1)


class PilotStop(RuntimeError):
    pass


class IntelligenceLedger:
    """One durable transaction for every admission. Reserved and ambiguous rows count in full."""

    def __init__(self, path: Path, identity: str, *, cap: int = CAP, carryover: int = HOLD):
        self.path, self.cap, self.carryover = path, cap, carryover
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS grant_identity (identity TEXT, cap INTEGER, historical_hold INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS requests (id INTEGER PRIMARY KEY, cell TEXT, slot INTEGER, role TEXT, model TEXT, "
                       "status TEXT, reserved INTEGER, input_limit INTEGER, output_limit INTEGER, actual INTEGER, "
                       "input_tokens INTEGER, output_tokens INTEGER, latency_ms INTEGER, http_status INTEGER, provider_request TEXT, "
                       "started_utc TEXT, ended_utc TEXT)")
            if not db.execute("SELECT 1 FROM grant_identity").fetchone():
                db.execute("INSERT INTO grant_identity VALUES (?,?,?)", (identity, cap, carryover))
            if db.execute("SELECT * FROM grant_identity").fetchall() != [(identity, cap, carryover)]:
                raise PilotStop("The financial ledger is bound to a different authorization.")

    @contextlib.contextmanager
    def connection(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            yield db

    rules = RULES
    call_limit = CALL_LIMIT

    def validate_slot(self, cell, slot, role):
        arm = cell.partition("/")[2]
        if cell not in {f"tiddlywiki/{name}" for name in ARMS} or role not in RULES:
            raise PilotStop("Request lies outside the sealed study.")
        if role in {"master", "shadow"}:
            if slot != -1 or arm not in ({"B"} if role == "shadow" else {"B", "C"}):
                raise PilotStop("The master role is not permitted in this cell.")
        elif slot not in range(PERSONAS) or (role == "complex" and arm != "C"):
            raise PilotStop("The persona routing slot is not permitted.")
    def validate_slot_exposure(self, db, cell, slot, role):
        slot_count, stronger = db.execute("SELECT count(*), coalesce(sum(role='complex'),0) FROM requests "
                                          "WHERE cell=? AND slot=?", (cell, slot)).fetchone()
        if slot < 0:
            if db.execute("SELECT 1 FROM requests WHERE cell=? AND role=?", (cell, role)).fetchone():
                raise PilotStop("This advice slot has already been used.")
        elif slot_count >= STEPS or (role == "complex" and stronger >= 2):
            raise PilotStop("This persona's reservation or escalation limit was reached.")

    def reserve(self, cell, slot, role, estimate):
        self.validate_slot(cell, slot, role)
        model, input_limit, output = self.rules[role]
        if not 0 < estimate.input_tokens <= input_limit or not 0 < estimate.output_tokens <= output or estimate.micros <= 0:
            raise PilotStop("The request exceeds the frozen token envelope.")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            count, used, pending = db.execute("""SELECT count(*), coalesce(sum(coalesce(actual,reserved)),0),
                      coalesce(sum(CASE WHEN status!='settled' THEN 1 ELSE 0 END),0) FROM requests""").fetchone()
            if pending or count >= self.call_limit or used + self.carryover + estimate.micros > self.cap:
                raise PilotStop("A pending attempt, exhausted budget or request limit stopped dispatch.")
            self.validate_slot_exposure(db, cell, slot, role)
            return db.execute("INSERT INTO requests(cell,slot,role,model,status,reserved,input_limit,output_limit,started_utc) "
                              "VALUES (?,?,?,?,'reserved',?,?,?,?) RETURNING id",
                              (cell, slot, role, model, estimate.micros, estimate.input_tokens, estimate.output_tokens,
                               datetime.now(UTC).isoformat())).fetchone()[0]

    def settle(self, identity, result=None, error=None):
        provider_request = getattr(result, "provider_request_id", None) or getattr(error, "request_id", None)
        provider_request = provider_request if isinstance(provider_request, str) and re.fullmatch(r"req_[\w-]{8,120}", provider_request) else None
        status_code = 200 if result else getattr(error, "status_code", None)
        problem = False
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            model, state, reserved, input_cap, output_cap = db.execute(
                "SELECT model,status,reserved,input_limit,output_limit FROM requests WHERE id=?", (identity,)).fetchone()
            if state != "reserved":
                raise PilotStop("An attempt can only be settled once.")
            if not result or result.provider != "anthropic" or result.model != model:
                db.execute("UPDATE requests SET status='ambiguous',http_status=?,provider_request=?,ended_utc=? WHERE id=?",
                           (status_code, provider_request, datetime.now(UTC).isoformat(), identity))
                problem = True
            else:
                cost = usage_micros(model, result.input_tokens, result.output_tokens, result.cache_write_tokens,
                                    result.cache_read_tokens, result.cache_write_1h_tokens)
                problem = (cost > reserved or result.input_tokens > input_cap or result.output_tokens > output_cap
                           or bool(result.cache_read_tokens or result.cache_write_tokens or result.cache_write_1h_tokens))
                db.execute("UPDATE requests SET status=?, actual=?,input_tokens=?,output_tokens=?,latency_ms=?,http_status=?,"
                           "provider_request=?,ended_utc=? WHERE id=?",
                           ("overrun" if problem else "settled", cost, result.input_tokens, result.output_tokens,
                            result.latency_ms, 200, provider_request, datetime.now(UTC).isoformat(), identity))
        if problem:
            raise PilotStop("An ambiguous response or usage outside its reservation stopped the study.")

    def rows(self):
        with self.connection() as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM requests ORDER BY id")]


class PilotGateway(LLMGateway):
    def __init__(self):
        super().__init__(adapter=self)

    def model_for_tier(self, tier):
        return HAIKU

    async def generate_structured(self, **options):
        status = await exchange({"operation": "gate-status"})
        if status["validation_halt"]:
            raise StructuredOutputError(options["schema_model"].__name__, [{"field": "<response>", "type": "study_halted"}])
        return await super().generate_structured(**options)

    async def complete(self, *, model, system_prompt, user_text, image_png, response_schema, max_tokens):
        if image_png is not None:
            raise PilotStop("The paired pilot has a text-only input agreement.")
        answer = await exchange({"operation": "infer", "slot": PERSONA_SLOT.get(), "model": model,
                                 "system": system_prompt, "user": user_text, "schema": response_schema, "output": max_tokens})
        return LLMCallResult(**answer["receipt"])


def validate_planner_reply(result: LLMCallResult, offered):
    choice = validate_output(LegalActionChoice, result.parsed, short_notes={"rationale": 250})
    if choice.choice not in offered:
        raise StructuredOutputError("LegalActionChoice", [{"field": "choice", "type": "not_offered"}])
    return choice.model_dump()


def _unwrap(quoted: str) -> str:
    match = re.fullmatch(r'<untrusted_page_content nonce="([a-f0-9]{12})">\n(.*)\n</untrusted_page_content nonce="\1">',
                         quoted, re.S)
    if not match:
        raise PilotStop("Untrusted observation was not quoted as data.")
    return match[2]


def authorize_prompt(req):
    if set(req) != {"operation", "slot", "model", "system", "user", "schema", "output"}:
        raise PilotStop("Inference envelope is invalid.")
    system, user, model = (req[field] for field in ("system", "user", "model"))
    if any(not isinstance(value, str) or redact_text(value) != value for value in (system, user, model)):
        raise PilotStop("Provider input failed data redaction.")
    if system == MASTER_SYSTEM_PROMPT and req["schema"] == ApplicationInterpretation.model_json_schema() and model == SONNET:
        payload = json.loads(_unwrap(user))
        if set(payload) != {"states", "objectives"} or not 1 <= len(payload["states"]) <= 8 or len(payload["objectives"]) > 12:
            raise PilotStop("Incorrect application observation shape.")
        return "master", payload
    match = re.match(r"^Step ([1-4])/4 \| URL: http://127\.0\.0\.1:8765/index\.html \| ", user)
    if not match or model not in {HAIKU, SONNET}:
        raise PilotStop("The planner left the authorized origin or model envelope.")
    payload = json.loads(_unwrap(user[match.end():]) if user[match.end():].startswith("<untrusted") else user[match.end():])
    actions = payload.get("actions")
    if not isinstance(actions, dict) or not 2 <= len(actions) <= 30:
        raise PilotStop("The planner has no bounded catalog.")
    expected = LegalActionChoice.model_json_schema()
    expected["properties"]["choice"]["enum"] = list(actions)
    if req["schema"] != expected or any(not re.fullmatch(r"open_\d{1,3}|ev-[0-9a-f]{24}|finish|stop|back|scroll|tab|previous_focus", a)
                                         for a in actions):
        raise PilotStop("The provider schema does not match the observed catalog.")
    if set(payload) not in ({"actions", "page", "own_actions"}, {"actions", "page", "own_actions", "objective", "persona"}):
        raise PilotStop("Unexpected planner context fields.")
    return ("routine" if model == HAIKU else "complex"), payload


def fake_reply(role, payload, model):
    if role in {"master", "shadow"}:
        out = {"category": "knowledge management", "purpose": "Create, organize and configure a local wiki.",
               "audience": [], "risks": [], "unknowns": [], "source_states": [payload["states"][0]["id"]],
               "ranked_objective_ids": []}
    else:
        reached = "control panel" in payload.get("page", "").lower() and payload.get("own_actions")
        eligible = [action for action, label in payload["actions"].items()
                    if action.startswith("open_") and re.search(r"control\s*panel", label, re.I)]
        choice = "finish" if reached else (eligible[0] if eligible else "scroll")
        out = {"choice": choice, "rationale": "Scripted offline evidence-path decision."}
    return LLMCallResult("", out, model, "anthropic", 128, 0, 0, 64, 0, 0, stop_reason="end_turn")


def hashes():
    return {path: hashlib.sha256((PROJECT / path).read_bytes()).hexdigest() for path in SCORERS}


def verify_eligible(controls):
    if set(controls) != {"mouse", "touch"}:
        return False
    checks = [controls[profile] for profile in ("mouse", "touch")]
    return (all(row.get("positive") and row.get("baseline_negative") and row.get("wrong_action_negative") for row in checks)
            and len({(row.get("destination_url"), row.get("selector")) for row in checks}) == 1)


async def execute(phase, tag, guard, state):
    live = phase == "intel-live"
    eligibility = phase == "intel-eligibility"
    recovery = phase == "intel-recovery"
    charter = None if eligibility else json.loads(MANIFEST.read_text(encoding="utf8"))
    if charter and ((not recovery and charter.get("source_hashes") != hashes())
                    or charter.get("source") != verify_sources(ASSETS, CHEF)["tiddlywiki"]
                    or not verify_eligible(charter.get("controls", {}))):
        raise PilotStop("The sealed controls or scorer fingerprint changed.")
    trials = ("tiddlywiki/B",) if recovery else tuple(f"tiddlywiki/{arm}" for arm in ARMS)
    if live:
        proof = json.loads((AUDIT / "intelligence-pilot-offline-proof.json").read_text(encoding="utf8"))
        if (proof.get("seal") != fingerprint(charter) or not proof.get("eligible_to_dispatch")
                or not all(cell["report"]["verified_completion_count"] == PERSONAS for cell in proof["cells"]) or
                len(proof.get("cells", [])) != len(ARMS)):
            raise PilotStop("A complete unpaid rehearsal is required for this exact seal.")
    with tempfile.TemporaryDirectory(prefix="cl-launch-") as directory:
        root = Path(directory)
        journal = state / "intelligence-paired-2026-12-06.sqlite3" if live else root / "offline.sqlite3"
        if live and journal.exists():
            raise PilotStop("A paid journal already exists. Automatic replay is prohibited.")
        ledger = IntelligenceLedger(journal, fingerprint(charter))
        if live:
            checkpoint_path = state / "intelligence-paired-2026-12-06-cells.sqlite3"
        else:
            checkpoint_path = root / "cells.sqlite3"
        checkpoint = StudyCheckpoint(checkpoint_path, fingerprint(charter), trials)
        adapter = (AnthropicAdapter(_read_anthropic_key(PROJECT / ".env"), cache_system_prompt=False,
                                   strict_tool=True, timeout=24) if live else None)
        peaks = {}
        monitor_task = asyncio.create_task(monitor(peaks))
        current = None
        observations = {}
        halted = False
        validation_halt = False
        host_stop = False
        shadows = []
        contract_diagnostics = []
        gate = asyncio.Lock()

        async def request(role, req, payload):
            model, _, output_cap = RULES[role]
            if guard.exists() or available_memory() < 960 * MIB:
                raise PilotStop("Live environment resource floor was reached.")
            output = req["output"]
            if not isinstance(output, int) or isinstance(output, bool) or not 0 < output <= output_cap:
                raise PilotStop("Unapproved output token limit.")
            transformed = AnthropicAdapter.strict_schema(req["schema"])
            estimate = estimate_request(model, req["system"], req["user"], transformed, None, output)
            number = ledger.reserve(current, req["slot"], role, estimate)
            try:
                result = (await adapter.complete(model=model, system_prompt=req["system"], user_text=req["user"],
                                                  image_png=None, response_schema=req["schema"], max_tokens=output)
                          if adapter else fake_reply(role, payload, model))
                if recovery and role == "routine" and req["slot"] == 1:
                    result.parsed = {"choice": 27}
            except BaseException as error:
                ledger.settle(number, error=error)
                raise
            ledger.settle(number, result)
            return number, result

        async def handle(reader, writer):
            nonlocal current, observations, halted, validation_halt
            try:
                async with gate, asyncio.timeout(37):
                    req = json.loads(await reader.readline())
                    op = req.get("operation")
                    if op == "cohort":
                        response = {"eligibility": eligibility, "charter": charter, "schedule": trials}
                    elif op == "gate-status" and current and not eligibility:
                        response = {"validation_halt": validation_halt}
                    elif op == "eligibility" and eligibility:
                        observations = req["controls"]
                        response = {"saved": True}
                    elif op == "finish" and current and req.get("trial") == current:
                        report = req["report"]
                        checkpoint.finish(current, report)
                        if not report.get("technical_pass") or (live and current.endswith("/B")
                                                                and not report["verified_completion_count"]):
                            halted = True
                        current = None
                        response = {"saved": True, "halted": halted}
                    elif halted or eligibility or guard.exists():
                        raise PilotStop("The study was stopped or is limited to eligibility checks.")
                    elif op == "begin" and current is None and checkpoint.claim(req["trial"]):
                        current = req["trial"]
                        response = {"accepted": True}
                    elif op == "infer" and current and checkpoint.permits_request(current):
                        role, payload = authorize_prompt(req)
                        attempt, reply = await request(role, req, payload)
                        if role == "master":
                            checked = ApplicationInterpretation.model_validate(reply.parsed, strict=True)
                            if (not set(checked.source_states) <= {item["id"] for item in payload["states"]}
                                    or not set(checked.ranked_objective_ids) <= {item["id"] for item in payload["objectives"]}
                                    or len(set(checked.ranked_objective_ids)) != len(checked.ranked_objective_ids)):
                                raise PilotStop("The master interpretation cited identities outside its observation.")
                        else:
                            try:
                                reply.parsed = validate_planner_reply(reply, payload["actions"])
                            except StructuredOutputError as exc:
                                # Usage is settled already. Forward an explicit no-action schema failure to the worker,
                                # letting it preserve completed personas while this relay rejects all further spending.
                                halted = validation_halt = True
                                contract_diagnostics.append({"attempt": attempt, "trial": current, "slot": req["slot"],
                                                             "issues": exc.issues, "stop_reason": reply.stop_reason})
                                reply.parsed = None
                        if role == "master" and current.endswith("/B") and not recovery:
                            # This shadow can neither choose objectives nor change the returned Sonnet interpretation.
                            _, shadow = await request("shadow", req, payload)
                            shadows.append({"trial": current, "interpretation": shadow.parsed, "stop_reason": shadow.stop_reason})
                        response = {"receipt": {**asdict(reply), "text": ""}}
                    else:
                        raise PilotStop("Unexpected relay operation.")
                    writer.write(json.dumps(response).encode() + b"\n")
                    await writer.drain()
            except Exception as exc:
                halted = True
                print(f"Intelligence relay stopped: {str(exc) if isinstance(exc, PilotStop) else type(exc).__name__}", flush=True)
                with contextlib.suppress(OSError):
                    writer.write(b'{"error":"stopped"}\n')
                    await writer.drain()
            finally:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

        start = time.monotonic()
        try:
            sock = root / "model.sock"
            async with await asyncio.start_unix_server(handle, path=sock, limit=4_194_304):
                with (AUDIT / f"{tag}-worker.txt").open("xb") as output:
                    proc = await asyncio.create_subprocess_exec("/bin/bash", str(AUDIT / "run-launch-isolated.sh"),
                                                                 str(sock), "intelligence", stdout=output, stderr=output)
                    while proc.returncode is None:
                        if guard.exists() or time.monotonic() - start > 1300:
                            host_stop = True
                            halted = True
                            proc.terminate()
                            break
                        await asyncio.sleep(0.5)
                    await proc.wait()
        finally:
            monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await monitor_task
            if adapter:
                await adapter.close()
        rows = ledger.rows()
        snapshot = checkpoint.snapshot()
        recovered = bool(recovery and proc.returncode == 0 and len(contract_diagnostics) == 1
                         and all(row["status"] == "settled" for row in rows) and snapshot[0]["state"] == "completed"
                         and snapshot[0]["report"]["verified_completion_count"] == 1
                         and len(snapshot[0]["report"]["customer_report"]["sessions"]) == PERSONAS
                         and snapshot[0]["report"]["customer_report"]["manifest_verified"])
        summary = {"phase": phase, "seal": fingerprint(charter), "eligible_controls": observations, "cells": snapshot,
                   "eligible_to_dispatch": not live and not eligibility and not recovery and proc.returncode == 0 and not halted
                   and len(snapshot) == 3 and all(c["state"] == "completed" and c["report"]["technical_pass"]
                                                  and c["report"]["verified_completion_count"] == PERSONAS for c in snapshot),
                   "receipts": rows, "historical_hold_micros": HOLD, "host_gate_stopped": host_stop, "halted": halted,
                   "peak_bytes": peaks, "shadow_interpretations": shadows, "elapsed_ms": round((time.monotonic()-start)*1000),
                   "worker_exit": proc.returncode, "contract_diagnostics": contract_diagnostics, "recovery_verified": recovered}
        with (AUDIT / f"{tag}.json").open("x", encoding="utf8") as stream:
            json.dump(summary, stream, indent=2)
        return int(not recovered if recovery else proc.returncode != 0 or halted)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("intel-eligibility", "intel-offline", "intel-live", "intel-recovery", "seal"))
    parser.add_argument("--host-gate")
    parser.add_argument("--eligibility-proof", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    sources = verify_sources(ASSETS, CHEF)
    state = Path.home() / ".local/state/crowdlens"
    historical = json.loads((AUDIT / "hierarchy-frozen.json").read_text(encoding="utf8"))
    verify_historical_hold(state / "hierarchy-v1.sqlite3", fingerprint(historical))
    if args.phase == "seal":
        proof = json.loads(args.eligibility_proof.read_text(encoding="utf8"))
        if proof.get("worker_exit") != 0 or not verify_eligible(proof["eligible_controls"]):
            raise PilotStop("The matched-app controls have not passed.")
        manifest = {"cap_micros": CAP, "hold_micros": HOLD, "source": sources["tiddlywiki"], "source_hashes": hashes(),
                    "controls": proof["eligible_controls"], "arms": ARMS, "goal": SECTION_GOAL, "personas": PERSONAS,
                    "planner_turns": STEPS, "max_calls": CALL_LIMIT, "model_slots": RULES,
                    "stage_gate": "stop on preflight, security, spending or technical failure, or no verified B journey"}
        with MANIFEST.open("x", encoding="utf8") as output:
            json.dump(manifest, output, indent=2)
        return 0
    if not args.host_gate or not re.fullmatch(rf"launch-apps-{args.phase}-\d{{8}}T\d{{6}}Z", args.host_gate):
        raise PilotStop("The monitored Windows launcher is required.")
    if available_memory() < 960 * MIB:
        raise PilotStop("WSL does not have sufficient browser headroom.")
    with (state / "intelligence-paired-2026-12-06.lock").open("ab") as control:
        fcntl.flock(control, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return asyncio.run(execute(args.phase, args.host_gate, AUDIT / f"{args.host_gate}.resource-stop", state))


if __name__ == "__main__":
    raise SystemExit(main())
