"""Google OAuth 2.0 PKCE + OIDC JWKS verification + DB-backed revocable sessions + RBAC."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import Cookie, Depends, Header, HTTPException, Request, Response
from jwt import PyJWKClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.config import get_settings
from backend.app.db.models import AuditLog, Membership, Organization, User, UserSession
from backend.app.db.session import bind_session_tenant, get_admin_session

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"

SESSION_COOKIE_NAME = "crowdlens_session"
OAUTH_STATE_COOKIE = "crowdlens_oauth_state"

_jwks_client = PyJWKClient(GOOGLE_JWKS_URL)


@dataclass
class AuthContext:
    user: User
    org: Organization
    role: str
    session_id: uuid.UUID


def hash_session_token(raw_token: str) -> str:
    secret = get_settings().session_secret.encode("utf-8")
    return hmac.new(secret, raw_token.encode("utf-8"), hashlib.sha256).hexdigest()


def generate_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def sign_oauth_state_blob(payload: dict[str, str]) -> str:
    secret = get_settings().session_secret
    return jwt.encode(
        {**payload, "exp": datetime.now(UTC) + timedelta(minutes=10)},
        secret,
        algorithm="HS256",
    )


def verify_oauth_state_blob(token: str) -> dict[str, Any]:
    secret = get_settings().session_secret
    try:
        return dict(jwt.decode(token, secret, algorithms=["HS256"]))
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid OAuth state: {exc}") from exc


def build_google_authorize_url(state_jwt: str, code_challenge: str) -> str:
    settings = get_settings()
    if not settings.google_client_id or not settings.google_client_secret:
        raise HTTPException(
            status_code=503,
            detail="Google OAuth credentials (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET) are not configured.",
        )
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state_jwt,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "select_account",
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


async def exchange_google_code(code: str, code_verifier: str) -> dict[str, Any]:
    settings = get_settings()
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "redirect_uri": settings.google_redirect_uri,
                "grant_type": "authorization_code",
                "code_verifier": code_verifier,
            },
        )
        if resp.status_code != 200:
            raise HTTPException(status_code=401, detail=f"Google token exchange failed: {resp.text}")
        token_data = resp.json()

    id_token = token_data.get("id_token")
    if not id_token:
        raise HTTPException(status_code=401, detail="Missing id_token from Google")

    signing_key = _jwks_client.get_signing_key_from_jwt(id_token)
    claims = jwt.decode(
        id_token,
        signing_key.key,
        algorithms=["RS256"],
        audience=settings.google_client_id,
        issuer=["https://accounts.google.com", "accounts.google.com"],
    )
    if not claims.get("email_verified"):
        raise HTTPException(status_code=403, detail="Google account email is not verified.")
    return dict(claims)


async def upsert_google_user_and_create_session(
    *,
    email: str,
    name: str,
    google_sub: str | None,
    avatar_url: str | None,
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> tuple[User, Organization, str]:
    """Find or provision Google-authenticated User + default Organization + DB session token."""
    settings = get_settings()
    norm_email = email.strip().lower()
    async with get_admin_session() as db:
        user: User | None = None
        if google_sub:
            res = await db.execute(select(User).where(User.google_sub == google_sub))
            user = res.scalar_one_or_none()
        if user is None:
            res = await db.execute(select(User).where(User.email == norm_email))
            user = res.scalar_one_or_none()

        is_admin = norm_email in settings.admin_email_set
        if user is None:
            user = User(
                email=norm_email,
                name=name or norm_email.split("@")[0],
                google_sub=google_sub,
                avatar_url=avatar_url,
                role="admin" if is_admin else "user",
                last_login_at=datetime.now(UTC),
            )
            db.add(user)
            await db.flush()

            slug_base = "".join(ch if ch.isalnum() else "-" for ch in norm_email.split("@")[0]).strip("-") or "org"
            org = Organization(
                name=f"{user.name}'s Workspace",
                slug=f"{slug_base}-{secrets.token_hex(3)}",
                plan_slug="instant_audit",
                credit_balance=20,  # Starter evaluation credits on signup
                owner_user_id=user.id,
            )
            db.add(org)
            await db.flush()
            db.add(Membership(org_id=org.id, user_id=user.id, role="owner"))
        else:
            user.name = name or user.name
            user.avatar_url = avatar_url or user.avatar_url
            user.google_sub = google_sub or user.google_sub
            if is_admin:
                user.role = "admin"
            user.last_login_at = datetime.now(UTC)

            m_res = await db.execute(select(Membership).where(Membership.user_id == user.id))
            membership = m_res.scalars().first()
            if membership is None:
                org = Organization(
                    name=f"{user.name}'s Workspace",
                    slug=f"ws-{secrets.token_hex(4)}",
                    plan_slug="instant_audit",
                    owner_user_id=user.id,
                )
                db.add(org)
                await db.flush()
                db.add(Membership(org_id=org.id, user_id=user.id, role="owner"))
            else:
                o_res = await db.execute(select(Organization).where(Organization.id == membership.org_id))
                org = o_res.scalar_one()

        raw_token = secrets.token_urlsafe(36)
        sess = UserSession(
            user_id=user.id,
            active_org_id=org.id,
            token_hash=hash_session_token(raw_token),
            expires_at=datetime.now(UTC) + timedelta(days=14),
            user_agent=(user_agent or "")[:500],
            ip_address=(ip_address or "")[:60],
        )
        db.add(sess)
        db.add(
            AuditLog(
                org_id=org.id,
                user_id=user.id,
                action="user.login",
                resource_type="user",
                resource_id=str(user.id),
                details_json={"provider": "google" if google_sub else "test_harness"},
            )
        )
        return user, org, raw_token


def set_session_cookie(response: Response, raw_token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        secure=(settings.app_env == "production"),
        samesite="lax",
        max_age=14 * 24 * 3600,
        path="/",
    )


async def revoke_session(raw_token: str, *, all_devices: bool = False) -> None:
    thash = hash_session_token(raw_token)
    async with get_admin_session() as db:
        res = await db.execute(select(UserSession).where(UserSession.token_hash == thash))
        sess = res.scalar_one_or_none()
        if not sess:
            return
        now = datetime.now(UTC)
        if all_devices:
            await db.execute(
                update(UserSession).where(UserSession.user_id == sess.user_id).values(revoked_at=now)
            )
        else:
            sess.revoked_at = now


async def delete_user_account_gdpr(user_id: uuid.UUID) -> None:
    """Erase user account and owned organizations completely."""
    async with get_admin_session() as db:
        await db.execute(delete(UserSession).where(UserSession.user_id == user_id))
        await db.execute(delete(Organization).where(Organization.owner_user_id == user_id))
        await db.execute(delete(User).where(User.id == user_id))


async def get_current_auth(
    request: Request,
    crowdlens_session: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    authorization: str | None = Header(default=None),
) -> AuthContext:
    token = crowdlens_session
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")

    thash = hash_session_token(token)
    async with get_admin_session() as db:
        res = await db.execute(select(UserSession).where(UserSession.token_hash == thash))
        sess = res.scalar_one_or_none()
        if not sess or sess.revoked_at is not None or sess.expires_at < datetime.now(UTC):
            raise HTTPException(status_code=401, detail="Session expired or revoked")

        u_res = await db.execute(select(User).where(User.id == sess.user_id, User.is_active.is_(True)))
        user = u_res.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=401, detail="User inactive")

        m_res = await db.execute(select(Membership).where(Membership.user_id == user.id))
        memberships = list(m_res.scalars().all())
        if not memberships:
            raise HTTPException(status_code=403, detail="No active workspace membership")

        chosen_m = next((m for m in memberships if m.org_id == sess.active_org_id), memberships[0])
        o_res = await db.execute(select(Organization).where(Organization.id == chosen_m.org_id))
        org = o_res.scalar_one()

        return AuthContext(user=user, org=org, role=chosen_m.role, session_id=sess.id)


async def require_admin(auth: AuthContext = Depends(get_current_auth)) -> AuthContext:
    if auth.user.role != "admin":
        raise HTTPException(status_code=403, detail="Founder admin privilege required")
    return auth


async def get_tenant_db_for_auth(auth: AuthContext = Depends(get_current_auth)) -> AsyncIterator[AsyncSession]:
    """Provide an app-role AsyncSession with PostgreSQL RLS bound to auth.org.id."""
    from backend.app.db.session import _session_factory, get_app_engine

    factory = _session_factory(get_app_engine())
    async with factory() as session:
        try:
            await bind_session_tenant(session, auth.org.id)
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
