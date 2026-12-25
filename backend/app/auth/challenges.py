"""Short-lived, one-use OAuth challenges bound to the initiating browser."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import delete

from backend.app.db.models import OAuthChallenge
from backend.app.db.session import get_service_session

CHALLENGE_AGE_SECONDS = 600


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def issue_oauth_challenge(
    flow: str, *, verifier: str | None = None, redirect_to: str | None = None,
    session_id: uuid.UUID | None = None, org_id: uuid.UUID | None = None,
) -> tuple[str, str]:
    state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    async with get_service_session("auth") as db:
        await db.execute(delete(OAuthChallenge).where(OAuthChallenge.expires_at <= now))
        db.add(OAuthChallenge(
            state_digest=_digest(state), browser_digest=_digest(nonce), flow=flow,
            verifier=verifier, redirect_to=redirect_to, session_id=session_id, org_id=org_id,
            expires_at=now + timedelta(seconds=CHALLENGE_AGE_SECONDS),
        ))
    return state, nonce


async def consume_oauth_challenge(
    flow: str, *, state: str, nonce: str | None,
    session_id: uuid.UUID | None = None, org_id: uuid.UUID | None = None,
) -> OAuthChallenge:
    if nonce is None or len(state) > 128 or len(nonce) > 128:
        raise HTTPException(status_code=400, detail="Missing or invalid OAuth browser challenge.")
    async with get_service_session("auth") as db:
        claim = (await db.execute(delete(OAuthChallenge).where(
            OAuthChallenge.state_digest == _digest(state), OAuthChallenge.browser_digest == _digest(nonce),
            OAuthChallenge.flow == flow, OAuthChallenge.expires_at > datetime.now(UTC),
            OAuthChallenge.session_id == session_id, OAuthChallenge.org_id == org_id,
        ).returning(OAuthChallenge))).scalar_one_or_none()
    if claim is None:
        raise HTTPException(status_code=400, detail="OAuth browser challenge expired, mismatched or already used.")
    return claim
