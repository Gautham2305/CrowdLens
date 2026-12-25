"""Run the sealed v2 cohort with an explicitly authorized historical spending hold."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import stat
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from backend.app.agent.journey import fingerprint
from backend.app.browser.resources import MIB, available_memory
from backend.app.llm.gateway import AnthropicAdapter
from backend.evals.controlled_anthropic import _read_anthropic_key
from backend.evals.hierarchy_bridge import CAP, REQUEST_LIMIT, PilotLedger, RelayError
from backend.evals.hierarchy_checkpoint import StudyCheckpoint
from backend.evals.hierarchy_preflight import freeze, run, study_checks
from backend.evals.hierarchy_study import AUDIT, PROJECT
from backend.evals.hierarchy_v2_cases import CASES_V2

IDENTITY = "c42909b2caed72939c74ea3a"
STEM = "hierarchy-v2-study-candidate"
PROOF = "hierarchy-v2-study-candidate-20261204T171336344742Z.json"
HOLD = (17, "loam/sonnet", "claude-sonnet-5-5", 28_880, "unresolved")
GUARD = f"""CREATE TRIGGER guard_combined_exposure BEFORE INSERT ON attempts
WHEN (SELECT count(*) FROM historical_hold) <> 1
  OR (SELECT coalesce(sum(reserved), 0) FROM historical_hold)
     + (SELECT coalesce(sum(coalesce(actual, reserved)), 0) FROM attempts) + NEW.reserved > {CAP}
BEGIN SELECT RAISE(ABORT, 'combined authorization ceiling'); END"""  # noqa: S608


def require_private_file(path: Path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RelayError("The trusted spending journal has unsafe ownership or permissions.")


def verify_historical_hold(path: Path, original_identity: str):
    require_private_file(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if db.execute("SELECT identity, cap, request_limit FROM manifest").fetchall() != [(original_identity, CAP, REQUEST_LIMIT)]:
            raise RelayError("The previous journal identity does not match the historical seal.")
        unresolved = db.execute("SELECT id, trial, model, reserved FROM attempts WHERE actual IS NULL").fetchall()
        if unresolved != [HOLD[:4]] or db.execute("SELECT 1 FROM attempts WHERE actual > reserved").fetchone():
            raise RelayError("Historical exposure differs from the single unresolved attempt authorized for carryover.")


class CarryoverLedger(PilotLedger):
    @classmethod
    def open(cls, path, identity):
        existing = path.exists()
        ledger = cls.resume_settled(path, identity) if existing else cls(path, identity)
        with closing(ledger.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not existing:
                db.execute("""CREATE TABLE historical_hold (source_attempt INTEGER PRIMARY KEY, trial TEXT NOT NULL,
                           model TEXT NOT NULL, reserved INTEGER NOT NULL CHECK(reserved > 0),
                           status TEXT NOT NULL CHECK(status = 'unresolved'))""")
                db.execute("INSERT INTO historical_hold VALUES (?, ?, ?, ?, ?)", HOLD)
                db.execute(GUARD)
            hold = db.execute("SELECT * FROM historical_hold").fetchall()
            trigger = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='guard_combined_exposure'").fetchone()
            if hold != [HOLD] or trigger != (GUARD,):
                raise RelayError("The study journal has lost its historical hold or combined-ceiling guard.")
        return ledger

    def reserve(self, trial, model, estimate):
        try:
            return super().reserve(trial, model, estimate)
        except sqlite3.IntegrityError as exc:
            if str(exc) == "combined authorization ceiling":
                raise RelayError("The historical hold plus this request exceeds the combined spending ceiling.") from exc
            raise

    def receipts(self):
        with closing(self.connect()) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='provider_metadata'").fetchone():
                return []
            return [dict(row) for row in db.execute("""SELECT attempts.*, started_utc, ended_utc, provider_request_id,
                        http_status FROM attempts LEFT JOIN provider_metadata ON attempt_id=id ORDER BY id""")]


def validate(state: Path, grant_path: Path):
    manifest = freeze("study")
    frozen = json.loads((AUDIT / f"{STEM}-frozen.json").read_text(encoding="utf-8"))
    if manifest != frozen or fingerprint(manifest) != IDENTITY:
        raise RelayError("The frozen cohort or study implementation changed.")
    bounds = sum(item["maximum_aggregate_micros"] for item in frozen["bounds"].values())
    if bounds != 441_984 or bounds + HOLD[3] > CAP:
        raise RelayError("The complete frozen cohort cannot fit the combined ceiling.")
    grant = json.loads(grant_path.read_text(encoding="utf-8"))
    if grant != {
        "manifest_identity": IDENTITY, "offline_proof": PROOF, "combined_cap_micros": CAP,
        "historical_attempt": HOLD[0], "held_micros": HOLD[3],
        "authorization_reference": "2026-12-05 user authorization for frozen v2 and the retained Sonnet hold",
    }:
        raise RelayError("The authorization does not match the frozen study and conservative carryover.")
    proof = json.loads((AUDIT / PROOF).read_text(encoding="utf-8"))
    if (proof.get("manifest_identity") != IDENTITY or proof.get("paid_requests") != 0 or not proof.get("passed")
            or proof.get("mode") != "v2-offline" or not study_checks(proof, CASES_V2)):
        raise RelayError("The exact three-arm offline proof did not pass.")
    historical = json.loads((AUDIT / "hierarchy-frozen.json").read_text(encoding="utf-8"))
    verify_historical_hold(state / "hierarchy-v1.sqlite3", fingerprint(historical))
    return frozen, {"historical_hold_micros": HOLD[3], "cohort_bound_micros": bounds,
                    "combined_bound_micros": bounds + HOLD[3], "combined_cap_micros": CAP}


def main():
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grant", type=Path)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    state = Path.home() / ".local/state/crowdlens"
    frozen, limits = validate(state, args.grant)
    if args.check_only:
        print(json.dumps({**limits, "guest_available_mib": available_memory() // MIB, "dispatch": False}))
        return 0
    if available_memory() < 960 * MIB:
        raise RelayError("The Linux browser admission headroom is unavailable.")
    root = state / "hierarchy-v2-live"
    root.mkdir(mode=0o700, exist_ok=True)
    with (root / f"{STEM}.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ledger = CarryoverLedger.open(root / f"{STEM}-spend.sqlite3", IDENTITY)
        checkpoint = StudyCheckpoint(root / f"{STEM}.sqlite3", IDENTITY, tuple(frozen["schedule"]))
        checkpoint.interrupt_unfinished()
        adapter = AnthropicAdapter(_read_anthropic_key(PROJECT / ".env"), cache_system_prompt=False,
                                   timeout=24, strict_tool=True)
        prefix = f"{STEM}-live-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}"
        print(f"Study output: {prefix}.json", flush=True)
        report = asyncio.run(run("study", checkpoint, prefix, ledger=ledger, adapter=adapter))
        verify_historical_hold(state / "hierarchy-v1.sqlite3", fingerprint(json.loads(
            (AUDIT / "hierarchy-frozen.json").read_text(encoding="utf-8"))))
        limits["combined_final_exposure_micros"] = HOLD[3] + sum(
            receipt["reserved"] if receipt["actual"] is None else receipt["actual"] for receipt in report["receipts"])
        report["spending_limits"] = limits
        with (AUDIT / f"{prefix}.json").open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2)
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
