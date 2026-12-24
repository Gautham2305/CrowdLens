"""Ephemeral rotation fixtures. No environment file, live keys or persisted records."""
import json
import secrets
from uuid import uuid4

import pytest
from cryptography.exceptions import InvalidTag

from backend.app.config import get_settings
from backend.app.evidence.store import sign_run_manifest, verify_run_manifest
from backend.app.security.vault import decrypt_secret, encrypt_secret


def keys():
    return {"vault": secrets.token_hex(32), "manifest": secrets.token_hex(32)}


def test_legacy_and_two_rotations(monkeypatch):
    org, other = uuid4(), uuid4()
    settings = get_settings()
    legacy = keys()
    monkeypatch.setattr(settings, "vault_master_key", legacy["vault"])
    monkeypatch.setattr(settings, "manifest_signing_key", legacy["manifest"])
    monkeypatch.setattr(settings, "rotation_keys_json", "")
    manifest = {"org_id": str(org), "run_id": str(uuid4()), "artifacts": []}
    old = encrypt_secret(org, "old")
    original = sign_run_manifest(manifest)
    assert old.startswith("v1:") and len(original) == 64
    ring = {"active": "one", "keys": {"one": keys(), "two": keys()}}
    monkeypatch.setattr(settings, "rotation_keys_json", json.dumps(ring))
    first, sig = encrypt_secret(org, "first"), sign_run_manifest(manifest)
    assert first.startswith("v2:one:") and sig.startswith("v2:one:")
    ring["active"] = "two"
    monkeypatch.setattr(settings, "rotation_keys_json", json.dumps(ring))
    assert encrypt_secret(org, "second").startswith("v2:two:")
    assert sign_run_manifest(manifest).startswith("v2:two:")
    assert decrypt_secret(org, old) == "old"
    assert decrypt_secret(org, first) == "first"
    assert verify_run_manifest(manifest, original)[0] and verify_run_manifest(manifest, sig)[0]
    assert not verify_run_manifest(manifest, sig.replace("one:", "two:"))[0]
    assert not verify_run_manifest({**manifest, "org_id": str(other)}, sig)[0]
    with pytest.raises(InvalidTag):
        decrypt_secret(other, first)
    with pytest.raises(InvalidTag):
        decrypt_secret(org, first.replace("one:", "two:"))
    del ring["keys"]["one"]
    monkeypatch.setattr(settings, "rotation_keys_json", json.dumps(ring))
    with pytest.raises(ValueError):
        decrypt_secret(org, first)
    assert not verify_run_manifest(manifest, sig)[0]


def test_reject_misconfigured_keyring_without_disclosure(monkeypatch):
    settings = get_settings()
    pair = keys()
    for data in ({"active": "missing", "keys": {"one": pair}},
                 {"active": "x", "keys": {"x": {**pair, "vault": pair["manifest"]}}}):
        monkeypatch.setattr(settings, "rotation_keys_json", json.dumps(data))
        with pytest.raises(ValueError) as exc:
            settings.validate_production_readiness()
        assert pair["manifest"] not in str(exc.value)
        assert pair["manifest"] not in repr(settings)
