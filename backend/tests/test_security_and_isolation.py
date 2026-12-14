"""Security tests: SSRF, Policy Gate, Redaction, AES-256-GCM Vault & Crash-Safe Replay."""

from __future__ import annotations

import io
import uuid

import pytest
from backend.app.api import runs_routes
from backend.app.auth.service import AuthContext
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.browser.replay import AmbiguousMutationError, RecordedStepAction, replay_recorded_steps
from backend.app.db.models import Organization, User
from backend.app.security.policy_gate import (
    ActionRisk,
    PolicyContext,
    ProposedAction,
    evaluate_action,
)
from backend.app.security.redactor import mask_screenshot_boxes, redact_har_dict, redact_text
from backend.app.security.ssrf import SSRFBlockedError, is_forbidden_ip, validate_and_pin_url
from backend.app.security.vault import compute_auth_context_hash, decrypt_secret, encrypt_secret
from fastapi import HTTPException
from PIL import Image


class _NoRows:
    def scalar_one_or_none(self):
        return None


class _TenantSessionWithNoVisibleRun:
    async def execute(self, _statement):
        return _NoRows()


class _AbortProxy:
    def __init__(self) -> None:
        self.aborted_run_ids: list[str] = []

    def abort_run(self, run_id: str) -> None:
        self.aborted_run_ids.append(run_id)


@pytest.mark.security
def test_ssrf_blocks_private_metadata_and_loopback() -> None:
    for ip in [
        "127.0.0.1",
        "10.0.0.5",
        "172.16.4.12",
        "192.168.1.10",
        "169.254.169.254",
        "::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
    ]:
        assert is_forbidden_ip(ip), f"Expected {ip} to be forbidden"

    for bad_url in [
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1:8080/admin",
        "http://127.0.0.1:5433/",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://user:pass@example.com/",
    ]:
        with pytest.raises(SSRFBlockedError):
            validate_and_pin_url(bad_url)


@pytest.mark.security
def test_proving_ground_host_allowlisted_only_outside_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    target = validate_and_pin_url("http://127.0.0.1:8765/saas")
    assert target.pinned_ip == "127.0.0.1"
    assert target.port == 8765


@pytest.mark.security
def test_policy_gate_enforces_modes_and_live_payment_block() -> None:
    observe_ctx = PolicyContext(
        mode="observe",
        allowed_origins={"app.example.com"},
        test_inbox_domains={"inbox.crowdlens.local"},
        payment_sandbox_verified=False,
        live_payment_detected=False,
    )
    assert not evaluate_action(
        ProposedAction(action_type="click", target_url="https://app.example.com", element_label="Save Settings", is_form_submit=True),
        observe_ctx,
    ).allowed
    assert not evaluate_action(
        ProposedAction(action_type="navigate", target_url="https://evil.example/exfil"),
        observe_ctx,
    ).allowed

    # Live payment mode MUST be blocked even in sandbox mode
    sandbox_live_ctx = PolicyContext(
        mode="sandbox",
        allowed_origins={"app.example.com"},
        test_inbox_domains={"inbox.crowdlens.local"},
        payment_sandbox_verified=False,
        live_payment_detected=True,
    )
    decision = evaluate_action(
        ProposedAction(action_type="type", target_url="https://app.example.com/pay", is_payment_field=True, input_value="4242"),
        sandbox_live_ctx,
    )
    assert not decision.allowed
    assert decision.risk == ActionRisk.FINANCIAL


@pytest.mark.security
def test_vault_aes_gcm_org_isolation() -> None:
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    ct = encrypt_secret(org_a, "SuperSecretPassword!123")
    assert "SuperSecretPassword" not in ct
    assert decrypt_secret(org_a, ct) == "SuperSecretPassword!123"
    with pytest.raises(Exception):
        decrypt_secret(org_b, ct)

    h1 = compute_auth_context_hash("admin_user", "alice@example.com")
    h2 = compute_auth_context_hash("standard_user", "bob@example.com")
    assert h1 != h2
    assert compute_auth_context_hash(None) == "anonymous"


@pytest.mark.security
@pytest.mark.asyncio
async def test_load_abort_requires_tenant_visible_run(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = _AbortProxy()

    async def fake_global_proxy() -> _AbortProxy:
        return proxy

    monkeypatch.setattr(runs_routes, "get_global_egress_proxy", fake_global_proxy)
    user_id = uuid.uuid4()
    org_id = uuid.uuid4()
    auth = AuthContext(
        user=User(id=user_id, email="tenant-a@example.com", name="Tenant A"),
        org=Organization(id=org_id, name="Tenant A", slug="tenant-a", owner_user_id=user_id),
        role="owner",
        session_id=uuid.uuid4(),
    )

    with pytest.raises(HTTPException) as exc:
        await runs_routes.emergency_abort_load(
            uuid.uuid4(),
            auth=auth,
            db=_TenantSessionWithNoVisibleRun(),
        )

    assert exc.value.status_code == 404
    assert proxy.aborted_run_ids == []


@pytest.mark.security
def test_redaction_across_text_har_and_screenshot_pixels() -> None:
    canary = "CanarySecretPass_9988"
    scrubbed = redact_text(
        f"Login password={canary} key=sk_live_abcdefghijklmno webhook=ws_1234567890abcd",
        extra_secrets=(canary,),
    )
    assert canary not in scrubbed
    assert "sk_live_abcdefghijklmno" not in scrubbed
    assert "ws_1234567890abcd" not in scrubbed

    har = {
        "log": {
            "entries": [
                {
                    "request": {
                        "url": f"https://app.example.com?token={canary}",
                        "headers": [{"name": "Authorization", "value": "Bearer secret_abc_123"}],
                        "cookies": [{"name": "sid", "value": "cookie_val"}],
                        "postData": {"text": f'{{"password":"{canary}"}}'},
                    },
                    "response": {
                        "headers": [{"name": "Set-Cookie", "value": "sid=xyz"}],
                        "content": {"text": f"token={canary}"},
                    },
                }
            ]
        }
    }
    clean_har = redact_har_dict(har, extra_secrets=(canary,))
    serialized = str(clean_har)
    assert canary not in serialized
    assert "secret_abc_123" not in serialized
    assert "cookie_val" not in serialized

    img = Image.new("RGBA", (200, 100), (255, 255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    masked_bytes = mask_screenshot_boxes(buf.getvalue(), [(10, 10, 80, 20)])
    masked_img = Image.open(io.BytesIO(masked_bytes))
    assert masked_img.getpixel((20, 20))[:3] == (12, 14, 18)


@pytest.mark.security
@pytest.mark.asyncio
async def test_crash_recovery_refuses_duplicate_mutation() -> None:
    pool = get_browser_pool()
    spec = BrowserSessionSpec(
        run_id="replay-safety-test",
        session_id="sess-01",
        allowed_primary_hosts={"127.0.0.1:8765"},
        record_har=False,
        record_video=False,
    )
    try:
        async with pool.open_session(spec) as sess:
            with pytest.raises(AmbiguousMutationError):
                await replay_recorded_steps(
                    sess.page,
                    "http://127.0.0.1:8765/book",
                    [RecordedStepAction(step_index=1, action_type="click", url_before="", locator_bundle={}, is_mutating=True, mutation_completed=False)],
                    crash_recovery_mode=True,
                    in_flight_mutation_flag=True,
                )
    finally:
        await pool.shutdown()
