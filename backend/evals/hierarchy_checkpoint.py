"""Trusted host journal for serial, non-replaying experiment cells."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path


class CheckpointError(RuntimeError):
    pass


class StudyCheckpoint:
    def __init__(self, path: Path, identity: str, schedule: tuple[str, ...]):
        self.path = path
        self.identity = identity
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS study (id TEXT PRIMARY KEY)")
            db.execute("""CREATE TABLE IF NOT EXISTS cells (
                        position INTEGER PRIMARY KEY, trial TEXT UNIQUE NOT NULL, state TEXT NOT NULL,
                        report TEXT)""")
            existing = db.execute("SELECT id FROM study").fetchall()
            if not existing:
                db.execute("INSERT INTO study VALUES (?)", (identity,))
                db.executemany("INSERT INTO cells VALUES (?, ?, 'pending', NULL)", enumerate(schedule))
            elif existing != [(identity,)] or tuple(row[0] for row in db.execute(
                "SELECT trial FROM cells ORDER BY position"
            )) != schedule:
                raise CheckpointError("The persisted study differs from the frozen schedule.")

    def connect(self):
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def interrupt_unfinished(self):
        """Call only while holding the host execution lock and before starting a worker."""
        with closing(self.connect()) as db, db:
            db.execute("UPDATE cells SET state='interrupted' WHERE state='running'")

    def claim(self, trial: str) -> bool:
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM cells WHERE trial=?", (trial,)).fetchone()
            if row is None or row[0] == "running":
                raise CheckpointError("The cell is unknown or already active.")
            if row[0] != "pending":
                return False
            pending = db.execute("SELECT trial FROM cells WHERE state='pending' ORDER BY position LIMIT 1").fetchone()
            if pending != (trial,) or db.execute("SELECT 1 FROM cells WHERE state='running'").fetchone():
                raise CheckpointError("A cell cannot run out of order or in parallel.")
            db.execute("UPDATE cells SET state='running' WHERE trial=?", (trial,))
        return True

    def finish(self, trial: str, report: dict):
        if trial != f"{report.get('case')}/{report.get('arm')}" or report.get("run_status") not in {
            "completed", "failed", "cancelled"
        }:
            raise CheckpointError("The cell record does not match the active trial.")
        status = report["run_status"]
        with closing(self.connect()) as db, db:
            wrote = db.execute("UPDATE cells SET state=?, report=? WHERE trial=? AND state='running'",
                               (status, json.dumps(report, sort_keys=True), trial)).rowcount
            if wrote != 1:
                raise CheckpointError("The cell is absent or already terminal.")

    def permits_request(self, trial: str) -> bool:
        with closing(self.connect()) as db:
            return db.execute("SELECT state FROM cells WHERE trial=?", (trial,)).fetchone() == ("running",)

    def snapshot(self):
        with closing(self.connect()) as db:
            rows = db.execute("SELECT trial, state, report FROM cells ORDER BY position").fetchall()
        return [{"trial": trial, "state": state, "report": json.loads(report) if report else None}
                for trial, state, report in rows]
