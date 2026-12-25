"""Outbound notifications: queued in the transaction that made them true, delivered later with bounded retries."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
from sqlalchemy import CursorResult, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.db.models import OutboundWebhook
from backend.app.db.session import get_admin_session
from backend.app.security.http_client import pinned_http_client
from backend.app.security.ssrf import SSRFBlockedError
from backend.app.security.vault import decrypt_secret

EVENTS = ("run.completed", "regression.detected")
# Waits after each failure. The last failure abandons the delivery.
BACKOFF = tuple(timedelta(minutes=minutes) for minutes in (1, 5, 30, 120, 480))
_CLAIM = timedelta(minutes=2)


def new_secret() -> str:
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()


def signing_key(secret: str) -> bytes:
    """Secrets issued before server-side generation were customer text and sign as text."""
    return base64.b64decode(secret[6:]) if secret.startswith("whsec_") else secret.encode()


def signature_headers(secret: str, delivery: uuid.UUID, body: bytes, now: datetime) -> dict[str, str]:
    key, stamp = signing_key(secret), str(int(now.timestamp()))
    signed = hmac.new(key, f"{delivery}.{stamp}.".encode() + body, hashlib.sha256).digest()
    return {"Content-Type": "application/json", "User-Agent": "CrowdLens-Webhooks/1",
            "webhook-id": str(delivery), "webhook-timestamp": stamp,
            "webhook-signature": "v1," + base64.b64encode(signed).decode(),
            # Unchanged for receivers written against the original body-only signature.
            "X-CrowdLens-Signature": hmac.new(key, body, hashlib.sha256).hexdigest()}


async def queue_event(db: AsyncSession, *, org_id: uuid.UUID, project_id: uuid.UUID, event: str,
                      subject: uuid.UUID, data: dict[str, Any]) -> int:
    """Record one delivery per subscribed endpoint. A repeated finalisation cannot queue a second one."""
    hooks = await db.scalars(select(OutboundWebhook).where(
        OutboundWebhook.org_id == org_id, OutboundWebhook.project_id == project_id,
        OutboundWebhook.enabled.is_(True), OutboundWebhook.url.startswith("https://"),
    ))
    queued = 0
    for hook in hooks:
        if event not in hook.events:
            continue
        payload = {"event": event, "created_at": datetime.now(UTC).isoformat(), "project_id": str(project_id), **data}
        result = await db.execute(text("""
            INSERT INTO public.webhook_deliveries(org_id, webhook_id, event, dedupe_key, payload)
            VALUES (:org, :hook, :event, :key, CAST(:payload AS jsonb)) ON CONFLICT (webhook_id, dedupe_key) DO NOTHING
        """), {"org": org_id, "hook": hook.id, "event": event, "key": f"{event}:{subject}", "payload": json.dumps(payload)})
        queued += cast(CursorResult[Any], result).rowcount
    return queued


async def deliver_due(*, limit: int = 20, client: Callable[..., Any] = pinned_http_client) -> int:
    """Claim due deliveries first, so a crash while sending delays one attempt and never blocks the table."""
    async with get_admin_session() as db:
        due = (await db.execute(text("""
            UPDATE public.webhook_deliveries d SET attempts = d.attempts + 1,
                next_attempt_at = CURRENT_TIMESTAMP + :claim
            FROM public.webhooks w
            WHERE w.id = d.webhook_id AND d.id IN (
                SELECT id FROM public.webhook_deliveries WHERE status = 'pending' AND next_attempt_at <= CURRENT_TIMESTAMP
                ORDER BY next_attempt_at LIMIT :limit FOR UPDATE SKIP LOCKED)
            RETURNING d.id, d.org_id, d.webhook_id, d.payload, d.attempts, w.url, w.secret_hmac, w.enabled
        """), {"limit": limit, "claim": _CLAIM})).mappings().all()
    await asyncio.gather(*(_deliver(row, client) for row in due))
    return len(due)


async def _deliver(row: Any, client: Callable[..., Any]) -> None:
    status, code, error, gone = "pending", None, None, False
    if not row["enabled"]:
        status, error = "cancelled", "The endpoint was revoked."
    else:
        body = json.dumps(row["payload"], separators=(",", ":"), sort_keys=True).encode()
        try:
            headers = signature_headers(decrypt_secret(row["org_id"], row["secret_hmac"]), row["id"], body, datetime.now(UTC))
            async with asyncio.timeout(15), client(row["url"], request_timeout=8.0) as http, \
                    http.stream("POST", row["url"], content=body, headers=headers) as response:
                code = response.status_code
            if 200 <= code < 300:
                status = "delivered"
            else:
                error, gone = f"The endpoint answered {code}.", code == 410
        except SSRFBlockedError:
            error = "The destination is not permitted."
        except (httpx.HTTPError, TimeoutError, OSError):
            error = "The endpoint could not be reached."
        except Exception as exc:  # A damaged secret must not stop other deliveries.
            error = f"Delivery failed ({type(exc).__name__})."
    if status == "pending" and (gone or row["attempts"] > len(BACKOFF)):
        status = "abandoned"
    delay = BACKOFF[min(row["attempts"], len(BACKOFF)) - 1]
    async with get_admin_session() as db:
        await db.execute(text("""
            UPDATE public.webhook_deliveries SET status = CAST(:status AS text), response_status = :code, last_error = :error,
              delivered_at = CASE WHEN CAST(:status AS text) = 'delivered' THEN CURRENT_TIMESTAMP END,
              next_attempt_at = CURRENT_TIMESTAMP + :delay
            WHERE id = :id AND attempts = :attempts AND status = 'pending'
        """), {"status": status, "code": code, "error": error, "delay": delay, "id": row["id"], "attempts": row["attempts"]})
        if gone:
            await db.execute(text("UPDATE public.webhooks SET enabled = false WHERE id = :id"), {"id": row["webhook_id"]})
