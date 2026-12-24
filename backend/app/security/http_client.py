"""Network-pinned transport for customer-controlled HTTP destinations."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx

from backend.app.security.egress_proxy import EgressProxyServer, EgressScopePolicy
from backend.app.security.ssrf import SSRFBlockedError


def http_origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise SSRFBlockedError("Invalid HTTP destination.")
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


@asynccontextmanager
async def pinned_http_client(url: str, *, request_timeout: float) -> AsyncIterator[httpx.AsyncClient]:
    _, hostname, port = http_origin(url)
    proxy = EgressProxyServer()
    run_id = uuid.uuid4().hex
    proxy.register_run(EgressScopePolicy(run_id=run_id, primary_hosts={f"{hostname}:{port}"}))
    await proxy.start()
    try:
        async with httpx.AsyncClient(
            proxy=proxy.get_proxy_url(run_id), timeout=request_timeout, trust_env=False, follow_redirects=False,
        ) as client:
            yield client
    finally:
        await proxy.stop()
