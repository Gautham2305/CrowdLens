"""Local network-level SSRF, DNS-rebinding, scope and emergency kill-switch egress proxy.

Playwright browsers AND k6 load workers route through this HTTP/HTTPS CONNECT proxy,
enforcing target isolation on top-level navigations, HTTP redirects, subresources,
WebSockets, and load-test traffic at socket connection time.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from backend.app.security.redactor import redact_evidence_url, redact_observed_secrets
from backend.app.security.ssrf import PinnedTarget, SSRFBlockedError, destination_in_scope, validate_and_pin_url

MIB = 2**20
MAX_VISITS = 128


@dataclass
class EgressScopePolicy:
    run_id: str
    primary_hosts: set[str]
    third_party_allowlist: set[str] = field(default_factory=set)
    max_requests_per_second: int = 200
    aborted: bool = False
    blocked_events: list[dict[str, str]] = field(default_factory=list)
    # A target decides how much it sends. These bounds decide how much one session accepts.
    download_budget: int = 256 * MIB
    upload_budget: int = 32 * MIB
    connection_budget: int = 48 * MIB
    connection_seconds: float = 900
    idle_seconds: float = 30
    limits: set[str] = field(default_factory=set)
    on_limit: Callable[[str], None] | None = None

    def reached(self, limit: str) -> None:
        if limit not in self.limits:
            self.limits.add(limit)
            if self.on_limit is not None:
                self.on_limit(limit)


class WorkerNetworkLease:
    """Track proxies created by one worker claim, including specialist child tasks."""

    def __init__(self) -> None:
        self._bindings: dict[tuple[EgressProxyServer, str], EgressScopePolicy] = {}
        self.closed = False

    async def run(self, handler, job):
        token = _network_lease.set(self)
        try:
            with redact_observed_secrets():
                return await handler(job)
        finally:
            self.revoke()
            _network_lease.reset(token)

    def bind(self, server: EgressProxyServer, policy: EgressScopePolicy) -> None:
        if self.closed:
            raise RuntimeError("The worker network lease ended.")
        self._bindings[server, policy.run_id] = policy

    def revoke(self) -> None:
        self.closed = True
        for (server, key), policy in self._bindings.items():
            # A newly registered policy with the same run ID belongs to a different lifetime.
            if server._policies.get(key) is policy:
                server.unregister_run(key)
        self._bindings.clear()


_network_lease: ContextVar[WorkerNetworkLease | None] = ContextVar("network_lease", default=None)


class EgressProxyServer:
    """Async TCP HTTP/CONNECT proxy enforcing pinned IPs, scope rules, rate limits, and kill switch."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.host = host
        self._dedicated_socket = False
        self.port = port
        self._server: asyncio.AbstractServer | None = None
        self._secrets: dict[str, str] = {}
        self._policies: dict[str, EgressScopePolicy] = {}
        self._active_writers: dict[str, set[asyncio.StreamWriter]] = defaultdict(set)
        self._visits: Counter[str] = Counter()
        self._rps_windows: dict[str, list[float]] = defaultdict(list)

    def register_run(self, policy: EgressScopePolicy) -> str:
        """Register or safely merge a run scope policy without clearing abort flags or blocked logs."""
        existing = self._policies.get(policy.run_id)
        lease = _network_lease.get()
        if lease is not None:
            lease.bind(self, existing or policy)
        if existing is not None:
            existing.primary_hosts |= policy.primary_hosts
            existing.third_party_allowlist |= policy.third_party_allowlist
            return policy.run_id
        self._secrets[policy.run_id] = secrets.token_urlsafe(32)
        self._policies[policy.run_id] = policy
        return policy.run_id

    def abort_run(self, run_id: str) -> None:
        """Trigger emergency kill switch: block new connections & sever active sockets immediately."""
        policy = self._policies.get(run_id)
        if policy:
            policy.aborted = True
        for writer in list(self._active_writers.get(run_id, set())):
            with contextlib.suppress(Exception):
                writer.close()

    def unregister_run(self, run_id: str) -> list[dict[str, str]]:
        self.abort_run(run_id)
        self._secrets.pop(run_id, None)
        policy = self._policies.pop(run_id, None)
        self._active_writers.pop(run_id, None)
        self._rps_windows.pop(run_id, None)
        return list(policy.blocked_events) if policy else []

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        sockets = self._server.sockets
        if not sockets:
            raise RuntimeError("Failed to bind egress proxy socket")
        self.port = int(sockets[0].getsockname()[1])
        return self.port

    async def stop(self) -> None:
        for run_id in list(self._active_writers.keys()):
            self.abort_run(run_id)
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def password_for(self, run_id: str) -> str:
        return self._secrets[run_id]

    def get_proxy_url(self, run_id: str) -> str:
        return f"http://{run_id}:{self.password_for(run_id)}@{self.host}:{self.port}"

    def _extract_run_id(self, headers: dict[str, str]) -> str | None:
        auth = headers.get("proxy-authorization", "")
        if auth.lower().startswith("basic "):
            import base64

            with contextlib.suppress(Exception):
                decoded = base64.b64decode(auth.split(" ", 1)[1]).decode("utf-8")
                run_id, value = decoded.split(":", 1)
                if run_id in self._secrets and secrets.compare_digest(value, self._secrets[run_id]):
                    return run_id
            return None
        if auth or "x-crowdlens-run-id" in headers:
            return None
        if self._dedicated_socket and len(self._policies) == 1:
            return next(iter(self._policies.keys()))
        return None

    async def _check_policy_and_pin(self, run_id: str | None, url: str) -> PinnedTarget:
        if not run_id or run_id not in self._policies:
            raise SSRFBlockedError("Unregistered run proxy session")
        policy = self._policies[run_id]
        if policy.aborted:
            raise SSRFBlockedError("Run aborted by emergency kill switch")

        # RPS throttle
        now = time.monotonic()
        win = [t for t in self._rps_windows[run_id] if now - t < 1.0]
        if len(win) >= policy.max_requests_per_second:
            raise SSRFBlockedError("Egress rate limit exceeded")
        win.append(now)
        self._rps_windows[run_id] = win

        allowed_hosts = policy.primary_hosts | policy.third_party_allowlist
        if not destination_in_scope(url, allowed_hosts):
            policy.blocked_events.append(
                {
                    "timestamp": str(time.time()),
                    "url": redact_evidence_url(url),
                    "reason": "Off-scope egress blocked",
                }
            )
            raise SSRFBlockedError("Off-scope destination blocked.")
        try:
            pinned = await asyncio.wait_for(asyncio.to_thread(validate_and_pin_url, url), 6)
        except (TimeoutError, OSError, ValueError) as exc:
            if len(policy.blocked_events) < 4096:
                policy.blocked_events.append({"timestamp": str(time.time()), "url": redact_evidence_url(url),
                                              "reason": "Destination validation failed"})
            raise SSRFBlockedError("Destination validation failed") from exc
        if policy.aborted or self._policies.get(run_id) is not policy:
            raise SSRFBlockedError("Run revoked during resolution")
        return pinned

    async def _handle_client(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_head = await asyncio.wait_for(client_reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        except Exception:
            client_writer.close()
            return

        lines = raw_head.decode("latin-1").split("\r\n")
        if not lines or len(lines[0].split(" ")) < 3:
            client_writer.close()
            return
        method, target, version = lines[0].split(" ", 2)
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        run_id = self._extract_run_id(headers)
        if run_id not in self._policies:
            try:
                client_writer.write(b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="local"\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
                await client_writer.drain()
            finally:
                client_writer.close()
            return
        # Count visits, not sockets. A visit gets its second socket later, so a burst could pass a limit on sockets.
        if self._visits[run_id] >= MAX_VISITS:
            self._policies[run_id].reached("connection_count")
            client_writer.close()
            return
        self._active_writers[run_id].add(client_writer)
        self._visits[run_id] += 1
        try:
            await self._serve_visit(run_id, method, target, version, lines, client_reader, client_writer)
        finally:
            self._visits[run_id] -= 1
            if not self._visits[run_id]:
                del self._visits[run_id]

    async def _serve_visit(self, run_id: str, method: str, target: str, version: str, lines: list[str],
                           client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            if method.upper() == "CONNECT":
                parsed_authority = urlparse(f"//{target}")
                port = parsed_authority.port or 443
                scheme = "https" if port == 443 else "http"
                full_url = f"{scheme}://{parsed_authority.netloc}/"
            else:
                full_url = target
            policy = self._policies.get(run_id)
            pinned = await self._check_policy_and_pin(run_id, full_url)
        except ValueError:
            if run_id:
                self._active_writers[run_id].discard(client_writer)
            err_body = b"CrowdLens egress rejected the destination."
            client_writer.write(
                b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\n"
                + f"Content-Length: {len(err_body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + err_body
            )
            await client_writer.drain()
            client_writer.close()
            return

        try:
            # Connect directly to the validated pinned IP (prevents DNS rebinding TOCTOU)
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(pinned.pinned_ip, pinned.port),
                timeout=10.0,
            )
            if policy is None or policy.aborted or self._policies.get(run_id) is not policy:
                return
            self._active_writers[run_id].add(upstream_writer)

            if method.upper() == "CONNECT":
                client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await client_writer.drain()
                async with asyncio.timeout(policy.connection_seconds):
                    await asyncio.gather(
                        self._pipe(run_id, policy, client_reader, upstream_writer, upload=True),
                        self._pipe(run_id, policy, upstream_reader, client_writer),
                    )
            else:
                parsed = urlparse(target)
                path_query = parsed.path or "/"
                if parsed.query:
                    path_query += f"?{parsed.query}"
                rebuilt = [f"{method} {path_query} {version}"]
                for line in lines[1:]:
                    if not line:
                        continue
                    k_lower = line.split(":", 1)[0].strip().lower()
                    if k_lower in {"proxy-authorization", "x-crowdlens-run-id", "proxy-connection", "connection", "keep-alive"}:
                        continue
                    rebuilt.append(line)
                rebuilt.append("Connection: close")
                rebuilt.append("")
                rebuilt.append("")
                upstream_writer.write("\r\n".join(rebuilt).encode("latin-1"))
                await upstream_writer.drain()
                # Plain HTTP uses one connection per validated request. The browser may hold
                # its socket open until the proxy signals the end of the upstream response.
                upload = asyncio.create_task(self._pipe(run_id, policy, client_reader, upstream_writer, upload=True))
                try:
                    async with asyncio.timeout(policy.connection_seconds):
                        await self._pipe(run_id, policy, upstream_reader, client_writer)
                finally:
                    upload.cancel()
                    await asyncio.gather(upload, return_exceptions=True)
        except Exception as exc:
            if isinstance(exc, TimeoutError) and upstream_writer is not None and policy is not None:
                policy.reached("connection_time")
                return
            with contextlib.suppress(Exception):
                client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                await client_writer.drain()
        finally:
            if run_id:
                self._active_writers[run_id].discard(client_writer)
                if upstream_writer:
                    self._active_writers[run_id].discard(upstream_writer)
            with contextlib.suppress(Exception):
                client_writer.close()
            if upstream_writer:
                with contextlib.suppress(Exception):
                    upstream_writer.close()

    async def _pipe(self, run_id: str, policy: EgressScopePolicy, reader: asyncio.StreamReader,
                    writer: asyncio.StreamWriter, *, upload: bool = False) -> None:
        remaining = policy.connection_budget
        with contextlib.suppress(OSError):
            while True:
                data = await asyncio.wait_for(reader.read(65536), timeout=policy.idle_seconds)
                remaining -= len(data)
                if upload:
                    policy.upload_budget -= len(data)
                else:
                    policy.download_budget -= len(data)
                if min(policy.upload_budget, policy.download_budget) < 0:
                    policy.reached("session_bytes")
                    self.abort_run(run_id)
                    return
                if remaining < 0:
                    policy.reached("response_bytes")
                    writer.close()
                    return
                if not data:
                    break
                writer.write(data)
                await writer.drain()


_global_proxy: EgressProxyServer | None = None
_global_loop: asyncio.AbstractEventLoop | None = None
_global_lock: asyncio.Lock | None = None


@contextlib.asynccontextmanager
async def isolated_egress_proxy(policy: EgressScopePolicy) -> AsyncIterator[tuple[EgressProxyServer, Path]]:
    """A filesystem-scoped connection to a fresh, single-policy proxy."""
    proxy = EgressProxyServer()
    proxy.register_run(policy)
    proxy._dedicated_socket = True
    with tempfile.TemporaryDirectory(prefix="cl-egress-") as directory:
        path = Path(directory) / "proxy.sock"
        proxy._server = await asyncio.start_unix_server(proxy._handle_client, str(path))
        try:
            yield proxy, path
        finally:
            await proxy.stop()
            proxy.unregister_run(policy.run_id)
            lease = _network_lease.get()
            if lease is not None:
                lease._bindings.pop((proxy, policy.run_id), None)


async def get_global_egress_proxy() -> EgressProxyServer:
    global _global_proxy, _global_loop, _global_lock
    loop = asyncio.get_running_loop()
    if _global_loop is not loop:
        if _global_proxy is not None and _global_proxy._server is not None:
            with contextlib.suppress(RuntimeError):
                _global_proxy._server.close()
        _global_proxy, _global_loop, _global_lock = None, loop, asyncio.Lock()
    assert _global_lock is not None
    async with _global_lock:
        if _global_proxy is None or _global_proxy._server is None:
            proxy = EgressProxyServer()
            await proxy.start()
            _global_proxy = proxy
        return _global_proxy


def make_run_proxy_id(run_id: uuid.UUID | str) -> str:
    return str(run_id)
