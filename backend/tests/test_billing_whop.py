"""Synthetic Whop webhook signatures and offline Anthropic tariff checks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from unittest.mock import patch

import httpx
import pytest
from backend.app.billing.ledger import whop_full_refund
from backend.app.billing.whop import WebhookSignatureError, WhopBillingProvider, verify_whop_webhook_signature
from backend.app.config import Settings, get_settings
from backend.app.llm.gateway import calculate_cost_usd
from fastapi import HTTPException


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


def test_anthropic_list_rates_include_cached_tokens_in_context_tier() -> None:
    assert calculate_cost_usd("claude-haiku-5-5", 5000, 250, cache_read_tokens=3000) == 0.000655
    assert calculate_cost_usd("claude-haiku-5-5", 110000, 1000, cache_write_tokens=10000) == 0.06375
    assert calculate_cost_usd("claude-haiku-5-5", 1000, 100, cache_read_tokens=100000) == 0.00575
    with pytest.raises(ValueError, match="No verified Anthropic tariff"):
        calculate_cost_usd("unknown-model", 1000, 100)


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", [True, False])
async def test_checkout_uses_account_variant_and_sandbox_omits_loopback_redirect(sandbox: bool) -> None:
    settings = Settings(
        app_env="test", whop_env="sandbox" if sandbox else "production",
        whop_api_key="synthetic", whop_company_id="biz_test",
        whop_plan_map_json='{"builder":{"whop_plan_id":"plan_test"}}',
    )
    return_url = "http://localhost:3000/settings/billing" if sandbox else "https://app.example.test/settings/billing"
    expected_host = "sandbox-api.whop.com" if sandbox else "api.whop.com"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == expected_host
        assert request.url.path == "/api/v1/checkout_configurations"
        body = json.loads(request.content)
        assert (body["account_id"], body["variant_id"], body["mode"]) == ("biz_test", "plan_test", "payment")
        assert "company_id" not in body and "plan_id" not in body
        assert body.get("redirect_url") == (None if sandbox else return_url)
        assert body["metadata"]["crowdlens_link_nonce"] == "bound-intent"
        host = "sandbox.whop.com" if sandbox else "whop.com"
        return httpx.Response(200, json={"id": "ch_test", "purchase_url": f"https://{host}/checkout/ch_test"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with patch("backend.app.billing.whop.get_settings", return_value=settings), patch(
        "backend.app.billing.whop.httpx.AsyncClient", return_value=client,
    ):
        checkout = await WhopBillingProvider().create_checkout(
            org_id="org", user_id="user", plan_slug="builder", customer_email="user@example.test",
            return_url=return_url, link_nonce="bound-intent",
        )
    assert checkout.checkout_id == "ch_test" and checkout.sandbox is sandbox


@pytest.mark.asyncio
async def test_production_checkout_rejects_insecure_return_url_before_provider() -> None:
    settings = Settings(
        app_env="test", whop_env="production", whop_api_key="synthetic", whop_company_id="biz_test",
        whop_plan_map_json='{"builder":{"whop_plan_id":"plan_test"}}',
    )
    with patch("backend.app.billing.whop.get_settings", return_value=settings), patch(
        "backend.app.billing.whop.httpx.AsyncClient",
    ) as client, pytest.raises(HTTPException, match="HTTPS application return URL"):
        await WhopBillingProvider().create_checkout(
            org_id="org", user_id="user", plan_slug="builder", customer_email="user@example.test",
            return_url="http://localhost:3000/settings/billing", link_nonce="bound-intent",
        )
    client.assert_not_called()


def test_whop_full_refund_uses_total_including_tax_and_requires_settlement() -> None:
    receipt = {"status": "paid", "substatus": "refunded", "currency": "usd",
               "subtotal": 49, "tax_amount": 8.82, "total": 57.82, "refunded_amount": 57.82}
    assert whop_full_refund(receipt)
    assert not whop_full_refund({**receipt, "refunded_amount": 49})
    assert not whop_full_refund({**receipt, "substatus": "succeeded"})
    assert not whop_full_refund({**receipt, "refunded_amount": {"amount": "57.82", "currency": "cad"}})
    assert whop_full_refund({**receipt, "refunded_amount": {"amount": "57.82", "currency": "usd"}})


@pytest.mark.asyncio
async def test_whop_scheduled_cancellation_and_full_refund_wire_contract() -> None:
    settings = Settings(app_env="test", whop_env="sandbox", whop_api_key="synthetic", whop_company_id="biz_test")
    methods = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "sandbox-api.whop.com"
        methods.append((request.method, request.url.path))
        if request.method == "GET":
            assert dict(request.url.params) == {"account_id": "biz_test"}
            return httpx.Response(200, json={"id": "pay_123"})
        if request.method == "PATCH":
            assert json.loads(request.content) == {"cancel_at_period_end": True}
        else:
            assert json.loads(request.content) == {}
        return httpx.Response(200, json={"id": "pay_123"})

    transport = httpx.MockTransport(handler)
    make_client = httpx.AsyncClient
    with patch("backend.app.billing.whop.get_settings", return_value=settings), patch(
        "backend.app.billing.whop.httpx.AsyncClient", side_effect=lambda **kwargs: make_client(transport=transport, **kwargs),
    ):
        provider = WhopBillingProvider()
        await provider.retrieve_payment("pay_123")
        await provider.cancel_subscription("mem_123")
        await provider.refund_payment("pay_123")
        with pytest.raises(ValueError, match="Invalid Whop payment identity"):
            await provider.refund_payment("pay_unscoped/other")
    assert methods == [("GET", "/api/v1/payments/pay_123"), ("PATCH", "/api/v1/memberships/mem_123"),
                       ("POST", "/api/v1/payments/pay_123/refund")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "ended"), [("canceled", True), ("expired", True), ("completed", True), ("past_due", False), ("active", False)])
async def test_a_membership_that_already_ended_counts_as_cancelled(monkeypatch, status, ended):
    monkeypatch.setattr(get_settings(), "whop_api_key", "synthetic")

    def answer(request):
        return httpx.Response(422) if request.method == "PATCH" else httpx.Response(200, json={"id": "mem_123", "status": status})

    make_client = httpx.AsyncClient
    with patch("backend.app.billing.whop.httpx.AsyncClient", side_effect=lambda **kwargs: make_client(transport=httpx.MockTransport(answer), **kwargs)):
        if ended:
            assert (await WhopBillingProvider().cancel_subscription("mem_123"))["status"] == status
        else:
            with pytest.raises(HTTPException):
                await WhopBillingProvider().cancel_subscription("mem_123")
