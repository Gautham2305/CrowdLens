"""Whop official v1 API integration, Standard Webhooks ws_ verifier & marketplace account linking."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import HTTPException

from backend.app.billing.provider import CheckoutSessionResult, VerifiedWebhookEvent
from backend.app.config import get_settings


class WebhookSignatureError(ValueError):
    """Raised when Whop Standard Webhooks signature or replay timestamp validation fails."""


def verify_whop_webhook_signature(
    *,
    raw_body: bytes,
    headers: dict[str, str],
    secret: str,
    tolerance_seconds: int = 300,
    now_ts: int | None = None,
) -> VerifiedWebhookEvent:
    """Verify Whop Standard Webhooks signature (uses raw UTF-8 bytes of ws_... secret per Whop docs)."""
    if not secret:
        raise WebhookSignatureError("WHOP_WEBHOOK_SECRET is not configured")

    norm_headers = {k.lower(): v for k, v in headers.items()}
    webhook_id = norm_headers.get("webhook-id", "").strip()
    webhook_ts_raw = norm_headers.get("webhook-timestamp", "").strip()
    webhook_sig = norm_headers.get("webhook-signature", "").strip()

    if not webhook_id or not webhook_ts_raw or not webhook_sig:
        raise WebhookSignatureError("Missing required Standard Webhooks headers (webhook-id/timestamp/signature)")

    try:
        ts_int = int(webhook_ts_raw)
    except ValueError as exc:
        raise WebhookSignatureError("Invalid webhook-timestamp integer") from exc

    current_ts = now_ts if now_ts is not None else int(time.time())
    if abs(current_ts - ts_int) > tolerance_seconds:
        raise WebhookSignatureError(
            f"Webhook timestamp outside replay tolerance ({abs(current_ts - ts_int)}s > {tolerance_seconds}s)"
        )

    signed_payload = f"{webhook_id}.{webhook_ts_raw}.".encode() + raw_body
    # Whop quirk: ws_ secrets are signed using raw UTF-8 secret bytes directly (fallback to base64 if whsec_)
    if secret.startswith("whsec_"):
        key_bytes = base64.b64decode(secret[6:])
    else:
        key_bytes = secret.encode("utf-8")

    expected_b64 = base64.b64encode(
        hmac.new(key_bytes, signed_payload, hashlib.sha256).digest()
    ).decode("ascii")

    # Standard Webhooks header may hold multiple space-separated versioned sigs: "v1,<b64> v1,<b64>"
    sig_valid = False
    for part in webhook_sig.split():
        if "," not in part:
            continue
        ver, provided = part.split(",", 1)
        if ver == "v1" and hmac.compare_digest(expected_b64, provided.strip()):
            sig_valid = True
            break

    if not sig_valid:
        raise WebhookSignatureError("Webhook HMAC-SHA256 signature mismatch")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise WebhookSignatureError(f"Malformed JSON webhook body: {exc}") from exc

    event_type = str(payload.get("type") or payload.get("action") or "")
    if not event_type:
        raise WebhookSignatureError("Missing webhook event type")

    return VerifiedWebhookEvent(
        webhook_id=webhook_id,
        timestamp=ts_int,
        event_type=event_type,
        data=dict(payload.get("data") or payload),
    )


class WhopBillingProvider:
    """Official Whop API v1 commercial payment provider (Sandbox + Production)."""

    provider_name = "whop"

    def __init__(self) -> None:
        self.settings = get_settings()

    def _headers(self) -> dict[str, str]:
        if not self.settings.whop_api_key:
            raise HTTPException(
                status_code=503,
                detail="WHOP_API_KEY is not configured. Add your Whop Sandbox or Production API key to .env.",
            )
        return {
            "Authorization": f"Bearer {self.settings.whop_api_key}",
            "Api-Version-Date": self.settings.whop_api_version_date,
            "Content-Type": "application/json",
        }

    async def create_checkout(
        self,
        *,
        org_id: str,
        user_id: str,
        plan_slug: str,
        customer_email: str,
        return_url: str,
        link_nonce: str,
    ) -> CheckoutSessionResult:
        plans = self.settings.billing_plans
        if plan_slug not in plans or plan_slug == "instant_audit":
            raise HTTPException(status_code=400, detail=f"Invalid purchasable plan '{plan_slug}'")

        plan_cfg = plans[plan_slug]
        whop_plan_id = str(plan_cfg.get("whop_plan_id") or "").strip()
        if not whop_plan_id:
            raise HTTPException(
                status_code=503,
                detail=f"Whop plan ID for '{plan_slug}' is not configured in WHOP_PLAN_MAP_JSON.",
            )
        if not self.settings.whop_company_id:
            raise HTTPException(
                status_code=503,
                detail="WHOP_COMPANY_ID is not configured in .env.",
            )

        body = {
            "company_id": self.settings.whop_company_id,
            "plan_id": whop_plan_id,
            "redirect_url": return_url,
            "metadata": {
                "crowdlens_org_id": org_id,
                "crowdlens_user_id": user_id,
                "crowdlens_plan_slug": plan_slug,
                "crowdlens_link_nonce": link_nonce,
                "customer_email": customer_email,
            },
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{self.settings.whop_base_url}/checkout_configurations",
                headers=self._headers(),
                json=body,
            )
            if resp.status_code not in {200, 201}:
                raise HTTPException(
                    status_code=502,
                    detail=f"Whop checkout configuration failed ({resp.status_code}): {resp.text}",
                )
            data = resp.json()

        return CheckoutSessionResult(
            provider="whop",
            checkout_id=str(data.get("id", "")),
            checkout_url=str(data.get("purchase_url") or data.get("url") or ""),
            plan_slug=plan_slug,
            sandbox=(self.settings.whop_env == "sandbox"),
        )

    async def cancel_subscription(self, external_membership_id: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{self.settings.whop_base_url}/memberships/{external_membership_id}/cancel",
                headers=self._headers(),
                json={"cancellation_mode": "at_period_end"},
            )
            if resp.status_code not in {200, 201, 204}:
                raise HTTPException(
                    status_code=502,
                    detail=f"Whop membership cancel failed ({resp.status_code}): {resp.text}",
                )
            return resp.json() if resp.content else {"status": "cancel_at_period_end"}

    async def refund_payment(self, external_payment_id: str, reason: str = "") -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{self.settings.whop_base_url}/payments/{external_payment_id}/refund",
                headers=self._headers(),
                json={"reason": reason or "Customer requested refund"},
            )
            if resp.status_code not in {200, 201}:
                raise HTTPException(
                    status_code=502,
                    detail=f"Whop refund failed ({resp.status_code}): {resp.text}",
                )
            return resp.json()

    def build_whop_oauth_url(self, state: str, redirect_uri: str) -> str:
        if not self.settings.whop_client_id:
            raise HTTPException(status_code=503, detail="WHOP_CLIENT_ID not configured for account linking.")
        base = "https://sandbox.whop.com/oauth" if self.settings.whop_env == "sandbox" else "https://whop.com/oauth"
        params = {
            "client_id": self.settings.whop_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": state,
        }
        return f"{base}?{urlencode(params)}"

    async def exchange_whop_oauth_code(self, code: str, redirect_uri: str) -> dict[str, Any]:
        if not self.settings.whop_client_id or not self.settings.whop_client_secret:
            raise HTTPException(status_code=503, detail="Whop OAuth client credentials not configured.")
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{self.settings.whop_base_url}/oauth/token",
                json={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": self.settings.whop_client_id,
                    "client_secret": self.settings.whop_client_secret,
                    "redirect_uri": redirect_uri,
                },
            )
            if resp.status_code != 200:
                raise HTTPException(status_code=401, detail=f"Whop OAuth exchange failed: {resp.text}")
            tok = resp.json()
            me_resp = await client.get(
                f"{self.settings.whop_base_url}/me",
                headers={"Authorization": f"Bearer {tok['access_token']}", "Api-Version-Date": self.settings.whop_api_version_date},
            )
            me_resp.raise_for_status()
            return {"tokens": tok, "profile": me_resp.json()}

    async def verify_marketplace_user_token(self, whop_user_token: str) -> dict[str, Any]:
        """Verify Whop Marketplace app-view JWT/token passed inside Whop iframe or header."""
        if not self.settings.whop_app_id:
            raise HTTPException(status_code=503, detail="WHOP_APP_ID not configured.")
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{self.settings.whop_base_url}/me",
                headers={
                    "Authorization": f"Bearer {whop_user_token}",
                    "Api-Version-Date": self.settings.whop_api_version_date,
                },
            )
            if resp.status_code != 200:
                raise HTTPException(status_code=401, detail="Invalid Whop marketplace user token")
            return resp.json()

    def verify_and_parse_webhook(
        self,
        *,
        raw_body: bytes,
        headers: dict[str, str],
        tolerance_seconds: int = 300,
    ) -> VerifiedWebhookEvent:
        return verify_whop_webhook_signature(
            raw_body=raw_body,
            headers=headers,
            secret=self.settings.whop_webhook_secret,
            tolerance_seconds=tolerance_seconds,
        )
