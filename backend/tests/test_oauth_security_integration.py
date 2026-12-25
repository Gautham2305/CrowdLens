"""Test browser binding and authorization using only synthetic provider callbacks."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from backend.app.api import auth_routes
from backend.app.auth.challenges import issue_oauth_challenge
from backend.app.config import Settings, get_settings
from backend.app.db.models import OAuthChallenge
from backend.app.db.session import get_admin_engine, get_admin_session, reset_engines
from backend.app.main import app
from sqlalchemy import select, text, update

pytestmark = pytest.mark.integration


@pytest.fixture
async def browser_clients(monkeypatch):
    settings = get_settings()
    if settings.app_env != "test" or not settings.database_admin_url.endswith("@127.0.0.1:55439/phase0_crowdlens"):
        pytest.skip("Run only with the disposable PostgreSQL test launcher.")
    reset_engines()
    monkeypatch.setattr(settings, "google_client_id", "synthetic-id")
    monkeypatch.setattr(settings, "google_client_secret", "synthetic-fixture-key")
    async with get_admin_session() as db:
        assert await db.scalar(text("SELECT current_database()")) == "phase0_crowdlens"
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.app_base_url) as first,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.app_base_url) as second,
    ):
        yield first, second
    await get_admin_engine().dispose()
    reset_engines()


@pytest.mark.asyncio
async def test_google_checks_initiating_cookie_expiry_and_single_use(browser_clients, monkeypatch):
    first, second = browser_clients
    calls = []

    async def synthetic_exchange(code, verifier):
        calls.append((code, verifier))
        return {"email": f"{uuid.uuid4().hex}@example.test", "sub": uuid.uuid4().hex, "email_verified": True}

    monkeypatch.setattr(auth_routes, "exchange_google_code", synthetic_exchange)
    response = await first.get("/api/auth/google/start", params={"redirect_to": "/projects"})
    assert response.status_code == 200
    state = parse_qs(urlsplit(response.json()["authorize_url"]).query)["state"][0]
    assert state.count(".") == 0
    async with get_admin_session() as db:
        challenge = (await db.scalars(select(OAuthChallenge))).one()
        assert challenge.verifier and challenge.verifier not in response.json()["authorize_url"]
    path = "/api/auth/google/callback"
    params = {"code": "synthetic-code", "state": state}
    assert (await second.get(path, params=params)).status_code == 400
    second.cookies.set(auth_routes.OAUTH_STATE_COOKIE, "unrelated-browser")
    assert (await second.get(path, params=params)).status_code == 400
    assert calls == []

    replies = await asyncio.gather(first.get(path, params=params), first.get(path, params=params))
    assert sorted(reply.status_code for reply in replies) == [302, 400]
    assert len(calls) == 1 and calls[0][1] == challenge.verifier

    expired, nonce = await issue_oauth_challenge("google", verifier="synthetic-verifier")
    async with get_admin_session() as db:
        await db.execute(update(OAuthChallenge).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    second.cookies.set(auth_routes.OAUTH_STATE_COOKIE, nonce)
    assert (await second.get(path, params={"code": "synthetic-code", "state": expired})).status_code == 400
    assert len(calls) == 1

    # A person who refuses at Google comes back in a browser, and needs a page to try again.
    person = {"Accept": "text/html,application/xhtml+xml"}
    refused = await second.get(path, params={"error": "access_denied", "state": expired}, headers=person)
    assert refused.status_code == 302 and refused.headers["location"].endswith("/login?error=1")
    assert "set-cookie" not in refused.headers and (await second.get("/api/auth/me")).status_code == 401
    assert (await second.get(path, params={"error": "access_denied"})).status_code == 400


@pytest.mark.asyncio
async def test_whop_link_requires_initiating_session_and_existing_link_for_login(browser_clients, monkeypatch):
    first, second = browser_clients
    calls = []
    email = f"{uuid.uuid4().hex}@example.test"
    whop_uid = f"synthetic-{uuid.uuid4().hex}"

    class SyntheticWhop:
        def build_whop_oauth_url(self, *, state, redirect_uri):
            return f"https://whop.example.test/authorize?state={state}"

        async def exchange_whop_oauth_code(self, *, code, redirect_uri):
            calls.append(code)
            return {"profile": {"id": whop_uid, "email": email}, "tokens": {"access_token": "synthetic-token"}}

        async def verify_marketplace_user_token(self, _token):
            return {"id": whop_uid, "email": email}

    monkeypatch.setattr(auth_routes, "WhopBillingProvider", SyntheticWhop)
    who_a = await first.post("/api/auth/test-session", json={"email": email})
    await second.post("/api/auth/test-session", json={"email": f"{uuid.uuid4().hex}@example.test"})
    origin = get_settings().app_base_url
    link_start = "/api/auth/whop/connect"
    assert (await first.post(link_start)).status_code == 403
    assert (await first.post(link_start, headers={"Origin": "https://unrelated.example.test"})).status_code == 403
    headers = {"Origin": origin}
    marketplace = "/api/auth/whop/marketplace-session"
    assert (await first.post(marketplace, headers=headers, json={"whop_user_token": "fixture"})).status_code == 403
    start = await first.post(link_start, headers=headers)
    assert start.status_code == 200
    state = parse_qs(urlsplit(start.json()["authorize_url"]).query)["state"][0]
    second.cookies.set(auth_routes.WHOP_STATE_COOKIE, first.cookies.get(auth_routes.WHOP_STATE_COOKIE))
    params = {"code": "synthetic-code", "state": state}
    callback = "/api/auth/whop/callback"
    assert (await second.get(callback, params=params)).status_code == 400
    assert calls == []
    assert (await first.get(callback, params=params)).status_code == 302
    assert (await first.get(callback, params=params)).status_code == 400 and calls == ["synthetic-code"]
    logged_in = await first.post(marketplace, headers=headers, json={"whop_user_token": "fixture"})
    assert logged_in.status_code == 200 and logged_in.json()["org_id"] == who_a.json()["org_id"]


def test_production_requires_persisted_keys(monkeypatch):
    for name in ("SESSION_SECRET", "VAULT_MASTER_KEY", "MANIFEST_SIGNING_KEY"):
        monkeypatch.delenv(name, raising=False)
    config = Settings(
        _env_file=None, app_env="production", service_role="api", google_client_id="synthetic", google_client_secret="synthetic",
        whop_api_key="synthetic", whop_webhook_secret="synthetic",
    )
    assert config.admin_email_set == set()
    with pytest.raises(RuntimeError, match="SESSION_SECRET"):
        config.validate_production_readiness()
