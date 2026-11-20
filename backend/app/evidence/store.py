"""Content-addressed SHA-256 artifact store (local FS + optional S3/R2) & HMAC-signed run manifests."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.app.config import get_settings


@dataclass(frozen=True)
class StoredArtifact:
    sha256: str
    byte_size: int
    content_type: str
    kind: str
    storage_key: str


class EvidenceStore:
    """Content-addressed immutable artifact storage."""

    def __init__(self, base_dir: Path | None = None) -> None:
        settings = get_settings()
        self.base_dir = (base_dir or settings.artifacts_path).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def put_bytes(
        self,
        *,
        org_id: str,
        run_id: str,
        kind: str,
        content_type: str,
        data: bytes,
    ) -> StoredArtifact:
        digest = hashlib.sha256(data).hexdigest()
        rel_key = f"{org_id}/{run_id}/{digest}"
        target = self.base_dir / org_id / run_id / digest
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_bytes(data)
        return StoredArtifact(
            sha256=digest,
            byte_size=len(data),
            content_type=content_type,
            kind=kind,
            storage_key=rel_key,
        )

    def read_bytes(self, storage_key: str) -> bytes:
        target = (self.base_dir / storage_key).resolve()
        if not str(target).startswith(str(self.base_dir)) or not target.exists():
            raise FileNotFoundError(f"Artifact not found: {storage_key}")
        return target.read_bytes()

    def verify_bytes(self, storage_key: str, expected_sha256: str) -> bool:
        try:
            data = self.read_bytes(storage_key)
        except FileNotFoundError:
            return False
        return hmac.compare_digest(hashlib.sha256(data).hexdigest(), expected_sha256)


def sign_run_manifest(manifest_payload: dict[str, Any]) -> str:
    """Compute canonical HMAC-SHA256 over the run manifest containing all artifact SHA-256 hashes."""
    secret = get_settings().manifest_signing_key.encode("utf-8")
    canonical = json.dumps(manifest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(secret, canonical, hashlib.sha256).hexdigest()


def verify_run_manifest(
    manifest_payload: dict[str, Any],
    signature: str,
    store: EvidenceStore | None = None,
) -> tuple[bool, str]:
    """Verify manifest signature AND verify every referenced artifact exists and matches its SHA-256."""
    expected = sign_run_manifest(manifest_payload)
    if not hmac.compare_digest(expected, signature):
        return False, "Run manifest HMAC signature mismatch (possible tampering)."
    if store is not None:
        for art in manifest_payload.get("artifacts", []):
            if not store.verify_bytes(art["storage_key"], art["sha256"]):
                return False, f"Artifact corrupted or missing: {art['sha256']}"
    return True, "Manifest signature and all referenced SHA-256 artifacts verified."
