"""Defensive security gates on synthetic requests in the isolated test environment."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from backend.app.config import get_settings
from backend.app.db.models import Environment, LoadAuthorization
from backend.app.detectors.load import compile_har_to_k6
from backend.app.security.policy_gate import PolicyContext, ProposedAction, evaluate_action
from backend.app.security.redactor import redact_evidence_url
from backend.app.verification.service import sign_load_authorization, validate_load_dispatch, verify_domain_meta_tag


def test_load_authorization_validates_owner_signature_window_and_limit():
    now = datetime.now(UTC)
    org_id, env_id = uuid.uuid4(), uuid.uuid4()
    environment = Environment(id=env_id, org_id=org_id, is_verified=True, is_sandbox_attested=True)
    claim = dict(
        org_id=org_id, environment_id=env_id, owner_name="Synthetic", max_vus=4, max_duration_seconds=20,
        window_start=now - timedelta(seconds=5), window_end=now + timedelta(seconds=60),
    )
    grant = LoadAuthorization(**claim, signature=sign_load_authorization(**claim))
    validate_load_dispatch(environment, grant, org_id=org_id, vus=3, duration_seconds=10)
    with pytest.raises(ValueError, match="owned"):
        validate_load_dispatch(environment, grant, org_id=uuid.uuid4(), vus=3, duration_seconds=10)
    with pytest.raises(ValueError, match="limits"):
        validate_load_dispatch(environment, grant, org_id=org_id, vus=5, duration_seconds=10)
    grant.revoked_at = now
    with pytest.raises(ValueError, match="revoked"):
        validate_load_dispatch(environment, grant, org_id=org_id, vus=3, duration_seconds=10)
    claim["window_end"] = now + timedelta(seconds=5)
    nearly_expired = LoadAuthorization(**claim, signature=sign_load_authorization(**claim))
    with pytest.raises(ValueError, match="cannot finish"):
        validate_load_dispatch(environment, nearly_expired, org_id=org_id, vus=3, duration_seconds=10)


def test_generated_load_uses_bounded_same_origin_gets_without_url_values():
    script = compile_har_to_k6(
        har_dicts=[{"log": {"entries": [{"request": {"method": method, "url": url}} for method, url in [
            ("GET", "http://127.0.0.1:8765/fixture?token=synthetic-value"),
            ("POST", "http://127.0.0.1:8765/fixture-other"),
            ("GET", "http://127.0.0.1:8766/unrelated"),
        ]]}}],
        allowed_primary_hosts={"127.0.0.1:8765"}, target_vus=4, duration_seconds=20,
    )
    assert 'http.get("http://127.0.0.1:8765/fixture"' in script
    assert "maxRedirects: 0" in script and "vus: 4, duration: '20s'" in script
    assert "synthetic-value" not in script and "fixture-other" not in script and "unrelated" not in script


def test_observe_mode_treats_controls_as_mutations():
    origin = "https://fixture.example.test"
    context = PolicyContext("observe", {"fixture.example.test"}, set(), False, False)
    assert evaluate_action(ProposedAction("navigate", origin), context).allowed
    assert evaluate_action(ProposedAction("press_key", origin, element_label="Tab"), context).allowed
    assert not evaluate_action(ProposedAction("press_key", origin, element_label="Enter"), context).allowed
    assert not evaluate_action(ProposedAction("click", origin, element_role="checkbox"), context).allowed
    assert not evaluate_action(ProposedAction("hover", origin), context).allowed


def test_evidence_url_omits_query_and_fragment():
    assert redact_evidence_url("https://fixture.example.test/receipt?token=synthetic#private") == "https://fixture.example.test/receipt"


@pytest.mark.asyncio
async def test_domain_verification_uses_local_pinned_transport_without_following_redirects():
    settings = get_settings()
    if settings.app_env != "test" or settings.local_proving_ground_allowlist != "127.0.0.1:8765":
        pytest.skip("Run only with the isolated proving-ground listener.")
    received = []
    content = b'<meta name="crowdlens-verification" content="synthetic-token">'

    async def respond(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            path = headers.split(b" ", 2)[1]
            received.append(path)
            response = (
                b"HTTP/1.1 302 Found\r\nLocation: /valid\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                if path == b"/redirect" else (
                    b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(content)).encode()
                    + b"\r\nConnection: close\r\n\r\n" + content
                )
            )
            writer.write(response)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(respond, "127.0.0.1", 8765)
    async with server:
        allowed, _ = await verify_domain_meta_tag("http://127.0.0.1:8765/valid", "synthetic-token")
        refused, _ = await verify_domain_meta_tag("http://127.0.0.1:8765/redirect", "synthetic-token")
    assert allowed and not refused and received == [b"/valid", b"/redirect"]
def test_playground_scope_only_admits_pinned_static_payloads(monkeypatch):
    from types import SimpleNamespace

    from backend.app.security import validation_scope
    from backend.app.security.apg_diagnostic import APG_PLAYGROUND_ENTRY, APG_PLAYGROUND_FILES

    settings = SimpleNamespace(validation_apg_profile=True, validation_apg_playground_workload=True)
    monkeypatch.setattr(validation_scope, "get_settings", lambda: settings)
    for url, (_, kind, _) in APG_PLAYGROUND_FILES.items():
        assert validation_scope.validation_request_allowed(url, "GET", kind)
        assert not validation_scope.validation_request_allowed(url, "POST", kind)
    assert not validation_scope.validation_request_allowed(APG_PLAYGROUND_ENTRY + "?next=/", "GET", "document")
    assert not validation_scope.validation_request_allowed("https://code.jquery.com/jquery-3.2.1.min.js", "GET", "document")
    assert not validation_scope.validation_request_allowed("https://code.jquery.com/unlisted.js", "GET", "script")
