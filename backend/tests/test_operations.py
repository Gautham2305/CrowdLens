"""Request limits, live progress, logs, figures and readiness, as an operator depends on them."""
import asyncio
import json
import logging
import shutil
import socket
import statistics
import subprocess
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import uvicorn
from backend.app import telemetry
from backend.app.api import limits
from backend.app.config import Settings, get_settings
from backend.app.db.models import Run, UserSession
from backend.app.db.session import get_admin_session
from backend.app.evidence.store import EvidenceStore
from backend.app.main import app, create_app
from backend.app.orchestrator import changes as changes_module
from backend.app.orchestrator import health, liveness, progress
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from sqlalchemy import select, text
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.asyncio


def client_of(application, address="203.0.113.5"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(application, client=(address, 4000)), base_url="http://api.test")


async def fresh_windows():
    async with get_admin_session() as db:
        await db.execute(text("DELETE FROM public.request_windows"))


async def test_two_replicas_share_one_limit_and_other_clients_keep_theirs(monkeypatch):
    monkeypatch.setattr(get_settings(), "request_limits", True)
    # A window that cannot end during the test.
    monkeypatch.setattr(limits, "RULES", (limits.Rule("sign_in", None, limits.re.compile("/api/auth/"), 6, 86400),))
    await fresh_windows()
    first, second = create_app(), create_app()
    async with client_of(first) as one, client_of(second) as two, client_of(second, "203.0.113.6") as other:
        codes = [(await client.get("/api/auth/providers")).status_code for client in (one, two) * 4]
        assert codes == [200] * 6 + [429] * 2
        refusal = await one.get("/api/auth/providers")
        assert int(refusal.headers["retry-after"]) >= 1 and refusal.headers["x-content-type-options"] == "nosniff"
        assert (await other.get("/api/auth/providers")).status_code == 200
        assert (await one.get("/livez")).status_code == 204
    async with get_admin_session() as db:
        kept = (await db.execute(text("SELECT bucket FROM public.request_windows"))).scalars().all()
    assert len(kept) == 2 and not any("203" in row for row in kept)


async def test_the_limit_survives_a_sick_database_and_a_rotating_ipv6_address(monkeypatch):
    monkeypatch.setattr(get_settings(), "request_limits", True)
    monkeypatch.setattr(limits, "RULES", (limits.Rule("sign_in", None, limits.re.compile("/api/auth/"), 3, 86400),))

    def unavailable():
        raise OSError("synthetic outage")

    monkeypatch.setattr(limits, "get_app_engine", unavailable)
    application, codes = create_app(), []
    for n in range(5):
        async with client_of(application, f"2001:db8:1:2::{n + 1:x}") as client:
            codes.append((await client.get("/api/auth/providers")).status_code)
    assert codes == [200, 200, 200, 429, 429]
    assert limits.client_network("::ffff:203.0.113.5") == limits.client_network("203.0.113.5") == "203.0.113.5"


@pytest.mark.parametrize("chunked", [False, True])
async def test_an_oversized_body_is_refused_before_it_is_parsed(chunked):
    async def parts():
        for _ in range(30):
            yield b"x" * 50_000

    async with client_of(app) as client:
        body = parts() if chunked else b"x" * 1_000_001
        answer = await client.post("/api/webhooks/whop", content=body, headers={"content-type": "application/json"})
        assert answer.status_code == 413 and answer.headers["x-content-type-options"] == "nosniff"
        small = await client.post("/api/webhooks/whop", content=b"{}")
        assert small.status_code not in {413, 500}


class Server:
    """A real HTTP server on a free port, started the way the image starts it."""

    def __init__(self, application, **options):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=self.port, log_level="error", lifespan="off", backlog=2048, **options))

    async def __aenter__(self):
        self.task = asyncio.create_task(self.server.serve())
        while not self.server.started:  # noqa: ASYNC110 - uvicorn offers no event
            await asyncio.sleep(0.02)
        return f"http://127.0.0.1:{self.port}"

    async def __aexit__(self, *_):
        self.server.should_exit = self.server.force_exit = True
        await self.task


@pytest.mark.parametrize("trusted,expected", [("127.0.0.0/8", "198.51.100.7"), ("10.0.0.0/8", "127.0.0.1")])
async def test_only_a_trusted_proxy_may_name_the_client(trusted, expected):
    async def who(request):
        return PlainTextResponse(request.client.host)

    async with Server(Starlette(routes=[Route("/", who)]), forwarded_allow_ips=trusted) as base, httpx.AsyncClient(trust_env=False) as client:
        # The first entry is what a caller could invent. The proxy appends the address it saw.
        answer = await client.get(base, headers={"X-Forwarded-For": "192.0.2.1, 198.51.100.7"})
    assert answer.text == expected


async def running(workspaces):  # noqa: F811
    client, [(org, _, env, auth), *_] = workspaces
    started = await client.post("/api/runs", json={"environment_id": str(env), "agent_count": 1}, headers=auth)
    run = UUID(started.raise_for_status().json()["id"])
    async with get_admin_session() as db:
        (await db.get(Run, run)).status = "running"
        session = await db.scalar(select(UserSession).filter_by(active_org_id=org))
    return org, run, session, auth


async def test_a_change_reaches_an_open_stream_at_once_and_a_revoked_session_ends_it(workspaces):  # noqa: F811
    org, run, session, _ = await running(workspaces)
    fresh = changes_module.Changes()
    changes, progress.changes = progress.changes, fresh
    try:
        stream = progress.stream(org, run, session.id, session.user_id, 0)
        assert '"running"' in await anext(stream)
        async with asyncio.timeout(10):
            while not fresh.connected:  # noqa: ASYNC110
                await asyncio.sleep(0.02)
        assert "keepalive" in await anext(stream)
        for phase in ("discovery", "agents"):
            waiting = asyncio.create_task(anext(stream))
            await asyncio.sleep(0.3)
            sent = time.monotonic()
            await progress.publish(org, run, {"type": "phase", "phase": phase})
            frame = await asyncio.wait_for(waiting, 2)
            # Polling took up to two seconds. A keepalive may come first when another notice raced it.
            while "keepalive" in frame:
                frame = await asyncio.wait_for(anext(stream), 2)
            assert phase in frame and time.monotonic() - sent < 1
        waiting = asyncio.create_task(anext(stream))
        await asyncio.sleep(0.3)
        sent = time.monotonic()
        async with get_admin_session() as db:
            await db.execute(text("UPDATE public.user_sessions SET revoked_at = CURRENT_TIMESTAMP WHERE id = :id"), {"id": session.id})
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(waiting, 2)
        assert time.monotonic() - sent < 1
    finally:
        progress.changes = changes
        await fresh.stop()
    assert not progress._open and not fresh._waiting


async def test_one_person_cannot_hold_every_stream(workspaces):  # noqa: F811
    org, run, session, auth = await running(workspaces)
    client = workspaces[0]
    streams = [progress.stream(org, run, session.id, session.user_id, 0) for _ in range(progress.STREAMS_PER_USER)]
    for stream in streams:
        await anext(stream)
    refused = await client.get(f"/api/runs/{run}/events", headers=auth)
    assert refused.status_code == 429 and refused.headers["retry-after"]
    for stream in streams:
        await stream.aclose()
    assert not progress._open
    progress.reserve_stream(session.user_id)
    await progress.changes.stop()


async def test_five_hundred_live_views_leave_the_api_responsive(workspaces, monkeypatch):  # noqa: F811
    org, run, session, auth = await running(workspaces)
    monkeypatch.setattr(progress, "STREAMS_PER_USER", 600)
    limit = httpx.Limits(max_connections=600, max_keepalive_connections=600)
    async with Server(app) as base, httpx.AsyncClient(base_url=base, limits=limit, timeout=60, trust_env=False) as client:
        opened, delivered = 0, 0
        ready = asyncio.Event()

        async def watch():
            nonlocal opened, delivered
            async with client.stream("GET", f"/api/runs/{run}/events", headers=auth) as answer:
                assert answer.status_code == 200
                async for line in answer.aiter_lines():
                    if '"running"' in line:
                        opened += 1
                        if opened == 500:
                            ready.set()
                    if '"discovery"' in line:
                        delivered += 1
                        return

        watchers = [asyncio.create_task(watch()) for _ in range(500)]
        async with asyncio.timeout(60):
            await ready.wait()
        times = []
        for _ in range(60):
            started = time.perf_counter()
            assert (await client.get("/readyz")).status_code == 204
            times.append(time.perf_counter() - started)
            await asyncio.sleep(0.02)
        p95 = statistics.quantiles(times, n=20)[-1]
        assert p95 < 0.2, f"p95 {p95:.3f}s"
        await progress.publish(org, run, {"type": "phase", "phase": "discovery"})
        async with asyncio.timeout(20):
            await asyncio.gather(*watchers)
        assert delivered == 500
    await progress.changes.stop()


async def test_readiness_covers_storage(monkeypatch, tmp_path):
    async with client_of(app) as client:
        assert (await client.get("/readyz")).status_code == 204
        monkeypatch.setattr(EvidenceStore, "probe", lambda self: (_ for _ in ()).throw(OSError("synthetic")))
        assert (await client.get("/readyz")).status_code == 503
        assert (await client.get("/livez")).status_code == 204


async def test_metrics_need_a_token_in_production_and_never_hold_identifiers(monkeypatch):
    settings, run = get_settings(), uuid4()
    async with client_of(app) as client:
        await client.get(f"/api/runs/{run}")
        body = (await client.get("/metrics")).text
        assert 'route="/api/runs/{run_id}"' in body and str(run) not in body
        monkeypatch.setattr(settings, "app_env", "production")
        assert (await client.get("/metrics")).status_code == 404
        monkeypatch.setattr(settings, "metrics_token", "scrape-token")
        assert (await client.get("/metrics", headers={"Authorization": "Bearer wrong"})).status_code == 404
        assert (await client.get("/metrics", headers={"Authorization": "Bearer scrape-token"})).status_code == 200


async def test_logs_are_structured_and_hold_no_private_value():
    record = logging.LogRecord("crowdlens", logging.ERROR, "x.py", 1, "Mail to %s failed at %s",
                               ("jane.doe@customer.example", "https://user:pa55word@site.example/reset?token=abc123"), None)
    record.run_id = "run-7"
    record.headers = {"authorization": "Bearer secret-value"}
    try:
        raise ValueError("bad login for jane.doe@customer.example, postgresql://owner:hunter22@db/crowdlens")
    except ValueError:
        import sys
        record.exc_info = sys.exc_info()
    line = telemetry.JsonLines("api").format(record)
    row = json.loads(line)
    assert row["service"] == "api" and row["level"] == "error" and row["run_id"] == "run-7" and "\n" not in line
    for private in ("jane.doe", "pa55word", "abc123", "secret-value", "hunter22"):
        assert private not in line, private


async def test_each_fault_shows_in_the_figures(tmp_path):
    org = uuid4()
    async with get_admin_session() as db:
        await db.execute(text("DELETE FROM public.service_heartbeats"))
        await db.execute(text("""INSERT INTO public.service_heartbeats(service, instance, seen_at)
            VALUES ('worker', 'lost-worker', CURRENT_TIMESTAMP - interval '10 minutes')"""))
        await db.execute(text("""INSERT INTO public.durable_jobs(id, org_id, job_type, payload_json, status, attempts, max_attempts, available_at)
            SELECT gen_random_uuid(), id, 'synthetic', '{}'::jsonb, 'pending', 0, 1, CURRENT_TIMESTAMP - interval '20 minutes'
            FROM public.organizations LIMIT 1"""))
        await db.execute(text("""INSERT INTO public.billing_webhook_events(webhook_id, provider, event_type, payload_hash, status, received_at)
            VALUES (:event, 'whop', 'payment.succeeded', repeat('0', 64), 'pending_reconciliation', CURRENT_TIMESTAMP - interval '3 hours')"""), {"event": str(org)})

    class Down(EvidenceStore):
        def probe(self):
            raise OSError("synthetic")

    try:
        await health.run_checks()
        await liveness.measure(Down(tmp_path))
        value = lambda gauge, *labels: (gauge.labels(*labels) if labels else gauge)._value.get()  # noqa: E731
        assert value(liveness.LAST_SEEN, "worker") >= 600 and value(liveness.INSTANCES, "worker") == 0
        assert value(liveness.OLDEST_JOB) >= 1200 and value(liveness.BILLING_OLDEST) >= 10800
        assert value(liveness.STORAGE) == 0 and value(liveness.ALERTS, "worker_absent") == 1 and value(liveness.ALERTS, "billing_pending") == 1
        await liveness.beat("worker")
        assert "worker_absent" not in await health.run_checks()
        await liveness.leave("worker")
        await liveness.measure(EvidenceStore(tmp_path))
        assert value(liveness.STORAGE) == 1
    finally:
        async with get_admin_session() as db:
            await db.execute(text("DELETE FROM public.service_heartbeats"))
            await db.execute(text("DELETE FROM public.durable_jobs WHERE job_type = 'synthetic'"))
            await db.execute(text("DELETE FROM public.billing_webhook_events WHERE webhook_id = :event"), {"event": str(org)})


@pytest.mark.skipif(not shutil.which("promtool"), reason="promtool is not installed")
async def test_every_alert_rule_fires_for_its_fault_and_is_quiet_otherwise():
    folder = ROOT / "deploy" / "monitoring"
    run = await asyncio.to_thread(subprocess.run, ["promtool", "test", "rules", "alerts_test.yml"], cwd=folder, capture_output=True, text=True, timeout=60, check=False)
    assert run.returncode == 0, run.stdout + run.stderr
    # A rule on a name that no service exports would never fire.
    from prometheus_client import REGISTRY
    exported = set(REGISTRY._names_to_collectors)
    used = set(limits.re.findall(r"crowdlens_\w+", (folder / "alerts.yml").read_text()))
    assert used <= exported, used - exported


def production(role="api", **changed):
    base = dict(
        app_env="production", service_role=role, app_base_url="https://app.example", api_base_url="https://app.example",
        database_url="postgresql+asyncpg://tenant:x@db/crowdlens", vault_master_key="v" * 40, manifest_signing_key="m" * 40,
        inference_micros_per_credit=200_000, whop_api_key="k", whop_company_id="c", whop_env="production",
    )
    if role == "api":
        plans = {name: {"whop_plan_id": f"plan_{name}"} for name in ("builder", "pro_team", "agency_scale", "credit_pack_100", "credit_pack_500")}
        base |= {f"database_{name}_url": f"postgresql+asyncpg://{name}:x@db/crowdlens" for name in ("auth", "billing", "platform")}
        base |= dict(session_secret="s" * 40, google_client_id="g", google_client_secret="gs", whop_webhook_secret="w", whop_plan_map_json=json.dumps(plans))
    else:
        base |= dict(database_admin_url="postgresql+asyncpg://control:x@db/crowdlens")
    base |= changed
    return Settings(_env_file=None, **{key: value for key, value in base.items() if value is not None})


@pytest.mark.parametrize("role,changed,message", [
    ("api", {"vault_master_key": None}, "VAULT_MASTER_KEY"),
    ("api", {"manifest_signing_key": "short"}, "MANIFEST_SIGNING_KEY"),
    ("api", {"session_secret": "replace_with_a_secret_of_32_bytes_or_more"}, "SESSION_SECRET"),
    ("api", {"google_client_secret": None}, "GOOGLE_CLIENT_SECRET"),
    ("api", {"whop_webhook_secret": None}, "WHOP_WEBHOOK_SECRET"),
    ("api", {"service_role": "all"}, "explicit API or worker service role"),
    ("api", {"app_base_url": "http://app.example"}, "APP_BASE_URL must be an https origin"),
    ("api", {"api_base_url": "https://app.example/api"}, "API_BASE_URL must be an https origin"),
    ("api", {"database_url": None}, "DATABASE_URL must be set explicitly"),
    ("api", {"database_auth_url": None}, "DATABASE_AUTH_URL must be set explicitly"),
    ("api", {"database_billing_url": "postgresql+asyncpg://tenant:x@db/crowdlens"}, "its own role"),
    ("api", {"database_admin_url": "postgresql+asyncpg://control:x@db/crowdlens"}, "must not be given to the API"),
    ("api", {"whop_env": "sandbox"}, "WHOP_ENV must be production"),
    ("api", {"whop_company_id": None}, "WHOP_COMPANY_ID is required"),
    ("api", {"whop_plan_map_json": None}, "no provider plan for builder"),
    ("api", {"inference_micros_per_credit": 0}, "INFERENCE_MICROS_PER_CREDIT must be positive"),
    ("api", {"inference_micros_per_credit": 100_000}, "INFERENCE_MICROS_PER_CREDIT must be at least"),
    ("worker", {"max_run_cost_usd": 1.0}, "MAX_RUN_COST_USD cannot fund the 20 personas"),
    ("api", {"max_run_cost_usd": 50.0}, "run <= workspace <= platform"),
    ("api", {"max_workspace_cost_usd": 0}, "MAX_WORKSPACE_COST_USD must be positive"),
    ("api", {"request_limits": False}, "REQUEST_LIMITS cannot be turned off"),
    ("api", {"storage_backend": "s3"}, "S3_BUCKET is required"),
    ("worker", {"storage_backend": "s3", "s3_bucket": "b", "s3_endpoint_url": "http://store.example"}, "S3_ENDPOINT_URL must be an https origin"),
    ("worker", {"storage_backend": "s3", "s3_bucket": "b", "s3_access_key_id": "only-one"}, "must be set together"),
    ("worker", {"database_admin_url": None}, "DATABASE_ADMIN_URL must be set explicitly"),
    ("maintenance", {"whop_api_key": None}, "WHOP_API_KEY"),
    ("maintenance", {"alert_webhook_url": "http://hooks.example/x"}, "ALERT_WEBHOOK_URL must use https"),
])
async def test_each_misconfiguration_stops_the_start_with_its_name(role, changed, message, monkeypatch):
    for name in ("DATABASE_URL", "DATABASE_ADMIN_URL", "DATABASE_AUTH_URL", "DATABASE_BILLING_URL", "DATABASE_PLATFORM_URL", "SESSION_SECRET",
                 "VAULT_MASTER_KEY", "MANIFEST_SIGNING_KEY", "GOOGLE_CLIENT_SECRET", "WHOP_API_KEY", "WHOP_WEBHOOK_SECRET", "REQUEST_LIMITS"):
        monkeypatch.delenv(name, raising=False)
    production(role).validate_production_readiness()
    with pytest.raises(RuntimeError, match=message):
        production(role, **changed).validate_production_readiness()


async def test_retired_switches_and_secrets_in_the_environment_are_refused(monkeypatch, tmp_path):
    for name in ("DATABASE_URL", "DATABASE_ADMIN_URL", "DATABASE_AUTH_URL", "DATABASE_BILLING_URL", "DATABASE_PLATFORM_URL", "SESSION_SECRET",
                 "VAULT_MASTER_KEY", "MANIFEST_SIGNING_KEY", "REQUEST_LIMITS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LIVE_VALIDATION_ADMISSION", "true")
    with pytest.raises(RuntimeError, match="LIVE_VALIDATION_ADMISSION is not supported"):
        production().validate_production_readiness()
    monkeypatch.delenv("LIVE_VALIDATION_ADMISSION")
    production(require_file_secrets=True).validate_production_readiness()
    monkeypatch.setenv("VAULT_MASTER_KEY", "e" * 40)
    with pytest.raises(RuntimeError, match="VAULT_MASTER_KEY must be a file"):
        production(require_file_secrets=True).validate_production_readiness()


async def test_secrets_are_read_from_files(monkeypatch, tmp_path):
    (tmp_path / "vault_master_key").write_text("from-a-file-that-only-this-service-can-read\n")
    code = "from backend.app.config import Settings; print(Settings(_env_file=None).vault_master_key)"
    import os
    import sys
    env = {key: value for key, value in os.environ.items() if key != "VAULT_MASTER_KEY"} | {"SECRETS_DIR": str(tmp_path)}
    run = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30, check=True)
    assert run.stdout.strip() == "from-a-file-that-only-this-service-can-read"
