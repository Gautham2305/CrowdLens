"""Run-history keyset, ties and workspace boundaries."""
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from backend.app.db.models import Finding, FindingCluster, Run
from backend.app.db.session import get_admin_session
from backend.app.evidence.store import EvidenceStore, sign_run_manifest
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401


@pytest.mark.asyncio
async def test_all_120_runs_reachable_across_timestamp_ties(workspaces):
    client, [(org, project, env, owner), (_, _, _, peer)] = workspaces
    ids = sorted([uuid4() for _ in range(120)], reverse=True)
    instant = datetime.now(UTC)
    async with get_admin_session() as db:
        db.add_all([Run(id=rid, org_id=org, project_id=project, environment_id=env,
                        status="completed", created_at=instant) for rid in ids])
    endpoint = "/api/runs"
    for scoped in (False, True):
        query = {"project_id": str(project)} if scoped else {}
        result = []
        for expected in (50, 50, 20, 0):
            batch = (await client.get(endpoint, headers=owner, params=query)).raise_for_status().json()
            assert len(batch) == expected
            result.extend(row["id"] for row in batch)
            query["before"] = result[-1]
        assert result == list(map(str, ids))
    for headers, cursor in ((peer, ids[0]), (owner, uuid4())):
        assert (await client.get(endpoint, headers=headers, params={"before": str(cursor)})).status_code == 404
    assert (await client.get(endpoint, headers=owner, params={
        "project_id": str(uuid4()), "before": str(ids[0])})).status_code == 404


@pytest.mark.asyncio
async def test_1000_findings_arrive_in_pages_and_exports_stay_complete(workspaces, monkeypatch):
    client, [(org, project, env, owner), (_, _, _, peer)] = workspaces
    run_id = uuid4()
    async with get_admin_session() as db:
        db.add(Run(id=run_id, org_id=org, project_id=project, environment_id=env, status="completed"))
        cluster = FindingCluster(org_id=org, project_id=project, signature="paging", category="functional", title="Paging")
        db.add(cluster)
        await db.flush()
        db.add_all([Finding(org_id=org, run_id=run_id, cluster_id=cluster.id, category="functional", summary="Offline fixture",
                            engine="functional" if n % 4 else "accessibility", title=f"Issue {n:04}", provenance="observed",
                            severity=("low", "medium")[n % 2], confidence=0.5, evidence_refs_json=[], metrics_json={}) for n in range(1000)])
    path = f"/api/runs/{run_id}"
    detail = (await client.get(path, headers=owner)).raise_for_status().json()
    assert detail["findings_total"] == 1000 and len(detail["findings"]) == 200 and detail["summary"]["finding_counts"]["total"] == 1000
    assert (await client.get(path, headers=owner, params={"findings_limit": 0})).json()["findings"] == []
    seen = []
    for offset in range(0, 1001, 200):
        page = (await client.get(f"{path}/findings", headers=owner, params={"limit": 200, "offset": offset})).raise_for_status().json()
        assert page["total"] == page["counts"]["all"] == 1000
        seen += [row["id"] for row in page["findings"]]
    assert len(seen) == len(set(seen)) == 1000
    assert seen[:200] == [row["id"] for row in detail["findings"]]
    part = (await client.get(f"{path}/findings", headers=owner, params={"engine": "accessibility", "limit": 1})).json()
    assert part["total"] == 250 and len(part["findings"]) == 1 and part["counts"]["all"] == 1000
    assert (await client.get(f"{path}/findings/{seen[0]}", headers=owner)).json()["finding"]["id"] == seen[0]
    for url in (path, f"{path}/findings", f"{path}/findings/{seen[0]}"):
        assert (await client.get(url, headers=peer)).status_code == 404
    assert (await client.get(f"{path}/findings", headers=owner, params={"limit": 5000})).status_code == 422
    assert len((await client.get(f"{path}/export/json", headers=owner)).json()["findings"]) == 1000


@pytest.mark.asyncio
async def test_repeated_reads_hash_the_evidence_once_and_never_trust_a_failure(workspaces, monkeypatch):
    client, [(org, project, env, owner), _] = workspaces
    run_id, store = uuid4(), EvidenceStore()
    saved = store.put_bytes(org_id=str(org), run_id=str(run_id), kind="evidence_json", content_type="application/json", data=b"{}")
    manifest = {"org_id": str(org), "run_id": str(run_id), "artifacts": [
        {"kind": "evidence_json", "sha256": saved.sha256, "storage_key": saved.storage_key}]}
    async with get_admin_session() as db:
        db.add(Run(id=run_id, org_id=org, project_id=project, environment_id=env, status="completed",
                   manifest_json=manifest, manifest_signature=sign_run_manifest(manifest)))
    passes = []
    original = EvidenceStore.verify_bytes
    monkeypatch.setattr(EvidenceStore, "verify_bytes", lambda self, key, digest: passes.append(key) or original(self, key, digest))
    path = store.base_dir / saved.storage_key
    path.write_bytes(b"changed")
    for _ in range(2):
        assert not (await client.get(f"/api/runs/{run_id}", headers=owner)).json()["manifest_verified"]
    assert len(passes) == 2
    path.write_bytes(b"{}")
    passes.clear()
    for _ in range(100):
        assert (await client.get(f"/api/runs/{run_id}/findings", headers=owner)).json()["manifest_verified"]
    assert len(passes) == 1
