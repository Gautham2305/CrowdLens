"""Conditions a person must look at. Each check is one query over the durable state, not a guess from a log line."""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
from sqlalchemy import text

from backend.app.config import get_settings
from backend.app.db.session import get_admin_session
from backend.app.security.http_client import pinned_http_client

logger = logging.getLogger("crowdlens.alerts")
# code -> query returning (scope, detail). Zero rows means healthy.
CHECKS: dict[str, str] = {
    "ledger_mismatch": """
        SELECT o.id::text, 'Ledger and balance differ by ' || (coalesce(l.net, 0) - (o.credit_balance - o.credit_debt))
               || ' credits; open reservations differ by ' || (coalesce(r.held, 0) - o.reserved_credits) || '.'
        FROM public.organizations o
        LEFT JOIN (SELECT org_id, sum(delta) net FROM public.credit_ledger_entries GROUP BY org_id) l ON l.org_id = o.id
        LEFT JOIN (SELECT e.org_id, sum(-e.delta) held FROM public.credit_ledger_entries e
                   WHERE e.entry_type = 'reserve_run' AND NOT EXISTS (
                     SELECT 1 FROM public.credit_ledger_entries s
                     WHERE s.org_id = e.org_id AND s.run_id = e.run_id AND s.entry_type = 'settle_run')
                   GROUP BY e.org_id) r ON r.org_id = o.id
        WHERE o.status <> 'closed' AND (coalesce(l.net, 0) <> o.credit_balance - o.credit_debt
              OR coalesce(r.held, 0) <> o.reserved_credits)
        ORDER BY o.id LIMIT 50""",
    "billing_pending": """
        SELECT '', count(*) || ' billing events have waited more than an hour. Oldest: '
               || to_char(min(received_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI') || ' UTC.'
        FROM public.billing_webhook_events
        WHERE status = 'pending_reconciliation' AND received_at < CURRENT_TIMESTAMP - interval '1 hour' HAVING count(*) > 0""",
    "spend_unresolved": """
        SELECT '', count(*) || ' model calls hold $' || round(sum(reserved_micros) / 1000000.0, 4)
               || ' without a settled cost for more than an hour.'
        FROM public.llm_spend_attempts
        WHERE status IN ('reserved','ambiguous') AND created_at < CURRENT_TIMESTAMP - interval '1 hour' HAVING count(*) > 0""",
    "spend_overrun": """
        SELECT a.org_id::text, count(*) || ' model calls cost more than their reservation. This workspace is paused.'
        FROM public.llm_spend_attempts a WHERE a.status = 'overrun' GROUP BY a.org_id ORDER BY 1 LIMIT 50""",
    "spend_budget": """
        SELECT '', 'Inference this month is at ' || round(100 * sum(micros) / :budget) || '% of the platform budget.'
        FROM public.llm_spend_totals
        WHERE scope = 'open_all' OR scope = 'settled_all' AND period = date_trunc('month', CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date
        HAVING sum(micros) >= 0.8 * :budget""",
    "payment_variance": """
        SELECT '', count(*) || ' payments in the last week were granted at a price that differs from the list price.'
        FROM public.billing_webhook_events
        WHERE error_detail = 'amount_variance' AND received_at > CURRENT_TIMESTAMP - interval '7 days' HAVING count(*) > 0""",
    "queue_delayed": """
        SELECT '', count(*) || ' jobs have waited more than ten minutes for a worker.'
        FROM public.durable_jobs
        WHERE status = 'pending' AND available_at < CURRENT_TIMESTAMP - interval '10 minutes' HAVING count(*) > 0""",
    "worker_lost": """
        SELECT '', count(*) || ' jobs are marked running but no worker has renewed them for two minutes.'
        FROM public.durable_jobs
        WHERE status = 'running' AND lease_expires_at < CURRENT_TIMESTAMP - interval '2 minutes' HAVING count(*) > 0""",
    "worker_absent": """
        SELECT '', 'No worker has reported for two minutes. Jobs waiting: '
               || (SELECT count(*) FROM public.durable_jobs WHERE status = 'pending') || '.'
        WHERE EXISTS (SELECT 1 FROM public.service_heartbeats WHERE service = 'worker')
          AND NOT EXISTS (SELECT 1 FROM public.service_heartbeats
                          WHERE service = 'worker' AND seen_at > CURRENT_TIMESTAMP - interval '2 minutes')""",
    "runs_failing": """
        SELECT '', count(*) FILTER (WHERE status = 'failed') || ' of ' || count(*) || ' runs failed in the last hour.'
        FROM public.runs WHERE completed_at > CURRENT_TIMESTAMP - interval '1 hour'
        HAVING count(*) FILTER (WHERE status = 'failed') >= 3 AND count(*) FILTER (WHERE status = 'failed') * 2 >= count(*)""",
    "closure_stuck": """
        SELECT org_id::text, 'Workspace closure is stuck at ' || state || ' after ' || attempts || ' attempts ('
               || coalesce(last_error, 'waiting') || ').'
        FROM public.workspace_closures
        WHERE state IN ('requested','cancelling','erasing') AND attempts >= 5 ORDER BY org_id LIMIT 50""",
}


async def run_checks(*, notify: Callable[..., Any] = pinned_http_client) -> list[str]:
    """Open, refresh and resolve alerts, then announce each new one once."""
    current: list[str] = []
    budget = max(1, round(get_settings().max_experiment_budget_usd * 1_000_000))
    for code, query in CHECKS.items():
        async with get_admin_session() as db:
            rows = (await db.execute(text(query), {"budget": budget} if ":budget" in query else {})).all()
            await db.execute(text("""
                UPDATE public.operational_alerts SET resolved_at = CURRENT_TIMESTAMP
                WHERE code = :code AND resolved_at IS NULL AND NOT (scope = ANY(:open))
            """), {"code": code, "open": [scope for scope, _ in rows]})
            for scope, detail in rows:
                current.append(code)
                await db.execute(text("""
                    INSERT INTO public.operational_alerts(code, scope, detail) VALUES (:code, :scope, left(:detail, 400))
                    ON CONFLICT (code, scope) DO UPDATE SET detail = excluded.detail, last_seen_at = CURRENT_TIMESTAMP,
                      first_seen_at = CASE WHEN operational_alerts.resolved_at IS NULL
                                           THEN operational_alerts.first_seen_at ELSE CURRENT_TIMESTAMP END,
                      notified_at = CASE WHEN operational_alerts.resolved_at IS NULL THEN operational_alerts.notified_at END,
                      resolved_at = NULL
                """), {"code": code, "scope": scope, "detail": detail})
    await _announce(notify)
    return current


async def _announce(notify: Callable[..., Any]) -> None:
    async with get_admin_session() as db:
        fresh = (await db.execute(text("""
            SELECT code, scope, detail FROM public.operational_alerts
            WHERE resolved_at IS NULL AND notified_at IS NULL ORDER BY first_seen_at LIMIT 20 FOR UPDATE SKIP LOCKED
        """))).all()
        if not fresh:
            return
        for code, scope, detail in fresh:
            logger.error("alert code=%s scope=%s detail=%s", code, scope or "-", detail)
        url = get_settings().alert_webhook_url
        if url:
            lines = "\n".join(f"[{code}] {detail}" + (f" Workspace {scope}." if scope else "") for code, scope, detail in fresh)
            try:
                async with notify(url, request_timeout=8.0) as client:
                    response = await client.post(url, content=json.dumps({"text": "CrowdLens needs attention\n" + lines}),
                                                 headers={"Content-Type": "application/json"})
                    response.raise_for_status()
            except (httpx.HTTPError, OSError, ValueError) as exc:
                logger.error("alert delivery failed (%s)", type(exc).__name__)
                return  # Unannounced alerts are retried on the next pass.
        for code, scope, _ in fresh:
            await db.execute(text("""UPDATE public.operational_alerts SET notified_at = CURRENT_TIMESTAMP
                WHERE code = :code AND scope = :scope"""), {"code": code, "scope": scope})
