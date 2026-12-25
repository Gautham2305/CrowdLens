"""Which services are alive, as the database sees them, and the figures that a monitoring system reads."""

from __future__ import annotations

import asyncio
import logging
import os
import socket

from prometheus_client import Gauge
from sqlalchemy import text

from backend.app.config import get_settings
from backend.app.db.session import get_admin_session
from backend.app.evidence.store import EvidenceStore

logger = logging.getLogger("crowdlens")
INSTANCE = f"{socket.gethostname()}:{os.getpid()}"[:80]

JOBS = Gauge("crowdlens_queue_jobs", "Jobs that wait or run", ["status"])
OLDEST_JOB = Gauge("crowdlens_queue_oldest_seconds", "How long the oldest due job has waited")
RUNS = Gauge("crowdlens_runs_last_hour", "Runs that ended in the last hour", ["status"])
LAST_SEEN = Gauge("crowdlens_service_last_seen_seconds", "Seconds since the newest instance of a service reported", ["service"])
INSTANCES = Gauge("crowdlens_service_instances", "Instances that reported in the last minute", ["service"])
SPEND = Gauge("crowdlens_inference_dollars", "Inference cost", ["scope"])
ATTEMPTS = Gauge("crowdlens_inference_attempts", "Model calls whose cost is not normally settled", ["status"])
OLDEST_HOLD = Gauge("crowdlens_inference_oldest_hold_seconds", "Age of the oldest unsettled model call")
BILLING = Gauge("crowdlens_billing_events_last_day", "Payment provider events received in the last day", ["status"])
BILLING_OLDEST = Gauge("crowdlens_billing_oldest_pending_seconds", "Age of the oldest event that waits for reconciliation")
ALERTS = Gauge("crowdlens_alerts_open", "Open conditions that a person must look at", ["code"])
STORAGE = Gauge("crowdlens_storage_up", "Whether evidence storage answers")
UNARCHIVED = Gauge("crowdlens_change_log_age_seconds", "Time since the database last saved its change log. Absent when a provider does it")
MEASURED = Gauge("crowdlens_measured_timestamp_seconds", "When these figures were last read")

_FIGURES = {
    JOBS: "SELECT status, count(*) FROM public.durable_jobs WHERE status IN ('pending','running') GROUP BY status",
    RUNS: "SELECT status, count(*) FROM public.runs WHERE completed_at > CURRENT_TIMESTAMP - interval '1 hour' GROUP BY status",
    LAST_SEEN: "SELECT service, extract(epoch FROM CURRENT_TIMESTAMP - max(seen_at)) FROM public.service_heartbeats GROUP BY service",
    INSTANCES: "SELECT service, count(*) FILTER (WHERE seen_at > CURRENT_TIMESTAMP - interval '1 minute') FROM public.service_heartbeats GROUP BY service",
    SPEND: """SELECT CASE scope WHEN 'open_all' THEN 'platform_held' ELSE 'platform_month' END, sum(micros) / 1000000.0
              FROM public.llm_spend_totals WHERE scope = 'open_all'
                 OR scope = 'settled_all' AND period = date_trunc('month', CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date GROUP BY 1""",
    ATTEMPTS: "SELECT status, count(*) FROM public.llm_spend_attempts WHERE status IN ('reserved','ambiguous','overrun') GROUP BY status",
    BILLING: """SELECT status, count(*) FROM public.billing_webhook_events
                WHERE received_at > CURRENT_TIMESTAMP - interval '1 day' GROUP BY status""",
    ALERTS: "SELECT code, count(*) FROM public.operational_alerts WHERE resolved_at IS NULL GROUP BY code",
}
_SINGLE = {
    OLDEST_JOB: """SELECT coalesce(extract(epoch FROM CURRENT_TIMESTAMP - min(available_at)), 0) FROM public.durable_jobs
                   WHERE status = 'pending' AND available_at <= CURRENT_TIMESTAMP""",
    OLDEST_HOLD: """SELECT coalesce(extract(epoch FROM CURRENT_TIMESTAMP - min(created_at)), 0) FROM public.llm_spend_attempts
                    WHERE status IN ('reserved','ambiguous')""",
    BILLING_OLDEST: """SELECT coalesce(extract(epoch FROM CURRENT_TIMESTAMP - min(received_at)), 0) FROM public.billing_webhook_events
                       WHERE status = 'pending_reconciliation'""",
}


async def beat(service: str) -> None:
    async with get_admin_session() as db:
        await db.execute(text("""INSERT INTO public.service_heartbeats(service, instance) VALUES (:service, :instance)
            ON CONFLICT (service, instance) DO UPDATE SET seen_at = CURRENT_TIMESTAMP"""), {"service": service, "instance": INSTANCE})


async def leave(service: str) -> None:
    """A planned stop is not a lost service."""
    async with get_admin_session() as db:
        await db.execute(text("DELETE FROM public.service_heartbeats WHERE service = :service AND instance = :instance"),
                         {"service": service, "instance": INSTANCE})


async def tidy() -> None:
    async with get_admin_session() as db:
        await db.execute(text("DELETE FROM public.request_windows WHERE opened_at < CURRENT_TIMESTAMP - interval '1 hour'"))
        await db.execute(text("DELETE FROM public.service_heartbeats WHERE service <> 'backup' AND seen_at < CURRENT_TIMESTAMP - interval '1 day'"))
        # An invitation holds the address of a person who may never have become a customer.
        await db.execute(text("DELETE FROM public.workspace_invitations WHERE coalesce(ended_at, expires_at) < CURRENT_TIMESTAMP - interval '30 days'"))


async def measure(store: EvidenceStore) -> None:
    async with get_admin_session() as db:
        for gauge, query in _FIGURES.items():
            rows = (await db.execute(text(query))).all()
            gauge.clear()
            for label, value in rows:
                gauge.labels(label).set(float(value))
        for single, query in _SINGLE.items():
            single.set(float(await db.scalar(text(query)) or 0))
        archived = (await db.execute(text("""SELECT extract(epoch FROM CURRENT_TIMESTAMP - coalesce(last_archived_time, stats_reset))
            FROM pg_stat_archiver WHERE current_setting('archive_mode') <> 'off'"""))).scalar_one_or_none()
        UNARCHIVED.set(float(archived) if archived is not None else float("nan"))
    try:
        await asyncio.wait_for(asyncio.to_thread(store.probe), 5)
        STORAGE.set(1)
    except (OSError, TimeoutError) as error:
        STORAGE.set(0)
        logger.error("Evidence storage does not answer (%s)", type(error).__name__)
    MEASURED.set_to_current_time()


def serve_metrics() -> None:
    """Only the private service network can reach this port."""
    from prometheus_client import start_http_server
    if port := get_settings().metrics_port:
        start_http_server(port)
