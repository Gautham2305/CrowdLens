"""Find settled provider payments that the webhook path missed, and apply each through the same ledger processor."""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import text

from backend.app.billing.ledger import reconcile_whop_payment_receipt
from backend.app.billing.whop import WhopBillingProvider
from backend.app.config import get_settings
from backend.app.db.session import get_admin_session

logger = logging.getLogger("crowdlens")
_REFUNDED = {"refunded", "partially_refunded"}


class Payments(Protocol):
    list_payments: Callable[..., Awaitable[list[dict[str, Any]]]]
    retrieve_payment: Callable[..., Awaitable[dict[str, Any]]]


async def recent_payments(provider: Payments | None = None, *, days: int = 3) -> int:
    settings = get_settings()
    if provider is None:
        if not (settings.whop_api_key and settings.whop_company_id):
            return 0
        provider = WhopBillingProvider()
    since = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    listed = {item["id"]: item for item in await provider.list_payments(created_after=since)
              if isinstance(item.get("id"), str) and item["id"].startswith("pay_") and item.get("status") == "paid"
              and item.get("substatus") in {"succeeded", *_REFUNDED}}
    async with get_admin_session() as db:
        granted = set((await db.scalars(text("SELECT reference_id FROM public.credit_ledger_entries WHERE reference_id = ANY(:refs)"),
                                        {"refs": [f"whop_pay:{key}" for key in listed]})).all())
    applied = 0
    for payment, item in listed.items():
        if item["substatus"] == "succeeded" and f"whop_pay:{payment}" in granted:
            continue
        # The listing says where to look. Only a direct read of the payment can move credits.
        try:
            receipt = await provider.retrieve_payment(payment)
            async with get_admin_session() as db:
                result = await reconcile_whop_payment_receipt(db, receipt=receipt)
            applied += bool(result["processed"] and result["status"] == "processed")
        except (ValueError, KeyError) as exc:
            digest = hashlib.sha256(payment.encode()).hexdigest()[:12]
            logger.warning("Payment %s could not be reconciled (%s)", digest, type(exc).__name__)
    return applied
