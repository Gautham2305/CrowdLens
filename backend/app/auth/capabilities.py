"""One table that decides what each workspace role may do, and which operations leave an audit record."""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Depends, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.auth.service import TENANT_DB, AuthContext, get_current_auth

MEMBER = frozenset({"owner", "admin", "member"})
MANAGER = frozenset({"owner", "admin"})
OWNER = frozenset({"owner"})

CAPABILITIES: dict[str, frozenset[str]] = {
    "finding.triage": MEMBER,
    "persona.interview": MEMBER,
    "report.export": MEMBER,
    "project.manage": MANAGER,
    "environment.verify": MANAGER,
    "run.manage": MANAGER,
    "run.token": MANAGER,
    "load.dispatch": MANAGER,
    "schedule.manage": MANAGER,
    "companion.manage": MANAGER,
    "billing.view": MANAGER,
    "member.view": MANAGER,
    # Money, legal attestations, stored secrets and outbound data belong to the owner.
    "billing.manage": OWNER,
    "account.link": OWNER,
    "environment.attest": OWNER,
    "environment.scope": OWNER,
    "load.authorize": OWNER,
    "credential.manage": OWNER,
    "webhook.manage": OWNER,
    "member.manage": OWNER,
    "workspace.settings": OWNER,
    "workspace.delete": OWNER,
    "workspace.audit": OWNER,
}
# Written in the operation's own transaction, so a record exists exactly when the change does.
# Attestation, verification revocation, read scope and changes to the team write their own richer event.
AUDITED = frozenset({
    "billing.manage", "account.link", "load.authorize", "load.dispatch", "credential.manage", "webhook.manage",
    "workspace.settings", "workspace.delete", "schedule.manage", "finding.triage", "run.token",
})


def allowed(role: str, capability: str) -> bool:
    return role in CAPABILITIES[capability]


async def record(db: AsyncSession, auth: AuthContext, action: str, resource_type: str, resource_id: str | None,
                 details: dict[str, Any] | None = None) -> None:
    await db.execute(text("SELECT public.cl_audit(:session, :action, :type, :id, CAST(:details AS jsonb))"), {
        "session": auth.session_id, "action": action, "type": resource_type, "id": resource_id,
        "details": json.dumps(details or {}),
    })


def require_capability(capability: str) -> Callable[..., Awaitable[AuthContext]]:
    if capability not in CAPABILITIES:
        raise ValueError(f"Unknown capability: {capability}")

    def check(auth: AuthContext) -> AuthContext:
        if not allowed(auth.role, capability):
            raise HTTPException(status_code=403, detail="Your workspace role does not permit this operation.")
        return auth

    if capability not in AUDITED:
        async def gate(auth: AuthContext = Depends(get_current_auth)) -> AuthContext:  # pyright: ignore[reportRedeclaration]
            return check(auth)
    else:
        async def gate(
            request: Request, auth: AuthContext = Depends(get_current_auth),
            db: AsyncSession = TENANT_DB,
        ) -> AuthContext:
            check(auth)
            try:
                params = {key: str(uuid.UUID(str(value))) for key, value in request.path_params.items()}
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Invalid resource identifier.") from exc
            target = next(reversed(params.values()), None)
            await record(db, auth, capability, "endpoint", target,
                         {"method": request.method, "operation": request.scope["route"].name, **params})
            return auth
    gate.capability = capability  # type: ignore[attr-defined]
    return gate
