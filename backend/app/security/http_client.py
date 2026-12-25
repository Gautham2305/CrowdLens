"""Network-pinned transport for customer-controlled HTTP destinations."""

from __future__ import annotations

import uuid
import zlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx

from backend.app.security.egress_proxy import EgressProxyServer, EgressScopePolicy
from backend.app.security.ssrf import SSRFBlockedError

MIB = 1024 * 1024
MAX_DOCUMENT = 8 * MIB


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
    # The timeout below restarts with each byte, so the connection needs an end of its own.
    proxy.register_run(EgressScopePolicy(
        run_id=run_id, primary_hosts={f"{hostname}:{port}"}, connection_budget=MAX_DOCUMENT, connection_seconds=30,
    ))
    await proxy.start()
    try:
        async with httpx.AsyncClient(
            proxy=proxy.get_proxy_url(run_id), timeout=request_timeout, trust_env=False, follow_redirects=False,
        ) as client:
            yield client
    finally:
        await proxy.stop()


async def read_limited(client: httpx.AsyncClient, url: str, limit: int = MAX_DOCUMENT) -> httpx.Response:
    """Read at most `limit` bytes of the answer, counted after decompression. The rest is left unread."""
    body = bytearray()
    async with client.stream("GET", url, headers={"Accept-Encoding": "gzip"}) as response:
        encoding = response.headers.get("content-encoding", "identity").strip().lower()
        if encoding not in {"", "identity", "gzip", "x-gzip"}:
            raise httpx.DecodingError(f"The server used an encoding that was not offered ({encoding[:20]}).", request=response.request)
        unpack = zlib.decompressobj(wbits=31) if "gzip" in encoding else None
        async for chunk in response.aiter_raw():
            try:
                # One spare byte, because a limit of 0 means "no limit" here.
                body += unpack.decompress(chunk, limit + 1 - len(body)) if unpack else chunk
            except zlib.error as error:
                raise httpx.DecodingError("The compressed answer is damaged.", request=response.request) from error
            if len(body) > limit:
                break
    headers = [(name, value) for name, value in response.headers.multi_items() if name not in {"content-encoding", "content-length"}]
    return httpx.Response(response.status_code, headers=headers, content=bytes(body[:limit]), request=response.request)
