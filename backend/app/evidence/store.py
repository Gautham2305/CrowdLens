"""Content-addressed SHA-256 artifact store and run manifests that anyone can verify with the published key."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.config import get_settings
from backend.app.db.models import Artifact
from backend.app.security.keyring import envelope, select_key, unpack

_SAFE_PART = re.compile(r"[a-zA-Z0-9_-]{1,100}\Z")
UNVERIFIED_MEDIA_KINDS = frozenset(("trace", "video", "har", "screenshot", "step_screenshot", "step_som"))
PICTURE_KINDS = frozenset(("element_crop", "control_location", "screenshot"))


@lru_cache(maxsize=20_000)
def _digest(path: str, inode: int, size: int, modified: int, changed: int) -> str:
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class StoredArtifact:
    sha256: str
    byte_size: int
    content_type: str
    kind: str
    storage_key: str


def storage_prefix(org_id: str, run_id: str | None = None) -> str:
    if not _SAFE_PART.fullmatch(org_id) or (run_id is not None and not _SAFE_PART.fullmatch(run_id)):
        raise ValueError("Invalid evidence identity.")
    return f"{org_id}/{run_id}/" if run_id is not None else f"{org_id}/"


def artifact_key(org_id: str, run_id: str, digest: str) -> str:
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("Invalid evidence identity.")
    return storage_prefix(org_id, run_id) + digest


def evidence_store() -> EvidenceStore:
    """The store that this deployment is configured for."""
    if get_settings().storage_backend == "s3":
        from backend.app.evidence.object_store import ObjectEvidenceStore
        return ObjectEvidenceStore()
    return EvidenceStore()


class EvidenceStore:
    """Content-addressed immutable artifact storage on a local disk."""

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
        rel_key = artifact_key(org_id, run_id, digest)
        target = self.base_dir / org_id / run_id / digest
        if target.resolve() != target:
            raise ValueError("Invalid evidence destination.")
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file():
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                    temporary = stream.name
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, target)
            finally:
                if temporary is not None:
                    Path(temporary).unlink(missing_ok=True)
        elif not self.verify_bytes(rel_key, digest):
            raise ValueError("Existing evidence bytes do not match their content address.")
        directory_flag = getattr(os, "O_DIRECTORY", None)
        if directory_flag is not None:
            for folder in (target.parent, target.parent.parent, self.base_dir):
                descriptor = os.open(folder, os.O_RDONLY | directory_flag)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        return StoredArtifact(
            sha256=digest,
            byte_size=len(data),
            content_type=content_type,
            kind=kind,
            storage_key=rel_key,
        )

    def _artifact_path(self, storage_key: str) -> Path:
        target = self.base_dir / storage_key
        if target.resolve() != target or not target.is_relative_to(self.base_dir) or not target.is_file():
            raise FileNotFoundError(f"Artifact not found: {storage_key}")
        return target

    def read_bytes(self, storage_key: str) -> bytes:
        return self._artifact_path(storage_key).read_bytes()

    def erase(self, org_id: str, run_id: str | None = None) -> int:
        """Remove a run's or a workspace's bytes and prove they are gone. Safe to repeat."""
        storage_prefix(org_id, run_id)
        target = self.base_dir / org_id / run_id if run_id else self.base_dir / org_id
        if target.resolve() != target:
            raise ValueError("Invalid evidence destination.")
        if not target.exists():
            return 0
        count = sum(1 for path in target.rglob("*") if path.is_file())
        shutil.rmtree(target)
        if target.exists():
            raise OSError("Evidence remains after erasure.")
        return count

    def aged_keys(self, before: float, after: str = "") -> Iterator[str]:
        """Objects last written before a moment, as storage keys in order. Interrupted temporary files are included."""
        def children(folder: Path) -> list[Path]:
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                # The order of whole keys, in which the separator counts.
                return sorted(folder.iterdir(), key=lambda path: path.name + "/")
            return []

        workspace, _, rest = after.partition("/")
        for owner in children(self.base_dir):
            if owner.name + "/" < workspace + "/":
                continue
            for run in children(owner):
                if owner.name == workspace and run.name + "/" < rest.partition("/")[0] + "/":
                    continue
                for path in sorted(children(run)):
                    key = path.relative_to(self.base_dir).as_posix()
                    with contextlib.suppress(FileNotFoundError):
                        if key > after and path.is_file() and not path.is_symlink() and path.stat().st_mtime < before:
                            yield key

    def discard(self, storage_key: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            self._artifact_path(storage_key).unlink()

    def probe(self) -> None:
        """Raise when the store cannot be read. Any service may call this, also one that may not write."""
        next(os.scandir(self.base_dir), None)

    def verify_bytes(self, storage_key: str, expected_sha256: str) -> bool:
        try:
            path = self._artifact_path(storage_key)
            found = path.stat()
            # Any rewrite changes the inode or the change time, which a writer cannot set back.
            actual_sha256 = _digest(str(path), found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns)
        except FileNotFoundError:
            return False
        return hmac.compare_digest(actual_sha256, expected_sha256)


async def index_artifact(db: AsyncSession, *, org_id, run_id, artifact: StoredArtifact) -> None:
    if (not re.fullmatch("[a-f0-9]{64}", artifact.sha256)
            or artifact.storage_key != f"{org_id}/{run_id}/{artifact.sha256}"):
        raise ValueError("Artifact scope differs from its index.")
    await db.execute(insert(Artifact).values(
        org_id=org_id, run_id=run_id, sha256=artifact.sha256, kind=artifact.kind,
        content_type=artifact.content_type, byte_size=artifact.byte_size, storage_key=artifact.storage_key,
    ).on_conflict_do_nothing(index_elements=["org_id", "run_id", "sha256", "kind"]))


def _signing_key(secret: bytes) -> Ed25519PrivateKey:
    seed = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"crowdlens/run-manifest/ed25519/v1").derive(secret)
    return Ed25519PrivateKey.from_private_bytes(seed)


def manifest_public_key(key_id: str | None = None) -> tuple[str, str]:
    """The key identifier and the raw Ed25519 public key in hex. Publishing it lets a third party check a report."""
    chosen, secret = select_key(get_settings(), "manifest", key_id)
    raw = _signing_key(secret).public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return chosen, raw.hex()


def manifest_message(manifest_payload: dict[str, Any], key_id: str) -> bytes:
    canonical = json.dumps(manifest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return envelope(key_id).encode() + canonical


def sign_run_manifest(manifest_payload: dict[str, Any]) -> str:
    """Sign the canonical manifest, which lists every artifact digest."""
    key_id, secret = select_key(get_settings(), "manifest")
    signature = _signing_key(secret).sign(manifest_message(manifest_payload, key_id))
    return envelope(key_id) + "ed:" + base64.urlsafe_b64encode(signature).decode().rstrip("=")


def _signature_matches(manifest_payload: dict[str, Any], key_id: str, secret: bytes, value: str) -> bool:
    message = manifest_message(manifest_payload, key_id)
    if value.startswith("ed:"):
        try:
            _signing_key(secret).public_key().verify(base64.urlsafe_b64decode(value[3:] + "=="), message)
        except (InvalidSignature, ValueError):
            return False
        return True
    # Reports signed before public verification carry a keyed digest.
    return value.isascii() and hmac.compare_digest(hmac.new(secret, message, hashlib.sha256).hexdigest(), value)


def verify_run_manifest(
    manifest_payload: dict[str, Any],
    signature: str,
    store: EvidenceStore | None = None,
) -> tuple[bool, str]:
    """Verify manifest signature AND verify every referenced artifact exists and matches its SHA-256."""
    try:
        key_id, value = unpack(signature)
        _, key = select_key(get_settings(), "manifest", key_id)
        matches = _signature_matches(manifest_payload, key_id, key, value)
    except (AttributeError, ValueError):
        return False, "Unknown manifest signing key or invalid envelope."
    if not matches:
        return False, "Run manifest signature mismatch (possible tampering)."
    if store is not None:
        for art in manifest_payload.get("artifacts", []):
            if not store.verify_bytes(art["storage_key"], art["sha256"]):
                return False, f"Artifact corrupted or missing: {art['sha256']}"
    return True, "Manifest signature and all referenced SHA-256 artifacts verified."


_CHECKED: dict[str, float] = {}


def manifest_state(manifest: dict[str, Any] | None, signature: str | None, *, org_id: str, run_id: str, fresh: bool = False) -> tuple[bool, str]:
    """Verify a run's own manifest and every file it names. A success is reused briefly, because a page load asks several times.

    A failure is never reused. An export (`fresh`) and the serving of one artifact always read the bytes.
    """
    if not manifest or not signature or manifest.get("org_id") != org_id or manifest.get("run_id") != run_id:
        return False, "Pending"
    now, keep = time.monotonic(), get_settings().manifest_recheck_seconds
    key = hashlib.sha256(signature.encode() + json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    if not fresh and _CHECKED.get(key, 0) > now:
        return verify_run_manifest(manifest, signature)
    ok, message = verify_run_manifest(manifest, signature, evidence_store())
    if ok and keep:
        if len(_CHECKED) >= 2000:
            for old in [name for name, until in list(_CHECKED.items()) if until <= now] or list(_CHECKED)[:200]:
                _CHECKED.pop(old, None)
        _CHECKED[key] = now + keep
    return ok, message
