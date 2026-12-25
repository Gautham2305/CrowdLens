"""Bounds on what one client can send. They run before any route, session lookup or body parsing."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.app.config import get_settings
from backend.app.db.session import _session_factory, get_app_engine
from backend.app.telemetry import REFUSED

logger = logging.getLogger("crowdlens")
MAX_BODY = 1_000_000


@dataclass(frozen=True)
class Rule:
    name: str
    methods: frozenset[str] | None
    path: re.Pattern[str]
    limit: int
    seconds: int = 60
    # Shared rules count in the database, so adding a replica does not raise the limit.
    shared: bool = True


READS = frozenset(("GET", "HEAD", "OPTIONS"))
WRITES = frozenset(("POST", "PUT", "PATCH", "DELETE"))
RULES = (
    Rule("sign_in", None, re.compile(r"/api/auth/(google|whop|test-session|run-token)"), 40),
    Rule("companion", None, re.compile(r"/api/public/"), 120),
    # The payment provider sends bursts after an outage, and each message carries its own signature.
    Rule("webhook", WRITES, re.compile(r"/api/webhooks/"), 1200),
    Rule("report", READS, re.compile(r"/api/runs/[^/]+/export/(html|pdf)"), 30),
    Rule("write", WRITES, re.compile(r"/api/"), 240),
    Rule("read", READS, re.compile(r"/api/"), 1800, shared=False),
)


def client_network(address: str) -> str:
    """One IPv6 customer holds a whole /64, so a single address would be no limit."""
    try:
        parsed = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return address
    if isinstance(parsed, ipaddress.IPv6Address):
        if parsed.ipv4_mapped:
            return str(parsed.ipv4_mapped)
        return str(ipaddress.ip_network((parsed, 64), strict=False))
    return str(parsed)


class RequestLimits:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._local: OrderedDict[str, int] = OrderedDict()

    def _count_here(self, bucket: str, window: int) -> int:
        key = f"{bucket}:{window}"
        self._local[key] = self._local.get(key, 0) + 1
        while len(self._local) > 20_000:
            self._local.popitem(last=False)
        return self._local[key]

    async def _hits(self, rule: Rule, bucket: str) -> int:
        window = int(time.time() // rule.seconds)
        if rule.shared:
            try:
                async with _session_factory(get_app_engine()).begin() as db:
                    return int(await db.scalar(text("SELECT public.cl_request_hit(:bucket, :seconds)"), {"bucket": bucket, "seconds": rule.seconds}))
            except (SQLAlchemyError, OSError) as error:
                # A sick database must not switch the limit off.
                logger.warning("Shared request limit unavailable (%s)", type(error).__name__)
        return self._count_here(bucket, window)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        rule = next((rule for rule in RULES if (rule.methods is None or scope["method"] in rule.methods) and rule.path.match(scope["path"])), None)
        if rule and get_settings().request_limits:
            source = client_network((scope.get("client") or ("unknown",))[0])
            # Only a digest is kept. The table never holds an address.
            bucket = hashlib.sha256(f"{rule.name}|{source}".encode()).hexdigest()[:40]
            if await self._hits(rule, bucket) > rule.limit:
                REFUSED.labels("rate").inc()
                await _refuse(send, 429, "Too many requests. Try again in a minute.", rule.seconds - int(time.time() % rule.seconds))
                return
        declared = next((value for name, value in scope["headers"] if name == b"content-length"), b"")
        if declared.isdigit() and int(declared) > MAX_BODY:
            REFUSED.labels("size").inc()
            await _refuse(send, 413, "The request body is larger than 1 MB.")
            return
        received, refused, started = 0, False, False

        async def bounded() -> Message:
            """A chunked body has no declared size, so it is counted as it arrives."""
            nonlocal received, refused
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BODY:
                refused = True
                raise _TooLarge
            return message

        async def tracked(message: Message) -> None:
            nonlocal started
            if not refused:
                started = started or message["type"] == "http.response.start"
                await send(message)

        try:
            await self.app(scope, bounded, tracked)
        except _TooLarge:
            pass
        if refused and not started:
            REFUSED.labels("size").inc()
            await _refuse(send, 413, "The request body is larger than 1 MB.")


class _TooLarge(Exception):
    """The body passed the limit while it was read."""


async def _refuse(send: Send, status: int, detail: str, retry: int | None = None) -> None:
    body = json.dumps({"detail": detail}).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    if retry is not None:
        headers.append((b"retry-after", str(max(1, retry)).encode()))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
