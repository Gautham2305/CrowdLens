"""Local network-level SSRF, DNS-rebinding, scope and emergency kill-switch egress proxy.

Playwright browsers AND k6 load workers route through this HTTP/HTTPS CONNECT proxy,
enforcing target isolation on top-level navigations, HTTP redirects, subresources,
WebSockets, and load-test traffic at socket connection time.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from urllib.parse import urlparse

from backend.app.security.ssrf import PinnedTarget, SSRFBlockedError, validate_and_pin_url


@dataclass
class EgressScopePolicy:
    run_id: str
    primary_hosts: set[str]
    third_party_allowlist: set[str] = field(default_factory=set)
    max_requests_per_second: int = 200
    aborted: bool = False
    blocked_events: list[dict[str, str]] = field(default_factory=list)


class EgressProxyServer:
    """Async TCP HTTP/CONNECT proxy enforcing pinned IPs, scope rules, rate limits, and kill switch."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.host = host
        self.port = port
        self._server: asyncio.AbstractServer | None = None
        self._policies: dict[str, EgressScopePolicy] = {}
        self._active_writers: dict[str, set[asyncio.StreamWriter]] = defaultdict(set)
        self._rps_windows: dict[str, list[float]] = defaultdict(list)

    def register_run(self, policy: EgressScopePolicy) -> str:
        """Register or safely merge a run scope policy without clearing abort flags or blocked logs."""
        existing = self._policies.get(policy.run_id)
        if existing is not None:
            existing.primary_hosts |= policy.primary_hosts
            existing.third_party_allowlist |= policy.third_party_allowlist
            return policy.run_id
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

    def get_proxy_url(self, run_id: str) -> str:
        return f"http://{run_id}:crowdlens@{self.host}:{self.port}"

    def _extract_run_id(self, headers: dict[str, str]) -> str | None:
        auth = headers.get("proxy-authorization", "")
        if auth.lower().startswith("basic "):
            import base64

            with contextlib.suppress(Exception):
                decoded = base64.b64decode(auth.split(" ", 1)[1]).decode("utf-8")
                return decoded.split(":", 1)[0]
        custom = headers.get("x-crowdlens-run-id")
        if custom:
            return custom.strip()
        if len(self._policies) == 1:
            return next(iter(self._policies.keys()))
        return None

    def _check_policy_and_pin(self, run_id: str | None, url: str) -> PinnedTarget:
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

        pinned = validate_and_pin_url(url)
        host_port = f"{pinned.hostname}:{pinned.port}"
        allowed_hosts = policy.primary_hosts | policy.third_party_allowlist
        in_scope = (
            pinned.hostname in allowed_hosts
            or host_port in allowed_hosts
            or any(pinned.hostname.endswith("." + h) for h in allowed_hosts if ":" not in h)
        )
        if not in_scope:
            policy.blocked_events.append(
                {
                    "timestamp": str(time.time()),
                    "url": url,
                    "reason": f"Off-scope egress blocked for {pinned.hostname}",
                }
            )
            raise SSRFBlockedError(f"Off-scope target blocked: {pinned.hostname}")
        return pinned

    async def _handle_client(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        run_id: str | None = None
        upstream_writer: asyncio.StreamWriter | None = None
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
        if run_id:
            self._active_writers[run_id].add(client_writer)

        if method.upper() == "CONNECT":
            host_only, _, port_str = target.partition(":")
            port_num = int(port_str) if port_str else 443
            scheme = "https" if port_num == 443 else "http"
            full_url = f"{scheme}://{host_only}:{port_num}/"
        else:
            full_url = target

        try:
            pinned = self._check_policy_and_pin(run_id, full_url)
        except SSRFBlockedError as exc:
            err_body = f"CrowdLens Egress Blocked: {exc}".encode()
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
            if run_id:
                self._active_writers[run_id].add(upstream_writer)

            if method.upper() == "CONNECT":
                client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await client_writer.drain()
                await asyncio.gather(
                    self._pipe(client_reader, upstream_writer),
                    self._pipe(upstream_reader, client_writer),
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
                    if k_lower in {"proxy-authorization", "proxy-connection", "connection", "keep-alive"}:
                        continue
                    rebuilt.append(line)
                rebuilt.append("Connection: close")
                rebuilt.append("")
                rebuilt.append("")
                upstream_writer.write("\r\n".join(rebuilt).encode("latin-1"))
                await upstream_writer.drain()
                await asyncio.gather(
                    self._pipe(client_reader, upstream_writer),
                    self._pipe(upstream_reader, client_writer),
                )
        except Exception:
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

    @staticmethod
    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError, asyncio.CancelledError):
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()


_global_proxy: EgressProxyServer | None = None


async def get_global_egress_proxy() -> EgressProxyServer:
    global _global_proxy
    if _global_proxy is None:
        _global_proxy = EgressProxyServer()
        await _global_proxy.start()
    return _global_proxy


def make_run_proxy_id(run_id: uuid.UUID | str) -> str:
    return str(run_id)
