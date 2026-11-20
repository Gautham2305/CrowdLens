"""SSRF prevention, IP classification and DNS-rebinding-safe resolution."""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlparse

from backend.app.config import get_settings

BLOCKED_SCHEMES = {"file", "ftp", "gopher", "javascript", "data", "chrome", "chrome-extension", "about"}
ALLOWED_SCHEMES = {"http", "https"}

# Explicit metadata & special-use IPv4/IPv6 ranges beyond standard Python is_private
EXTRA_BLOCKED_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),   # Cloud metadata & link-local
    ipaddress.ip_network("100.64.0.0/10"),    # Carrier-grade NAT
    ipaddress.ip_network("0.0.0.0/8"),        # "This network"
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("198.18.0.0/15"),    # Benchmarking
    ipaddress.ip_network("fe80::/10"),        # IPv6 link-local
    ipaddress.ip_network("fc00::/7"),         # IPv6 unique local
)


class SSRFBlockedError(ValueError):
    """Raised when a URL or resolved IP violates CrowdLens network isolation policy."""


@dataclass(frozen=True)
class PinnedTarget:
    scheme: str
    hostname: str
    port: int
    pinned_ip: str
    netloc: str


def is_forbidden_ip(ip_str: str) -> bool:
    """Return True if IP address is private, loopback, link-local, metadata, or reserved."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True

    # Unwrap IPv6-mapped IPv4 (e.g. ::ffff:127.0.0.1 or ::ffff:169.254.169.254)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped

    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return True

    return any(addr in net for net in EXTRA_BLOCKED_NETS)


def is_proving_ground_allowed(host: str, port: int) -> bool:
    """Allow registered Proving Ground localhost ports strictly in development/test."""
    settings = get_settings()
    if settings.app_env == "production":
        return False
    netloc = f"{host.lower()}:{port}"
    return netloc in settings.proving_ground_hosts


def validate_and_pin_url(url: str) -> PinnedTarget:
    """Validate URL scheme/host and resolve+pin IP to prevent DNS rebinding."""
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise SSRFBlockedError(f"Blocked URL scheme '{scheme}': only http/https allowed.")
    if parsed.username or parsed.password:
        raise SSRFBlockedError("Embedded URL credentials are not permitted.")
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise SSRFBlockedError("Missing URL hostname.")

    port = parsed.port or (443 if scheme == "https" else 80)

    # Allow registered local proving ground exclusively in dev/test
    if is_proving_ground_allowed(hostname, port):
        pinned = "127.0.0.1"
        return PinnedTarget(
            scheme=scheme,
            hostname=hostname,
            port=port,
            pinned_ip=pinned,
            netloc=f"{hostname}:{port}",
        )

    # Resolve all A/AAAA addresses synchronously or via OS resolver and validate EVERY address
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SSRFBlockedError(f"DNS resolution failed for '{hostname}': {exc}") from exc

    if not infos:
        raise SSRFBlockedError(f"No DNS records resolved for '{hostname}'.")

    chosen_ip: str | None = None
    for family, _socktype, _proto, _canonname, sockaddr in infos:
        raw_ip = str(sockaddr[0]).split("%")[0]
        if is_forbidden_ip(raw_ip):
            raise SSRFBlockedError(
                f"Blocked SSRF target: '{hostname}' resolved to restricted IP {raw_ip}."
            )
        if chosen_ip is None and family == socket.AF_INET:
            chosen_ip = raw_ip
        elif chosen_ip is None:
            chosen_ip = raw_ip

    assert chosen_ip is not None
    return PinnedTarget(
        scheme=scheme,
        hostname=hostname,
        port=port,
        pinned_ip=chosen_ip,
        netloc=f"{hostname}:{port}" if parsed.port else hostname,
    )
