"""Authentication, Google OAuth 2.0 PKCE, Whop account linking & GDPR account deletion routes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.auth import run_grant
from backend.app.auth.capabilities import CAPABILITIES, allowed, require_capability
from backend.app.auth.challenges import CHALLENGE_AGE_SECONDS, consume_oauth_challenge, issue_oauth_challenge
from backend.app.auth.service import (
    OAUTH_STATE_COOKIE,
    SESSION_COOKIE_NAME,
    TENANT_DB,
    AuthContext,
    build_google_authorize_url,
    exchange_google_code,
    generate_pkce_pair,
    get_current_auth,
    hash_session_token,
    revoke_session,
    set_session_cookie,
    start_linked_whop_session,
    upsert_google_user_and_create_session,
)
from backend.app.billing.entitlements import dispute_hold, resolve_access
from backend.app.billing.ledger import grant_credits
from backend.app.billing.whop import WhopBillingProvider
from backend.app.config import get_settings
from backend.app.db.models import CreditLedgerEntry, Environment, WhopAccountLink
from backend.app.db.session import get_service_session, get_tenant_session
from backend.app.security.vault import encrypt_secret

router = APIRouter(prefix="/api/auth", tags=["auth"])
WHOP_STATE_COOKIE = "crowdlens_whop_state"


def _set_challenge_cookie(response: Response, key: str, nonce: str) -> None:
    response.set_cookie(
        key, nonce, httponly=True, secure=get_settings().app_env == "production",
        samesite="lax", max_age=CHALLENGE_AGE_SECONDS, path="/",
    )


def _safe_redirect(path: str) -> str:
    if (
        len(path) > 512 or not path.startswith("/") or path.startswith("//")
        or chr(92) in path or any(ord(char) < 32 for char in path)
    ):
        return "/dashboard"
    return path if not urlsplit(path).netloc else "/dashboard"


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
    settings = get_settings()
    if not settings.google_client_id or not settings.google_client_secret:
        raise HTTPException(status_code=503, detail="Google OAuth is not configured.")
    verifier, challenge = generate_pkce_pair()
    state, nonce = await issue_oauth_challenge(
        "google", verifier=verifier, redirect_to=_safe_redirect(redirect_to),
    )
    auth_url = build_google_authorize_url(state, challenge)
    _set_challenge_cookie(response, OAUTH_STATE_COOKIE, nonce)
    return {"authorize_url": auth_url}


def browser_returns_to(path: str) -> Callable[..., Callable[..., Awaitable[Response]]]:
    """People arrive at a callback from another site, also when they refused there. They need a page, not JSON."""

    def wrap(callback: Callable[..., Awaitable[Response]]) -> Callable[..., Awaitable[Response]]:
        @wraps(callback)
        async def guarded(request: Request, *args: Any, **kwargs: Any) -> Response:
            try:
                return await callback(request, *args, **kwargs)
            except (HTTPException, httpx.HTTPError):
                if "text/html" not in request.headers.get("accept", ""):
                    raise
                return RedirectResponse(url=f"{get_settings().app_base_url}{path}", status_code=302)

        return guarded

    return wrap


@router.get("/google/callback")
@browser_returns_to("/login?error=1")
async def google_oauth_callback(
    request: Request,
    code: str = "",
    state: str = "",
    oauth_nonce: str | None = Cookie(default=None, alias=OAUTH_STATE_COOKIE),
) -> RedirectResponse:
    if not code or not state:
        raise HTTPException(status_code=400, detail="The sign-in did not finish.")
    challenge = await consume_oauth_challenge("google", state=state, nonce=oauth_nonce)
    if not challenge.verifier:
        raise HTTPException(status_code=400, detail="OAuth verifier is missing.")
    claims = await exchange_google_code(code, challenge.verifier)
    _user, _org, raw_token = await upsert_google_user_and_create_session(
        email=str(claims["email"]),
        name=str(claims.get("name") or claims["email"]),
        google_sub=str(claims.get("sub") or ""),
        avatar_url=claims.get("picture"),
        user_agent=request.headers.get("user-agent"),
        ip_address=request.client.host if request.client else None,
    )

    settings = get_settings()
    redirect_to = challenge.redirect_to or "/dashboard"
    resp = RedirectResponse(url=f"{settings.app_base_url}{redirect_to}", status_code=302)
    set_session_cookie(resp, raw_token)
    resp.delete_cookie(OAUTH_STATE_COOKIE, path="/")
    return resp


@router.post("/whop/connect")
async def whop_connect_start(response: Response, auth: AuthContext = Depends(require_capability("account.link"))) -> dict[str, str]:
    settings = get_settings()
    provider = WhopBillingProvider()
    state, nonce = await issue_oauth_challenge(
        "whop_link", session_id=auth.session_id, org_id=auth.org.id,
    )
    redirect_uri = f"{settings.api_base_url}/api/auth/whop/callback"
    _set_challenge_cookie(response, WHOP_STATE_COOKIE, nonce)
    return {"authorize_url": provider.build_whop_oauth_url(state=state, redirect_uri=redirect_uri)}


@router.get("/whop/callback")
@browser_returns_to("/settings/billing?whop_error=1")
async def whop_connect_callback(
    request: Request, code: str = "", state: str = "", auth: AuthContext = Depends(require_capability("account.link")),
    nonce: str | None = Cookie(default=None, alias=WHOP_STATE_COOKIE),
) -> RedirectResponse:
    if not code or not state:
        raise HTTPException(status_code=400, detail="The Whop account was not linked.")
    settings = get_settings()
    await consume_oauth_challenge("whop_link", state=state, nonce=nonce, session_id=auth.session_id, org_id=auth.org.id)
    org_id, user_id = auth.org.id, auth.user.id
    provider = WhopBillingProvider()
    redirect_uri = f"{settings.api_base_url}/api/auth/whop/callback"
    res = await provider.exchange_whop_oauth_code(code=code, redirect_uri=redirect_uri)
    profile = res["profile"]
    whop_uid = str(profile.get("id") or "")
    if not whop_uid:
        raise HTTPException(status_code=400, detail="Missing Whop user ID")

    enc_token = encrypt_secret(org_id, str(res["tokens"].get("access_token", "")))
    async with get_service_session("auth") as db:
        await db.execute(select(func.pg_advisory_xact_lock(8234511, func.hashtext(whop_uid))))
        links = (
            await db.execute(select(WhopAccountLink).where(WhopAccountLink.whop_user_id == whop_uid))
        ).scalars().all()
        if links:
            if len(links) != 1 or links[0].org_id != org_id or links[0].user_id != user_id:
                raise HTTPException(status_code=409, detail="Whop identity is already linked.")
            existing = links[0]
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
    response = RedirectResponse(url=f"{settings.app_base_url}/settings/billing?whop_linked=1", status_code=302)
    response.delete_cookie(WHOP_STATE_COOKIE, path="/")
    return response


@router.post("/whop/marketplace-session")
async def whop_marketplace_session(
    body: WhopMarketplaceExchangeRequest, request: Request, response: Response
) -> dict[str, object]:
    """Authenticate an explicitly linked user from the Whop Marketplace."""
    provider = WhopBillingProvider()
    profile = await provider.verify_marketplace_user_token(body.whop_user_token)
    whop_uid = str(profile.get("id") or "")
    if not whop_uid:
        raise HTTPException(status_code=400, detail="Whop profile missing identity.")
    user, org, raw_token = await start_linked_whop_session(
        whop_uid,
        user_agent=request.headers.get("user-agent"),
        ip_address=request.client.host if request.client else None,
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
    if body.role == "admin" and body.email.strip().lower() not in settings.admin_email_set:
        raise HTTPException(status_code=403, detail="Test administrator must be explicitly allowed.")
    user, org, raw_token = await upsert_google_user_and_create_session(
        email=body.email,
        name=body.name,
        google_sub=None,
        avatar_url=None,
        user_agent=request.headers.get("user-agent"),
        ip_address=request.client.host if request.client else None,
    )
    # A test allowance is still money: it goes through the ledger, once per workspace.
    async with get_service_session("billing") as db:
        reference = f"trial:{org.id}"
        if not await db.scalar(select(CreditLedgerEntry.id).where(CreditLedgerEntry.reference_id == reference)):
            await grant_credits(db, org_id=org.id, delta=20, entry_type="grant_trial", reference_id=reference,
                                description="Test workspace allowance.")
    set_session_cookie(response, raw_token)
    return {"user_id": str(user.id), "org_id": str(org.id), "email": user.email, "token": raw_token}


@router.get("/me")
async def get_me(auth: AuthContext = Depends(get_current_auth)) -> dict[str, object]:
    async with get_tenant_session(auth.org.id) as tenant:
        access = await resolve_access(tenant, auth.org.id)
        held = await dispute_hold(tenant, auth.org.id)
        workspaces = (await tenant.execute(text("SELECT * FROM public.cl_workspaces(:session)"), {"session": auth.session_id})).mappings().all()
    return {
        "workspaces": [{"id": str(row["id"]), "name": row["name"], "role": row["role"]} for row in workspaces],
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
            "plan_slug": access.plan_slug,
            "credit_balance": auth.org.credit_balance,
            "dispute_hold": held,
            "spendable_credits": 0 if held else auth.org.credit_balance,
            "membership_role": auth.role,
            "credit_debt": auth.org.credit_debt,
            "reserved_credits": auth.org.reserved_credits,
            "retention_days": auth.org.retention_days,
            "model_processing": auth.org.model_processing,
            "evidence_pictures": auth.org.evidence_pictures,
        },
        "membership_role": auth.role,
        "capabilities": sorted(name for name in CAPABILITIES if allowed(auth.role, name)),
    }


class RunTokenRequest(BaseModel):
    environment_id: UUID
    agent_count: int = Field(ge=1, le=20)


@router.post("/run-token")
async def create_run_token(
    body: RunTokenRequest,
    auth: AuthContext = Depends(require_capability("run.token")),
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> dict[str, object]:
    if not session:
        raise HTTPException(403, "A run token needs an interactive sign-in.")
    async with get_tenant_session(auth.org.id) as db:
        env = await db.get(Environment, body.environment_id)
        if env is None:
            raise HTTPException(404, "Environment not found")
        if env.mode != "observe":
            raise HTTPException(403, "Token scope requires Observe mode.")
    token = run_grant.issue(hash_session_token(session), auth.org.id, body.environment_id, body.agent_count)
    return {"token": token, "expires_in": run_grant.TTL_SECONDS, "scope": "observe:create-one,read-own"}


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    all_devices: bool = False,
    crowdlens_session: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> dict[str, bool]:
    token = crowdlens_session
    header = request.headers.get("authorization", "")
    if not token and header and get_settings().app_env != "test":
        raise HTTPException(401, "Logout requires the parent session cookie.")
    if not token and header.lower().startswith("bearer "):
        token = header[7:].strip()
    if token:
        await revoke_session(token, all_devices=all_devices)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/", secure=get_settings().app_env == "production")
    return {"logged_out": True}


class CloseWorkspaceRequest(BaseModel):
    confirm_name: str = Field(max_length=200)


@router.delete("/account")
async def delete_account(
    body: CloseWorkspaceRequest,
    response: Response,
    auth: AuthContext = Depends(require_capability("workspace.delete")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, object]:
    """Close the workspace now. Cancellation at the provider and erasure continue in the background."""
    if body.confirm_name.strip() != auth.org.name.strip():
        raise HTTPException(status_code=422, detail="Enter the workspace name exactly to confirm.")
    result = await db.scalar(text("SELECT public.cl_close_workspace(:session)"), {"session": auth.session_id})
    if result == "stale":
        raise HTTPException(status_code=403, detail="Sign in again, then close the workspace within 15 minutes.")
    if result != "accepted":
        raise HTTPException(status_code=409, detail="This workspace cannot be closed from this session.")
    response.delete_cookie(SESSION_COOKIE_NAME, path="/", secure=get_settings().app_env == "production")
    return {"closing": True, "financial_records_kept_days": get_settings().financial_retention_days}
