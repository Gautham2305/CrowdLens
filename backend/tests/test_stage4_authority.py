"""Authority lapse must invalidate prior privileged modes, including after renewal."""
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from backend.app.api import projects_routes
from backend.app.db.models import DomainVerification, Environment, LoadAuthorization
from backend.app.db.session import get_admin_session
from backend.app.verification import service
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from sqlalchemy import select, update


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


@pytest.mark.asyncio
async def test_a_challenge_survives_a_slow_record_and_a_load_permission_can_be_withdrawn(workspaces, monkeypatch):
    client, [(_, _, env, headers), (_, _, other_env, peer)] = workspaces
    base = f"/api/environments/{env}"
    found = False

    async def lookup(host, token):
        return found, "Record found" if found else "No TXT record yet"

    async def authority():
        return (await client.get(f"{base}/authority", headers=headers)).raise_for_status().json()

    monkeypatch.setattr(projects_routes, "verify_domain_dns_txt", lookup)
    assert await authority() == {"verified_until": None, "pending": None, "load_authorizations": []}
    issued = (await client.post(f"{base}/verify/init", headers=headers, json={"method": "dns_txt"})).raise_for_status().json()
    assert issued["place"].startswith("_crowdlens-verify.") and issued["token"] in issued["instructions"]
    check = f"{base}/verify/check?verification_id={issued['verification_id']}"
    for _ in range(2):
        assert (await client.post(check, headers=headers)).raise_for_status().json()["verified"] is False
    waiting = (await authority())["pending"]
    assert (waiting["token"], waiting["last_error"]) == (issued["token"], "No TXT record yet")
    found = True
    assert (await client.post(check, headers=headers)).raise_for_status().json()["verified"] is True

    (await client.post(f"{base}/sandbox-attest", headers=headers, json={
        "confirmed_non_production": True, "attestation_statement": "Synthetic test only"})).raise_for_status()
    grant = (await client.post(f"{base}/load-authorizations", headers=headers, json={"owner_name": "Test only"})).raise_for_status().json()
    current = await authority()
    assert current["pending"] is None and current["verified_until"] > datetime.now(UTC).isoformat()
    assert [item["id"] for item in current["load_authorizations"]] == [grant["id"]]

    assert (await client.get(f"{base}/authority", headers=peer)).status_code == 404
    assert (await client.delete(f"{base}/load-authorizations/{grant['id']}", headers=peer)).status_code == 404
    assert (await client.delete(f"/api/environments/{other_env}/load-authorizations/{grant['id']}", headers=headers)).status_code == 404
    (await client.delete(f"{base}/load-authorizations/{grant['id']}", headers=headers)).raise_for_status()
    assert (await authority())["load_authorizations"] == []
    async with get_admin_session() as db:
        assert (await db.get(LoadAuthorization, UUID(grant["id"]))).revoked_at is not None


@pytest.mark.asyncio
async def test_a_load_test_needs_a_domain_proof_that_still_holds_today(workspaces, monkeypatch):
    client, [(org, _, env, headers), _] = workspaces
    base, asked, present = f"/api/environments/{env}", [], True

    async def lookup(host, token):
        asked.append((host, token))
        return present, "synthetic"

    monkeypatch.setattr(service, "verify_domain_dns_txt", lookup)
    async with get_admin_session() as db:
        row = await db.get(Environment, env)
        row.is_verified = True
        db.add(DomainVerification(org_id=org, environment_id=env, method="dns_txt", token="synthetic", status="verified",
                                  target_host=row.origin_host, verified_at=datetime.now(UTC)))
    (await client.post(f"{base}/sandbox-attest", headers=headers, json={
        "confirmed_non_production": True, "attestation_statement": "Synthetic test only"})).raise_for_status()

    async def allow():
        return (await client.post(f"{base}/load-authorizations", headers=headers, json={"owner_name": "Test only"})).status_code

    assert await allow() == 200 and not asked, "a proof from today needs no second lookup"
    async with get_admin_session() as db:
        await db.execute(update(DomainVerification).where(DomainVerification.environment_id == env)
                         .values(verified_at=datetime.now(UTC) - timedelta(hours=25)))
    assert await allow() == 200 and len(asked) == 1
    present = False
    assert await allow() == 403 and len(asked) == 2
    async with get_admin_session() as db:
        row = await db.get(Environment, env)
        assert await service.has_current_authority(db, row), "ordinary reads keep their 30 days"
