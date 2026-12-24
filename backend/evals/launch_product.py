"""Trusted, text-only inference relay for launch acceptance on independent apps."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from backend.app.agent.journey import fingerprint
from backend.app.agent.runtime import AgentActionProposal
from backend.app.browser.resources import MIB, available_memory
from backend.app.config import get_settings
from backend.app.llm.gateway import AnthropicAdapter, LLMCallResult, LLMGateway
from backend.app.llm.pricing import estimate_request, usage_micros
from backend.app.security.redactor import redact_text
from backend.evals.controlled_anthropic import _read_anthropic_key
from backend.evals.hierarchy_carryover import verify_historical_hold
from backend.evals.launch_apps import APPLICATIONS, verify_sources
from backend.evals.reliability import monitor

PROJECT = Path(__file__).resolve().parents[2]
AUDIT = PROJECT / "audit/remediation"
ASSETS = AUDIT / "launch-app-assets"
CHEF = AUDIT / "CyberChef_f464d62c7c943cda9749a765932a7548ba9bfb16.zip"
MODEL = "claude-haiku-5-5"
CAP = 250_000
OUTPUT = 320
MAX_REQUESTS = 110
WINDOW = 44_000
BROKER = Path("/test-broker.sock")


class LaunchStop(RuntimeError):
    pass


class Ledger:
    def __init__(self, path, identity):
        self.path = path
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS authorized (identity TEXT PRIMARY KEY, cap INTEGER NOT NULL)")
            if not db.execute("SELECT 1 FROM authorized").fetchone():
                db.execute("INSERT INTO authorized VALUES (?, ?)", (identity, CAP))
            if db.execute("SELECT identity, cap FROM authorized").fetchall() != [(identity, CAP)]:
                raise LaunchStop("The upstream assets or spending authorization changed.")
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (id INTEGER PRIMARY KEY, trial TEXT NOT NULL,
                      started TEXT NOT NULL, reserved INTEGER NOT NULL, actual INTEGER, input_tokens INTEGER,
                      output_tokens INTEGER, latency_ms INTEGER, provider_request_id TEXT, http_status INTEGER)""")
            db.execute("CREATE TABLE IF NOT EXISTS cells (trial TEXT PRIMARY KEY, report TEXT)")
            if db.execute("SELECT 1 FROM attempts WHERE actual IS NULL OR actual > reserved").fetchone():
                raise LaunchStop("A previous launch request has unresolved or out-of-envelope usage.")

    def connect(self):
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def reserve(self, trial, estimate):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            count, exposure, open_count = db.execute("""SELECT count(*), coalesce(sum(coalesce(actual,reserved)),0),
                                                        count(*)-count(actual) FROM attempts""").fetchone()
            if open_count or count >= MAX_REQUESTS or exposure + estimate.micros > CAP:
                raise LaunchStop("The launch authorization cannot fund another request.")
            return db.execute("INSERT INTO attempts(trial,started,reserved) VALUES (?,?,?) RETURNING id",
                              (trial, datetime.now(UTC).isoformat(), estimate.micros)).fetchone()[0]

    def complete(self, attempt, *, result=None, error=None):
        identity = getattr(result, "provider_request_id", None) if result else getattr(error, "request_id", None)
        identity = identity if isinstance(identity, str) and re.fullmatch(r"req_[A-Za-z0-9_-]{8,120}", identity) else None
        http_status = 200 if result else getattr(error, "status_code", None)
        with closing(self.connect()) as db, db:
            db.execute("UPDATE attempts SET provider_request_id=?, http_status=? WHERE id=?", (identity, http_status, attempt))
            if result:
                if result.model != MODEL or result.provider != "anthropic":
                    raise LaunchStop("The provider returned an unauthorized model.")
                cost = usage_micros(MODEL, result.input_tokens, result.output_tokens, result.cache_write_tokens,
                                    result.cache_read_tokens, result.cache_write_1h_tokens)
                db.execute("UPDATE attempts SET actual=?,input_tokens=?,output_tokens=?,latency_ms=? WHERE id=?",
                           (cost, result.input_tokens, result.output_tokens, result.latency_ms, attempt))
        if result:
            return cost

    def claim(self, trial):
        with closing(self.connect()) as db, db:
            return bool(db.execute("INSERT OR IGNORE INTO cells(trial) VALUES (?)", (trial,)).rowcount)

    def finish(self, trial, report):
        with closing(self.connect()) as db, db:
            if db.execute("UPDATE cells SET report=? WHERE trial=? AND report IS NULL", (json.dumps(report), trial)).rowcount != 1:
                raise LaunchStop("Invalid terminal study checkpoint.")

    def receipts(self):
        with closing(self.connect()) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM attempts ORDER BY id")]


async def exchange(message):
    if not get_settings().isolate_target_processes or get_settings().app_env != "test" or not BROKER.is_socket():
        raise LaunchStop("This relay is restricted to the isolated launch worker.")
    async with asyncio.timeout(46):
        reader, writer = await asyncio.open_unix_connection(BROKER, limit=262_144)
        try:
            writer.write(json.dumps(message, ensure_ascii=True).encode() + b"\n")
            await writer.drain()
            answer = json.loads(await reader.readline())
            if "error" in answer:
                raise LaunchStop("The trusted launch relay stopped dispatch.")
            return answer
        finally:
            writer.close()
            await writer.wait_closed()


class LaunchAdapter:
    async def complete(self, *, model, system_prompt, user_text, image_png, response_schema, max_tokens):
        if (model != MODEL or image_png is not None or max_tokens != OUTPUT
                or response_schema != AgentActionProposal.model_json_schema()):
            raise LaunchStop("The launch worker sent an unauthorized inference shape.")
        answer = await exchange({"operation": "infer", "system": system_prompt, "prompt": user_text})
        return LLMCallResult(**answer["receipt"])


class LaunchGateway(LLMGateway):
    def __init__(self):
        super().__init__(adapter=LaunchAdapter())

    def model_for_tier(self, tier):
        return MODEL

    async def generate_structured(self, **options):
        if options.get("schema_model") is not AgentActionProposal or options.get("bucket") not in {"inference", "escalation"}:
            raise LaunchStop("Unexpected launch inference role.")
        options.update(image_png=None, max_tokens=OUTPUT)
        return await super().generate_structured(**options)


def request_fields(request):
    if set(request) != {"operation", "system", "prompt"}:
        raise LaunchStop("Invalid provider request envelope.")
    system, prompt = request["system"], request["prompt"]
    if not isinstance(system, str) or not isinstance(prompt, str) or not system.startswith("You are simulating persona "):
        raise LaunchStop("Invalid launch persona prompt.")
    location = re.match(r"^Step [1-6]/[1-6] \| URL: ([^\s]+) \|", prompt)
    parsed = urlsplit(location[1]) if location else None
    if (not parsed or parsed.scheme != "http" or parsed.netloc != "127.0.0.1:8765" or parsed.username
            or len(system) > 4000 or len(prompt) > 16_000 or any(redact_text(x) != x for x in (system, prompt))):
        raise LaunchStop("The provider observation left the authorized, redacted local scope.")
    return system, prompt


async def run(phase, ledger, prefix, stop_file=None):
    mode = "live" if ledger else "offline"
    offline_workloads = {"offline-5": 5, "offline-10": 10, "offline-20": 20}
    scoped = {"preflight": "cyberchef", "diagnose": "jspaint", "workload": "cyberchef", "offline-routing": "jspaint",
              "offline-tiddlywiki": "tiddlywiki", "offline-cyberchef": "cyberchef",
              **dict.fromkeys(offline_workloads, "todomvc")}
    cohort = [scoped[phase]] if phase in scoped else list(APPLICATIONS)
    if phase == "offline-real":
        # Keep lighter releases first so completed independent records survive a subsequent host gate.
        cohort = ["todomvc", "game2048", "tiddlywiki", "jspaint", "cyberchef"]
    scheduled_count = offline_workloads.get(phase, 20 if phase == "workload" else 1)
    active = None
    records = []
    halted = False
    host_gate_stopped = False
    lock = asyncio.Lock()
    schema = AnthropicAdapter.strict_schema(AgentActionProposal.model_json_schema())
    adapter = AnthropicAdapter(_read_anthropic_key(PROJECT / ".env"), cache_system_prompt=False,
                               timeout=25, strict_tool=True) if ledger else None
    peaks = {}
    sampler = asyncio.create_task(monitor(peaks))
    start = time.monotonic()

    async def receive(reader, writer):
        nonlocal active, halted
        try:
            async with asyncio.timeout(39), lock:
                req = json.loads(await reader.readline())
                operation = req.get("operation")
                if operation == "cohort" and set(req) == {"operation"}:
                    answer = {"applications": cohort, "workload": scheduled_count > 1, "agent_count": scheduled_count,
                              "adaptive": phase.startswith("offline-"), "live": bool(ledger),
                              "original_objective_controls": phase in {"offline-real", "offline-tiddlywiki", "offline-cyberchef"},
                              "routing_cassette": phase == "offline-routing"}
                elif operation == "finish" and set(req) == {"operation", "application", "report"} and req["application"] == active:
                    trial = f"{phase}/{active}"
                    records.append(req["report"])
                    if ledger:
                        ledger.finish(trial, req["report"])
                    active = None
                    answer = {"saved": True}
                elif halted:
                    raise LaunchStop("A previous violation stopped this launch cohort.")
                elif operation == "begin" and set(req) == {"operation", "application"} and active is None and req["application"] in cohort:
                    active = req["application"]
                    accepted = ledger.claim(f"{phase}/{active}") if ledger else True
                    if not accepted:
                        active = None
                    answer = {"accepted": accepted}
                elif operation == "infer" and active and adapter and ledger:
                    system, prompt = request_fields(req)
                    estimate = estimate_request(MODEL, system, prompt, schema, None, OUTPUT)
                    if estimate.input_tokens > WINDOW:
                        raise LaunchStop("The request exceeded the conservative launch envelope.")
                    attempt = ledger.reserve(f"{phase}/{active}", estimate)
                    try:
                        result = await adapter.complete(model=MODEL, system_prompt=system, user_text=prompt, image_png=None,
                                                        response_schema=schema, max_tokens=OUTPUT)
                    except Exception as exc:
                        ledger.complete(attempt, error=exc)
                        raise
                    actual = ledger.complete(attempt, result=result)
                    if (actual > estimate.micros or result.input_tokens > estimate.input_tokens or result.output_tokens > OUTPUT
                            or result.cache_write_tokens or result.cache_read_tokens):
                        raise LaunchStop("Provider usage breached the frozen reservation.")
                    answer = {"receipt": {**asdict(result), "text": "", "provider_request_id": None}}
                else:
                    raise LaunchStop("Unexpected trusted relay operation.")
                writer.write(json.dumps(answer).encode() + b"\n")
                await writer.drain()
        except Exception as exc:
            halted = True
            print(f"Launch dispatch stopped ({exc if isinstance(exc, LaunchStop) else type(exc).__name__}).", flush=True)
            with contextlib.suppress(OSError):
                writer.write(b'{"error":"stopped"}\n')
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    try:
        with tempfile.TemporaryDirectory(prefix="cl-launch-") as directory:
            sock = Path(directory) / "model.sock"
            async with await asyncio.start_unix_server(receive, path=sock, limit=4_194_304):
                with (AUDIT / f"{prefix}-worker.txt").open("xb") as log:
                    child = await asyncio.create_subprocess_exec("/bin/bash", str(AUDIT / "run-launch-isolated.sh"),
                                                                 str(sock), stdout=log, stderr=log)
                    try:
                        async with asyncio.timeout(2600):
                            while child.returncode is None:
                                if stop_file and stop_file.exists():
                                    host_gate_stopped = True
                                    halted = True
                                    child.terminate()
                                    break
                                await asyncio.sleep(0.5)
                            await child.wait()
                    except (TimeoutError, asyncio.CancelledError):
                        child.terminate()
                        await child.wait()
                        raise
    finally:
        sampler.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sampler
        if adapter:
            await adapter.close()
    receipts = ledger.receipts() if ledger else []
    final = {"phase": phase, "mode": mode, "records": records, "receipts_cumulative": receipts, "halted": halted,
             "worker_exit": child.returncode, "host_gate_stopped": host_gate_stopped,
             "peak_bytes": peaks, "elapsed_ms": round((time.monotonic() - start) * 1000)}
    with (AUDIT / f"{prefix}.json").open("x", encoding="utf-8") as stream:
        json.dump(final, stream, indent=2)
    return int(child.returncode != 0 or halted)


def main():
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("preflight", "cohort", "workload", "diagnose", "offline-real",
                                          "offline-5", "offline-10", "offline-20", "offline-routing", "offline-tiddlywiki",
                                          "offline-cyberchef"))
    parser.add_argument("--host-gate")
    args = parser.parse_args()
    if args.host_gate and not re.fullmatch(rf"launch-apps-{re.escape(args.phase)}-\d{{8}}T\d{{6}}Z", args.host_gate):
        raise LaunchStop("Invalid host guard identifier.")
    stop_file = AUDIT / f"{args.host_gate}.resource-stop" if args.host_gate else None
    os.umask(0o077)
    if available_memory() < 960 * MIB:
        raise LaunchStop("No serial Linux browser headroom.")
    sources = verify_sources(ASSETS, CHEF)
    approved = fingerprint(sources, list(APPLICATIONS), CAP, MODEL)
    historical = json.loads((AUDIT / "hierarchy-frozen.json").read_text(encoding="utf-8"))
    state = Path.home() / ".local/state/crowdlens"
    verify_historical_hold(state / "hierarchy-v1.sqlite3", fingerprint(historical))
    prefix = f"launch-apps-{args.phase}-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}"
    with (state / "launch-real-apps.lock").open("ab") as control:
        fcntl.flock(control, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ledger = Ledger(state / "launch-real-apps.sqlite3", approved) if args.phase in {"cohort", "workload"} else None
        print(f"Launch validation traces: {prefix}", flush=True)
        return asyncio.run(run(args.phase, ledger, prefix, stop_file))


if __name__ == "__main__":
    raise SystemExit(main())
