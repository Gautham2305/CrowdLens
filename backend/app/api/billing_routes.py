"""Whop commercial billing, plans, credit ledger, checkout, cancellation & signed webhooks."""

from __future__ import annotations

import secrets
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.auth.service import AuthContext, get_current_auth, get_tenant_db_for_auth
from backend.app.billing.ledger import process_whop_webhook_idempotently
from backend.app.billing.whop import WebhookSignatureError, WhopBillingProvider
from backend.app.config import get_settings
from backend.app.db.models import CreditLedgerEntry, Subscription, WhopAccountLink
from backend.app.db.session import get_admin_session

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
        "plans": s.billing_plans,
    }


@router.get("/api/billing/summary")
async def get_billing_summary(
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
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
        "plan_slug": auth.org.plan_slug,
        "credit_balance": auth.org.credit_balance,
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
    auth: AuthContext = Depends(get_current_auth),
) -> dict[str, Any]:
    s = get_settings()
    provider = WhopBillingProvider()
    return_path = body.return_path if body.return_path.startswith("/") else "/settings/billing"
    res = await provider.create_checkout(
        org_id=str(auth.org.id),
        user_id=str(auth.user.id),
        plan_slug=body.plan_slug,
        customer_email=auth.user.email,
        return_url=f"{s.app_base_url}{return_path}",
        link_nonce=secrets.token_hex(12),
    )
    return {
        "provider": res.provider,
        "checkout_id": res.checkout_id,
        "checkout_url": res.checkout_url,
        "plan_slug": res.plan_slug,
        "sandbox": res.sandbox,
    }


@router.post("/api/billing/cancel/{subscription_id}")
async def cancel_whop_subscription(
    subscription_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    sub = (
        await db.execute(select(Subscription).where(Subscription.id == subscription_id))
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    provider = WhopBillingProvider()
    res = await provider.cancel_subscription(sub.external_membership_id)
    sub.cancel_at_period_end = True
    return {"cancelled_at_period_end": True, "provider_response": res}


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

    async with get_admin_session() as db:
        result = await process_whop_webhook_idempotently(db, event=verified, raw_body=raw_body)
    return {"received": True, **result}
