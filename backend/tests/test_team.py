"""People join, change role and leave. Every step goes through the real API and database roles."""
import asyncio
from uuid import uuid4

import httpx
import pytest
from backend.app.auth.service import upsert_google_user_and_create_session
from backend.app.config import get_settings
from backend.app.db.session import get_admin_session, get_tenant_session
from backend.app.main import app
from backend.app.orchestrator import liveness
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.asyncio


async def person(client, email=None):
    email = email or f"{uuid4().hex}@example.test"
    body = (await client.post("/api/auth/test-session", json={"email": email})).raise_for_status().json()
    client.cookies.clear()
    return email, {"Authorization": f"Bearer {body['token']}"}


async def me(client, headers):
    return (await client.get("/api/auth/me", headers=headers)).raise_for_status().json()


async def invite(client, owner, email, role="member"):
    answer = await client.post("/api/team/invitations", headers=owner, json={"email": email, "role": role})
    return answer.raise_for_status().json()["link"].split("/join#")[1]


async def test_a_person_joins_works_and_leaves_and_each_change_applies_at_once(workspaces):
    client, [(org, project, env, owner), (_, _, _, stranger)] = workspaces
    email, guest = await person(client)
    home = (await me(client, guest))["organization"]["id"]
    token = await invite(client, owner, email.upper())
    listed = (await client.get("/api/team", headers=owner)).raise_for_status().json()
    assert [item["email"] for item in listed["invitations"]] == [email] and token not in str(listed)

    wrong = await client.post("/api/team/join", headers=stranger, json={"token": token})
    assert wrong.status_code == 403 and "another email address" in wrong.json()["detail"]
    assert (await client.get(f"/api/projects/{project}", headers=guest)).status_code == 404
    (await client.post("/api/team/join", headers=guest, json={"token": token})).raise_for_status()
    account = await me(client, guest)
    assert account["organization"]["id"] == str(org) and account["membership_role"] == "member"
    assert {item["id"]: item["role"] for item in account["workspaces"]} == {str(org): "member", home: "owner"}
    assert (await client.get(f"/api/projects/{project}", headers=guest)).status_code == 200
    assert (await client.post("/api/team/join", headers=guest, json={"token": token})).status_code == 404, "a link works once"

    # A member sees no addresses of colleagues, spends nothing and invites nobody.
    assert (await client.get("/api/team", headers=guest)).status_code == 403
    assert (await client.post("/api/runs", headers=guest, json={"environment_id": str(env), "agent_count": 1})).status_code == 403
    assert (await client.post("/api/team/invitations", headers=guest, json={"email": "x@example.test", "role": "admin"})).status_code == 403

    people = (await client.get("/api/team", headers=owner)).json()["members"]
    guest_id = next(item["id"] for item in people if item["email"] == email)
    owner_id = next(item["id"] for item in people if item["you"])
    assert (await client.patch(f"/api/team/members/{guest_id}", headers=owner, json={"role": "owner"})).status_code == 422
    (await client.patch(f"/api/team/members/{guest_id}", headers=owner, json={"role": "admin"})).raise_for_status()
    assert (await client.get("/api/auth/me", headers=guest)).status_code == 401, "a new role needs a new sign-in"
    _, guest = await person(client, email)
    account = await me(client, guest)
    assert account["organization"]["id"] == str(org) and account["membership_role"] == "admin", "sign-in returns to the last workspace"
    assert len((await client.get("/api/team", headers=guest)).raise_for_status().json()["members"]) == 2
    assert (await client.patch(f"/api/team/members/{guest_id}", headers=guest, json={"role": "member"})).status_code == 403
    assert (await client.delete(f"/api/team/members/{owner_id}", headers=guest)).status_code == 403
    assert (await client.delete(f"/api/team/members/{owner_id}", headers=owner)).status_code == 409

    (await client.post(f"/api/team/open/{home}", headers=guest)).raise_for_status()
    assert (await me(client, guest))["membership_role"] == "owner"
    assert (await client.get(f"/api/projects/{project}", headers=guest)).status_code == 404
    (await client.post(f"/api/team/open/{org}", headers=guest)).raise_for_status()
    assert (await client.post(f"/api/team/open/{org}", headers=stranger)).status_code == 404
    (await client.delete(f"/api/team/members/{guest_id}", headers=guest)).raise_for_status()
    assert (await client.get("/api/auth/me", headers=guest)).status_code == 401
    _, guest = await person(client, email)
    assert (await me(client, guest))["organization"]["id"] == home
    async with get_admin_session() as db:
        events = (await db.scalars(text("SELECT action FROM audit_logs WHERE org_id = :org AND action LIKE 'member.%' ORDER BY created_at"),
                                   {"org": org})).all()
    assert events == ["member.invited", "member.joined", "member.role", "member.removed"]


async def test_invitations_end_when_withdrawn_replaced_expired_or_full(workspaces):
    client, [(org, _, _, owner), (_, _, _, other)] = workspaces
    email, guest = await person(client)

    async def join(token):
        return (await client.post("/api/team/join", headers=guest, json={"token": token})).status_code

    first = await invite(client, owner, email)
    second = await invite(client, owner, email)
    assert await join(first) == 404, "a second invitation replaces the first"
    waiting = (await client.get("/api/team", headers=owner)).json()["invitations"][0]["id"]
    assert (await client.delete(f"/api/team/invitations/{waiting}", headers=other)).status_code == 404
    (await client.delete(f"/api/team/invitations/{waiting}", headers=owner)).raise_for_status()
    assert await join(second) == 404
    third = await invite(client, owner, email)
    async with get_admin_session() as db:
        await db.execute(text("UPDATE workspace_invitations SET expires_at = CURRENT_TIMESTAMP - interval '1 minute' WHERE org_id = :org AND ended_at IS NULL"), {"org": org})
    assert await join(third) == 404 and not (await client.get("/api/team", headers=owner)).json()["invitations"]
    for address in ("nobody", "two words@example.test", "a@b"):
        assert (await client.post("/api/team/invitations", headers=owner, json={"email": address, "role": "member"})).status_code == 422

    answers = await asyncio.gather(*(client.post("/api/team/invitations", headers=owner, json={
        "email": f"p{index}@example.test", "role": "member"}) for index in range(30)))
    assert sorted(answer.status_code for answer in answers) == [200] * 24 + [409] * 6

    async with get_admin_session() as db:
        await db.execute(text("UPDATE workspace_invitations SET ended_at = CURRENT_TIMESTAMP - interval '31 days' WHERE org_id = :org"), {"org": org})
    await liveness.tidy()
    async with get_admin_session() as db:
        assert await db.scalar(text("SELECT count(*) FROM workspace_invitations WHERE org_id = :org"), {"org": org}) == 0


async def test_the_tenant_role_cannot_add_people_by_itself(workspaces):
    _, [(org, _, _, _), _] = workspaces
    for statement in ("INSERT INTO workspace_invitations(org_id, email, role, token_hash) VALUES (:org, 'a@example.test', 'admin', repeat('a', 64))",
                      "SELECT token_hash FROM workspace_invitations WHERE org_id = :org",
                      "UPDATE memberships SET role = 'member' WHERE org_id = :org", "SELECT * FROM cl_acting_owner(:org)"):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with get_tenant_session(org) as db:
                await db.execute(text(statement), {"org": org})


async def test_a_real_sign_in_skips_a_workspace_that_is_closing(workspaces, monkeypatch):
    client, [(org, _, _, owner), _] = workspaces
    monkeypatch.setattr(get_settings(), "admin_emails", "")
    email, identity = f"{uuid4().hex}@example.test", uuid4().hex

    async def sign_in():
        user, workspace, token = await upsert_google_user_and_create_session(email=email, name="Guest", google_sub=identity, avatar_url=None)
        return user, workspace, {"Authorization": f"Bearer {token}"}

    _, home, guest = await sign_in()
    (await client.post("/api/team/join", headers=guest, json={"token": await invite(client, owner, email)})).raise_for_status()
    assert (await sign_in())[1].id == org
    async with get_admin_session() as db:
        await db.execute(text("UPDATE organizations SET status = 'closing' WHERE id = :org"), {"org": org})
    assert (await sign_in())[1].id == home.id
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test.local") as visitor:
        assert (await visitor.post("/api/team/join", json={"token": "x" * 40})).status_code == 401
