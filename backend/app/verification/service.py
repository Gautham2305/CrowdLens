"""Domain ownership verification (DNS TXT, .well-known file, meta tag) & load authorization."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import dns.asyncresolver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.config import get_settings
from backend.app.db.models import DomainVerification, Environment, LoadAuthorization
from backend.app.security.http_client import pinned_http_client, read_limited
from backend.app.security.ssrf import SSRFBlockedError

PROOF_LIFETIME = timedelta(days=30)
LOAD_PROOF_LIFETIME = timedelta(hours=24)


async def has_current_authority(db: AsyncSession, env: Environment) -> bool:
    return await current_proof(db, env) is not None


async def current_proof(db: AsyncSession, env: Environment) -> DomainVerification | None:
    """The newest ownership proof that still counts for this exact host."""
    if not env.is_verified or env.origin_host != normalize_target_host(env.base_url):
        return None
    now = datetime.now(UTC)
    return await db.scalar(select(DomainVerification).where(
        DomainVerification.org_id == env.org_id, DomainVerification.environment_id == env.id,
        DomainVerification.target_host == env.origin_host, DomainVerification.status == "verified",
        DomainVerification.method.in_(("dns_txt", "well_known")),
        DomainVerification.verified_at > now - PROOF_LIFETIME, DomainVerification.verified_at <= now,
    ).order_by(DomainVerification.verified_at.desc()).limit(1))


async def has_fresh_authority(db: AsyncSession, env: Environment) -> bool:
    """Load can hurt a site, so an older proof is looked up again. A domain may have a new owner within its 30 days."""
    proof = await current_proof(db, env)
    if proof is None or proof.verified_at is None:
        return False
    if proof.verified_at > datetime.now(UTC) - LOAD_PROOF_LIFETIME:
        return True
    if proof.method == "dns_txt":
        return (await verify_domain_dns_txt(proof.target_host, proof.token))[0]
    return (await verify_domain_well_known(env.base_url, proof.token))[0]


def generate_verification_token() -> str:
    return f"crowdlens-verify-{secrets.token_hex(16)}"


def normalize_target_host(base_url: str) -> str:
    parsed = urlparse(base_url.strip())
    if not parsed.hostname:
        raise ValueError("Invalid target URL")
    host = parsed.hostname.lower()
    return f"{host}:{parsed.port}" if parsed.port else host


async def verify_domain_dns_txt(target_host: str, expected_token: str) -> tuple[bool, str]:
    hostname_only = target_host.split(":", 1)[0]
    lookup_name = f"_crowdlens-verify.{hostname_only}"
    try:
        answers = await dns.asyncresolver.resolve(lookup_name, "TXT", lifetime=5.0)
        for rdata in answers:
            txt_value = "".join(s.decode("utf-8") if isinstance(s, bytes) else str(s) for s in rdata.strings)
            if txt_value.strip() == expected_token:
                return True, f"Verified DNS TXT record at {lookup_name}"
        return False, f"TXT record at {lookup_name} did not contain {expected_token}"
    except Exception as exc:
        return False, f"DNS TXT lookup failed for {lookup_name}: {exc}"


async def verify_domain_well_known(base_url: str, expected_token: str) -> tuple[bool, str]:
    parsed = urlparse(base_url)
    check_url = f"{parsed.scheme}://{parsed.netloc}/.well-known/crowdlens-verification.txt"
    try:
        async with pinned_http_client(check_url, request_timeout=8.0) as client:
            resp = await read_limited(client, check_url, 4096)
        if resp.status_code == 200 and resp.text.strip() == expected_token:
            return True, f"Verified file at {check_url}"
        return False, f"Expected token not found at {check_url} (HTTP {resp.status_code})"
    except SSRFBlockedError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"Well-known fetch error: {type(exc).__name__}"


async def verify_domain_meta_tag(base_url: str, expected_token: str) -> tuple[bool, str]:
    try:
        async with pinned_http_client(base_url, request_timeout=8.0) as client:
            resp = await read_limited(client, base_url)
        if resp.status_code == 200:
            pattern = re.compile(
                rf'<meta[^<>]+name=["\']crowdlens-verification["\'][^<>]+content=["\'][^"\']*{re.escape(expected_token)}',
                re.IGNORECASE,
            )
            pattern_rev = re.compile(
                rf'<meta[^<>]+content=["\'][^"\']*{re.escape(expected_token)}[^"\']*["\'][^<>]+name=["\']crowdlens-verification["\']',
                re.IGNORECASE,
            )
            if pattern.search(resp.text) or pattern_rev.search(resp.text):
                return True, f"Verified <meta name='crowdlens-verification'> on {base_url}"
        return False, f"Meta tag with {expected_token} not found on {base_url} (HTTP {resp.status_code})"
    except SSRFBlockedError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"Meta verification fetch error: {type(exc).__name__}"


def sign_load_authorization(
    *,
    org_id: uuid.UUID,
    environment_id: uuid.UUID,
    owner_name: str,
    max_vus: int,
    max_duration_seconds: int,
    window_start: datetime,
    window_end: datetime,
) -> str:
    # A key of its own, derived from the stored secret: the key that signs evidence cannot make or check a permission.
    secret = hmac.new(get_settings().manifest_signing_key.encode(), b"crowdlens load permission v2", hashlib.sha256).digest()
    msg = json.dumps([str(org_id), str(environment_id), owner_name, max_vus, max_duration_seconds,
                      window_start.isoformat(), window_end.isoformat()]).encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def verify_load_authorization_window(
    *,
    org_id: uuid.UUID,
    environment_id: uuid.UUID,
    owner_name: str,
    max_vus: int,
    max_duration_seconds: int,
    window_start: datetime,
    window_end: datetime,
    signature: str,
    revoked_at: datetime | None,
) -> tuple[bool, str]:
    if revoked_at is not None:
        return False, "Load authorization has been revoked."
    expected = sign_load_authorization(
        org_id=org_id,
        environment_id=environment_id,
        owner_name=owner_name,
        max_vus=max_vus,
        max_duration_seconds=max_duration_seconds,
        window_start=window_start,
        window_end=window_end,
    )
    if not hmac.compare_digest(expected, signature):
        return False, "Load authorization signature invalid."
    now = datetime.now(UTC)
    if now < window_start - timedelta(seconds=5) or now > window_end:
        return False, "Current time is outside authorized load testing window."
    return True, "Load authorization valid."


def validate_load_dispatch(
    env: Environment, authorization: LoadAuthorization, *, org_id: uuid.UUID, vus: int, duration_seconds: int,
) -> None:
    if (
        env.org_id != org_id or authorization.org_id != org_id or authorization.environment_id != env.id
        or not env.is_verified or not env.is_sandbox_attested
    ):
        raise ValueError("Load testing requires the owned, verified and sandbox-attested environment.")
    valid, reason = verify_load_authorization_window(
        org_id=org_id, environment_id=env.id, owner_name=authorization.owner_name,
        max_vus=authorization.max_vus, max_duration_seconds=authorization.max_duration_seconds,
        window_start=authorization.window_start, window_end=authorization.window_end,
        signature=authorization.signature, revoked_at=authorization.revoked_at,
    )
    if not valid:
        raise ValueError(reason)
    if not (1 <= vus <= authorization.max_vus and 1 <= duration_seconds <= authorization.max_duration_seconds):
        raise ValueError("Requested load exceeds the authorization limits.")
    now = datetime.now(UTC)
    if not authorization.window_start <= now or now + timedelta(seconds=duration_seconds) > authorization.window_end:
        raise ValueError("The workload cannot finish inside the authorization window.")
