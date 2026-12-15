"""Configuration validation tests."""

from __future__ import annotations

import pytest
from backend.app.config import Settings


def test_production_requires_explicit_generated_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_name in ("SESSION_SECRET", "VAULT_MASTER_KEY", "MANIFEST_SIGNING_KEY"):
        monkeypatch.delenv(env_name, raising=False)

    settings = Settings(
        app_env="production",
        google_client_id="google-client-id",
        google_client_secret="google-client-secret",
        whop_api_key="whop-api-key",
        whop_webhook_secret="whop-webhook-secret",
    )

    with pytest.raises(RuntimeError) as exc_info:
        settings.validate_production_readiness()

    message = str(exc_info.value)
    assert "SESSION_SECRET" in message
    assert "VAULT_MASTER_KEY" in message
    assert "MANIFEST_SIGNING_KEY" in message


def test_production_accepts_explicit_required_settings() -> None:
    settings = Settings(
        app_env="production",
        session_secret="session-secret",
        vault_master_key="vault-master-key",
        manifest_signing_key="manifest-signing-key",
        google_client_id="google-client-id",
        google_client_secret="google-client-secret",
        whop_api_key="whop-api-key",
        whop_webhook_secret="whop-webhook-secret",
    )

    assert settings.validate_production_readiness() == []
