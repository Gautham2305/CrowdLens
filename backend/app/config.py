"""Application configuration and strict startup validation."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

DEFAULT_WHOP_PLAN_MAP: dict[str, dict[str, Any]] = {
    "instant_audit": {
        "whop_plan_id": "",
        "name": "Instant Audit",
        "price_usd": 0,
        "credits": 0,
        "billing_period": "free",
        "max_agents": 2,
    },
    "builder": {
        "whop_plan_id": "",
        "name": "Builder",
        "price_usd": 49,
        "credits": 120,
        "billing_period": "monthly",
        "max_agents": 20,
    },
    "pro_team": {
        "whop_plan_id": "",
        "name": "Pro Team",
        "price_usd": 149,
        "credits": 400,
        "billing_period": "monthly",
        "max_agents": 20,
        "allow_schedules": True,
    },
    "agency_scale": {
        "whop_plan_id": "",
        "name": "Agency & Scale",
        "price_usd": 349,
        "credits": 1000,
        "billing_period": "monthly",
        "max_agents": 20,
        "allow_schedules": True,
    },
    "credit_pack_100": {
        "whop_plan_id": "",
        "name": "100 Credit Pack",
        "price_usd": 29,
        "credits": 100,
        "billing_period": "one_time",
        "max_agents": 20,
    },
    "credit_pack_500": {
        "whop_plan_id": "",
        "name": "500 Credit Pack",
        "price_usd": 119,
        "credits": 500,
        "billing_period": "one_time",
        "max_agents": 20,
    },
}


_SECRETS_DIR = os.environ.get("SECRETS_DIR", "/run/secrets")


class Settings(BaseSettings):
    """Strongly-typed runtime settings for CrowdLens."""

    model_config = SettingsConfigDict(
        env_file=".env",
        # One file per secret, named after its setting. An environment variable still wins, so nothing existing changes.
        secrets_dir=_SECRETS_DIR if Path(_SECRETS_DIR).is_dir() else None,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: Literal["development", "test", "production"] = "development"
    service_role: Literal["all", "api", "worker", "maintenance"] = "all"
    isolate_target_processes: bool = False
    app_base_url: str = "http://localhost:3000"
    api_base_url: str = "http://localhost:8000"

    database_admin_url: str = Field(
        default="postgresql+asyncpg://crowdlens_admin:crowdlens_dev_admin@127.0.0.1:5433/crowdlens", repr=False,
    )
    database_url: str = Field(
        default="postgresql+asyncpg://crowdlens_app:crowdlens_dev_app@127.0.0.1:5433/crowdlens", repr=False,
    )
    # Request-path service roles without row-security bypass. Required for the production API.
    database_auth_url: str = Field(default="", repr=False)
    database_billing_url: str = Field(default="", repr=False)
    database_platform_url: str = Field(default="", repr=False)

    session_secret: str = Field(
        repr=False,
        default_factory=lambda: secrets.token_hex(32),
        description="HMAC key for session tokens. Must be explicitly set in production.",
    )
    rotation_keys_json: str = Field(default="", repr=False, exclude=True)
    vault_master_key: str = Field(
        repr=False,
        default_factory=lambda: secrets.token_hex(32),
        description="Master key for HKDF/AES-256-GCM credential encryption.",
    )
    manifest_signing_key: str = Field(
        repr=False,
        default_factory=lambda: secrets.token_hex(32),
        description="Secret from which the Ed25519 key for run manifests is derived.",
    )

    # LLM providers & models (verified 2026 Anthropic API identifiers)
    anthropic_api_key: str = Field(default="", repr=False)
    anthropic_model_fast: str = "claude-haiku-5-5"
    anthropic_model_smart: str = "claude-sonnet-5-5"
    enable_orchestration_adviser: bool = False
    deterministic_observe_schedules: bool = False
    application_intelligence: Literal["legacy", "observed", "sonnet", "opus"] = "legacy"
    adaptive_persona_routing: bool = False
    quality_first_personas: bool = False
    inference_layout_maps: bool = True

    # Strict spending limits
    max_experiment_budget_usd: float = 20.0
    max_workspace_cost_usd: float = 20.0
    max_run_cost_usd: float = 4.50
    # Explicit commercial cost policy. No purchased-credit valuation is implied by a plan's sticker price.
    inference_micros_per_credit: int = 0
    # Private staging only: lets a production-shaped deployment talk to the Whop sandbox.
    allow_sandbox_billing: bool = False
    max_instant_audit_cost_usd: float = 0.12
    # Google OAuth 2.0
    google_client_id: str = ""
    google_client_secret: str = Field(default="", repr=False)
    google_redirect_uri: str = "http://localhost:3000/api/auth/google/callback"

    # Whop Commercial Billing (primary & sole initial MoR)
    whop_env: Literal["sandbox", "production"] = "sandbox"
    whop_api_key: str = Field(default="", repr=False)
    whop_webhook_secret: str = Field(default="", repr=False)
    whop_company_id: str = ""
    whop_app_id: str = ""
    whop_token_public_key: str = ""
    whop_token_issuer: str = "urn:whopcom:exp-proxy"  # noqa: S105 - a public name
    whop_client_id: str = ""
    whop_client_secret: str = Field(default="", repr=False)
    whop_api_version_date: str = "2026-07-01"
    whop_plan_map_json: str = ""

    # Execution & hardware caps
    max_concurrent_browsers: int = 2
    max_workspace_open_runs: int = Field(default=4, ge=1, le=100)
    browser_recycle_after_sessions: int = 5
    local_proving_ground_allowlist: str = "127.0.0.1:8765,localhost:8765"

    # Storage & external utilities
    artifacts_dir: str = ".crowdlens-artifacts"
    storage_backend: Literal["local", "s3"] = "local"
    s3_endpoint_url: str = ""
    s3_region: str = "us-east-1"
    s3_bucket: str = ""
    # A customer-managed key. Without one the provider encrypts with its own key.
    s3_kms_key_id: str = ""
    # Off for providers that always encrypt and refuse the header.
    s3_encryption_header: bool = True
    s3_access_key_id: str = Field(default="", repr=False)
    s3_secret_access_key: str = Field(default="", repr=False)

    google_crux_api_key: str = Field(default="", repr=False)
    # Traces, network recordings, video and whole-page pictures can hold anything that a page shows. For local debugging only.
    raw_evidence_media: bool = False
    # An explicit path, or a command name resolved from PATH.
    k6_binary_path: str = "k6"
    node_engines_dir: str = "packages/node-engines"

    # A coupon up to this share of the list price is granted without review. Deeper discounts wait for an operator.
    billing_max_discount_percent: int = Field(default=50, ge=0, le=100)
    # Paid features continue this long after a failed renewal while the provider retries the charge.
    billing_grace_days: int = Field(default=5, ge=0, le=30)
    # One administrator may apply corrections up to this size. A larger one needs a second administrator.
    admin_adjustment_solo_limit: int = Field(default=100, ge=0, le=10000)

    # Pseudonymised billing records outlive a closed workspace. The period needs the owner's legal confirmation.
    manifest_recheck_seconds: int = Field(default=60, ge=0, le=3600)
    financial_retention_days: int = Field(default=2555, ge=365, le=3650)
    # Optional HTTPS endpoint (Slack-compatible JSON) that receives each new operational alert once.
    alert_webhook_url: str = Field(default="", repr=False)

    # Bearer token for the API's /metrics. In production the route stays closed without one.
    metrics_token: str = Field(default="", repr=False)
    metrics_port: int = Field(default=9464, ge=0, le=65535)
    # Request-rate limits. Only a test stack that sends everything from one address turns them off.
    request_limits: bool = True
    # Refuse to start when a secret arrives as an environment variable, which any child process or crash dump could show.
    require_file_secrets: bool = False

    # Admin bootstrap emails (comma-separated)
    admin_emails: str = ""

    @field_validator("max_concurrent_browsers")
    @classmethod
    def _clamp_browsers(cls, v: int) -> int:
        return max(1, min(v, 16))

    @property
    def whop_base_url(self) -> str:
        if self.whop_env == "production":
            return "https://api.whop.com/api/v1"
        return "https://sandbox-api.whop.com/api/v1"

    @property
    def billing_plans(self) -> dict[str, dict[str, Any]]:
        if self.whop_plan_map_json.strip():
            parsed = json.loads(self.whop_plan_map_json)
            merged = {k: dict(v) for k, v in DEFAULT_WHOP_PLAN_MAP.items()}
            for k, val in parsed.items():
                if k in merged:
                    merged[k].update(val)
                else:
                    merged[k] = val
            return merged
        return DEFAULT_WHOP_PLAN_MAP

    @property
    def proving_ground_hosts(self) -> set[str]:
        if self.app_env == "production":
            return set()
        return {
            item.strip().lower()
            for item in self.local_proving_ground_allowlist.split(",")
            if item.strip()
        }

    @property
    def admin_email_set(self) -> set[str]:
        return {e.strip().lower() for e in self.admin_emails.split(",") if e.strip()}

    @property
    def artifacts_path(self) -> Path:
        return Path(self.artifacts_dir).resolve()

    @property
    def unified_intelligence(self) -> bool:
        """Every deployment runs what production runs. Only the test suite also covers the older separate planners."""
        return self.app_env != "test"

    def service_database_url(self, service: str) -> str:
        url = {"auth": self.database_auth_url, "billing": self.database_billing_url,
               "platform": self.database_platform_url}[service]
        if not url and self.app_env == "production":
            raise RuntimeError(f"Production requires DATABASE_{service.upper()}_URL.")
        return url

    def _production_problems(self) -> list[str]:
        """Settings that start cleanly but would misbill, leak or spend without a limit."""
        # Retired evaluation switches must not look accepted by a commercial deployment.
        problems = [f"{name} is not supported in production" for name in sorted(os.environ)
                    if name.startswith(("VALIDATION_", "LIVE_VALIDATION_"))]
        if self.require_file_secrets:
            present = {name.lower() for name, value in os.environ.items() if value}
            problems += [f"{name.upper()} must be a file in {_SECRETS_DIR}, not an environment variable"
                         for name, field in type(self).model_fields.items() if field.repr is False and name in present]
        if not self.request_limits:
            problems.append("REQUEST_LIMITS cannot be turned off in production")
        problems += [f"{name.upper()} must be an https origin" for name in ("app_base_url", "api_base_url")
                     if not self._https_origin(getattr(self, name))]
        urls = {"database_url": self.database_url}
        if self.service_role == "api":
            urls |= {f"database_{name}_url": getattr(self, f"database_{name}_url")
                     for name in ("auth", "billing", "platform")}
            if "database_admin_url" in self.model_fields_set:
                problems.append("DATABASE_ADMIN_URL must not be given to the API")
            if self.whop_env != "production" and not self.allow_sandbox_billing:
                problems.append("WHOP_ENV must be production, or ALLOW_SANDBOX_BILLING explicitly enabled for staging")
            if not self.whop_company_id:
                problems.append("WHOP_COMPANY_ID is required")
            for slug, plan in self.billing_plans.items():
                if plan.get("price_usd") and not (plan.get("whop_plan_id") or plan.get("plan_id")):
                    problems.append(f"WHOP_PLAN_MAP_JSON has no provider plan for {slug}")
        else:
            urls["database_admin_url"] = self.database_admin_url
        for name, url in urls.items():
            if not url or name not in self.model_fields_set or "crowdlens_dev" in url or "127.0.0.1:5433" in url:
                problems.append(f"{name.upper()} must be set explicitly")
        users = [make_url(url).username for url in urls.values() if url]
        if len(set(users)) != len(users):
            problems.append("each database URL must use its own role")
        if self.alert_webhook_url and urlsplit(self.alert_webhook_url).scheme != "https":
            problems.append("ALERT_WEBHOOK_URL must use https")
        if self.storage_backend == "s3":
            if not self.s3_bucket:
                problems.append("S3_BUCKET is required")
            if self.s3_endpoint_url and not self._https_origin(self.s3_endpoint_url):
                problems.append("S3_ENDPOINT_URL must be an https origin")
            if bool(self.s3_access_key_id) != bool(self.s3_secret_access_key):
                problems.append("S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY must be set together")
        if self.inference_micros_per_credit <= 0:
            problems.append("INFERENCE_MICROS_PER_CREDIT must be positive")
        else:
            from backend.app.llm.allocation import FIXED, SEAT_MINIMUM

            largest = max((int(plan.get("max_agents", 0)) for plan in self.billing_plans.values()), default=0)
            if self.inference_micros_per_credit < SEAT_MINIMUM:
                problems.append(f"INFERENCE_MICROS_PER_CREDIT must be at least {SEAT_MINIMUM}, or no run can start")
            elif self.max_run_cost_usd * 1_000_000 < FIXED + largest * SEAT_MINIMUM:
                problems.append(f"MAX_RUN_COST_USD cannot fund the {largest} personas that the plans offer")
        for name in ("max_run_cost_usd", "max_workspace_cost_usd", "max_experiment_budget_usd"):
            if getattr(self, name) <= 0:
                problems.append(f"{name.upper()} must be positive")
        if not self.max_run_cost_usd <= self.max_workspace_cost_usd <= self.max_experiment_budget_usd:
            problems.append("inference caps must satisfy run <= workspace <= platform")
        return problems

    @staticmethod
    def _https_origin(value: str) -> bool:
        parsed = urlsplit(value)
        return (parsed.scheme == "https" and bool(parsed.hostname) and parsed.path in {"", "/"}
                and not parsed.query and not parsed.fragment and not parsed.username)

    def fingerprint(self) -> str:
        """Digest of the non-secret configuration, for comparing deployments without revealing values."""
        public = {name: value for name, value in self
                  if type(self).model_fields[name].repr and not any(
                      word in name for word in ("key", "secret", "password", "token", "email", "database"))}
        return hashlib.sha256(json.dumps(public, sort_keys=True, default=str).encode()).hexdigest()[:16]

    def validate_production_readiness(self) -> list[str]:
        """Return missing or unsafe settings; raises in production if critical secrets missing."""
        if self.rotation_keys_json:
            from backend.app.security.keyring import select_key
            select_key(self, "vault")
        warnings: list[str] = []
        if self.app_env == "production":
            if self.service_role == "all":
                raise RuntimeError("Production requires an explicit API or worker service role.")
            if self.raw_evidence_media:
                raise RuntimeError("RAW_EVIDENCE_MEDIA stores whole pages without masking. It is for local debugging only.")
            required_non_default = [
                ("VAULT_MASTER_KEY", self.vault_master_key),
                ("MANIFEST_SIGNING_KEY", self.manifest_signing_key),
            ]
            durable_fields = ["vault_master_key", "manifest_signing_key"]
            if self.service_role == "api":
                required_non_default.extend((
                    ("SESSION_SECRET", self.session_secret),
                    ("GOOGLE_CLIENT_ID", self.google_client_id),
                    ("GOOGLE_CLIENT_SECRET", self.google_client_secret),
                    ("WHOP_API_KEY", self.whop_api_key),
                    ("WHOP_WEBHOOK_SECRET", self.whop_webhook_secret),
                ))
                durable_fields.append("session_secret")
            elif self.service_role == "maintenance":
                required_non_default.append(("WHOP_API_KEY", self.whop_api_key))
            missing = [k for k, v in required_non_default if not v or "replace_with" in v]
            for field in durable_fields:
                if field not in self.model_fields_set or len(getattr(self, field)) < 32:
                    if field.upper() not in missing:
                        missing.append(field.upper())
            if missing:
                raise RuntimeError(f"Production requires configured secrets: {', '.join(missing)}")
            problems = self._production_problems()
            if problems:
                raise RuntimeError("Unsafe production configuration: " + "; ".join(problems))
        else:
            if not self.anthropic_api_key:
                warnings.append("ANTHROPIC_API_KEY not set: live LLM calls blocked until configured.")
            if not self.google_client_id or not self.google_client_secret:
                warnings.append("GOOGLE_CLIENT_ID/SECRET not set: live Google OAuth unavailable.")
            if not self.whop_api_key or not self.whop_webhook_secret:
                warnings.append("WHOP_API_KEY/WEBHOOK_SECRET not set: live Whop API calls disabled.")
        return warnings


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
