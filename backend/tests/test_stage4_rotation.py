"""Ephemeral rotation fixtures. No environment file, live keys or persisted records."""
import base64
import hmac
import json
import os
import secrets
from uuid import uuid4

import pytest
from backend.app.config import get_settings
from backend.app.evidence.store import (
    EvidenceStore,
    _digest,
    manifest_public_key,
    sign_run_manifest,
    verify_run_manifest,
)
from backend.app.security.vault import decrypt_secret, encrypt_secret
from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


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
    assert old.startswith("v1:") and original.startswith("ed:")
    # A report signed before public verification still verifies.
    keyed = hmac.new(legacy["manifest"].encode(), json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode(), "sha256").hexdigest()
    assert verify_run_manifest(manifest, keyed)[0] and not verify_run_manifest({**manifest, "run_id": "x"}, keyed)[0]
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


def test_a_third_party_needs_only_the_published_key():
    manifest = {"run_id": "r", "artifacts": [{"sha256": "0" * 64}]}
    signature = sign_run_manifest(manifest)
    key_id, public = manifest_public_key()
    prefix, _, value = signature.rpartition("ed:")
    message = prefix.encode() + json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(public)).verify(base64.urlsafe_b64decode(value + "=="), message)
    with pytest.raises(InvalidSignature):
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public)).verify(base64.urlsafe_b64decode(value + "=="), message + b" ")
    assert len(f"v2:{'k' * 32}:ed:{value}") <= 128


def test_repeated_reads_hash_once_and_a_rewrite_is_noticed(tmp_path):
    store = EvidenceStore(tmp_path)
    kept = store.put_bytes(org_id="o", run_id="r", kind="k", content_type="text/plain", data=b"evidence")
    before = _digest.cache_info().misses
    assert all(store.verify_bytes(kept.storage_key, kept.sha256) for _ in range(100))
    assert _digest.cache_info().misses == before + 1
    target, found = tmp_path / kept.storage_key, (tmp_path / kept.storage_key).stat()
    target.write_bytes(b"evidencE")
    os.utime(target, ns=(found.st_atime_ns, found.st_mtime_ns))
    assert not store.verify_bytes(kept.storage_key, kept.sha256)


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
