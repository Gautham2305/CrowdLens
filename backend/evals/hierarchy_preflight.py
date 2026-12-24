"""Run the frozen v2 three-arm offline preflight or a separately approved live study."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from backend.app.agent.journey import fingerprint
from backend.app.llm.gateway import AnthropicAdapter
from backend.evals.controlled_anthropic import _read_anthropic_key
from backend.evals.hierarchy_bridge import CAP, REQUEST_LIMIT, PilotLedger, RelayError, run_worker
from backend.evals.hierarchy_cases import ARMS, PERSONAS
from backend.evals.hierarchy_checkpoint import StudyCheckpoint
from backend.evals.hierarchy_study import AUDIT, FILES, PROJECT, budget_bounds, evaluate, validate_rendered_truth
from backend.evals.hierarchy_v2_cases import CASES_V2
from backend.evals.reliability import monitor

V2_FILES = (
    "backend/evals/HIERARCHY_V2_RUBRIC.md", "backend/evals/hierarchy_v2_cases.py",
    "backend/evals/hierarchy_checkpoint.py", "backend/evals/hierarchy_preflight.py",
    "backend/app/perception/serializer.py", "audit/remediation/run-hierarchy-v2.sh",
)


def schedule(cases):
    return tuple(f"{case.id}/{ARMS[(CASES_V2.index(case) + shift) % len(ARMS)]}" for case in cases for shift in range(len(ARMS)))


def freeze(kind):
    cases = CASES_V2 if kind == "study" else CASES_V2[:1]
    validate_rendered_truth(cases)
    return {
        "version": "hierarchy-v2", "kind": kind, "cases": [case.id for case in cases], "arms": list(ARMS),
        "personas": list(PERSONAS), "schedule": list(schedule(cases)), "proposed_cap_micros": CAP,
        "request_limit": REQUEST_LIMIT, "bounds": budget_bounds(cases),
        "sha256": {file: hashlib.sha256((PROJECT / file).read_bytes()).hexdigest() for file in (*FILES, *V2_FILES)},
    }


def study_checks(report, cases):
    records = {f"{row['case']}/{row['arm']}": row for row in report["records"]}
    if set(records) != set(schedule(cases)) or any(row["run_status"] != "completed" or not row["isolation_verified"]
                                                  for row in records.values()):
        return False
    for case in cases:
        cells = [records[f"{case.id}/{arm}"] for arm in ARMS]
        waves = [row["first_wave_request_digests"] for row in cells]
        if not waves[0] or not all(wave == waves[0] for wave in waves[1:]):
            return False
        for row in cells:
            if {journey["persona"] for journey in row["journeys"] if journey["verified"]} != set(PERSONAS):
                return False
            coverage = row["coordination"]
            tasks = coverage["tasks"]
            if row["arm"] == "legacy":
                if tasks:
                    return False
                continue
            completed = {task["state_id"] for task in tasks if task["status"] == "completed" and task["evidence"]}
            if len(tasks) != 2 or len(completed) != 2 or completed & set(coverage["first_wave"]["navigation"]):
                return False
            if any(ref not in coverage["evidence"] for task in tasks for ref in task["evidence"]):
                return False
    scored = report["scores"]
    return all(scored[arm]["confirmed"] == scored[arm]["expected"] and not scored[arm]["unsupported"]
               for arm in ("deterministic", "sonnet"))


def validate_live_prerequisites(grant, identity, label, prior_ledger):
    if set(grant) != {"manifest_identity", "maximum_micros", "offline_proof", "authorization_reference"} or (
        grant["manifest_identity"] != identity or grant["maximum_micros"] != CAP
    ) or not isinstance(grant["authorization_reference"], str) or not grant["authorization_reference"].strip():
        raise RelayError("The live grant does not match the sealed cohort or spending ceiling.")
    proof_name = grant["offline_proof"]
    if not isinstance(proof_name, str) or not re.fullmatch(
        rf"hierarchy-v2-study-{re.escape(label)}-\d{{8}}T\d{{12}}Z\.json", proof_name
    ):
        raise RelayError("The local offline proof filename is invalid.")
    proof = json.loads((AUDIT / proof_name).read_text(encoding="utf-8"))
    if (proof.get("manifest_identity") != identity or proof.get("paid_requests") != 0 or not proof.get("passed")
            or proof.get("mode") != "v2-offline" or not study_checks(proof, CASES_V2)):
        raise RelayError("The frozen three-arm offline proof is incomplete.")
    with closing(sqlite3.connect(prior_ledger.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT trial, model, reserved FROM attempts WHERE id=17").fetchone() != (
            "loam/sonnet", "claude-sonnet-5-5", 28_880
        ):
            raise RelayError("The historical Sonnet reservation could not be confirmed.")
        if db.execute("SELECT 1 FROM attempts WHERE actual IS NULL OR actual > reserved").fetchone():
            raise RelayError("The original experiment still has unresolved provider exposure.")


async def run(kind, checkpoint, prefix, *, ledger=None, adapter=None):
    cases = CASES_V2 if kind == "study" else CASES_V2[:1]
    peaks = {}
    sampler = asyncio.create_task(monitor(peaks))
    start = time.monotonic()
    try:
        mode = "v2-live" if adapter else ("v2-offline" if kind == "study" else "v2-fault")
        raw = await run_worker(PROJECT, AUDIT / f"{prefix}-worker.txt", adapter, ledger,
                               mode=mode, cases=cases, checkpoint=checkpoint)
    finally:
        sampler.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sampler
        if adapter:
            await adapter.close()
    receipts = ledger.receipts() if ledger else []
    raw.update(paid_requests=len(receipts), receipts=receipts, manifest_identity=checkpoint.identity,
               elapsed_ms=round((time.monotonic() - start) * 1000), peak_bytes=peaks,
               scores=evaluate(raw["records"], receipts, cases))
    if mode == "v2-live":
        passed = all(cell["state"] == "completed" for cell in raw["checkpoints"])
    elif kind == "study":
        passed = study_checks(raw, cases)
    else:
        rows = {row["arm"]: row for row in raw["records"]}
        passed = (len(rows) == 3 and rows["legacy"]["run_status"] == "failed" and rows["sonnet"]["run_status"] == "completed"
                  and sorted((j["browser_failure"], j["verified"]) for j in rows["deterministic"]["journeys"])
                  == [(False, True), (True, False)])
    raw["passed"] = passed and raw["worker_exit"] == 0 and not raw["halted"]
    return raw


def cli():
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("study", "fault"))
    parser.add_argument("label")
    parser.add_argument("--live-grant", type=Path, help="Separate operator grant for the exact frozen cohort.")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9-]{1,32}", args.label):
        parser.error("Use a short lowercase label for the checkpoint namespace.")
    if args.live_grant and args.kind != "study":
        parser.error("Fault injection is strictly offline.")
    os.umask(0o077)
    manifest = freeze(args.kind)
    identity = fingerprint(manifest)
    state = Path.home() / ".local/state/crowdlens"
    root = state / ("hierarchy-v2-live" if args.live_grant else "hierarchy-v2-offline")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    stem = f"hierarchy-v2-{args.kind}-{args.label}"
    with (root / f"{stem}.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        frozen_path = AUDIT / f"{stem}-frozen.json"
        if args.live_grant and not frozen_path.is_file():
            raise RelayError("A paid study must use a previously frozen offline cohort.")
        if frozen_path.exists():
            if json.loads(frozen_path.read_text(encoding="utf-8")) != manifest:
                raise RuntimeError("The source differs from the frozen checkpoint.")
        else:
            with frozen_path.open("x", encoding="utf-8") as stream:
                json.dump(manifest, stream, indent=2)
        ledger = adapter = None
        if args.live_grant:
            grant = json.loads(args.live_grant.read_text(encoding="utf-8"))
            validate_live_prerequisites(grant, identity, args.label, state / "hierarchy-v1.sqlite3")
            ledger_path = root / f"{stem}-spend.sqlite3"
            ledger = PilotLedger.resume_settled(ledger_path, identity) if ledger_path.exists() else PilotLedger(ledger_path, identity)
            adapter = AnthropicAdapter(_read_anthropic_key(PROJECT / ".env"), cache_system_prompt=False, timeout=24, strict_tool=True)
        checkpoint = StudyCheckpoint(root / f"{stem}.sqlite3", identity, tuple(manifest["schedule"]))
        checkpoint.interrupt_unfinished()
        prefix = f"{stem}{'-live' if ledger else ''}-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}"
        report = asyncio.run(run(args.kind, checkpoint, prefix, ledger=ledger, adapter=adapter))
        with (AUDIT / f"{prefix}.json").open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2)
    print(f"{prefix}.json")
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(cli())
