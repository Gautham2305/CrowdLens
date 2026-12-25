"""Transactional anonymous Observe checkpoints for deterministic unified jobs.

The queue row and business records share a commit. A claim can resume between
seats and read-only units. It cannot re-enter an interrupted paid seat.
"""
from __future__ import annotations

import base64
import os
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.agent.runtime import AgentSessionOutcome, CandidateFinding
from backend.app.appintel.explorer import DiscoveryResult
from backend.app.config import get_settings
from backend.app.db.models import DurableJob, Run
from backend.app.db.session import database_now, get_tenant_session
from backend.app.evidence.store import EvidenceStore, StoredArtifact
from backend.app.personas.generator import GeneratedPersona
from backend.app.security.keyring import envelope, select_key, unpack

KEY = "observe_units_v1"
MAX_BYTES = 4 * 1024 * 1024


class EngineResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    findings: list[CandidateFinding]
    metadata: dict[str, Any]


class ObserveUnits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    scope: dict[str, Any]
    discovery: DiscoveryResult
    personas: list[GeneratedPersona]
    outcomes: list[AgentSessionOutcome] = Field(default_factory=list)
    artifacts: list[StoredArtifact] = Field(default_factory=list)
    specialists: dict[str, EngineResult] = Field(default_factory=dict)
    active_seat: str | None = None
    active_session: str | None = None

    def begin_seat(self, index: int, persona: str, session: str) -> bool:
        """Only a fresh, persisted claim can dispatch. A prior active seat is never retried."""
        if index != len(self.outcomes) or self.personas[index].id != persona:
            raise RuntimeError("Seat sequence is ambiguous.")
        if self.active_seat is not None:
            if self.active_seat != persona:
                raise RuntimeError("Active persona mismatch.")
            return False
        self.active_seat, self.active_session = persona, session
        return True

    def validate_bindings(self, scope: dict, store: EvidenceStore) -> None:
        ids = [p.id for p in self.personas]
        active = self.active_seat
        if (scope != self.scope or len(set(ids)) != scope["count"]
                or (active is not None and ids[len(self.outcomes):][:1] != [active])
                or (self.active_session is not None and (not active or
                    any(o.session_id == self.active_session for o in self.outcomes)))
                or len(ids) != scope["count"] or "intelligence" not in self.discovery.app_model
                or [o.persona_id for o in self.outcomes] != ids[:len(self.outcomes)]
                or (self.specialists and len(self.outcomes) != len(ids))
                or any(step.is_mutating for o in self.outcomes for step in o.steps)):
            raise RuntimeError("Unsafe checkpoint or execution scope changed.")
        for item in self.artifacts:
            if not store.verify_bytes(item.storage_key, item.sha256):
                raise RuntimeError("Missing or corrupt checkpoint artifact.")


@dataclass(frozen=True)
class Claim:
    org: uuid.UUID
    run: uuid.UUID
    job: uuid.UUID
    worker: str
    attempt: int
    packet: str | None

    def cipher(self, secret: bytes):
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=self.org.bytes,
                   info=b"crowdlens/observe/units/v1" + self.job.bytes).derive(
                       secret)
        return AESGCM(key)

    def encode(self, state: ObserveUnits) -> str:
        raw = state.model_dump_json(warnings="error").encode()
        if len(raw) > MAX_BYTES:
            raise RuntimeError("Observe checkpoint exceeds the bounded storage allocation.")
        nonce = os.urandom(12)
        version, secret = select_key(get_settings(), "vault")
        prefix = envelope(version)
        body = self.cipher(secret).encrypt(nonce, raw, self.run.bytes + prefix.encode())
        return prefix + base64.b64encode(nonce + body).decode("ascii")

    def restore(self, scope: dict, store: EvidenceStore) -> ObserveUnits:
        try:
            if not self.packet or len(self.packet) > 2 * MAX_BYTES:
                raise ValueError()
            version, packet = unpack(self.packet)
            _, secret = select_key(get_settings(), "vault", version)
            sealed = base64.b64decode(packet, validate=True)
            raw = self.cipher(secret).decrypt(sealed[:12], sealed[12:], self.run.bytes + envelope(version).encode())
            state = ObserveUnits.model_validate_json(raw)
            state.validate_bindings(scope, store)
            return state
        except Exception:
            raise RuntimeError("Observe checkpoint authentication or validation failed.") from None

    async def lock(self, db: AsyncSession) -> DurableJob:
        job = await db.get(DurableJob, self.job, with_for_update=True, populate_existing=True)
        if (not job or job.org_id != self.org or job.run_id != self.run or job.status != "running"
                or job.job_type != "execute_run" or job.locked_by != self.worker or job.attempts != self.attempt
                or not job.lease_expires_at or job.lease_expires_at <= await database_now(db)):
            raise RuntimeError("Work unit lease has expired.")
        return job

    async def save(self, db: AsyncSession, state: ObserveUnits) -> None:
        packet = self.encode(state)
        job = await self.lock(db)
        current = await db.get(Run, self.run, with_for_update=True, populate_existing=True)
        if not current or current.org_id != self.org or current.status != "running" or current.cancel_requested:
            raise RuntimeError("Work unit cancelled or no longer running.")
        job.payload_json = {**job.payload_json, KEY: packet}

    async def persist(self, state: ObserveUnits) -> None:
        async with get_tenant_session(self.org) as db:
            await self.save(db, state)


_active: ContextVar[Claim | None] = ContextVar("worker_claim", default=None)


def current_claim(org: uuid.UUID, run: uuid.UUID) -> Claim | None:
    claim = _active.get()
    if claim and (claim.org != org or claim.run != run):
        raise RuntimeError("Cross-scope worker claim.")
    return claim


@contextmanager
def active_claim(job: DurableJob):
    if job.run_id is None or job.locked_by is None:
        raise ValueError("Only a claimed run can hold a lease.")
    token = _active.set(Claim(job.org_id, job.run_id, job.id, job.locked_by, job.attempts, job.payload_json.get(KEY)))
    try:
        yield
    finally:
        _active.reset(token)
