"""Keyless regression controls for the commercial release boundaries."""

import asyncio
import csv
import io
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import jwt
import pytest
from backend.app.api.runs_routes import CompanionSubmitRequest
from backend.app.auth.capabilities import require_capability
from backend.app.billing.ledger import apply_credit_delta
from backend.app.billing.whop import WhopBillingProvider
from backend.app.main import create_app
from backend.app.orchestrator.queue import DurableJobQueue
from backend.app.reporting.exporters import generate_csv_export
from backend.app.security.egress_proxy import EgressProxyServer, EgressScopePolicy
from backend.app.security.ssrf import SSRFBlockedError, validate_and_pin_url
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException


@pytest.mark.asyncio
async def test_anonymous_surfaces_and_membership():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test") as client:
        for method, url, status in [
            # GET /runs/{run_id} still owns this path shape, with no POST handler.
            ("POST", "/api/runs/instant-audit", 405),
            ("GET", f"/api/audit/{uuid4()}", 404),
            ("GET", "/api/public/companion/unknown", 404),
            ("POST", "/api/public/companion/unknown/submit", 422),
            ("DELETE", "/api/auth/account", 401),
        ]:
            response = await client.request(method, url, headers={"X-Forwarded-For": "192.0.2.1"})
            assert response.status_code == status
            assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    with pytest.raises(HTTPException):
        await require_capability("run.manage")(SimpleNamespace(role="member"))
    with pytest.raises(ValueError):
        CompanionSubmitRequest(participant_label="A", completed=True, duration_seconds=3, stuck_step_url="x" * 2049)


@pytest.mark.asyncio
async def test_marketplace_requires_signed_app_bound_identity():
    key = ec.generate_private_key(ec.SECP256R1())
    provider = WhopBillingProvider()
    provider.settings = SimpleNamespace(whop_app_id="app_local", whop_token_issuer="https://identity.invalid",
                                        whop_token_public_key=jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
    now = int(time.time())
    claims = dict(iss="https://identity.invalid", sub="user_local", aud="app_local", iat=now, exp=now+60)
    for override in [dict(aud="other"), dict(exp=now-1), dict(iss="other"), dict(sub=""),
                     dict(sub=" user_local"), dict(azp="other"), dict(iat=True), dict(aud=["app_local","other"])]:
        token = jwt.encode({**claims, **override}, key, algorithm="ES256")
        with pytest.raises(HTTPException):
            await provider.verify_marketplace_user_token(token)
    stranger = ec.generate_private_key(ec.SECP256R1())
    for forged in (jwt.encode(claims, stranger, algorithm="ES256"), jwt.encode(claims, "", algorithm="none")):
        with pytest.raises(HTTPException):
            await provider.verify_marketplace_user_token(forged)
    token = jwt.encode(claims, key, algorithm="ES256")
    assert await provider.verify_marketplace_user_token(token) == {"id": "user_local"}


def test_export_cells_and_proxy_authority():
    finding = dict(severity="low", confidence=0.1, category="functional", engine="functional",
                   title="  =1+1", summary="\t@value", provenance="candidate")
    row = list(csv.reader(io.StringIO(generate_csv_export([finding]))))[1]
    assert row[6] == "'  =1+1" and row[9] == "'\t@value"
    proxy = EgressProxyServer()
    proxy.register_run(EgressScopePolicy(run_id="local", primary_hosts=set()))
    assert proxy._extract_run_id({}) is None
    for url in ["https://[64:ff9b::808:808]/", "https://[2002:808:808::1]/",
                "https://[2001:0:808:808::1]/", "https://example.invalid:8443/"]:
        with pytest.raises(SSRFBlockedError):
            validate_and_pin_url(url)


def test_debt_after_spend_and_release():
    org = SimpleNamespace(credit_balance=108, credit_debt=0)
    assert apply_credit_delta(org, -120) == -12
    assert (org.credit_balance, org.credit_debt) == (0, 12)
    assert apply_credit_delta(org, 8) == -4
    assert apply_credit_delta(org, 5) == 1
    assert (org.credit_balance, org.credit_debt) == (1, 0)


@pytest.mark.asyncio
async def test_worker_loses_health_on_queue_failure(monkeypatch, tmp_path):
    queue = DurableJobQueue()
    monkeypatch.setattr("backend.app.orchestrator.queue._IDLE_RETRY_SECONDS", .02)
    failures = []

    async def outage():
        failures.append(1)
        raise ConnectionError("isolated test outage")

    monkeypatch.setattr(queue, "claim_next_job", outage)
    marker = tmp_path / "liveness"
    marker.touch()
    queue.start_background()
    try:
        with pytest.raises(RuntimeError, match="queue loop stopped"):
            await asyncio.wait_for(queue.supervise(asyncio.Event(), marker), timeout=5)
    finally:
        await queue.stop_background()
    assert not marker.exists()
    assert len(failures) == 5
