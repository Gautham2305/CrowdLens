"""Exercise actual ASGI, PostgreSQL and role transitions in the disposable launcher."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from backend.app.auth.service import SESSION_COOKIE_NAME, hash_session_token
from backend.app.config import get_settings
from backend.app.db.models import AuditLog, Membership, UserSession
from backend.app.db.session import get_admin_session
from backend.app.main import create_app
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from backend.tests.test_stage4_routes import ROUTES
from sqlalchemy import select

pytestmark = pytest.mark.asyncio


async def test_production_cookie_flags(monkeypatch):
    from backend.app.auth.service import set_session_cookie
    from fastapi import Response
    monkeypatch.setattr(get_settings(), "app_env", "production")
    response = Response()
    set_session_cookie(response, "fake")
    name, *flags = response.headers["set-cookie"].split("; ")
    assert name == "__Host-crowdlens_session=fake"
    assert set(flags) == {"HttpOnly", "Secure", "Path=/", "SameSite=lax", "Max-Age=1209600"}


async def test_restricted_checkout_and_tenant_retention(workspaces):
    from backend.app.db.session import _assert_restricted_connection, get_tenant_session
    from sqlalchemy import event, text
    from sqlalchemy.ext.asyncio import create_async_engine
    client, [(org, _, _, owner), (peer, _, _, _)] = workspaces
    # Only the workspaces fixture's private, guarded database is reachable here.
    privileged = create_async_engine(get_settings().database_admin_url)
    event.listen(privileged.sync_engine, "checkout", _assert_restricted_connection)
    try:
        with pytest.raises(RuntimeError, match="must enforce row security"):
            async with privileged.connect():
                pytest.fail("Control-plane connection admitted")
    finally:
        await privileged.dispose()
    async with get_tenant_session(peer) as db:
        before = await db.scalar(text("SELECT retention_days FROM organizations"))
        assert before is not None
    days = 61 if before != 61 else 62
    response = await client.patch("/api/settings/organization", json={"retention_days": days}, headers=owner)
    assert response.status_code == 200
    for workspace, expected in [(org, days), (peer, before)]:
        async with get_tenant_session(workspace) as db:
            assert (await db.execute(text("SELECT id, retention_days FROM organizations"))).all() == [(workspace, expected)]


async def test_origin_checks_all_mutations_and_preflight():
    trusted = get_settings().app_base_url.rstrip("/")
    blocked = trusted + ".invalid"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test") as client:
        for route in ROUTES:
            method, url = route.split()
            if method == "GET":
                continue
            response = await client.request(method, url, headers={"Origin": blocked})
            assert response.status_code == 403 and "access-control-allow-origin" not in response.headers, route
            assert response.json()["detail"] == "Untrusted request origin."
        for origin, expected in [(trusted, 200), (blocked, 400), ("null", 400)]:
            response = await client.options("/api/projects", headers={"Origin": origin,
                                            "Access-Control-Request-Method": "POST"})
            assert response.status_code == expected
            assert response.headers.get("access-control-allow-origin") == (trusted if expected == 200 else None)
        client.cookies.set(SESSION_COOKIE_NAME, "synthetic")
        for headers in [[], [("Origin", "null")], [("Referer", "https://[")],
                        [("Origin", trusted), ("Origin", blocked)], [("Referer", blocked + "/x")]]:
            assert (await client.post("/api/disabled", headers=headers)).status_code == 403
        for headers in [{"Origin": trusted}, {"Referer": trusted + "/form"}]:
            assert (await client.post("/api/disabled", headers=headers)).status_code == 404


async def login(client, email):
    response = await client.post("/api/auth/test-session", json={"email": email})
    client.cookies.clear()
    return {"Authorization": "Bearer " + response.raise_for_status().json()["token"]}


async def test_logout_idle_absolute_and_privilege_rotation(workspaces, monkeypatch):
    client, [(org_id, _, _, first), (_, _, _, peer)] = workspaces
    endpoint = "/api/auth/me"
    email = (await client.get(endpoint, headers=first)).raise_for_status().json()["user"]["email"]
    second = await login(client, email)
    assert (await client.post("/api/auth/logout", headers=first)).status_code == 200
    assert (await client.get(endpoint, headers=first)).status_code == 401
    await client.post("/api/auth/logout?all_devices=true", headers=first)
    assert (await client.get(endpoint, headers=second)).status_code == 200
    third = await login(client, email)
    cookie = f"{SESSION_COOKIE_NAME}=" + second["Authorization"][7:]
    assert (await client.post("/api/auth/logout?all_devices=true",
            headers={"Cookie": cookie, "Origin": get_settings().app_base_url.rstrip("/")})).status_code == 200
    for headers in (second, third):
        assert (await client.get(endpoint, headers=headers)).status_code == 401

    for attr, age in (("updated_at", 9), ("expires_at", 1)):
        headers = await login(client, email)
        async with get_admin_session() as db:
            digest = hash_session_token(headers["Authorization"][7:])
            session = await db.scalar(select(UserSession).filter_by(token_hash=digest))
            setattr(session, attr, datetime.now(UTC) - timedelta(hours=age))
        assert (await client.get(endpoint, headers=headers)).status_code == 401
    for role in ("member", "owner"):
        old = await login(client, email)
        async with get_admin_session() as db:
            membership = await db.scalar(select(Membership).filter_by(org_id=org_id))
            membership.role = role
        assert (await client.get(endpoint, headers=old)).status_code == 401
        fresh = await login(client, email)
        assert (await client.get(endpoint, headers=fresh)).status_code == 200
        assert (await client.get("/api/billing/summary", headers=fresh)).status_code == (403 if role == "member" else 200)
    monkeypatch.setattr(get_settings(), "admin_emails", email)
    admin = await login(client, email)
    assert (await client.get(endpoint, headers=fresh)).status_code == 401
    assert (await client.get(endpoint, headers=admin)).status_code == 200
    assert (await client.get(endpoint, headers=peer)).status_code == 200


async def test_every_admin_action_audited_and_revoked(workspaces, monkeypatch):
    client, [(_, _, env, owner), _] = workspaces
    email = f"{uuid4().hex}@example.test"
    monkeypatch.setattr(get_settings(), "admin_emails", email)
    headers = await login(client, email)
    routes = [key for key, gate in ROUTES.items() if gate == "require_admin"]
    from backend.app.api.admin_routes import router
    names = {(method, route.path): route.name for route in router.routes for method in route.methods}
    async with get_admin_session() as db:
        current = await db.scalar(select(UserSession).filter_by(token_hash=hash_session_token(headers["Authorization"][7:])))
        user_id = current.user_id
    needs_body = {"/api/admin/billing/reconcile", "/api/admin/billing/close-event", "/api/admin/credits/adjustments"}
    expected = []
    for route in routes:
        method, path = route.split()
        url = path.format(job_id=uuid4(), run_id=uuid4(), adjustment_id=uuid4(), decision="approve")
        response = await client.request(method, url, headers=headers)
        assert response.status_code == (200 if method == "GET" else 422 if path in needs_body else 404), route
        expected.append((names[method, path], method))
    run = (await client.post("/api/runs", headers=owner,
                             json={"environment_id": str(env), "agent_count": 1})).raise_for_status().json()
    stop = f"/api/admin/runs/{run['id']}/emergency-kill"
    assert (await client.post(stop, headers=headers)).json() == {"killed": True, "cancel_requested": True}
    assert (await client.post(stop, headers=headers)).status_code == 409
    expected.extend([("admin_emergency_kill", "POST")] * 2)
    monkeypatch.setattr(get_settings(), "admin_emails", "")
    for route in routes:
        method, path = route.split()
        url = path.format(job_id=uuid4(), run_id=uuid4(), adjustment_id=uuid4(), decision="approve")
        assert (await client.request(method, url, headers=headers)).status_code == 403
    async with get_admin_session() as db:
        logs = list(await db.scalars(select(AuditLog).filter_by(user_id=user_id, action="admin.authorized")))
        assert sorted((log.resource_id, log.details_json["method"]) for log in logs) == sorted(expected)
        assert sum(log.details_json.get("run_id") == run["id"] for log in logs) == 2
        session = await db.get(UserSession, current.id)
        session.created_at = datetime.now(UTC) - timedelta(minutes=16)
    monkeypatch.setattr(get_settings(), "admin_emails", email)
    assert (await client.get("/api/admin/overview", headers=headers)).status_code == 403


async def test_ci_single_launch_and_revocation(workspaces, monkeypatch):
    from backend.app.auth import run_grant
    client, [(_, _, env, owner), (_, _, peer_env, _)] = workspaces
    session = owner["Authorization"][7:]
    cookie = {"Cookie": f"{SESSION_COOKIE_NAME}={session}", "Origin": get_settings().app_base_url.rstrip("/")}
    grant = "/api/auth/run-token"
    body = {"environment_id": str(env), "agent_count": 1}
    foreign = dict(body, environment_id=str(peer_env))
    assert (await client.post(grant, headers=cookie, json=foreign)).status_code == 404
    issued = (await client.post(grant, headers=cookie, json=body)).raise_for_status().json()
    assert issued["expires_in"] == 3600
    bearer = {"Authorization": "Bearer " + issued["token"]}
    with monkeypatch.context() as production:
        production.setattr(get_settings(), "app_env", "production")
        assert (await client.get("/api/auth/me", headers=owner)).status_code == 401
        assert (await client.post("/api/auth/logout", headers=owner)).status_code == 401
        assert (await client.get("/api/auth/me", headers=cookie | owner)).status_code == 401
    for path in ("/api/projects", "/api/runs", "/api/billing/summary", f"/api/runs/{uuid4()}"):
        assert (await client.get(path, headers=bearer)).status_code == 403, path
    assert (await client.post(grant, headers=bearer, json=body)).status_code == 403
    for invalid in (foreign, dict(body, agent_count=2), dict(body, baseline_run_id=str(uuid4()))):
        assert (await client.post("/api/runs", headers=bearer, json=invalid)).status_code == 403
    run = (await client.post("/api/runs", headers=bearer, json=body)).raise_for_status().json()
    retry = await client.post("/api/runs", headers=bearer | {"Idempotency-Key": str(uuid4())}, json=body)
    assert retry.raise_for_status().json()["id"] == run["id"]
    report = f"/api/runs/{run['id']}"
    assert (await client.get(report, headers=bearer)).status_code == 200
    assert (await client.post(report + "/cancel", headers=bearer)).status_code == 403
    with monkeypatch.context() as expired:
        expired.setattr(run_grant, "TTL_SECONDS", -1)
        assert (await client.get(report, headers=bearer)).status_code == 401
    assert (await client.post("/api/auth/logout", headers=cookie)).status_code == 200
    assert (await client.get(report, headers=bearer)).status_code == 401
