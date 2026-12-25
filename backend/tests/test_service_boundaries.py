"""Least privilege across database roles, workspace capabilities and production configuration."""
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from backend.app.auth.capabilities import CAPABILITIES, MEMBER, allowed
from backend.app.auth.service import hash_session_token
from backend.app.config import Settings
from backend.app.db.models import AuditLog, DomainVerification, Environment, Membership, Organization, UserSession
from backend.app.db.session import get_admin_session, get_service_session, get_tenant_session
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

FORBIDDEN = {
    "auth": ("projects", "runs", "findings", "credential_sets", "credit_ledger_entries", "billing_webhook_events"),
    "billing": ("projects", "findings", "credential_sets", "user_sessions", "users", "whop_account_links"),
    "platform": ("projects", "findings", "credential_sets", "agent_steps", "oauth_challenges", "whop_account_links"),
}


async def sign_in_as(org, role):
    """Changing a role revokes existing sessions, so each role needs its own sign-in."""
    token = uuid4().hex
    async with get_admin_session() as db:
        member = await db.scalar(select(Membership).filter_by(org_id=org))
        member.role = role
        await db.flush()
        db.add(UserSession(user_id=member.user_id, active_org_id=org, token_hash=hash_session_token(token),
                           expires_at=datetime.now(UTC) + timedelta(hours=1)))
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
@pytest.mark.parametrize("service", FORBIDDEN)
async def test_service_role_reaches_only_its_tables(workspaces, service):  # noqa: F811
    async with get_service_session(service) as db:
        assert await db.scalar(text("SELECT current_user")) == f"crowdlens_{service}"
        assert await db.scalar(text(
            "SELECT NOT rolbypassrls AND NOT rolsuper AND NOT rolcreaterole FROM pg_roles WHERE rolname=current_user"))
        assert (await db.scalars(select(Organization.id))).all()
    for table in FORBIDDEN[service]:
        with pytest.raises(DBAPIError, match="permission denied"):
            async with get_service_session(service) as db:
                await db.execute(text(f"SELECT * FROM {table} LIMIT 1"))  # noqa: S608 - fixed names above


@pytest.mark.asyncio
async def test_console_is_read_only_and_never_sees_session_tokens(workspaces):  # noqa: F811
    for statement in ("UPDATE organizations SET credit_balance = 1", "DELETE FROM durable_jobs",
                      "UPDATE runs SET status = 'failed'", "SELECT token_hash FROM user_sessions",
                      "SELECT google_sub FROM users", "UPDATE audit_logs SET action = 'x'"):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with get_service_session("platform") as db:
                await db.execute(text(statement))


@pytest.mark.asyncio
async def test_tenant_role_cannot_rewrite_money_or_membership(workspaces):  # noqa: F811
    _, [(org, *_), _] = workspaces
    for statement in ("UPDATE memberships SET role = 'owner'", "UPDATE subscriptions SET plan_slug = 'agency_scale'",
                      "UPDATE credit_ledger_entries SET delta = 100000", "DELETE FROM credit_ledger_entries",
                      "UPDATE organizations SET plan_slug = 'agency_scale'", "UPDATE alembic_version SET version_num = 'x'",
                      "INSERT INTO audit_logs(id, action) VALUES (gen_random_uuid(), 'forged.event')"):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with get_tenant_session(org) as db:
                await db.execute(text(statement))


@pytest.mark.asyncio
async def test_audit_is_bound_to_the_active_session_and_workspace(workspaces):  # noqa: F811
    _, [(org, *_), (peer, *_)] = workspaces
    async with get_admin_session() as db:
        session = await db.scalar(select(UserSession.id).filter_by(active_org_id=org))
    call = text("SELECT public.cl_audit(:s, :a, 'endpoint', NULL, '{}'::jsonb)")
    for workspace, sid, action in ((peer, session, "billing.manage"), (org, uuid4(), "billing.manage"),
                                   (org, session, "Forged Event")):
        with pytest.raises(DBAPIError, match="Audit event denied|Invalid audit event"):
            async with get_tenant_session(workspace) as db:
                await db.execute(call, {"s": sid, "a": action})


@pytest.mark.asyncio
async def test_owner_only_operations_are_audited_with_the_change(workspaces):  # noqa: F811
    client, [(org, project, env, headers), _] = workspaces
    credential = {"alias": "QA login", "login_url": "https://example.test/login", "username": "tester",
                  "password": "synthetic-password"}
    url = f"/api/environments/{env}/credentials"
    assert (await client.post(url, headers=await sign_in_as(org, "admin"), json=credential)).status_code == 403
    headers = await sign_in_as(org, "owner")
    async with get_admin_session() as db:
        environment = await db.get(Environment, env)
        base = environment.base_url
        environment.is_verified = True
        db.add(DomainVerification(org_id=org, environment_id=env, status="verified", verified_at=datetime.now(UTC),
                                  target_host=environment.origin_host, method="dns_txt", token=uuid4().hex))
        assert not (await db.scalars(select(AuditLog).filter_by(org_id=org, action="credential.manage"))).all()
    credential["login_url"] = base
    # A rejected body rolls the audit row back with the operation.
    assert (await client.post(url, headers=headers, json={})).status_code == 422
    created = await client.post(url, headers=headers, json=credential)
    assert created.status_code in {200, 201}, created.text
    async with get_admin_session() as db:
        rows = (await db.scalars(select(AuditLog).filter_by(org_id=org, action="credential.manage"))).all()
        assert len(rows) == 1 and rows[0].details_json["env_id"] == str(env)
        assert "synthetic-password" not in json.dumps(rows[0].details_json)


@pytest.mark.asyncio
async def test_member_can_read_and_triage_but_not_spend(workspaces):  # noqa: F811
    client, [(org, project, _, _), _] = workspaces
    headers = await sign_in_as(org, "member")
    assert (await client.get(f"/api/projects/{project}", headers=headers)).status_code == 200
    # Past the gate: the finding simply does not exist.
    path = f"/api/runs/{uuid4()}/findings/{uuid4()}"
    assert (await client.patch(path, headers=headers, json={"status": "accepted"})).status_code == 404
    assert (await client.post("/api/billing/checkout", headers=headers, json={"plan_slug": "builder"})).status_code == 403


def test_capability_table_is_monotonic():
    for capability, roles in CAPABILITIES.items():
        assert "owner" in roles and roles <= MEMBER
        assert "admin" in roles or "member" not in roles
        assert not allowed("viewer", capability)


PLANS = json.dumps({slug: {"whop_plan_id": f"plan_{slug}"} for slug in
                    ("builder", "pro_team", "agency_scale", "credit_pack_100", "credit_pack_500")})


def production(role="api", **changes):
    def dsn(user):
        return f"postgresql+asyncpg://{user}:synthetic-password@db.internal/crowdlens"
    values = {
        "app_env": "production", "service_role": role, "app_base_url": "https://app.example.test",
        "api_base_url": "https://app.example.test", "database_url": dsn("crowdlens_app"),
        "session_secret": "synthetic-session-key" * 3, "vault_master_key": "synthetic-vault-key" * 3,
        "manifest_signing_key": "synthetic-manifest-key" * 3, "inference_micros_per_credit": 200_000,
    }
    if role == "api":
        values |= {f"database_{name}_url": dsn(f"crowdlens_{name}") for name in ("auth", "billing", "platform")}
        values |= {"google_client_id": "synthetic", "google_client_secret": "synthetic", "whop_api_key": "synthetic",
                   "whop_webhook_secret": "synthetic", "whop_company_id": "biz_synthetic", "whop_env": "production",
                   "whop_plan_map_json": PLANS}
    else:
        values["database_admin_url"] = dsn("crowdlens_control")
    return Settings(_env_file=None, **{**values, **changes})


@pytest.fixture
def bare_environment(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def test_complete_production_configuration_starts(bare_environment):
    assert production().validate_production_readiness() == []
    assert production("worker").validate_production_readiness() == []


@pytest.mark.parametrize(("role", "changes", "message"), [
    ("api", {"app_base_url": "http://app.example.test"}, "APP_BASE_URL"),
    ("api", {"whop_env": "sandbox"}, "WHOP_ENV"),
    ("api", {"whop_company_id": ""}, "WHOP_COMPANY_ID"),
    ("api", {"whop_plan_map_json": ""}, "WHOP_PLAN_MAP_JSON"),
    ("api", {"database_billing_url": ""}, "DATABASE_BILLING_URL"),
    ("api", {"database_auth_url": "postgresql+asyncpg://crowdlens_app:x@db.internal/crowdlens"}, "own role"),
    ("api", {"database_admin_url": "postgresql+asyncpg://crowdlens_control:x@db.internal/crowdlens"}, "DATABASE_ADMIN_URL"),
    ("worker", {"inference_micros_per_credit": 0}, "INFERENCE_MICROS_PER_CREDIT"),
    ("worker", {"max_run_cost_usd": 50.0}, "inference caps"),
    ("worker", {"database_url": "postgresql+asyncpg://crowdlens_app:crowdlens_dev_app@127.0.0.1:5433/crowdlens"}, "DATABASE_URL"),
])
def test_unsafe_production_configuration_refuses_to_start(bare_environment, role, changes, message):
    with pytest.raises(RuntimeError, match=message) as error:
        production(role, **changes).validate_production_readiness()
    assert "synthetic-" not in str(error.value)


@pytest.mark.parametrize("name", ["LIVE_VALIDATION_ADMISSION", "VALIDATION_APG_PROFILE"])
def test_retired_evaluation_switches_stop_a_production_start(bare_environment, monkeypatch, name):
    monkeypatch.setenv(name, "true")
    with pytest.raises(RuntimeError, match=name):
        production("worker").validate_production_readiness()


def test_production_and_evaluation_code_stay_separate():
    """The service never imports the evaluators, and the scorer never borrows the detectors it judges."""
    root = Path(__file__).parents[1]
    for source in (root / "app").rglob("*.py"):
        assert "backend.evals" not in source.read_text(encoding="utf-8"), source
    for name in ("final_live.py",):
        assert "backend.app.detectors" not in (root / "evals" / name).read_text(encoding="utf-8")
    source_text = "\n".join(path.read_text(encoding="utf-8") for path in (root / "app").rglob("*.py")).lower()
    for benchmark in ("books.toscrape", "automationexercise", "w3.org/wai/aria/apg", "tiddlywiki"):
        assert benchmark not in source_text


def test_configuration_never_prints_secrets(bare_environment):
    settings = production(anthropic_api_key="synthetic-provider-key")
    assert "synthetic-" not in repr(settings)
    assert settings.fingerprint() == production(anthropic_api_key="another").fingerprint()
    assert settings.fingerprint() != production(max_concurrent_browsers=4).fingerprint()
    assert production(whop_env="sandbox", allow_sandbox_billing=True).validate_production_readiness() == []
