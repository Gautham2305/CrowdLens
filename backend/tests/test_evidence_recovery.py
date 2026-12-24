"""Local artifact durability and restore checks using disposable paths."""

import json
import shutil

import pytest

from backend.app.config import get_settings
from backend.app.evidence.store import EvidenceStore, sign_run_manifest, verify_run_manifest
from backend.app.security.redactor import redact_session_memory, redact_text


def test_signed_session_usage_keeps_internal_correlation_and_redacts_injected_text():
    attempt = "93ef1c83-3791-4d2c-9490-237249145010"
    card = "4111-1111-1111-1111"
    assert "[REDACTED_TOKEN]" in redact_text(attempt)
    raw = {"model_routing": [{"attempt_id":attempt,"reason":card}],"page_note":attempt}
    result = redact_session_memory(raw)
    assert result["model_routing"][0] == {"attempt_id":attempt,"reason":"[REDACTED_TOKEN]"}
    assert "[REDACTED_TOKEN]" in result["page_note"]
    assert "[REDACTED_SECRET]" in redact_session_memory(raw,(attempt,))["model_routing"][0]["attempt_id"]
    assert redact_session_memory({"model_routing":[{"attempt_id":card}]})["model_routing"][0]["attempt_id"] == "[REDACTED_TOKEN]"


def test_signed_manifest_survives_restore_and_rejects_corruption(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "manifest_signing_key", "synthetic-restore-test-key")
    source = EvidenceStore(tmp_path / "original")
    original = b'{"verified": true}'
    artifact = source.put_bytes(org_id="example-tenant", run_id="example-run", kind="evidence_json",
                                content_type="application/json", data=original)
    immutable_manifest = {"artifacts": [{"storage_key": artifact.storage_key, "sha256": artifact.sha256}]}
    signature = sign_run_manifest(immutable_manifest)
    snapshot = json.loads(json.dumps(immutable_manifest))
    destination = tmp_path / "restored"
    shutil.copytree(source.base_dir, destination)
    restored = EvidenceStore(destination)
    assert verify_run_manifest(snapshot, signature, restored)[0]
    assert restored.read_bytes(artifact.storage_key) == original
    (destination / artifact.storage_key).write_bytes(b"corrupted disposable fixture")
    assert not verify_run_manifest(snapshot, signature, restored)[0]
    with pytest.raises(ValueError, match="Existing evidence"):
        restored.put_bytes(org_id="example-tenant", run_id="example-run", kind="evidence_json",
                           content_type="application/json", data=original)
    assert (destination / artifact.storage_key).read_bytes() == b"corrupted disposable fixture"
