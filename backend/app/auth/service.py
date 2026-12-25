"""Google OAuth 2.0 PKCE + OIDC JWKS verification + DB-backed revocable sessions + RBAC."""

from __future__ import annotations

import asyncio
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
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.auth import run_grant
from backend.app.config import get_settings
from backend.app.db.models import AuditLog, Membership, Organization, User, UserSession, WhopAccountLink
from backend.app.db.session import bind_session_tenant, get_service_session

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"


def session_cookie_name() -> str:
    return "__Host-crowdlens_session" if get_settings().app_env == "production" else "crowdlens_session"


SESSION_COOKIE_NAME = session_cookie_name()
OAUTH_STATE_COOKIE = "crowdlens_oauth_state"

_jwks_client = PyJWKClient(GOOGLE_JWKS_URL)


@dataclass
class AuthContext:
    user: User
    org: Organization
    role: str
    session_id: uuid.UUID
    grant: run_grant.RunGrant | None = None


def hash_session_token(raw_token: str) -> str:
    secret = get_settings().session_secret.encode("utf-8")
    return hmac.new(secret, raw_token.encode("utf-8"), hashlib.sha256).hexdigest()


def generate_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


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
        "nonce": hashlib.sha256(code_challenge.encode("ascii")).hexdigest(),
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
            raise HTTPException(status_code=401, detail="Google token exchange failed.")
        token_data = resp.json()

    id_token = token_data.get("id_token")
    if not id_token:
        raise HTTPException(status_code=401, detail="Missing id_token from Google")

    try:
        signing_key = await asyncio.to_thread(_jwks_client.get_signing_key_from_jwt, id_token)
        claims = jwt.decode(
            id_token, signing_key.key, algorithms=["RS256"], audience=settings.google_client_id,
            issuer=["https://accounts.google.com", "accounts.google.com"],
            options={"require": ["exp", "iat", "iss", "aud", "sub", "nonce", "email"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Google identity validation failed.") from exc
    challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest()).rstrip(b"=")
    if (claims["nonce"] != hashlib.sha256(challenge).hexdigest() or not claims["sub"]
            or claims.get("azp", settings.google_client_id) != settings.google_client_id):
        raise HTTPException(status_code=401, detail="Google identity binding failed.")
    if claims.get("email_verified") is not True:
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
    if not norm_email or (google_sub is None and settings.app_env != "test") or (
        google_sub is not None and (not google_sub or google_sub != google_sub.strip() or not google_sub.isprintable())
    ):
        raise HTTPException(status_code=403, detail="A stable provider identity is required.")
    async with get_service_session("auth") as db:
        user: User | None = None
        if google_sub:
            res = await db.execute(select(User).where(User.google_sub == google_sub))
            user = res.scalar_one_or_none()
        if user is None:
            res = await db.execute(select(User).where(User.email == norm_email))
            user = res.scalar_one_or_none()
            if user is not None and google_sub and user.google_sub != google_sub:
                raise HTTPException(status_code=409, detail="The provider identity does not match this account.")

        if user and (not user.is_active or (google_sub and user.email != norm_email)):
            raise HTTPException(status_code=403, detail="Identity changes require account review.")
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
                owner_user_id=user.id,
            )
            db.add(org)
            await db.flush()
            db.add(Membership(org_id=org.id, user_id=user.id, role="owner"))
        else:
            user.name = name or user.name
            user.avatar_url = avatar_url or user.avatar_url
            user.google_sub = google_sub or user.google_sub
            user.role = "admin" if is_admin else "user"
            user.last_login_at = datetime.now(UTC)

            # Return to the workspace that the person used last. After that, prefer their own.
            last = await db.scalar(select(UserSession.active_org_id).where(UserSession.user_id == user.id)
                                   .order_by(UserSession.created_at.desc()).limit(1))
            membership = await db.scalar(select(Membership).join(Organization, Organization.id == Membership.org_id)
                .where(Membership.user_id == user.id).order_by(
                    (Organization.status == "active").desc(), (Membership.org_id == last).desc().nulls_last(),
                    (Membership.role == "owner").desc(), Membership.created_at, Membership.id).limit(1))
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
                if org.status != "active":
                    raise HTTPException(status_code=403, detail="This workspace is being closed. Try again after erasure ends.")

        raw_token = _record_login(db, user, org, "google" if google_sub else "test_harness", user_agent, ip_address)
        return user, org, raw_token


def _record_login(
    db: AsyncSession, user: User, org: Organization, provider: str,
    user_agent: str | None, ip_address: str | None,
) -> str:
    raw_token = secrets.token_urlsafe(36)
    db.add(UserSession(
        user_id=user.id, active_org_id=org.id, token_hash=hash_session_token(raw_token),
        expires_at=datetime.now(UTC) + timedelta(days=14), user_agent=(user_agent or "")[:500],
        ip_address=(ip_address or "")[:60],
    ))
    db.add(AuditLog(
        org_id=org.id, user_id=user.id, action="user.login", resource_type="user",
        resource_id=str(user.id), details_json={"provider": provider},
    ))
    return raw_token


async def start_linked_whop_session(
    whop_user_id: str, *, user_agent: str | None, ip_address: str | None,
) -> tuple[User, Organization, str]:
    async with get_service_session("auth") as db:
        matches = (await db.execute(select(User, Organization)
            .select_from(WhopAccountLink)
            .join(User, User.id == WhopAccountLink.user_id)
            .join(Organization, Organization.id == WhopAccountLink.org_id)
            .join(Membership, (Membership.user_id == User.id) & (Membership.org_id == Organization.id))
            .where(WhopAccountLink.whop_user_id == whop_user_id, User.is_active.is_(True), Organization.status == "active").limit(2))).all()
        if len(matches) != 1:
            raise HTTPException(status_code=403, detail="Link the Whop identity from an active workspace first.")
        user, org = matches[0]
        user.last_login_at = datetime.now(UTC)
        return user, org, _record_login(db, user, org, "whop", user_agent, ip_address)


def set_session_cookie(response: Response, raw_token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        key=session_cookie_name(),
        value=raw_token,
        httponly=True,
        secure=(settings.app_env == "production"),
        samesite="lax",
        max_age=14 * 24 * 3600,
        path="/",
    )


async def revoke_session(raw_token: str, *, all_devices: bool = False) -> None:
    from backend.app.db.session import _session_factory, get_app_engine
    async with _session_factory(get_app_engine()).begin() as db:
        await db.execute(text("SELECT public.cl_logout(:digest, :all_devices)"),
                         {"digest": hash_session_token(raw_token), "all_devices": all_devices})


async def get_current_auth(
    request: Request,
    crowdlens_session: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    authorization: str | None = Header(default=None),
) -> AuthContext:
    grant = None
    if crowdlens_session and authorization:
        raise HTTPException(401, "Choose a single authentication method.")
    if crowdlens_session:
        digest = hash_session_token(crowdlens_session)
    elif authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if get_settings().app_env == "test" and not token.startswith(run_grant.PREFIX):
            # Existing disposable keyless clients only. Deployed sessions are cookie-only.
            digest = hash_session_token(token)
        else:
            digest, grant = run_grant.resolve(token)
            route = request.scope["route"].path
            if not ((request.method == "POST" and route == "/api/runs")
                    or (request.method == "GET" and route == "/api/runs/{run_id}"
                        and request.path_params.get("run_id") == str(grant.run_id))):
                raise HTTPException(403, "Operation outside token scope.")
    else:
        raise HTTPException(status_code=401, detail="Authentication required")

    from backend.app.db.session import _session_factory, get_app_engine
    async with _session_factory(get_app_engine()).begin() as db:
        row = (await db.execute(text("SELECT * FROM public.cl_session(:digest)"),
                                {"digest": digest})).mappings().one_or_none()
        if not row:
            raise HTTPException(status_code=401, detail="Session expired or membership revoked")
        if grant and (row["org_id"] != grant.organization or row["member_role"] not in {"owner", "admin"}):
            raise HTTPException(403, "Token grant revoked.")
        await bind_session_tenant(db, row["org_id"])
        org = await db.get(Organization, row["org_id"])
        if not org:
            raise HTTPException(status_code=403, detail="Workspace unavailable")
        user = User(id=row["user_id"], name=row["display_name"], email=row["email"],
                    avatar_url=row["avatar"], role=row["platform_role"], is_active=True)
        return AuthContext(user=user, org=org, role=row["member_role"], session_id=row["session_id"], grant=grant)


async def require_admin(request: Request, auth: AuthContext = Depends(get_current_auth)) -> AuthContext:
    if auth.user.role != "admin" or auth.user.email.lower() not in get_settings().admin_email_set:
        raise HTTPException(status_code=403, detail="Founder admin privilege required")
    async with get_service_session("platform") as db:
        session = (await db.execute(select(
            UserSession.revoked_at, UserSession.expires_at, UserSession.created_at,
        ).where(UserSession.id == auth.session_id))).one_or_none()
        now = datetime.now(UTC)
        if (not session or session.revoked_at or session.expires_at <= now
                or session.created_at <= now - timedelta(minutes=15)):
            raise HTTPException(status_code=403, detail="Recent sign-in required.")
        target = {key: str(value) for key, value in request.path_params.items() if key in {"run_id", "job_id"}}
        db.add(AuditLog(org_id=auth.org.id, user_id=auth.user.id, action="admin.authorized",
                        resource_type="endpoint", resource_id=request.scope["route"].name,
                        details_json={"method": request.method, **target}))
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


# "function" ends the transaction before the response leaves, so a change that could not be saved is never reported as saved.
TENANT_DB = Depends(get_tenant_db_for_auth, scope="function")
