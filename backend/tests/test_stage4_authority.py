"""Authority lapse must invalidate prior privileged modes, including after renewal."""
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select

from backend.app.api import projects_routes
from backend.app.db.models import DomainVerification, Environment, LoadAuthorization
from backend.app.db.session import get_admin_session
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401


@pytest.mark.asyncio
async def test_lapsed_grant_is_not_revived_by_new_ownership(workspaces, monkeypatch):
    client, [(org, project, env, headers), (_, _, _, peer)] = workspaces
    base = f"/api/environments/{env}"

    async def post(path, payload=None):
        return await client.post(base + path, headers=headers, json=payload)

    async def ownership(host, proof):
        assert host == "127.0.0.1:8765" and proof
        return True, "Local resolver fixture"

    async def verify():
        issued = (await post("/verify/init", {"method": "dns_txt"})).raise_for_status().json()
        path = "/verify/check?verification_id=" + issued["verification_id"]
        assert (await client.post(base + path, headers=peer)).status_code == 404
        result = (await post(path)).raise_for_status().json()
        assert result["verified"] and result["environment_mode"] == "observe"
        assert (await post(path)).status_code == 409

    monkeypatch.setattr(projects_routes, "verify_domain_dns_txt", ownership)
    assert (await post("/verify/init", {"method": "meta_tag"})).status_code == 422
    async with get_admin_session() as db:
        target = await db.get(Environment, env)
        assert target.base_url.endswith("/saas")
        record = DomainVerification(org_id=org, environment_id=env, method="meta_tag",
                                    token="synthetic", status="pending", target_host=target.origin_host)
        db.add(record)
    assert (await post("/verify/check?verification_id=" + str(record.id))).status_code == 403
    await verify()
    attest = {"confirmed_non_production": True, "attestation_statement": "Synthetic test only"}
    assert (await post("/sandbox-attest", attest)).raise_for_status().json()["mode"] == "sandbox"
    load = (await post("/load-authorizations", {"owner_name": "Test only"})).raise_for_status().json()
    async with get_admin_session() as db:
        proof = await db.scalar(select(DomainVerification).filter_by(environment_id=env, method="dns_txt"))
        proof.verified_at = datetime.now(UTC) - timedelta(days=31)
    for path in ("/api/projects", f"/api/projects/{project}"):
        result = (await client.get(path, headers=headers)).raise_for_status().json()
        target = (result[0] if isinstance(result, list) else result)["environments"][0]
        assert target["mode"] == "observe" and not target["is_verified"] and not target["is_sandbox_attested"]
    assert (await post("/sandbox-attest", attest)).status_code == 403
    assert (await client.post("/api/runs", headers=headers,
            json={"environment_id": str(env), "agent_count": 1})).status_code == 403
    await verify()
    assert (await post("/load-authorizations", {"owner_name": "Test only"})).status_code == 403
    async with get_admin_session() as db:
        row = await db.get(Environment, env)
        assert row.mode == "observe" and not row.is_sandbox_attested and row.sandbox_attestation_at is None
        assert (await db.get(LoadAuthorization, UUID(load["id"]))).revoked_at is not None
