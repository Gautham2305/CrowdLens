import json
import sqlite3
from contextlib import closing

import pytest

from backend.app.llm.pricing import RequestEstimate
from backend.evals import hierarchy_preflight
from backend.evals.hierarchy_bridge import CAP, SONNET, PilotLedger, RelayError
from backend.evals.hierarchy_checkpoint import CheckpointError, StudyCheckpoint


def test_checkpoint_resumes_unclaimed_cells_without_replaying(tmp_path):
    path = tmp_path / "study.sqlite3"
    names = ("site/legacy", "site/deterministic", "site/sonnet", "control/legacy")
    study = StudyCheckpoint(path, "frozen", names)
    assert study.claim(names[0]) and study.permits_request(names[0])
    assert not study.permits_request(names[1])
    with pytest.raises(CheckpointError, match="out of order"):
        study.claim(names[1])
    with pytest.raises(CheckpointError, match="does not match"):
        study.finish(names[0], {"case": "other", "arm": "legacy", "run_status": "completed"})
    study.finish(names[0], {"case": "site", "arm": "legacy", "run_status": "completed", "proof": "retained"})
    assert study.claim(names[1])
    study.finish(names[1], {"case": "site", "arm": "deterministic", "run_status": "failed"})
    assert study.claim(names[2])

    resumed = StudyCheckpoint(path, "frozen", names)
    resumed.interrupt_unfinished()
    for old in names[:3]:
        assert not resumed.claim(old) and not resumed.permits_request(old)
    assert resumed.claim(names[3])
    assert [cell["state"] for cell in resumed.snapshot()] == ["completed", "failed", "interrupted", "running"]
    assert resumed.snapshot()[0]["report"]["proof"] == "retained"
    with pytest.raises(CheckpointError, match="differs"):
        StudyCheckpoint(path, "different", names)


def test_provider_rejection_metadata_preserves_the_reservation(tmp_path):
    ledger = PilotLedger(tmp_path / "ledger.sqlite3", "example")
    attempt = ledger.reserve("morrow/sonnet", SONNET, RequestEstimate(7000, 256, 32_000))
    ledger.record_provider_metadata(attempt, "req_synthetic1234", 400)
    with closing(sqlite3.connect(ledger.path)) as db:
        started, ended, request_id, status = db.execute(
            "SELECT started_utc, ended_utc, provider_request_id, http_status FROM provider_metadata"
        ).fetchone()
    assert started <= ended and started.endswith("+00:00")
    assert request_id == "req_synthetic1234" and status == 400
    assert ledger.receipts()[0]["reserved"] == 32_000 and ledger.receipts()[0]["actual"] is None


def test_live_grant_keeps_historical_hold_and_rejects_mismatched_proof(tmp_path, monkeypatch):
    monkeypatch.setattr(hierarchy_preflight, "AUDIT", tmp_path)
    monkeypatch.setattr(hierarchy_preflight, "study_checks", lambda *_: True)
    name = "hierarchy-v2-study-candidate-20261204T170001123456Z.json"
    proof = {"manifest_identity": "sealed", "paid_requests": 0, "passed": True, "mode": "v2-offline"}
    proof_path = tmp_path / name
    proof_path.write_text(json.dumps(proof), encoding="utf-8")
    grant = {"manifest_identity": "sealed", "maximum_micros": CAP,
             "offline_proof": name, "authorization_reference": "synthetic grant"}
    path = tmp_path / "prior.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE attempts (id INTEGER, trial TEXT, model TEXT, reserved INTEGER, actual INTEGER)")
        db.execute("INSERT INTO attempts VALUES (17, 'loam/sonnet', ?, 28880, NULL)", (SONNET,))
    with pytest.raises(RelayError, match="unresolved provider exposure"):
        hierarchy_preflight.validate_live_prerequisites(grant, "sealed", "candidate", path)
    proof_path.write_text(json.dumps({**proof, "manifest_identity": "unrelated"}), encoding="utf-8")
    with pytest.raises(RelayError, match="offline proof is incomplete"):
        hierarchy_preflight.validate_live_prerequisites(grant, "sealed", "candidate", path)
    with pytest.raises(RelayError, match="spending ceiling"):
        hierarchy_preflight.validate_live_prerequisites({**grant, "maximum_micros": CAP * 2}, "sealed", "candidate", path)
