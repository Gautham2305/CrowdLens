from uuid import uuid4

import pytest
from backend.app.evidence import store


@pytest.mark.asyncio
async def test_storage_failure_never_indexes_foreign_or_partial_bytes(tmp_path, monkeypatch):
    disk = store.EvidenceStore(tmp_path)
    org, run = uuid4(), uuid4()
    params = dict(org_id=str(org), run_id=str(run), data=b"offline-checkpoint", kind="evidence_json",
                  content_type="application/json")
    def unavailable(*args):
        raise OSError("synthetic storage interruption")
    with monkeypatch.context() as scoped:
        scoped.setattr(store.os, "replace", unavailable)
        with pytest.raises(OSError):
            disk.put_bytes(**params)
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]
    receipt = disk.put_bytes(**params)
    assert receipt == disk.put_bytes(**params)
    for tenant, job in ((uuid4(), run), (org, uuid4())):
        with pytest.raises(ValueError, match="scope"):
            await store.index_artifact(None, org_id=tenant, run_id=job, artifact=receipt)
    (tmp_path / receipt.storage_key).write_bytes(b"damaged-fixture")
    with pytest.raises(ValueError, match="content address"):
        disk.put_bytes(**params)


def test_interrupted_active_seat_is_never_admitted_twice(tmp_path):
    from types import SimpleNamespace

    from backend.app.orchestrator.recovery import ObserveUnits
    first, second = str(uuid4()), str(uuid4())
    scope = {"count": 2}
    units = ObserveUnits.model_construct(scope=scope, discovery=SimpleNamespace(app_model={"intelligence": {}}),
        personas=[SimpleNamespace(id=first), SimpleNamespace(id=second)])
    session = str(uuid4())
    assert units.begin_seat(0, first, session)
    units.validate_bindings(scope, store.EvidenceStore(tmp_path))
    assert not units.begin_seat(0, first, str(uuid4()))
    assert units.active_session == session
    units.active_seat = second
    with pytest.raises(RuntimeError):
        units.validate_bindings(scope, store.EvidenceStore(tmp_path))
