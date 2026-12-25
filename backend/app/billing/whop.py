"""Whop official v1 API integration, Standard Webhooks ws_ verifier & marketplace account linking."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from fastapi import HTTPException

from backend.app.billing.provider import CheckoutSessionResult, VerifiedWebhookEvent
from backend.app.config import get_settings

ENDED = frozenset({"canceled", "expired", "completed"})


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

        body: dict[str, Any] = {
            "account_id": self.settings.whop_company_id,
            "variant_id": whop_plan_id,
            "mode": "payment",
            "metadata": {
                "crowdlens_org_id": org_id,
                "crowdlens_user_id": user_id,
                "crowdlens_plan_slug": plan_slug,
                "crowdlens_link_nonce": link_nonce,
                "customer_email": customer_email,
            },
        }
        redirect = urlsplit(return_url)
        loopback = redirect.hostname in {"localhost", "127.0.0.1", "::1"}
        # Whop rejects loopback redirect URLs even when they use HTTPS.
        if self.settings.whop_env != "sandbox" or not loopback:
            if redirect.scheme != "https" or not redirect.hostname or redirect.username or redirect.password:
                raise HTTPException(status_code=503, detail="Whop checkout requires an HTTPS application return URL.")
            body["redirect_url"] = return_url
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{self.settings.whop_base_url}/checkout_configurations",
                headers=self._headers(),
                json=body,
            )
            if resp.status_code not in {200, 201}:
                raise HTTPException(
                    status_code=502,
                    detail=f"Whop checkout configuration failed ({resp.status_code}).",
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
        if not re.fullmatch(r"mem_[A-Za-z0-9]+", external_membership_id):
            raise ValueError("Invalid Whop membership identity.")
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            resp = await client.patch(
                f"{self.settings.whop_base_url}/memberships/{external_membership_id}",
                headers=self._headers(),
                json={"cancel_at_period_end": True},
            )
            if resp.status_code not in {200, 201, 204}:
                if resp.is_client_error:
                    # A membership that has already ended cannot be cancelled again, and needs no cancellation.
                    current = await client.get(f"{self.settings.whop_base_url}/memberships/{external_membership_id}", headers=self._headers())
                    facts = current.json() if current.is_success else {}
                    if isinstance(facts, dict) and facts.get("id") == external_membership_id and facts.get("status") in ENDED:
                        return {"status": facts["status"]}
                raise HTTPException(
                    status_code=502,
                    detail=f"Whop membership cancel failed ({resp.status_code}).",
                )
            return resp.json() if resp.content else {"status": "cancel_at_period_end"}

    async def retrieve_payment(self, external_payment_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"pay_[A-Za-z0-9]+", external_payment_id):
            raise ValueError("Invalid Whop payment identity.")
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            response = await client.get(
                f"{self.settings.whop_base_url}/payments/{external_payment_id}", headers=self._headers(),
                params={"account_id": self.settings.whop_company_id},
            )
            if not response.is_success:
                raise HTTPException(status_code=502, detail=f"Whop payment retrieval failed ({response.status_code}).")
            receipt = response.json()
        if not isinstance(receipt, dict) or receipt.get("id") != external_payment_id:
            raise HTTPException(status_code=502, detail="Whop returned the wrong payment identity.")
        return receipt

    async def list_payments(self, *, created_after: str, max_pages: int = 20) -> list[dict[str, Any]]:
        """Newest first. Used to find settlements whose webhook never arrived."""
        found: list[dict[str, Any]] = []
        cursor = None
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            for _ in range(max_pages):
                params: dict[str, Any] = {"account_id": self.settings.whop_company_id, "mode": "account_sales",
                                          "created_after": created_after, "first": 50}
                if cursor:
                    params["after"] = cursor
                response = await client.get(f"{self.settings.whop_base_url}/payments", headers=self._headers(), params=params)
                if not response.is_success:
                    raise HTTPException(status_code=502, detail=f"Whop payment listing failed ({response.status_code}).")
                page = response.json()
                if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                    raise HTTPException(status_code=502, detail="Whop returned an unexpected payment listing.")
                found += [item for item in page["data"] if isinstance(item, dict)]
                info = page.get("page_info") or {}
                cursor = info.get("end_cursor")
                if not info.get("has_next_page") or not cursor:
                    return found
        raise HTTPException(status_code=502, detail="Whop payment listing exceeded the page limit.")

    async def refund_payment(self, external_payment_id: str, reason: str = "") -> dict[str, Any]:
        if not re.fullmatch(r"pay_[A-Za-z0-9]+", external_payment_id):
            raise ValueError("Invalid Whop payment identity.")
        body = {"metadata": {"crowdlens_reason": reason[:200]}} if reason else {}
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            resp = await client.post(
                f"{self.settings.whop_base_url}/payments/{external_payment_id}/refund",
                headers=self._headers(),
                json=body,
            )
            if resp.status_code not in {200, 201}:
                raise HTTPException(
                    status_code=502,
                    detail=f"Whop refund failed ({resp.status_code}).",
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
                raise HTTPException(status_code=401, detail="Whop OAuth exchange failed.")
            tok = resp.json()
            me_resp = await client.get(
                f"{self.settings.whop_base_url}/me",
                headers={"Authorization": f"Bearer {tok['access_token']}", "Api-Version-Date": self.settings.whop_api_version_date},
            )
            me_resp.raise_for_status()
            return {"tokens": tok, "profile": me_resp.json()}

    async def verify_marketplace_user_token(self, whop_user_token: str) -> dict[str, Any]:
        settings = self.settings
        if not (settings.whop_app_id and settings.whop_token_issuer and settings.whop_token_public_key):
            raise HTTPException(status_code=503, detail="Marketplace sign-in is unavailable.")
        published = settings.whop_token_public_key.strip()
        try:
            # Whop publishes its key as a JWK. A PEM key works too.
            claims = jwt.decode(
                whop_user_token, jwt.PyJWK.from_json(published).key if published.startswith("{") else published, algorithms=["ES256"],
                audience=settings.whop_app_id, issuer=settings.whop_token_issuer,
                options={"require": ["exp", "iat", "iss", "aud", "sub"], "strict_aud": True},
            )
        except (jwt.PyJWTError, ValueError, TypeError) as exc:
            raise HTTPException(status_code=401, detail="Invalid marketplace identity.") from exc
        if (not isinstance(claims["sub"], str) or not claims["sub"].strip()
                or claims["sub"].strip() != claims["sub"] or len(claims["sub"]) > 128
                or not claims["sub"].isprintable()
                or type(claims["iat"]) is not int or type(claims["exp"]) is not int
                or claims["iat"] >= claims["exp"]
                or claims.get("azp", settings.whop_app_id) != settings.whop_app_id):
            raise HTTPException(status_code=401, detail="Missing marketplace identity.")
        return {"id": claims["sub"]}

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
