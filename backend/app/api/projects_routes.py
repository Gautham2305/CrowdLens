"""Project, Environment, Domain Verification, Vault Credentials, Load Authorizations & Schedules."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.auth.service import AuthContext, get_current_auth, get_tenant_db_for_auth
from backend.app.db.models import (
    AuditLog,
    CredentialSet,
    DomainVerification,
    Environment,
    LoadAuthorization,
    Organization,
    OutboundWebhook,
    Project,
    ScheduledRun,
)
from backend.app.orchestrator.queue import parse_simple_cron_next
from backend.app.security.ssrf import SSRFBlockedError, validate_and_pin_url
from backend.app.security.vault import compute_auth_context_hash, encrypt_extra_fields, encrypt_secret
from backend.app.verification.service import (
    generate_verification_token,
    normalize_target_host,
    sign_load_authorization,
    verify_domain_dns_txt,
    verify_domain_meta_tag,
    verify_domain_well_known,
)

router = APIRouter(prefix="/api", tags=["projects"])


class ProjectCreate(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    primary_url: str
    description: str | None = None


class EnvironmentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    base_url: str
    mode: Literal["observe", "standard", "sandbox", "load"] = "observe"
    allowed_third_party_origins: list[str] = Field(default_factory=list)


class VerifyInitRequest(BaseModel):
    method: Literal["dns_txt", "well_known", "meta_tag"]


class SandboxAttestRequest(BaseModel):
    confirmed_non_production: bool
    attestation_statement: str = Field(min_length=10)


class LoadAuthCreateRequest(BaseModel):
    owner_name: str = Field(min_length=2, max_length=200)
    max_vus: int = Field(ge=1, le=500, default=50)
    max_duration_seconds: int = Field(ge=10, le=600, default=120)
    window_hours: int = Field(ge=1, le=24, default=4)


class CredentialCreateRequest(BaseModel):
    alias: str = Field(min_length=1, max_length=64)
    login_url: str | None = None
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)
    extra_fields: dict[str, str] = Field(default_factory=dict)


class ScheduleCreateRequest(BaseModel):
    environment_id: uuid.UUID
    cron_expr: str = Field(default="@daily", max_length=64)
    agent_count: int = Field(ge=1, le=20, default=10)


class WebhookCreateRequest(BaseModel):
    url: str
    secret_hmac: str = Field(min_length=8)
    events: list[str] = Field(default_factory=lambda: ["run.completed", "regression.detected"])


class OrgSettingsUpdate(BaseModel):
    retention_days: int = Field(ge=7, le=365)


@router.get("/projects")
async def list_projects(
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> list[dict[str, Any]]:
    projs = (await db.execute(select(Project).order_by(Project.created_at.desc()))).scalars().all()
    envs = (await db.execute(select(Environment))).scalars().all()
    envs_by_proj: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for e in envs:
        envs_by_proj.setdefault(e.project_id, []).append(
            {
                "id": str(e.id),
                "name": e.name,
                "base_url": e.base_url,
                "origin_host": e.origin_host,
                "mode": e.mode,
                "is_verified": e.is_verified,
                "is_sandbox_attested": e.is_sandbox_attested,
            }
        )
    return [
        {
            "id": str(p.id),
            "name": p.name,
            "primary_url": p.primary_url,
            "description": p.description,
            "created_at": p.created_at.isoformat(),
            "environments": envs_by_proj.get(p.id, []),
        }
        for p in projs
    ]


@router.post("/projects")
async def create_project(
    body: ProjectCreate,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    try:
        validate_and_pin_url(body.primary_url)
        host = normalize_target_host(body.primary_url)
    except (SSRFBlockedError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    proj = Project(
        org_id=auth.org.id,
        name=body.name.strip(),
        primary_url=body.primary_url.strip(),
        description=body.description,
    )
    db.add(proj)
    await db.flush()

    env = Environment(
        org_id=auth.org.id,
        project_id=proj.id,
        name="Primary",
        base_url=body.primary_url.strip(),
        origin_host=host,
        mode="observe",
    )
    db.add(env)
    await db.flush()
    return {
        "id": str(proj.id),
        "name": proj.name,
        "primary_url": proj.primary_url,
        "default_environment_id": str(env.id),
    }


@router.get("/projects/{project_id}")
async def get_project(
    project_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    proj = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    envs = (await db.execute(select(Environment).where(Environment.project_id == project_id))).scalars().all()
    return {
        "id": str(proj.id),
        "name": proj.name,
        "primary_url": proj.primary_url,
        "description": proj.description,
        "environments": [
            {
                "id": str(e.id),
                "name": e.name,
                "base_url": e.base_url,
                "origin_host": e.origin_host,
                "mode": e.mode,
                "is_verified": e.is_verified,
                "is_sandbox_attested": e.is_sandbox_attested,
                "allowed_third_party_origins": e.allowed_third_party_origins,
            }
            for e in envs
        ],
    }


@router.post("/projects/{project_id}/environments")
async def create_environment(
    project_id: uuid.UUID,
    body: EnvironmentCreate,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    proj = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        validate_and_pin_url(body.base_url)
        host = normalize_target_host(body.base_url)
    except (SSRFBlockedError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    env = Environment(
        org_id=auth.org.id,
        project_id=proj.id,
        name=body.name.strip(),
        base_url=body.base_url.strip(),
        origin_host=host,
        mode="observe",  # Always starts in observe until verified/attested
        allowed_third_party_origins=body.allowed_third_party_origins,
    )
    db.add(env)
    await db.flush()
    return {"id": str(env.id), "name": env.name, "origin_host": env.origin_host, "mode": env.mode}


@router.post("/environments/{env_id}/verify/init")
async def init_domain_verification(
    env_id: uuid.UUID,
    body: VerifyInitRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    env = (await db.execute(select(Environment).where(Environment.id == env_id))).scalar_one_or_none()
    if not env:
        raise HTTPException(status_code=404, detail="Environment not found")

    token = generate_verification_token()
    ver = DomainVerification(
        org_id=auth.org.id,
        environment_id=env.id,
        method=body.method,
        token=token,
        target_host=env.origin_host,
        status="pending",
    )
    db.add(ver)
    await db.flush()

    hostname_only = env.origin_host.split(":", 1)[0]
    instructions = {
        "dns_txt": f"Add TXT record at _crowdlens-verify.{hostname_only} with value: {token}",
        "well_known": f"Serve plain text at {env.base_url.rstrip('/')}/.well-known/crowdlens-verification.txt containing: {token}",
        "meta_tag": f'Add <meta name="crowdlens-verification" content="{token}"> in <head> of {env.base_url}',
    }[body.method]
    return {"verification_id": str(ver.id), "method": body.method, "token": token, "instructions": instructions}


@router.post("/environments/{env_id}/verify/check")
async def check_domain_verification(
    env_id: uuid.UUID,
    verification_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    env = (await db.execute(select(Environment).where(Environment.id == env_id))).scalar_one_or_none()
    ver = (
        await db.execute(
            select(DomainVerification).where(
                DomainVerification.id == verification_id, DomainVerification.environment_id == env_id
            )
        )
    ).scalar_one_or_none()
    if not env or not ver:
        raise HTTPException(status_code=404, detail="Verification record not found")

    if ver.method == "dns_txt":
        ok, detail = await verify_domain_dns_txt(ver.target_host, ver.token)
    elif ver.method == "well_known":
        ok, detail = await verify_domain_well_known(env.base_url, ver.token)
    else:
        ok, detail = await verify_domain_meta_tag(env.base_url, ver.token)

    if ok:
        ver.status = "verified"
        ver.verified_at = datetime.now(UTC)
        ver.last_error = None
        env.is_verified = True
        if env.mode == "observe":
            env.mode = "standard"
    else:
        ver.status = "failed"
        ver.last_error = detail

    return {"verified": ok, "status": ver.status, "detail": detail, "environment_mode": env.mode}


@router.post("/environments/{env_id}/sandbox-attest")
async def attest_sandbox_environment(
    env_id: uuid.UUID,
    body: SandboxAttestRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    env = (await db.execute(select(Environment).where(Environment.id == env_id))).scalar_one_or_none()
    if not env:
        raise HTTPException(status_code=404, detail="Environment not found")
    if not env.is_verified:
        raise HTTPException(status_code=403, detail="Domain ownership verification required before Sandbox Attestation.")
    if not body.confirmed_non_production:
        raise HTTPException(status_code=400, detail="Must explicitly confirm environment is non-production.")

    env.is_sandbox_attested = True
    env.sandbox_attestation_at = datetime.now(UTC)
    env.mode = "sandbox"
    db.add(
        AuditLog(
            org_id=auth.org.id,
            user_id=auth.user.id,
            action="environment.sandbox_attested",
            resource_type="environment",
            resource_id=str(env.id),
            details_json={"statement": body.attestation_statement},
        )
    )
    return {"is_sandbox_attested": True, "mode": env.mode}


@router.post("/environments/{env_id}/load-authorizations")
async def create_load_authorization(
    env_id: uuid.UUID,
    body: LoadAuthCreateRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    env = (await db.execute(select(Environment).where(Environment.id == env_id))).scalar_one_or_none()
    if not env:
        raise HTTPException(status_code=404, detail="Environment not found")
    if not env.is_verified or not env.is_sandbox_attested:
        raise HTTPException(
            status_code=403,
            detail="Load testing requires both Domain Ownership Verification and Sandbox Attestation.",
        )

    now = datetime.now(UTC)
    window_end = now + timedelta(hours=body.window_hours)
    sig = sign_load_authorization(
        org_id=auth.org.id,
        environment_id=env.id,
        owner_name=body.owner_name.strip(),
        max_vus=body.max_vus,
        max_duration_seconds=body.max_duration_seconds,
        window_start=now,
        window_end=window_end,
    )
    la = LoadAuthorization(
        org_id=auth.org.id,
        environment_id=env.id,
        authorized_by_user_id=auth.user.id,
        owner_name=body.owner_name.strip(),
        max_vus=body.max_vus,
        max_duration_seconds=body.max_duration_seconds,
        window_start=now,
        window_end=window_end,
        signature=sig,
    )
    db.add(la)
    env.mode = "load"
    await db.flush()
    return {
        "id": str(la.id),
        "max_vus": la.max_vus,
        "max_duration_seconds": la.max_duration_seconds,
        "window_start": la.window_start.isoformat(),
        "window_end": la.window_end.isoformat(),
        "signature": la.signature,
    }


@router.get("/environments/{env_id}/credentials")
async def list_credentials(
    env_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> list[dict[str, Any]]:
    rows = (
        await db.execute(select(CredentialSet).where(CredentialSet.environment_id == env_id))
    ).scalars().all()
    # NEVER return decrypted secrets in API responses
    return [
        {
            "id": str(c.id),
            "alias": c.alias,
            "login_url": c.login_url,
            "auth_context_hash": c.auth_context_hash,
            "created_at": c.created_at.isoformat(),
        }
        for c in rows
    ]


@router.post("/environments/{env_id}/credentials")
async def create_credential(
    env_id: uuid.UUID,
    body: CredentialCreateRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    env = (await db.execute(select(Environment).where(Environment.id == env_id))).scalar_one_or_none()
    if not env:
        raise HTTPException(status_code=404, detail="Environment not found")
    if not env.is_verified:
        raise HTTPException(status_code=403, detail="Verify domain ownership before storing authenticated credentials.")

    cred = CredentialSet(
        org_id=auth.org.id,
        environment_id=env.id,
        alias=body.alias.strip(),
        login_url=body.login_url,
        username_ciphertext=encrypt_secret(auth.org.id, body.username),
        password_ciphertext=encrypt_secret(auth.org.id, body.password),
        extra_fields_ciphertext=encrypt_extra_fields(auth.org.id, body.extra_fields) if body.extra_fields else None,
        auth_context_hash=compute_auth_context_hash(body.alias.strip(), body.username),
    )
    db.add(cred)
    await db.flush()
    return {"id": str(cred.id), "alias": cred.alias, "auth_context_hash": cred.auth_context_hash}


@router.delete("/environments/{env_id}/credentials/{cred_id}")
async def delete_credential(
    env_id: uuid.UUID,
    cred_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, bool]:
    await db.execute(
        delete(CredentialSet).where(CredentialSet.id == cred_id, CredentialSet.environment_id == env_id)
    )
    return {"deleted": True}


@router.get("/projects/{project_id}/schedules")
async def list_schedules(
    project_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> list[dict[str, Any]]:
    rows = (await db.execute(select(ScheduledRun).where(ScheduledRun.project_id == project_id))).scalars().all()
    return [
        {
            "id": str(r.id),
            "environment_id": str(r.environment_id),
            "cron_expr": r.cron_expr,
            "agent_count": r.agent_count,
            "enabled": r.enabled,
            "next_run_at": r.next_run_at.isoformat(),
        }
        for r in rows
    ]


@router.post("/projects/{project_id}/schedules")
async def create_schedule(
    project_id: uuid.UUID,
    body: ScheduleCreateRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    sched = ScheduledRun(
        org_id=auth.org.id,
        project_id=project_id,
        environment_id=body.environment_id,
        cron_expr=body.cron_expr,
        agent_count=body.agent_count,
        next_run_at=parse_simple_cron_next(body.cron_expr),
    )
    db.add(sched)
    await db.flush()
    return {"id": str(sched.id), "next_run_at": sched.next_run_at.isoformat()}


@router.get("/projects/{project_id}/webhooks")
async def list_webhooks(
    project_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> list[dict[str, Any]]:
    rows = (await db.execute(select(OutboundWebhook))).scalars().all()
    return [{"id": str(w.id), "url": w.url, "events": w.events, "enabled": w.enabled} for w in rows]


@router.post("/projects/{project_id}/webhooks")
async def create_webhook(
    project_id: uuid.UUID,
    body: WebhookCreateRequest,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_tenant_db_for_auth),
) -> dict[str, Any]:
    try:
        validate_and_pin_url(body.url)
    except SSRFBlockedError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    wh = OutboundWebhook(
        org_id=auth.org.id,
        url=body.url,
        secret_hmac=encrypt_secret(auth.org.id, body.secret_hmac),
        events=body.events,
    )
    db.add(wh)
    await db.flush()
    return {"id": str(wh.id), "url": wh.url}


@router.patch("/settings/organization")
async def update_org_settings(
    body: OrgSettingsUpdate,
    auth: AuthContext = Depends(get_current_auth),
) -> dict[str, int]:
    from backend.app.db.session import get_admin_session

    async with get_admin_session() as db:
        org = (await db.execute(select(Organization).where(Organization.id == auth.org.id))).scalar_one()
        org.retention_days = body.retention_days
    return {"retention_days": body.retention_days}
