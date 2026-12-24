"""Short-lived CI authority for one idempotent Observe launch and its own report."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from uuid import UUID, NAMESPACE_URL, uuid5

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

from backend.app.config import get_settings

PREFIX = "clrun1."
TTL_SECONDS = 3600


@dataclass(frozen=True)
class RunGrant:
    environment: UUID
    organization: UUID
    seats: int
    request_key: str

    @property
    def run_id(self) -> UUID:
        return uuid5(NAMESPACE_URL, f"urn:crowdlens:run:{self.organization}:interactive:{self.request_key}")


def _cipher() -> Fernet:
    key = hmac.digest(get_settings().session_secret.encode(), b"crowdlens/ci-run-grant/v1", hashlib.sha256)
    return Fernet(base64.urlsafe_b64encode(key))


def issue(parent_digest: str, org: UUID, environment: UUID, seats: int) -> str:
    payload = [parent_digest, str(org), str(environment), seats, secrets.token_hex(24)]
    return PREFIX + _cipher().encrypt(json.dumps(payload).encode()).decode("ascii")


def resolve(token: str) -> tuple[str, RunGrant]:
    if token.startswith(PREFIX) and len(token) <= 1024:
        try:
            digest, org, env, seats, nonce = json.loads(_cipher().decrypt(
                token[len(PREFIX):].encode("ascii"), ttl=TTL_SECONDS))
            return digest, RunGrant(UUID(env), UUID(org), seats, "ci-" + nonce)
        except (InvalidToken, ValueError, TypeError, UnicodeError):
            pass
    raise HTTPException(401, "Invalid or expired scoped token.")
