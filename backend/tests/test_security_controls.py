"""Defensive security gates on synthetic requests in the isolated test environment."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import shutil
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from backend.app.config import get_settings
from backend.app.db.models import Environment, LoadAuthorization
from backend.app.detectors.load import compile_har_to_k6
from backend.app.security.egress_proxy import EgressScopePolicy, isolated_egress_proxy
from backend.app.security.policy_gate import PolicyContext, ProposedAction, evaluate_action
from backend.app.security.process_sandbox import isolated_command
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
    # The key that signs evidence, used directly over the same content, cannot make a permission.
    content = json.dumps([str(org_id), str(env_id), "Synthetic", 4, 20, claim["window_start"].isoformat(), claim["window_end"].isoformat()])
    direct = hmac.new(get_settings().manifest_signing_key.encode(), content.encode(), hashlib.sha256).hexdigest()
    with pytest.raises(ValueError):
        validate_load_dispatch(environment, LoadAuthorization(**claim, signature=direct), org_id=org_id, vus=3, duration_seconds=10)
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


@pytest.mark.asyncio
async def test_the_sandbox_starts_with_a_python_from_any_folder_and_shows_nothing_beside_it(tmp_path, monkeypatch):
    base, moved = Path(sys.base_prefix), tmp_path / "python"
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    (moved / "bin").mkdir(parents=True)
    shutil.copy2(base / "bin" / version, moved / "bin" / version)
    shutil.copytree(base / "lib" / version, moved / "lib" / version, ignore=shutil.ignore_patterns("site-packages", "test", "__pycache__", "idlelib"))
    for library in (base / "lib").glob("libpython*"):
        shutil.copy2(library, moved / "lib" / library.name)
    (tmp_path / "private.txt").write_text("not for a page")
    monkeypatch.setattr(sys, "executable", str(moved / "bin" / version))
    async with isolated_egress_proxy(EgressScopePolicy(run_id="moved", primary_hosts=set())) as (_, proxy):
        command = isolated_command((sys.executable, "-S", "-c", f"import os, sys; sys.exit(os.path.exists({str(tmp_path / 'private.txt')!r}))"),
                                   proxy_socket=proxy, environment={"LD_LIBRARY_PATH": str(moved / "lib")})
        process = await asyncio.create_subprocess_exec(*command)
        assert await process.wait() == 0
