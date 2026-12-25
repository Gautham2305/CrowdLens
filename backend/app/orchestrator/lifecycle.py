"""Customer data has an end. Evidence expires on the workspace's own schedule and a closed workspace is erased.

Every step may be repeated after a crash. Bytes go before the rows that name them, so nothing is left unreachable.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
import uuid
from datetime import timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, select, text

from backend.app.billing.whop import WhopBillingProvider
from backend.app.config import get_settings
from backend.app.db.models import Artifact, Run, Subscription
from backend.app.db.session import get_admin_session
from backend.app.evidence.store import EvidenceStore

logger = logging.getLogger("crowdlens")
# Children before the tables they restrict. Ledger, subscription, dispute and spend rows are financial records.
RUN_TABLES = ("report_exports", "load_tests", "findings", "coverage_items", "artifacts", "agent_steps", "agent_sessions",
              "human_companion_tasks", "personas")
WORKSPACE_TABLES = ("workspace_invitations", "webhook_deliveries", "webhooks", "report_exports", "load_tests", "scheduled_runs", "findings", "finding_clusters",
                    "coverage_items", "artifacts", "agent_steps", "agent_sessions", "human_companion_tasks", "personas",
                    "runs", "app_models", "state_understanding_cache", "credential_sets", "load_authorizations",
                    "domain_verifications", "environments", "projects", "whop_account_links")
LIVE = ("queued", "running")


async def expire_evidence(store: EvidenceStore, *, limit: int = 50) -> int:
    """Remove the evidence of finished runs that are older than the workspace keeps it."""
    async with get_admin_session() as db:
        due = (await db.execute(text("""
            UPDATE public.runs r SET evidence_expired_at = coalesce(r.evidence_expired_at, CURRENT_TIMESTAMP)
            WHERE r.id IN (
                SELECT run.id FROM public.runs run JOIN public.organizations o ON o.id = run.org_id
                WHERE run.status NOT IN ('queued','running')
                  AND coalesce(run.completed_at, run.updated_at) < CURRENT_TIMESTAMP - make_interval(days => o.retention_days)
                  AND (run.evidence_expired_at IS NULL
                       OR EXISTS (SELECT 1 FROM public.agent_sessions s WHERE s.run_id = run.id)
                       OR EXISTS (SELECT 1 FROM public.artifacts a WHERE a.run_id = run.id))
                ORDER BY run.completed_at LIMIT :limit FOR UPDATE OF run SKIP LOCKED)
            RETURNING r.id, r.org_id
        """), {"limit": limit})).all()
    for run_id, org_id in due:
        await asyncio.to_thread(store.erase, str(org_id), str(run_id))
        async with get_admin_session() as db:
            for table in RUN_TABLES:
                await db.execute(text(f"DELETE FROM public.{table} WHERE run_id = :run"), {"run": run_id})  # noqa: S608 - fixed names
            await db.execute(text("""
                DELETE FROM public.finding_clusters c WHERE c.org_id = :org
                  AND NOT EXISTS (SELECT 1 FROM public.findings f WHERE f.cluster_id = c.id)
            """), {"org": org_id})
            await db.execute(text("""
                UPDATE public.runs SET summary_json = jsonb_build_object('evidence_expired', true,
                    'finding_counts', summary_json -> 'finding_counts'), manifest_json = '{}'::jsonb, manifest_signature = NULL
                WHERE id = :run
            """), {"run": run_id})
    return len(due)


# Where the next look at the store starts. Losing it on a restart only repeats a look.
_orphan_cursor = ""


async def collect_orphans(store: EvidenceStore, *, older_than: timedelta = timedelta(hours=24), limit: int = 5000) -> int:
    """Remove objects written by an attempt that never committed its index. Each call looks at the next part of the store."""
    global _orphan_cursor
    after = _orphan_cursor

    def aged() -> list[str]:
        return list(itertools.islice(store.aged_keys(time.time() - older_than.total_seconds(), after), limit))

    keys = await asyncio.to_thread(aged)
    _orphan_cursor = keys[-1] if len(keys) == limit else ""
    removed = 0
    for start in range(0, len(keys), 500):
        batch = keys[start:start + 500]
        async with get_admin_session() as db:
            known = set(await db.scalars(select(Artifact.storage_key).where(Artifact.storage_key.in_(batch))))
            runs = {uuid.UUID(part) for key in batch if _is_uuid(part := key.split("/")[1])}
            live = {str(run) for run in await db.scalars(select(Run.id).where(Run.id.in_(runs), Run.status.in_(LIVE)))}
        for key in batch:
            if key not in known and key.split("/")[1] not in live:
                await asyncio.to_thread(store.discard, key)
                removed += 1
    return removed


def _is_uuid(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


async def advance_closures(store: EvidenceStore, *, provider: Any = None, limit: int = 5) -> int:
    """Move each closing workspace as far as it can go now. A failed step is retried with growing waits."""
    async with get_admin_session() as db:
        due = (await db.scalars(text("""
            UPDATE public.workspace_closures SET attempts = attempts + 1, updated_at = CURRENT_TIMESTAMP,
                next_attempt_at = CURRENT_TIMESTAMP + make_interval(mins => least(360, 2 * (attempts + 1) * (attempts + 1)))
            WHERE org_id IN (
                SELECT org_id FROM public.workspace_closures
                WHERE (state IN ('requested','cancelling','erasing') AND next_attempt_at <= CURRENT_TIMESTAMP)
                   OR (state = 'retained' AND purge_after <= CURRENT_TIMESTAMP)
                ORDER BY next_attempt_at LIMIT :limit FOR UPDATE SKIP LOCKED)
            RETURNING org_id
        """), {"limit": limit})).all()
    for org_id in due:
        try:
            await _close(org_id, store, provider or WhopBillingProvider())
        except Exception as exc:
            logger.error("Workspace closure step failed (%s) for %s", type(exc).__name__, org_id)
            async with get_admin_session() as db:
                await db.execute(text("UPDATE public.workspace_closures SET last_error = :error WHERE org_id = :org"),
                                 {"error": type(exc).__name__, "org": org_id})
    return len(due)


async def _advance(org_id: uuid.UUID, state: str) -> None:
    async with get_admin_session() as db:
        await db.execute(text("""UPDATE public.workspace_closures
            SET state = :state, attempts = 0, last_error = NULL, updated_at = CURRENT_TIMESTAMP WHERE org_id = :org"""),
                         {"state": state, "org": org_id})


async def _close(org_id: uuid.UUID, store: EvidenceStore, provider: Any) -> None:
    async with get_admin_session() as db:
        state = await db.scalar(text("SELECT state FROM public.workspace_closures WHERE org_id = :org"), {"org": org_id})
    if state == "retained":
        await _purge(org_id)
        return
    if state == "requested":
        if not await _stop_runs(org_id):
            return
        state = "cancelling"
        await _advance(org_id, state)
    if state == "cancelling":
        await _cancel_memberships(org_id, provider)
        state = "erasing"
        await _advance(org_id, state)
    if state == "erasing":
        await _erase(org_id, store)


async def _stop_runs(org_id: uuid.UUID) -> bool:
    from backend.app.orchestrator.queue import get_job_queue

    async with get_admin_session() as db:
        live = (await db.scalars(select(Run.id).where(Run.org_id == org_id, Run.status.in_(LIVE)))).all()
    results = [await get_job_queue().request_run_cancellation(run, org_id=org_id) for run in live]
    return "requested" not in results


async def _cancel_memberships(org_id: uuid.UUID, provider: Any) -> None:
    """Record each acknowledged cancellation at once, so a later failure never repeats it."""
    # After a failed or refunded payment the provider may still renew. Only "expired" is its own word that nothing follows.
    async with get_admin_session() as db:
        receipts = await db.scalar(text("SELECT provider_receipts FROM public.workspace_closures WHERE org_id = :org"), {"org": org_id})
        open_memberships = (await db.scalars(select(Subscription.external_membership_id).where(
            Subscription.org_id == org_id, Subscription.status != "expired", Subscription.cancel_at_period_end.is_(False)))).all()
    for membership in open_memberships:
        if membership in receipts:
            continue
        answer = await provider.cancel_subscription(membership)
        receipt = {membership: {"status": str(answer.get("status", "accepted"))[:60]}}
        async with get_admin_session() as db:
            await db.execute(text("""UPDATE public.workspace_closures
                SET provider_receipts = provider_receipts || CAST(:receipt AS jsonb) WHERE org_id = :org"""),
                             {"receipt": json.dumps(receipt), "org": org_id})
            await db.execute(text("""UPDATE public.subscriptions SET cancel_at_period_end = true
                WHERE org_id = :org AND external_membership_id = :membership"""), {"org": org_id, "membership": membership})


async def _erase(org_id: uuid.UUID, store: EvidenceStore) -> None:
    files = await asyncio.to_thread(store.erase, str(org_id))
    async with get_admin_session() as db:
        counts = {"files": files}
        for table in WORKSPACE_TABLES:
            result = await db.execute(text(f"DELETE FROM public.{table} WHERE org_id = :org"), {"org": org_id})  # noqa: S608 - fixed names
            counts[table] = cast(CursorResult[Any], result).rowcount
        await db.execute(text("DELETE FROM public.durable_jobs WHERE org_id = :org"), {"org": org_id})
        await db.execute(text("UPDATE public.audit_logs SET details_json = '{}'::jsonb WHERE org_id = :org"), {"org": org_id})
        # A person who belongs to another workspace keeps that account.
        await db.execute(text("""
            WITH leaving AS (
              DELETE FROM public.memberships WHERE org_id = :org RETURNING user_id
            ), alone AS (
              SELECT DISTINCT user_id FROM leaving l WHERE NOT EXISTS (
                SELECT 1 FROM public.memberships m WHERE m.user_id = l.user_id AND m.org_id <> :org)
            )
            UPDATE public.users u SET email = 'closed-' || u.id || '@invalid', name = 'Closed account',
                google_sub = NULL, avatar_url = NULL, is_active = false, role = 'user'
            FROM alone WHERE u.id = alone.user_id
        """), {"org": org_id})
        await db.execute(text("DELETE FROM public.user_sessions WHERE active_org_id = :org"), {"org": org_id})
        await db.execute(text("""UPDATE public.organizations SET name = 'Closed workspace', slug = 'closed-' || id,
            status = 'closed', updated_at = CURRENT_TIMESTAMP WHERE id = :org"""), {"org": org_id})
        await db.execute(text("""UPDATE public.workspace_closures SET state = 'retained', erased = CAST(:counts AS jsonb),
            attempts = 0, last_error = NULL, updated_at = CURRENT_TIMESTAMP,
            purge_after = CURRENT_TIMESTAMP + make_interval(days => :days) WHERE org_id = :org"""),
                         {"counts": json.dumps(counts), "org": org_id, "days": get_settings().financial_retention_days})


async def _purge(org_id: uuid.UUID) -> None:
    """The statutory period is over. Aggregate spend stays, without a workspace to connect it to."""
    async with get_admin_session() as db:
        owner = await db.scalar(text("SELECT owner_user_id FROM public.organizations WHERE id = :org"), {"org": org_id})
        for table in ("billing_dispute_holds", "billing_checkout_intents", "billing_webhook_events", "audit_logs",
                      "credit_ledger_entries", "subscriptions"):
            await db.execute(text(f"DELETE FROM public.{table} WHERE org_id = :org"), {"org": org_id})  # noqa: S608 - fixed names
        await db.execute(text("DELETE FROM public.organizations WHERE id = :org AND status = 'closed'"), {"org": org_id})
        await db.execute(text("""DELETE FROM public.users u WHERE u.id = :owner AND NOT u.is_active
            AND NOT EXISTS (SELECT 1 FROM public.organizations o WHERE o.owner_user_id = u.id)
            AND NOT EXISTS (SELECT 1 FROM public.memberships m WHERE m.user_id = u.id)"""), {"owner": owner})
        await db.execute(text("UPDATE public.workspace_closures SET state = 'purged', updated_at = CURRENT_TIMESTAMP WHERE org_id = :org"),
                         {"org": org_id})
