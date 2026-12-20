"""Authentication route security regressions."""

from __future__ import annotations

import pytest
from backend.app.api import auth_routes
from backend.app.auth.service import sign_oauth_state_blob
from fastapi import HTTPException
from starlette.requests import Request


def _request() -> Request:
    return Request({"type": "http", "headers": [], "client": ("127.0.0.1", 12345)})


@pytest.mark.asyncio
async def test_google_callback_requires_oauth_nonce_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_exchange(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("OAuth code exchange must not run without the CSRF nonce cookie")

    monkeypatch.setattr(auth_routes, "exchange_google_code", fail_exchange)

    state = sign_oauth_state_blob({"verifier": "pkce-verifier", "nonce": "expected", "redirect_to": "/dashboard"})
    with pytest.raises(HTTPException) as exc:
        await auth_routes.google_oauth_callback(
            request=_request(),
            code="auth-code",
            state=state,
            oauth_nonce=None,
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "OAuth CSRF nonce mismatch"


@pytest.mark.asyncio
async def test_google_callback_rejects_mismatched_oauth_nonce_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_exchange(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("OAuth code exchange must not run when the CSRF nonce mismatches")

    monkeypatch.setattr(auth_routes, "exchange_google_code", fail_exchange)

    state = sign_oauth_state_blob({"verifier": "pkce-verifier", "nonce": "expected", "redirect_to": "/dashboard"})
    with pytest.raises(HTTPException) as exc:
        await auth_routes.google_oauth_callback(
            request=_request(),
            code="auth-code",
            state=state,
            oauth_nonce="attacker-cookie",
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "OAuth CSRF nonce mismatch"
