"""The people of a workspace: who belongs to it, who is invited and which workspace a session works in."""

from __future__ import annotations

import secrets
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.auth.capabilities import require_capability
from backend.app.auth.service import TENANT_DB, AuthContext, get_current_auth, hash_session_token
from backend.app.config import get_settings

router = APIRouter(prefix="/api/team", tags=["team"])
Role = Literal["admin", "member"]
REFUSALS = {
    "denied": (403, "Your workspace role does not permit this operation."),
    "invalid": (422, "Enter a complete email address and choose a role."),
    "member": (409, "This person is already in the workspace."),
    "full": (409, "A workspace can have 25 people, open invitations included."),
    "missing": (404, "This is no longer there. It was used, withdrawn, or its time ended."),
    "owner": (409, "The owner's role cannot change, and the owner cannot leave. The owner can close the workspace."),
    "other_address": (403, "This invitation is for another email address. Sign in with the address that was invited."),
}


async def _call(db: AsyncSession, statement: str, **values: Any) -> str:
    result = await db.scalar(text(f"SELECT public.{statement}"), values)
    if result in REFUSALS:
        raise HTTPException(*REFUSALS[result])
    return str(result)


class Invitation(BaseModel):
    email: str = Field(min_length=5, max_length=255)
    role: Role


class RoleChange(BaseModel):
    role: Role


class Join(BaseModel):
    token: str = Field(min_length=20, max_length=100)


@router.get("")
async def list_team(auth: AuthContext = Depends(require_capability("member.view")), db: AsyncSession = TENANT_DB) -> dict[str, Any]:
    people = (await db.execute(text("SELECT * FROM public.cl_members(:session)"), {"session": auth.session_id})).mappings().all()
    invited = (await db.execute(text("""SELECT id, email, role, expires_at FROM public.workspace_invitations
        WHERE ended_at IS NULL AND expires_at > CURRENT_TIMESTAMP ORDER BY created_at"""))).mappings().all()
    return {"members": [{**row, "id": str(row["id"]), "joined_at": row["joined_at"].isoformat(), "you": row["id"] == auth.user.id} for row in people],
            "invitations": [{**row, "id": str(row["id"]), "expires_at": row["expires_at"].isoformat()} for row in invited]}


@router.post("/invitations")
async def invite(body: Invitation, auth: AuthContext = Depends(require_capability("member.manage")),
                 db: AsyncSession = TENANT_DB) -> dict[str, str]:
    token = secrets.token_urlsafe(32)
    await _call(db, "cl_invite_member(:session, :email, :role, :digest)", session=auth.session_id,
                email=body.email.strip().lower(), role=body.role, digest=hash_session_token(token))
    # The part after # never reaches a server log. Only this answer ever contains the token.
    return {"link": f"{get_settings().app_base_url.rstrip('/')}/join#{token}"}


@router.delete("/invitations/{invitation_id}")
async def withdraw(invitation_id: UUID, auth: AuthContext = Depends(require_capability("member.manage")),
                   db: AsyncSession = TENANT_DB) -> dict[str, str]:
    return {"status": await _call(db, "cl_withdraw_invitation(:session, :id)", session=auth.session_id, id=invitation_id)}


@router.patch("/members/{member_id}")
async def change_role(member_id: UUID, body: RoleChange, auth: AuthContext = Depends(require_capability("member.manage")),
                      db: AsyncSession = TENANT_DB) -> dict[str, str]:
    return {"status": await _call(db, "cl_change_member(:session, :id, :role)", session=auth.session_id, id=member_id, role=body.role)}


@router.delete("/members/{member_id}")
async def remove(member_id: UUID, auth: AuthContext = Depends(get_current_auth), db: AsyncSession = TENANT_DB) -> dict[str, str]:
    """The owner removes anybody else. Everybody else can only leave."""
    return {"status": await _call(db, "cl_change_member(:session, :id, NULL)", session=auth.session_id, id=member_id)}


@router.post("/join")
async def join(body: Join, auth: AuthContext = Depends(get_current_auth), db: AsyncSession = TENANT_DB) -> dict[str, str]:
    return {"status": await _call(db, "cl_join_workspace(:session, :digest)", session=auth.session_id, digest=hash_session_token(body.token))}


@router.post("/open/{workspace_id}")
async def open_workspace(workspace_id: UUID, auth: AuthContext = Depends(get_current_auth), db: AsyncSession = TENANT_DB) -> dict[str, bool]:
    if not await db.scalar(text("SELECT public.cl_open_workspace(:session, :org)"), {"session": auth.session_id, "org": workspace_id}):
        raise HTTPException(404, "You are not in this workspace, or it was closed.")
    return {"opened": True}
