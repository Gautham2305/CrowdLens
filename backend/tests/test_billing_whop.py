"""Whop webhook signature verification (ws_ raw-byte HMAC), timestamp replay, idempotency & SpendTracker."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from backend.app.billing.whop import WebhookSignatureError, verify_whop_webhook_signature
from backend.app.llm.gateway import BudgetExceededError, LLMCallResult, SpendTracker, calculate_cost_usd


def _sign_whop_payload(webhook_id: str, ts: int, body: bytes, secret: str) -> dict[str, str]:
    msg = f"{webhook_id}.{ts}.".encode() + body
    sig_b64 = base64.b64encode(hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).digest()).decode("ascii")
    return {
        "webhook-id": webhook_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": f"v1,{sig_b64}",
        "content-type": "application/json",
    }


def test_whop_webhook_signature_valid_and_rejects_tampering_and_replay() -> None:
    secret = "ws_test_crowdlens_secret_987654321"
    body = json.dumps({"type": "payment.succeeded", "data": {"id": "pay_123", "metadata": {"crowdlens_org_id": "00000000-0000-0000-0000-000000000001"}}}).encode("utf-8")
    now = int(time.time())
    headers = _sign_whop_payload("msg_abc123", now, body, secret)

    evt = verify_whop_webhook_signature(raw_body=body, headers=headers, secret=secret, now_ts=now)
    assert evt.webhook_id == "msg_abc123"
    assert evt.event_type == "payment.succeeded"

    # Tampered body fails
    with pytest.raises(WebhookSignatureError):
        verify_whop_webhook_signature(raw_body=body + b" ", headers=headers, secret=secret, now_ts=now)

    # Expired replay timestamp fails (>300s)
    with pytest.raises(WebhookSignatureError):
        verify_whop_webhook_signature(raw_body=body, headers=headers, secret=secret, now_ts=now + 305)

    # Wrong secret fails
    with pytest.raises(WebhookSignatureError):
        verify_whop_webhook_signature(raw_body=body, headers=headers, secret="ws_wrong_secret", now_ts=now)


def test_anthropic_cost_calculation_and_spend_guard_caps() -> None:
    # Haiku 5.5: $0.10/M input, $0.50/M output, $0.01/M cache read
    c = calculate_cost_usd("claude-haiku-5-5", input_tokens=5000, output_tokens=250, cache_read_tokens=3000)
    assert abs(c - (0.0005 + 0.000125 + 0.00003)) < 1e-6

    tracker = SpendTracker(experiment_cap_usd=20.0, run_cap_usd=4.50)
    res = LLMCallResult(
        text="{}",
        parsed={},
        model="claude-sonnet-5-5",
        provider="anthropic",
        input_tokens=1000,
        cache_write_tokens=0,
        cache_read_tokens=0,
        output_tokens=100,
        cost_usd=4.60,
        latency_ms=120,
    )
    tracker.record(org_id="o1", run_id="r1", bucket="inference", result=res)
    with pytest.raises(BudgetExceededError):
        tracker.check_before_call("r1")
