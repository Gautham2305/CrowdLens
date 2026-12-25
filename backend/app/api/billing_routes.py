"""Whop commercial billing, plans, credit ledger, checkout, cancellation & signed webhooks."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.auth.capabilities import require_capability
from backend.app.auth.service import TENANT_DB, AuthContext
from backend.app.billing.entitlements import dispute_hold, resolve_access
from backend.app.billing.ledger import (
    process_whop_webhook_idempotently,
    reconcile_whop_payment_receipt,
    refund_fraction,
    whop_full_refund,
    whop_refund_notification_payment,
)
from backend.app.billing.whop import WebhookSignatureError, WhopBillingProvider
from backend.app.config import get_settings
from backend.app.db.models import (
    BillingWebhookEvent,
    CreditLedgerEntry,
    Subscription,
    WhopAccountLink,
)
from backend.app.db.session import get_service_session, get_tenant_session

router = APIRouter(tags=["billing"])


class CheckoutRequest(BaseModel):
    plan_slug: str
    return_path: str = "/settings/billing"


@router.get("/api/billing/plans")
async def get_billing_plans() -> dict[str, Any]:
    s = get_settings()
    return {
        "provider": "whop",
        "sandbox": s.whop_env == "sandbox",
        "plans": {slug: {key: value for key, value in plan.items() if key != "whop_plan_id"}
                  for slug, plan in s.billing_plans.items()},
    }


@router.get("/api/billing/summary")
async def get_billing_summary(
    auth: AuthContext = Depends(require_capability("billing.view")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    access = await resolve_access(db, auth.org.id)
    held = await dispute_hold(db, auth.org.id)
    subs = (await db.execute(select(Subscription).order_by(Subscription.created_at.desc()))).scalars().all()
    ledger = (
        await db.execute(
            select(CreditLedgerEntry).order_by(CreditLedgerEntry.created_at.desc()).limit(50)
        )
    ).scalars().all()
    links = (await db.execute(select(WhopAccountLink))).scalars().all()
    s = get_settings()
    return {
        "provider": "whop",
        "whop_env": s.whop_env,
        "whop_configured": bool(s.whop_api_key and s.whop_webhook_secret),
        "plan_slug": access.plan_slug,
        "entitlements": {"max_agents": access.max_agents, "schedules": access.schedules},
        "credit_balance": auth.org.credit_balance,
        "dispute_hold": held,
        "spendable_credits": 0 if held else auth.org.credit_balance,
        "credit_debt": auth.org.credit_debt,
        "reserved_credits": auth.org.reserved_credits,
        "linked_whop_accounts": [
            {"whop_user_id": link.whop_user_id, "whop_username": link.whop_username, "whop_email": link.whop_email}
            for link in links
        ],
        "subscriptions": [
            {
                "id": str(sub.id),
                "external_membership_id": sub.external_membership_id,
                "plan_slug": sub.plan_slug,
                "status": sub.status,
                "cancel_at_period_end": sub.cancel_at_period_end,
                "created_at": sub.created_at.isoformat(),
            }
            for sub in subs
        ],
        "ledger": [
            {
                "id": str(e.id),
                "entry_type": e.entry_type,
                "delta": e.delta,
                "balance_after": e.balance_after,
                "description": e.description,
                "created_at": e.created_at.isoformat(),
            }
            for e in ledger
        ],
    }


@router.post("/api/billing/checkout")
async def create_whop_checkout(
    body: CheckoutRequest,
    auth: AuthContext = Depends(require_capability("billing.manage")),
) -> dict[str, Any]:
    s = get_settings()
    provider = WhopBillingProvider()
    return_path = body.return_path
    if (len(return_path) > 512 or not return_path.startswith("/") or return_path.startswith("//")
            or "\\" in return_path or any(ord(char) < 32 for char in return_path)):
        return_path = "/settings/billing"
    nonce = secrets.token_urlsafe(24)
    res = await provider.create_checkout(
        org_id=str(auth.org.id),
        user_id=str(auth.user.id),
        plan_slug=body.plan_slug,
        customer_email=auth.user.email,
        return_url=f"{s.app_base_url}{return_path}",
        link_nonce=nonce,
    )
    try:
        checkout_url = urlsplit(res.checkout_url)
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="The checkout provider returned an invalid checkout.") from exc
    expected_host = "sandbox.whop.com" if s.whop_env == "sandbox" else "whop.com"
    if (
        not res.checkout_id or len(res.checkout_id) > 128 or checkout_url.scheme != "https"
        or checkout_url.netloc != expected_host or res.sandbox != (s.whop_env == "sandbox")
    ):
        raise HTTPException(status_code=502, detail="The checkout provider returned an invalid checkout.")
    async with get_tenant_session(auth.org.id) as db:
        if not await db.scalar(select(func.public.cl_checkout(
            auth.session_id, hashlib.sha256(nonce.encode()).hexdigest(), res.checkout_id,
            s.billing_plans[body.plan_slug]["whop_plan_id"], body.plan_slug,
        ))):
            raise HTTPException(status_code=403, detail="Checkout authorization is no longer active.")
    return {
        "provider": res.provider,
        "checkout_id": res.checkout_id,
        "checkout_url": res.checkout_url,
        "plan_slug": res.plan_slug,
        "sandbox": res.sandbox,
    }


@router.get("/api/billing/checkouts/{checkout_id}")
async def get_checkout_state(
    checkout_id: str, auth: AuthContext = Depends(require_capability("billing.view")), db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    """Where one checkout stands. Only a signed provider event moves it to paid, never the customer's return."""
    row = (await db.execute(text("SELECT * FROM public.cl_checkout_state(:checkout)"), {"checkout": checkout_id[:128]})).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Checkout not found")
    return {"checkout_id": checkout_id, "state": row.state, "plan_slug": row.plan_slug, "expires_at": row.expires_at.isoformat(),
            "credit_balance": auth.org.credit_balance}


@router.post("/api/billing/cancel/{subscription_id}")
async def cancel_whop_subscription(
    subscription_id: uuid.UUID,
    auth: AuthContext = Depends(require_capability("billing.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    sub = (
        await db.execute(select(Subscription).where(Subscription.id == subscription_id))
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    provider = WhopBillingProvider()
    await provider.cancel_subscription(sub.external_membership_id)
    sub.cancel_at_period_end = True
    return {"cancelled_at_period_end": True}


@router.post("/api/webhooks/whop")
async def whop_webhook_receiver(request: Request) -> dict[str, Any]:
    raw_body = await request.body()
    provider = WhopBillingProvider()
    try:
        verified = provider.verify_and_parse_webhook(
            raw_body=raw_body,
            headers=dict(request.headers),
        )
    except WebhookSignatureError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    receipt = None
    payment_id = whop_refund_notification_payment(verified, get_settings().whop_company_id)
    if payment_id and verified.data.get("status") not in {"failed", "canceled", "cancelled"}:
        try:
            current = await provider.retrieve_payment(payment_id)
            if current.get("id") == payment_id and (whop_full_refund(current) or refund_fraction(current)):
                receipt = current
        except (HTTPException, ValueError, httpx.HTTPError):
            # The authenticated notification is retained for operator reconciliation.
            pass
    async with get_service_session("billing") as db:
        result = await process_whop_webhook_idempotently(db, event=verified, raw_body=raw_body)
        if receipt is not None and not result.get("conflicting_payload"):
            delivery = await db.get(BillingWebhookEvent, verified.webhook_id)
            if delivery and delivery.status == "pending_reconciliation" and delivery.payment_id == payment_id:
                try:
                    settlement = await reconcile_whop_payment_receipt(db, receipt=receipt)
                except (KeyError, TypeError, ValueError):
                    return {"received": True, **result}
                if settlement.get("duplicate") and not settlement.get("conflicting_payload"):
                    original = await db.get(BillingWebhookEvent, settlement["webhook_id"])
                    accepted = original is not None and original.status in {"processed", "duplicate_economic_event"}
                else:
                    accepted = settlement.get("status") in {"processed", "duplicate_economic_event"}
                if accepted:
                    delivery.status = "reconciled_from_receipt"
                    result.update(status=delivery.status, processed=True)
    return {"received": True, **result}
