"""Evidence in an S3-compatible bucket, with the same guarantees as the local store.

Keys start with the workspace. Objects are created once and never replaced. The service checks and keeps the SHA-256
of what it stored, so a later check costs one small request. Erasing removes every stored version.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
from collections.abc import Iterator
from functools import lru_cache
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from backend.app.config import get_settings
from backend.app.evidence.store import EvidenceStore, StoredArtifact, artifact_key, storage_prefix


@lru_cache(maxsize=1)
def _client(endpoint: str, region: str, key_id: str, secret: str) -> Any:
    return boto3.client(
        "s3", endpoint_url=endpoint or None, region_name=region,
        aws_access_key_id=key_id or None, aws_secret_access_key=secret or None,
        config=Config(signature_version="s3v4", connect_timeout=3, read_timeout=10, retries={"mode": "standard", "total_max_attempts": 3},
                      max_pool_connections=32),
    )


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code", ""))


@contextlib.contextmanager
def _as_storage_errors() -> Iterator[None]:
    """Callers know OSError. A missing object is a missing file, and a refusal never reads as one."""
    try:
        yield
    except ClientError as error:
        if _code(error) in {"NoSuchKey", "404", "NotFound"}:
            raise FileNotFoundError("Artifact not found.") from None
        raise OSError(f"Evidence storage refused the request: {_code(error)}") from None
    except BotoCoreError as error:
        raise OSError(f"Evidence storage is unavailable: {type(error).__name__}") from None


class ObjectEvidenceStore(EvidenceStore):
    def __init__(self, client: Any = None, bucket: str | None = None) -> None:
        settings = get_settings()
        self.bucket = bucket or settings.s3_bucket
        self.client = client or _client(settings.s3_endpoint_url, settings.s3_region, settings.s3_access_key_id, settings.s3_secret_access_key)
        self.encryption: dict[str, str] = {}
        if settings.s3_kms_key_id:
            self.encryption = {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": settings.s3_kms_key_id}
        elif settings.s3_encryption_header:
            self.encryption = {"ServerSideEncryption": "AES256"}

    def put_bytes(self, *, org_id: str, run_id: str, kind: str, content_type: str, data: bytes) -> StoredArtifact:
        digest = hashlib.sha256(data).hexdigest()
        key = artifact_key(org_id, run_id, digest)
        try:
            with _as_storage_errors():
                try:
                    self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type, IfNoneMatch="*",
                                           ChecksumSHA256=base64.b64encode(bytes.fromhex(digest)).decode(), **self.encryption)
                except ClientError as error:
                    if _code(error) not in {"PreconditionFailed", "412"}:
                        raise
                    if not self.verify_bytes(key, digest):
                        raise ValueError("Existing evidence bytes do not match their content address.") from None
        except FileNotFoundError:
            raise OSError("The evidence bucket does not exist.") from None
        return StoredArtifact(sha256=digest, byte_size=len(data), content_type=content_type, kind=kind, storage_key=key)

    def read_bytes(self, storage_key: str) -> bytes:
        with _as_storage_errors():
            return self.client.get_object(Bucket=self.bucket, Key=artifact_key(*storage_key.split("/")))["Body"].read()

    def verify_bytes(self, storage_key: str, expected_sha256: str) -> bool:
        try:
            with _as_storage_errors():
                head = self.client.head_object(Bucket=self.bucket, Key=artifact_key(*storage_key.split("/")), ChecksumMode="ENABLED")
                if stored := head.get("ChecksumSHA256"):
                    with contextlib.suppress(ValueError):
                        return hmac.compare_digest(base64.b64decode(stored).hex(), expected_sha256)
                # A provider that keeps no checksum costs a full read.
                return hmac.compare_digest(hashlib.sha256(self.read_bytes(storage_key)).hexdigest(), expected_sha256)
        except FileNotFoundError:
            return False

    def _versions(self, prefix: str) -> Iterator[list[dict[str, str]]]:
        """Pages of everything below a prefix, older versions and delete markers included."""
        try:
            for page in self.client.get_paginator("list_object_versions").paginate(Bucket=self.bucket, Prefix=prefix):
                yield [{"Key": row["Key"], "VersionId": row["VersionId"]} for row in (*page.get("Versions", ()), *page.get("DeleteMarkers", ()))]
        except ClientError as error:
            if _code(error) not in {"NotImplemented", "501"}:
                raise
            for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
                yield [{"Key": row["Key"]} for row in page.get("Contents", ())]

    def erase(self, org_id: str, run_id: str | None = None) -> int:
        prefix = storage_prefix(org_id, run_id)
        with _as_storage_errors():
            keys: set[str] = set()
            for page in self._versions(prefix):
                if not page:
                    continue
                failed = self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": page, "Quiet": True}).get("Errors")
                if failed:
                    raise OSError(f"Evidence storage kept {len(failed)} objects.")
                keys.update(row["Key"] for row in page)
            if any(self._versions(prefix)):
                raise OSError("Evidence remains after erasure.")
        return len(keys)

    def aged_keys(self, before: float, after: str = "") -> Iterator[str]:
        with _as_storage_errors():
            for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, StartAfter=after):
                yield from (row["Key"] for row in page.get("Contents", ()) if row["LastModified"].timestamp() < before)

    def discard(self, storage_key: str) -> None:
        with _as_storage_errors():
            for page in self._versions(storage_key):
                if exact := [row for row in page if row["Key"] == storage_key]:
                    self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": exact, "Quiet": True})

    def probe(self) -> None:
        with _as_storage_errors():
            self.client.head_bucket(Bucket=self.bucket)
