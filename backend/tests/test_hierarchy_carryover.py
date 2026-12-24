import sqlite3
from contextlib import closing

import pytest

from backend.app.llm.pricing import RequestEstimate
from backend.evals.hierarchy_bridge import CAP, HAIKU, REQUEST_LIMIT, RelayError
from backend.evals.hierarchy_carryover import HOLD, CarryoverLedger, verify_historical_hold


def test_combined_limit_is_enforced_inside_reservation_transaction(tmp_path):
    path = tmp_path / "combined.sqlite3"
    ledger = CarryoverLedger.open(path, "v2")
    with pytest.raises(RelayError, match="historical hold plus this request"):
        ledger.reserve("morrow/legacy", HAIKU, RequestEstimate(1000, 256, CAP - HOLD[3] + 1))
    assert ledger.receipts() == []
    assert CarryoverLedger.open(path, "v2").reserve("morrow/legacy", HAIKU, RequestEstimate(1000, 256, CAP - HOLD[3])) == 1
    with pytest.raises(RelayError, match="unresolved"):
        CarryoverLedger.open(path, "v2")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM historical_hold").fetchall() == [HOLD]
        assert db.execute("SELECT actual FROM attempts").fetchone() == (None,)


def test_historical_hold_read_only_and_no_other_ambiguous_attempts(tmp_path):
    path = tmp_path / "historical.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE manifest (identity TEXT, cap INTEGER, request_limit INTEGER)")
        db.execute("INSERT INTO manifest VALUES (?, ?, ?)", ("v1", CAP, REQUEST_LIMIT))
        db.execute("CREATE TABLE attempts (id INTEGER, trial TEXT, model TEXT, reserved INTEGER, actual INTEGER)")
        db.execute("INSERT INTO attempts VALUES (?, ?, ?, ?, NULL)", HOLD[:4])
    path.chmod(0o600)
    snapshot = path.read_bytes()
    verify_historical_hold(path, "v1")
    assert path.read_bytes() == snapshot
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO attempts VALUES (18, 'loam/legacy', ?, 100, NULL)", (HAIKU,))
    with pytest.raises(RelayError, match="differs from the single unresolved attempt"):
        verify_historical_hold(path, "v1")
