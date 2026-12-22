"""Authentication, Google OAuth 2.0 PKCE, Whop account linking & GDPR account deletion routes."""

from __future__ import annotations

import secrets
import uuid

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select

from backend.app.auth.service import (
    OAUTH_STATE_COOKIE,
    SESSION_COOKIE_NAME,
    AuthContext,
    build_google_authorize_url,
    delete_user_account_gdpr,
    exchange_google_code,
    generate_pkce_pair,
    get_current_auth,
    revoke_session,
    set_session_cookie,
    sign_oauth_state_blob,
    upsert_google_user_and_create_session,
    verify_oauth_state_blob,
)
from backend.app.billing.whop import WhopBillingProvider
from backend.app.config import get_settings
from backend.app.db.models import WhopAccountLink
from backend.app.db.session import get_admin_session
from backend.app.security.vault import encrypt_secret

router = APIRouter(prefix="/api/auth", tags=["auth"])


class TestSessionRequest(BaseModel):
    email: str
    name: str = "Test User"
    role: str = "user"


class WhopMarketplaceExchangeRequest(BaseModel):
    whop_user_token: str


@router.get("/providers")
async def auth_provider_status() -> dict[str, object]:
    s = get_settings()
    return {
        "google_configured": bool(s.google_client_id and s.google_client_secret),
        "whop_oauth_configured": bool(s.whop_client_id and s.whop_client_secret),
        "test_session_enabled": s.app_env == "test",
    }


@router.get("/google/start")
async def google_oauth_start(response: Response, redirect_to: str = "/dashboard") -> dict[str, str]:
    verifier, challenge = generate_pkce_pair()
    nonce = secrets.token_hex(12)
    state_jwt = sign_oauth_state_blob(
        {"verifier": verifier, "nonce": nonce, "redirect_to": redirect_to}
    )
    auth_url = build_google_authorize_url(state_jwt, challenge)
    response.set_cookie(
        key=OAUTH_STATE_COOKIE,
        value=nonce,
        httponly=True,
        samesite="lax",
        max_age=600,
        path="/",
    )
    return {"authorize_url": auth_url}


@router.get("/google/callback")
async def google_oauth_callback(
    request: Request,
    code: str,
    state: str,
    oauth_nonce: str | None = Cookie(default=None, alias=OAUTH_STATE_COOKIE),
) -> RedirectResponse:
    blob = verify_oauth_state_blob(state)
    if not oauth_nonce or blob.get("nonce") != oauth_nonce:
        raise HTTPException(status_code=400, detail="OAuth CSRF nonce mismatch")

    claims = await exchange_google_code(code, str(blob["verifier"]))
    _user, _org, raw_token = await upsert_google_user_and_create_session(
        email=str(claims["email"]),
        name=str(claims.get("name") or claims["email"]),
        google_sub=str(claims.get("sub") or ""),
        avatar_url=claims.get("picture"),
        user_agent=request.headers.get("user-agent"),
        ip_address=request.client.host if request.client else None,
    )

    settings = get_settings()
    redirect_to = str(blob.get("redirect_to") or "/dashboard")
    if not redirect_to.startswith("/"):
        redirect_to = "/dashboard"
    resp = RedirectResponse(url=f"{settings.app_base_url}{redirect_to}", status_code=302)
    set_session_cookie(resp, raw_token)
    resp.delete_cookie(OAUTH_STATE_COOKIE, path="/")
    return resp


@router.post("/whop/connect")
async def whop_connect_start(auth: AuthContext = Depends(get_current_auth)) -> dict[str, str]:
    settings = get_settings()
    provider = WhopBillingProvider()
    state = sign_oauth_state_blob(
        {"org_id": str(auth.org.id), "user_id": str(auth.user.id), "kind": "whop_link"}
    )
    redirect_uri = f"{settings.api_base_url}/api/auth/whop/callback"
    return {"authorize_url": provider.build_whop_oauth_url(state=state, redirect_uri=redirect_uri)}


@router.get("/whop/callback")
async def whop_connect_callback(code: str, state: str) -> RedirectResponse:
    settings = get_settings()
    blob = verify_oauth_state_blob(state)
    if blob.get("kind") != "whop_link":
        raise HTTPException(status_code=400, detail="Invalid Whop link state")

    org_id = uuid.UUID(str(blob["org_id"]))
    user_id = uuid.UUID(str(blob["user_id"]))
    provider = WhopBillingProvider()
    redirect_uri = f"{settings.api_base_url}/api/auth/whop/callback"
    res = await provider.exchange_whop_oauth_code(code=code, redirect_uri=redirect_uri)
    profile = res["profile"]
    whop_uid = str(profile.get("id") or "")
    if not whop_uid:
        raise HTTPException(status_code=400, detail="Missing Whop user ID")

    enc_token = encrypt_secret(org_id, str(res["tokens"].get("access_token", "")))
    async with get_admin_session() as db:
        existing = (
            await db.execute(select(WhopAccountLink).where(WhopAccountLink.whop_user_id == whop_uid))
        ).scalar_one_or_none()
        if existing:
            existing.org_id = org_id
            existing.user_id = user_id
            existing.whop_username = profile.get("username")
            existing.whop_email = profile.get("email")
            existing.access_token_encrypted = enc_token
        else:
            db.add(
                WhopAccountLink(
                    org_id=org_id,
                    user_id=user_id,
                    whop_user_id=whop_uid,
                    whop_username=profile.get("username"),
                    whop_email=profile.get("email"),
                    access_token_encrypted=enc_token,
                )
            )
    return RedirectResponse(url=f"{settings.app_base_url}/settings/billing?whop_linked=1", status_code=302)


@router.post("/whop/marketplace-session")
async def whop_marketplace_session(
    body: WhopMarketplaceExchangeRequest, request: Request, response: Response
) -> dict[str, object]:
    """Authenticate/link a user launching CrowdLens from Whop Marketplace App view."""
    provider = WhopBillingProvider()
    profile = await provider.verify_marketplace_user_token(body.whop_user_token)
    whop_uid = str(profile.get("id") or "")
    email = str(profile.get("email") or "").strip().lower()
    if not whop_uid or not email:
        raise HTTPException(status_code=400, detail="Whop profile missing id or verified email")

    # Link to existing Google/CrowdLens account by email or create workspace, then attach WhopAccountLink
    user, org, raw_token = await upsert_google_user_and_create_session(
        email=email,
        name=str(profile.get("name") or profile.get("username") or email),
        google_sub=None,
        avatar_url=profile.get("profile_pic_url"),
        user_agent=request.headers.get("user-agent"),
        ip_address=request.client.host if request.client else None,
    )
    async with get_admin_session() as db:
        existing = (
            await db.execute(select(WhopAccountLink).where(WhopAccountLink.whop_user_id == whop_uid))
        ).scalar_one_or_none()
        if not existing:
            db.add(
                WhopAccountLink(
                    org_id=org.id,
                    user_id=user.id,
                    whop_user_id=whop_uid,
                    whop_username=profile.get("username"),
                    whop_email=email,
                )
            )
    set_session_cookie(response, raw_token)
    return {"user_id": str(user.id), "org_id": str(org.id), "whop_user_id": whop_uid}


@router.post("/test-session")
async def create_test_session(
    body: TestSessionRequest, request: Request, response: Response
) -> dict[str, object]:
    """Strictly gated test-environment helper for automated E2E suites. Disabled outside APP_ENV=test."""
    settings = get_settings()
    if settings.app_env != "test":
        raise HTTPException(status_code=404, detail="Not found")
    user, org, raw_token = await upsert_google_user_and_create_session(
        email=body.email,
        name=body.name,
        google_sub=None,
        avatar_url=None,
        user_agent=request.headers.get("user-agent"),
        ip_address=request.client.host if request.client else None,
    )
    if body.role == "admin":
        async with get_admin_session() as db:
            from backend.app.db.models import User

            db_u = (await db.execute(select(User).where(User.id == user.id))).scalar_one()
            db_u.role = "admin"
    set_session_cookie(response, raw_token)
    return {"user_id": str(user.id), "org_id": str(org.id), "email": user.email, "token": raw_token}


@router.get("/me")
async def get_me(auth: AuthContext = Depends(get_current_auth)) -> dict[str, object]:
    return {
        "user": {
            "id": str(auth.user.id),
            "email": auth.user.email,
            "name": auth.user.name,
            "avatar_url": auth.user.avatar_url,
            "role": auth.user.role,
        },
        "organization": {
            "id": str(auth.org.id),
            "name": auth.org.name,
            "slug": auth.org.slug,
            "plan_slug": auth.org.plan_slug,
            "credit_balance": auth.org.credit_balance,
            "reserved_credits": auth.org.reserved_credits,
            "retention_days": auth.org.retention_days,
        },
        "membership_role": auth.role,
    }


@router.post("/logout")
async def logout(
    response: Response,
    all_devices: bool = False,
    crowdlens_session: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> dict[str, bool]:
    if crowdlens_session:
        await revoke_session(crowdlens_session, all_devices=all_devices)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return {"logged_out": True}


@router.delete("/account")
async def delete_account(
    response: Response,
    auth: AuthContext = Depends(get_current_auth),
) -> dict[str, bool]:
    await delete_user_account_gdpr(auth.user.id)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return {"deleted": True}
