"""Both evidence stores give the same guarantees. The bucket tests run on an emulator, or on a real server named by CROWDLENS_TEST_S3."""
import hashlib
import os
import time
from uuid import uuid4

import boto3
import pytest
from backend.app.config import get_settings
from backend.app.evidence import object_store
from backend.app.evidence.object_store import ObjectEvidenceStore
from backend.app.evidence.store import EvidenceStore, evidence_store
from backend.app.orchestrator import lifecycle
from botocore.exceptions import ClientError
from moto.server import ThreadedMotoServer

ORG, RUN, OTHER = "org-one", "run-one", "org-one-more"


@pytest.fixture(scope="module")
def endpoint():
    if real := os.environ.get("CROWDLENS_TEST_S3"):
        yield real
        return
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0)
    server.start()
    host, port = server.get_host_and_port()
    yield f"http://{host}:{port}"
    server.stop()


@pytest.fixture
def client(endpoint):
    return boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1", aws_access_key_id="testing-key", aws_secret_access_key="testing-secret-value")


@pytest.fixture(params=["disk", "bucket", "versioned"])
def store(request, tmp_path):
    if request.param == "disk":
        return EvidenceStore(tmp_path)
    client, bucket = request.getfixturevalue("client"), f"evidence-{uuid4().hex[:12]}"
    client.create_bucket(Bucket=bucket)
    if request.param == "versioned":
        client.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    made = ObjectEvidenceStore(client, bucket)
    # The emulated servers hold no key service. The header itself is checked separately.
    made.encryption = {}
    return made


def put(store, data=b"evidence", org=ORG, run=RUN):
    return store.put_bytes(org_id=org, run_id=run, kind="evidence_json", content_type="application/json", data=data)


def test_write_read_verify_and_missing(store):
    first = put(store)
    assert first == put(store)
    assert first.storage_key == f"{ORG}/{RUN}/{hashlib.sha256(b'evidence').hexdigest()}"
    assert store.read_bytes(first.storage_key) == b"evidence"
    assert store.verify_bytes(first.storage_key, first.sha256)
    assert not store.verify_bytes(first.storage_key, "0" * 64)
    absent = f"{ORG}/{RUN}/{'0' * 64}"
    assert not store.verify_bytes(absent, "0" * 64)
    with pytest.raises(FileNotFoundError):
        store.read_bytes(absent)
    store.probe()


@pytest.mark.parametrize("org,run", [("../other", RUN), (ORG, "a/b"), ("", RUN), (ORG, "")])
def test_a_key_cannot_leave_its_workspace(store, org, run):
    with pytest.raises(ValueError):
        put(store, org=org, run=run)
    with pytest.raises(ValueError):
        store.erase(org, run)


def test_erasing_a_workspace_leaves_its_namesake(store):
    kept = put(store, org=OTHER)
    gone = [put(store, data=bytes([n])) for n in range(3)] + [put(store, run="run-two")]
    assert store.erase(ORG, RUN) == 3
    assert store.verify_bytes(gone[3].storage_key, gone[3].sha256)
    assert store.erase(ORG) == 1 and store.erase(ORG) == 0
    assert not any(store.verify_bytes(row.storage_key, row.sha256) for row in gone)
    assert store.verify_bytes(kept.storage_key, kept.sha256)
    if isinstance(store, ObjectEvidenceStore):
        listed = store.client.list_object_versions(Bucket=store.bucket, Prefix=f"{ORG}/")
        assert not listed.get("Versions") and not listed.get("DeleteMarkers")


def test_replaced_bytes_are_noticed_and_never_accepted(store):
    row = put(store)
    if isinstance(store, ObjectEvidenceStore):
        store.client.put_object(Bucket=store.bucket, Key=row.storage_key, Body=b"replaced", ChecksumAlgorithm="SHA256")
    else:
        (store.base_dir / row.storage_key).write_bytes(b"replaced")
    assert not store.verify_bytes(row.storage_key, row.sha256)
    with pytest.raises(ValueError, match="content address"):
        put(store)


def test_an_object_without_a_kept_checksum_is_read_and_checked(client):
    bucket = f"evidence-{uuid4().hex[:12]}"
    client.create_bucket(Bucket=bucket)
    store, digest = ObjectEvidenceStore(client, bucket), hashlib.sha256(b"old").hexdigest()
    client.put_object(Bucket=bucket, Key=f"{ORG}/{RUN}/{digest}", Body=b"old")
    assert store.verify_bytes(f"{ORG}/{RUN}/{digest}", digest)
    client.put_object(Bucket=bucket, Key=f"{ORG}/{RUN}/{digest}", Body=b"new")
    assert not store.verify_bytes(f"{ORG}/{RUN}/{digest}", digest)


def test_objects_are_listed_in_parts_and_every_part_is_reached(store):
    keys = sorted(put(store, data=bytes([n]), run=f"run-{n % 3}", org=org).storage_key for n in range(6) for org in (ORG, OTHER))
    later, found, after = time.time() + 60, [], ""
    while part := [key for key, _ in zip(store.aged_keys(later, after), range(5), strict=False)]:
        found += part
        after = part[-1]
    assert sorted(found) == keys and len(found) == len(keys)
    assert list(store.aged_keys(time.time() - 3600)) == []
    store.discard(keys[0])
    assert keys[0] not in list(store.aged_keys(later))


@pytest.mark.asyncio
async def test_orphans_beyond_the_first_part_are_removed(store, monkeypatch):
    rows = [put(store, data=bytes([n]), org=str(uuid4()), run=str(uuid4())) for n in range(7)]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def scalars(self, _query):
            # Every object but the last in the order of the store has its index row.
            return [] if next(self.calls) % 2 else sorted(row.storage_key for row in rows)[:-1]

    Session.calls = iter(range(1000))
    monkeypatch.setattr(lifecycle, "get_admin_session", Session)
    monkeypatch.setattr(lifecycle, "_orphan_cursor", "")
    from datetime import timedelta
    removed = [await lifecycle.collect_orphans(store, older_than=timedelta(seconds=-60), limit=3) for _ in range(3)]
    assert removed == [0, 0, 1]
    assert len(list(store.aged_keys(time.time() + 60))) == 6


def test_provider_faults_are_storage_faults_and_encryption_is_asked_for(monkeypatch):
    sent = []

    class Refusing:
        def put_object(self, **values):
            sent.append(values)
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")

        def head_object(self, **_):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject")

    settings = get_settings()
    store = ObjectEvidenceStore(Refusing(), "bucket")
    with pytest.raises(OSError, match="AccessDenied"):
        put(store)
    # A refusal must not read as a missing object: a report would then call its evidence lost.
    with pytest.raises(OSError, match="AccessDenied"):
        store.verify_bytes(f"{ORG}/{RUN}/{'0' * 64}", "0" * 64)
    assert sent[0]["ServerSideEncryption"] == "AES256" and sent[0]["IfNoneMatch"] == "*"
    monkeypatch.setattr(settings, "s3_kms_key_id", "alias/evidence")
    with pytest.raises(OSError):
        put(ObjectEvidenceStore(Refusing(), "bucket"))
    assert sent[1]["ServerSideEncryption"] == "aws:kms" and sent[1]["SSEKMSKeyId"] == "alias/evidence"


def test_the_configured_store_is_used(endpoint, monkeypatch):
    settings = get_settings()
    assert type(evidence_store()) is EvidenceStore
    for name, value in {"storage_backend": "s3", "s3_bucket": "configured", "s3_endpoint_url": endpoint,
                        "s3_access_key_id": "testing-key", "s3_secret_access_key": "testing-secret-value"}.items():
        monkeypatch.setattr(settings, name, value)
    object_store._client.cache_clear()
    chosen = evidence_store()
    assert isinstance(chosen, ObjectEvidenceStore) and chosen.bucket == "configured"
    with pytest.raises(OSError):
        chosen.probe()
