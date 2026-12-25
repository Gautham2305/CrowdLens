"""Project, Environment, Domain Verification, Vault Credentials, Load Authorizations & Schedules."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlparse, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.auth.capabilities import record, require_capability
from backend.app.auth.service import TENANT_DB, AuthContext, get_current_auth
from backend.app.billing.entitlements import require_access
from backend.app.db.models import (
    CredentialSet,
    DomainVerification,
    Environment,
    LoadAuthorization,
    Organization,
    OutboundWebhook,
    Project,
    ScheduledRun,
)
from backend.app.orchestrator.admission import get_run_environment
from backend.app.orchestrator.queue import parse_simple_cron_next
from backend.app.orchestrator.webhooks import EVENTS, new_secret
from backend.app.security.ssrf import SSRFBlockedError, destination_in_scope, validate_and_pin_url
from backend.app.security.vault import compute_auth_context_hash, encrypt_extra_fields, encrypt_secret
from backend.app.verification.service import (
    PROOF_LIFETIME,
    current_proof,
    generate_verification_token,
    has_current_authority,
    has_fresh_authority,
    normalize_target_host,
    sign_load_authorization,
    verify_domain_dns_txt,
    verify_domain_well_known,
)

router = APIRouter(prefix="/api", tags=["projects"])


class ProjectCreate(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    primary_url: str
    description: str | None = None


class EnvironmentCreate(BaseModel):
    observe_read_paths: list[str] = Field(default_factory=list, max_length=256)
    name: str = Field(min_length=1, max_length=100)
    base_url: str
    mode: Literal["observe", "standard", "sandbox", "load"] = "observe"
    allowed_third_party_origins: list[str] = Field(default_factory=list, max_length=0)


class ObserveScope(BaseModel):
    """What the owner attests can be read without changing anything."""
    model_config = {"extra": "forbid"}

    prefixes: list[str] = Field(default_factory=list, max_length=64)
    exclusions: list[str] = Field(default_factory=list, max_length=128)
    asset_hosts: list[str] = Field(default_factory=list, max_length=64)
    graphql_paths: list[str] = Field(default_factory=list, max_length=8)


class ObserveScopeUpdate(ObserveScope):
    read_paths: list[str] = Field(default_factory=list, max_length=256)
    attested: Literal[True]


class VerifyInitRequest(BaseModel):
    method: Literal["dns_txt", "well_known"]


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
    username: str = Field(min_length=1, max_length=320)
    # A shorter one could not be told apart from ordinary text when evidence is cleaned.
    password: str = Field(min_length=6, max_length=1024)
    extra_fields: dict[str, str] = Field(default_factory=dict)


class ScheduleCreateRequest(BaseModel):
    environment_id: uuid.UUID
    cron_expr: str = Field(default="@daily", max_length=64)
    agent_count: int = Field(ge=1, le=20, default=10)


class WebhookCreateRequest(BaseModel):
    url: str = Field(max_length=2048)
    events: list[Literal["run.completed", "regression.detected"]] = Field(
        default_factory=lambda: list(EVENTS), min_length=1, max_length=len(EVENTS))


class OrgSettingsUpdate(BaseModel):
    retention_days: int | None = Field(default=None, ge=7, le=365)
    model_processing: bool | None = None
    evidence_pictures: bool | None = None


async def _effective_access(db: AsyncSession, env: Environment) -> dict[str, Any]:
    verified = await has_current_authority(db, env)
    return {"mode": env.mode if verified else "observe", "is_verified": verified,
            "is_sandbox_attested": verified and env.is_sandbox_attested}


async def _retire_grants(db: AsyncSession, env: Environment) -> None:
    env.mode = "observe"
    env.is_sandbox_attested = False
    env.sandbox_attestation_at = None
    for grant in await db.scalars(select(LoadAuthorization).where(
        LoadAuthorization.environment_id == env.id, LoadAuthorization.revoked_at.is_(None)).with_for_update()
    ):
        grant.revoked_at = datetime.now(UTC)


@router.get("/projects")
async def list_projects(
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = TENANT_DB,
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
                **await _effective_access(db, e),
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
    auth: AuthContext = Depends(require_capability("project.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    try:
        await asyncio.to_thread(validate_and_pin_url, body.primary_url)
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
    db: AsyncSession = TENANT_DB,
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
                **await _effective_access(db, e),
                "allowed_third_party_origins": e.allowed_third_party_origins,
                "observe_read_paths": e.observe_read_paths,
                "observe_scope": ObserveScope(**e.observe_scope).model_dump(),
            }
            for e in envs
        ],
    }


@router.post("/projects/{project_id}/environments")
async def create_environment(
    project_id: uuid.UUID,
    body: EnvironmentCreate,
    auth: AuthContext = Depends(require_capability("project.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    proj = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
    if not proj:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        await asyncio.to_thread(validate_and_pin_url, body.base_url)
        host = normalize_target_host(body.base_url)
        from backend.app.browser.capabilities import approved_reads
        approved_reads(body.base_url.strip(), body.observe_read_paths)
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
        observe_read_paths=body.observe_read_paths,
    )
    db.add(env)
    await db.flush()
    return {"id": str(env.id), "name": env.name, "origin_host": env.origin_host, "mode": env.mode}


async def _verified_environment(db: AsyncSession, env_id: uuid.UUID) -> Environment:
    env = await db.get(Environment, env_id, with_for_update=True)
    if not env:
        raise HTTPException(status_code=404, detail="Environment not found")
    if not await has_current_authority(db, env):
        raise HTTPException(status_code=403, detail="Verify domain ownership before choosing what CrowdLens may read.")
    return env


@router.put("/environments/{env_id}/scope")
async def set_observe_scope(
    env_id: uuid.UUID, body: ObserveScopeUpdate,
    auth: AuthContext = Depends(require_capability("environment.scope")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    from backend.app.browser.capabilities import read_scope
    env = await _verified_environment(db, env_id)
    options = body.model_dump(include=set(ObserveScope.model_fields))
    try:
        read_scope(env.base_url, body.read_paths, options)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    env.observe_scope = options
    env.observe_read_paths = body.read_paths
    await record(db, auth, "environment.scope_changed", "environment", str(env.id), {**options, "read_paths": body.read_paths})
    return {"observe_scope": options, "observe_read_paths": body.read_paths}


@router.post("/environments/{env_id}/scope/preview")
async def preview_observe_scope(
    env_id: uuid.UUID, auth: AuthContext = Depends(require_capability("project.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    from backend.app.verification.scope_preview import preview_scope
    env = await _verified_environment(db, env_id)
    try:
        return await preview_scope(env.base_url)
    except (SSRFBlockedError, ValueError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=422, detail=str(exc) or "The entry page could not be read.") from exc


@router.post("/environments/{env_id}/verify/init")
async def init_domain_verification(
    env_id: uuid.UUID,
    body: VerifyInitRequest,
    auth: AuthContext = Depends(require_capability("environment.verify")),
    db: AsyncSession = TENANT_DB,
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

    return _challenge(env, ver)


def _challenge(env: Environment, ver: DomainVerification) -> dict[str, str]:
    origin = urlsplit(env.base_url)
    place = (f"_crowdlens-verify.{env.origin_host.split(':', 1)[0]}" if ver.method == "dns_txt"
             else f"{origin.scheme}://{origin.netloc}/.well-known/crowdlens-verification.txt")
    return {"verification_id": str(ver.id), "method": ver.method, "token": ver.token, "place": place,
            "instructions": f"Add TXT record at {place} with value: {ver.token}" if ver.method == "dns_txt"
            else f"Serve plain text at {place} containing: {ver.token}"}


@router.get("/environments/{env_id}/authority")
async def get_authority(
    env_id: uuid.UUID, auth: AuthContext = Depends(require_capability("environment.verify")), db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    """What this environment's owner has proved and allowed, how long it lasts, and what is still open."""
    env = await db.get(Environment, env_id)
    if not env or env.org_id != auth.org.id:
        raise HTTPException(status_code=404, detail="Environment not found")
    now = datetime.now(UTC)
    proof = await current_proof(db, env)
    waiting = await db.scalar(select(DomainVerification).where(
        DomainVerification.environment_id == env_id, DomainVerification.status == "pending",
        DomainVerification.target_host == env.origin_host, DomainVerification.created_at > now - timedelta(hours=24),
    ).order_by(DomainVerification.created_at.desc()).limit(1)) if proof is None else None
    grants = (await db.scalars(select(LoadAuthorization).where(
        LoadAuthorization.environment_id == env_id, LoadAuthorization.revoked_at.is_(None), LoadAuthorization.window_end > now,
    ).order_by(LoadAuthorization.window_end.desc()).limit(20))).all() if proof is not None else []
    return {
        "verified_until": (proof.verified_at + PROOF_LIFETIME).isoformat() if proof is not None and proof.verified_at else None,
        "pending": {**_challenge(env, waiting), "last_error": waiting.last_error} if waiting is not None else None,
        "load_authorizations": [{"id": str(g.id), "owner_name": g.owner_name, "max_vus": g.max_vus,
                                 "max_duration_seconds": g.max_duration_seconds, "window_end": g.window_end.isoformat()} for g in grants],
    }


@router.delete("/environments/{env_id}/load-authorizations/{grant_id}")
async def revoke_load_authorization(
    env_id: uuid.UUID, grant_id: uuid.UUID, auth: AuthContext = Depends(require_capability("load.dispatch")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, bool]:
    """Anyone who may start load may also stop it for good. A test under way ends within a second."""
    grant = await db.get(LoadAuthorization, grant_id, with_for_update=True)
    if not grant or grant.org_id != auth.org.id or grant.environment_id != env_id:
        raise HTTPException(status_code=404, detail="Load authorization not found")
    grant.revoked_at = grant.revoked_at or datetime.now(UTC)
    return {"revoked": True}


@router.post("/environments/{env_id}/verify/check")
async def check_domain_verification(
    env_id: uuid.UUID,
    verification_id: uuid.UUID,
    auth: AuthContext = Depends(require_capability("environment.verify")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    env = await db.get(Environment, env_id, with_for_update=True)
    ver = (
        await db.execute(
            select(DomainVerification).where(
                DomainVerification.id == verification_id, DomainVerification.environment_id == env_id
            ).with_for_update()
        )
    ).scalar_one_or_none()
    if not env or not ver:
        raise HTTPException(status_code=404, detail="Verification record not found")

    if (ver.target_host != env.origin_host or ver.status != "pending"
            or ver.created_at <= datetime.now(UTC) - timedelta(hours=24)):
        raise HTTPException(status_code=409, detail="Request a fresh ownership challenge.")
    if ver.method == "dns_txt":
        ok, detail = await verify_domain_dns_txt(ver.target_host, ver.token)
    elif ver.method == "well_known":
        ok, detail = await verify_domain_well_known(env.base_url, ver.token)
    else:
        raise HTTPException(status_code=403, detail="Use DNS or the well-known origin file.")

    if ok:
        # A lapse in ownership must not revive an old sandbox or load grant.
        if not await has_current_authority(db, env):
            await _retire_grants(db, env)
        ver.status = "verified"
        ver.verified_at = datetime.now(UTC)
        ver.last_error = None
        env.is_verified = True
    else:
        # A DNS record can take hours to spread. The same challenge stays valid for its 24 hours.
        ver.last_error = detail

    return {"verified": ok, "status": ver.status, "detail": detail,
            "environment_mode": (await _effective_access(db, env))["mode"]}


@router.delete("/environments/{env_id}/verification")
async def revoke_verification(
    env_id: uuid.UUID, auth: AuthContext = Depends(require_capability("environment.verify")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, bool]:
    env = await db.get(Environment, env_id, with_for_update=True)
    if not env or env.org_id != auth.org.id:
        raise HTTPException(status_code=404, detail="Environment not found")
    env.is_verified = False
    await _retire_grants(db, env)
    for proof in await db.scalars(select(DomainVerification).where(
        DomainVerification.environment_id == env_id).with_for_update()
    ):
        proof.status = "revoked"
    await db.execute(text("SELECT public.cl_authority_event(:session, :env, NULL)"),
                     {"session": auth.session_id, "env": env_id})
    return {"revoked": True}


@router.post("/environments/{env_id}/sandbox-attest")
async def attest_sandbox_environment(
    env_id: uuid.UUID,
    body: SandboxAttestRequest,
    auth: AuthContext = Depends(require_capability("environment.attest")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    env = await db.get(Environment, env_id, with_for_update=True)
    if not env:
        raise HTTPException(status_code=404, detail="Environment not found")
    if not await has_current_authority(db, env):
        raise HTTPException(status_code=403, detail="Domain ownership verification required before Sandbox Attestation.")
    if not body.confirmed_non_production:
        raise HTTPException(status_code=400, detail="Must explicitly confirm environment is non-production.")

    env.is_sandbox_attested = True
    env.sandbox_attestation_at = datetime.now(UTC)
    env.mode = "sandbox"
    await db.execute(text("SELECT public.cl_authority_event(:session, :env, :statement)"),
                     {"session": auth.session_id, "env": env_id, "statement": body.attestation_statement})
    return {"is_sandbox_attested": True, "mode": env.mode}


@router.post("/environments/{env_id}/load-authorizations")
async def create_load_authorization(
    env_id: uuid.UUID,
    body: LoadAuthCreateRequest,
    auth: AuthContext = Depends(require_capability("load.authorize")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    env = (await db.execute(select(Environment).where(Environment.id == env_id))).scalar_one_or_none()
    if not env:
        raise HTTPException(status_code=404, detail="Environment not found")
    if not env.is_sandbox_attested or not await has_fresh_authority(db, env):
        raise HTTPException(
            status_code=403,
            detail="Load testing needs a confirmed test environment and proof that you still own the domain. "
                   "Keep the DNS record or file in place, or verify the domain again.",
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
    db: AsyncSession = TENANT_DB,
) -> list[dict[str, Any]]:
    rows = (
        await db.execute(select(CredentialSet).where(CredentialSet.environment_id == env_id)
                         .order_by(CredentialSet.created_at.desc(), CredentialSet.id))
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
    auth: AuthContext = Depends(require_capability("credential.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    env = (await db.execute(select(Environment).where(Environment.id == env_id))).scalar_one_or_none()
    if not env:
        raise HTTPException(status_code=404, detail="Environment not found")
    if not await has_current_authority(db, env):
        raise HTTPException(status_code=403, detail="Verify domain ownership before storing authenticated credentials.")
    login_url = (body.login_url or "").strip() or None
    if login_url and (not destination_in_scope(login_url, {urlparse(env.base_url).netloc.lower()})
                      or urlparse(login_url).scheme != urlparse(env.base_url).scheme):
        raise HTTPException(status_code=422, detail=f"The sign-in page must be on {urlparse(env.base_url).netloc}, because ownership is proven only for that host.")

    cred = CredentialSet(
        org_id=auth.org.id,
        environment_id=env.id,
        alias=body.alias.strip(),
        login_url=login_url,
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
    auth: AuthContext = Depends(require_capability("credential.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, bool]:
    await db.execute(
        delete(CredentialSet).where(CredentialSet.id == cred_id, CredentialSet.environment_id == env_id)
    )
    return {"deleted": True}


@router.get("/projects/{project_id}/schedules")
async def list_schedules(
    project_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = TENANT_DB,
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
    auth: AuthContext = Depends(require_capability("schedule.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    await get_run_environment(db, org_id=auth.org.id, environment_id=body.environment_id, project_id=project_id)
    await require_access(db, auth.org.id, body.agent_count, scheduled=True)
    try:
        next_run = parse_simple_cron_next(body.cron_expr)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    sched = ScheduledRun(
        org_id=auth.org.id,
        project_id=project_id,
        environment_id=body.environment_id,
        cron_expr=body.cron_expr,
        agent_count=body.agent_count,
        next_run_at=next_run,
    )
    db.add(sched)
    await db.flush()
    return {"id": str(sched.id), "next_run_at": sched.next_run_at.isoformat()}


@router.delete("/projects/{project_id}/schedules/{schedule_id}")
async def disable_schedule(
    project_id: uuid.UUID, schedule_id: uuid.UUID, auth: AuthContext = Depends(require_capability("schedule.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, bool]:
    schedule = await db.get(ScheduledRun, schedule_id, with_for_update=True)
    if not schedule or schedule.org_id != auth.org.id or schedule.project_id != project_id:
        raise HTTPException(status_code=404, detail="Schedule not found")
    schedule.enabled = False
    return {"disabled": True}


@router.get("/projects/{project_id}/webhooks")
async def list_webhooks(
    project_id: uuid.UUID,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = TENANT_DB,
) -> list[dict[str, Any]]:
    rows = (await db.execute(select(OutboundWebhook).where(OutboundWebhook.project_id == project_id))).scalars().all()
    return [{"id": str(w.id), "url": w.url, "events": w.events, "enabled": w.enabled} for w in rows]


@router.post("/projects/{project_id}/webhooks")
async def create_webhook(
    project_id: uuid.UUID,
    body: WebhookCreateRequest,
    auth: AuthContext = Depends(require_capability("webhook.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    project = await db.get(Project, project_id)
    if project is None or project.org_id != auth.org.id:
        raise HTTPException(status_code=404, detail="Project not found")
    if urlsplit(body.url).scheme != "https":
        raise HTTPException(status_code=422, detail="An HTTPS destination is required.")
    try:
        await asyncio.to_thread(validate_and_pin_url, body.url)
    except SSRFBlockedError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    active = await db.scalar(select(func.count()).select_from(OutboundWebhook).where(
        OutboundWebhook.project_id == project_id, OutboundWebhook.enabled.is_(True)))
    if (active or 0) >= 5:
        raise HTTPException(status_code=409, detail="A project can have five active webhooks.")
    secret = new_secret()
    wh = OutboundWebhook(
        project_id=project_id,
        org_id=auth.org.id,
        url=body.url,
        secret_hmac=encrypt_secret(auth.org.id, secret),
        events=sorted(set(body.events)),
    )
    db.add(wh)
    await db.flush()
    # The only time the signing secret leaves the vault.
    return {"id": str(wh.id), "url": wh.url, "events": wh.events, "signing_secret": secret}


@router.post("/projects/{project_id}/webhooks/{hook_id}/rotate")
async def rotate_webhook_secret(
    project_id: uuid.UUID, hook_id: uuid.UUID, auth: AuthContext = Depends(require_capability("webhook.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, str]:
    hook = await _webhook(db, auth, project_id, hook_id)
    if not hook.enabled:
        raise HTTPException(status_code=409, detail="This webhook was revoked.")
    secret = new_secret()
    hook.secret_hmac = encrypt_secret(auth.org.id, secret)
    return {"id": str(hook.id), "signing_secret": secret}


@router.get("/projects/{project_id}/webhooks/{hook_id}/deliveries")
async def list_webhook_deliveries(
    project_id: uuid.UUID, hook_id: uuid.UUID, auth: AuthContext = Depends(require_capability("project.manage")),
    db: AsyncSession = TENANT_DB,
) -> list[dict[str, Any]]:
    await _webhook(db, auth, project_id, hook_id)
    rows = await db.execute(text("""
        SELECT id, event, status, attempts, response_status, last_error, created_at, delivered_at,
               CASE WHEN status = 'pending' THEN next_attempt_at END AS next_attempt_at
        FROM public.webhook_deliveries WHERE webhook_id = :hook ORDER BY created_at DESC LIMIT 50"""), {"hook": hook_id})
    return [{key: value.isoformat() if isinstance(value, datetime) else str(value) if isinstance(value, uuid.UUID) else value
             for key, value in row.items()} for row in rows.mappings()]


async def _webhook(db: AsyncSession, auth: AuthContext, project_id: uuid.UUID, hook_id: uuid.UUID) -> OutboundWebhook:
    hook = await db.get(OutboundWebhook, hook_id, with_for_update=True)
    if not hook or hook.org_id != auth.org.id or hook.project_id != project_id:
        raise HTTPException(status_code=404, detail="Webhook not found")
    return hook


@router.delete("/projects/{project_id}/webhooks/{hook_id}")
async def revoke_webhook(
    project_id: uuid.UUID, hook_id: uuid.UUID, auth: AuthContext = Depends(require_capability("webhook.manage")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, bool]:
    (await _webhook(db, auth, project_id, hook_id)).enabled = False
    return {"revoked": True}


@router.patch("/settings/organization")
async def update_org_settings(
    body: OrgSettingsUpdate,
    auth: AuthContext = Depends(require_capability("workspace.settings")),
    db: AsyncSession = TENANT_DB,
) -> dict[str, Any]:
    """Change only what the request names. Turning model processing off stops the next model request, even in a run that is under way."""
    org = (await db.execute(select(Organization).where(Organization.id == auth.org.id).with_for_update())).scalar_one()
    for name, value in body.model_dump(exclude_none=True).items():
        setattr(org, name, value)
    return {"retention_days": org.retention_days, "model_processing": org.model_processing, "evidence_pictures": org.evidence_pictures}
