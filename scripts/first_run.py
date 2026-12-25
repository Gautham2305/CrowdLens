"""The first live run, on your own computer, with a hard limit on what it may cost.

    python scripts/first_run.py            starts everything, until Ctrl+C
    python scripts/first_run.py report     says what the run did and what it cost

It reads the .env file and never changes it. It works in a database of its own, so the usual one stays as it is.
"""
import argparse
import asyncio
import contextlib
import os
import socket
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATABASE = "crowdlens_first_run"
LIMIT_USD = "1.03"
VISITORS = 3
SITE = "http://127.0.0.1:8765/saas"
MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
PORTS = {3000: "web application", 8000: "API", 8765: "practice site"}
# These win over the .env file, for this run only.
FIXED = {
    "APP_ENV": "development", "SERVICE_ROLE": "all", "APP_BASE_URL": "http://localhost:3000", "API_BASE_URL": "http://localhost:8000",
    "MAX_RUN_COST_USD": LIMIT_USD, "MAX_WORKSPACE_COST_USD": LIMIT_USD, "MAX_EXPERIMENT_BUDGET_USD": LIMIT_USD,
    "INFERENCE_MICROS_PER_CREDIT": "200000", "ANTHROPIC_MODEL_SMART": MODELS[1], "ANTHROPIC_MODEL_FAST": MODELS[2],
    "ENABLE_ORCHESTRATION_ADVISER": "false", "RAW_EVIDENCE_MEDIA": "false", "STORAGE_BACKEND": "local",
    "ARTIFACTS_DIR": ".crowdlens-artifacts/first-run", "LOCAL_PROVING_GROUND_ALLOWLIST": "127.0.0.1:8765",
    "DATABASE_AUTH_URL": "", "DATABASE_BILLING_URL": "", "DATABASE_PLATFORM_URL": "", "ALERT_WEBHOOK_URL": "", "GOOGLE_CRUX_API_KEY": "",
}


def prepare() -> str:
    """Point every setting at this run. Returns the address of the usual database, which is only used to create the new one."""
    from backend.app.config import Settings
    from sqlalchemy.engine import make_url

    os.environ.update(FIXED)
    usual = Settings()
    for name in ("database_admin_url", "database_url"):
        os.environ[name.upper()] = make_url(getattr(usual, name)).set(database=DATABASE).render_as_string(hide_password=False)
    return usual.database_admin_url


async def create_database(usual: str) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(usual, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as db:
            if not await db.scalar(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": DATABASE}):
                await db.execute(text(f"CREATE DATABASE {DATABASE}"))
    finally:
        await engine.dispose()


async def spent_in_an_earlier_month() -> bool:
    """The limits count one calendar month. The approval does not, so a new month must not open them again."""
    from backend.app.db.models import LLMSpendAttempt
    from backend.app.db.session import get_admin_session
    from backend.app.llm.allocation import month_start
    from sqlalchemy import select

    async with get_admin_session() as db:
        return bool(await db.scalar(select(LLMSpendAttempt.id).where(LLMSpendAttempt.created_at < month_start(datetime.now(UTC))).limit(1)))


async def give_credits() -> int:
    """A new workspace has none. Each gets enough for this one run, once."""
    from backend.app.billing.ledger import grant_credits
    from backend.app.db.models import CreditLedgerEntry, Organization
    from backend.app.db.session import get_admin_session
    from sqlalchemy import select

    async with get_admin_session() as db:
        given = 0
        for org in list(await db.scalars(select(Organization.id))):
            reference = f"first-run:{org}"
            if not await db.scalar(select(CreditLedgerEntry.id).where(CreditLedgerEntry.reference_id == reference)):
                await grant_credits(db, org_id=org, delta=VISITORS, entry_type="grant_trial", reference_id=reference,
                                    description="First live run.")
                given += 1
        return given


async def model_problems(key: str) -> list[str]:
    """Ask Anthropic whether the key may use each model. This request is free."""
    import httpx

    problems = []
    async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
        for model in MODELS:
            try:
                reply = await client.get(f"https://api.anthropic.com/v1/models/{model}",
                                         headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
            except httpx.HTTPError as error:
                return [f"Anthropic cannot be reached ({type(error).__name__})."]
            if reply.status_code == 401:
                return ["Anthropic refuses ANTHROPIC_API_KEY."]
            if reply.status_code != 200:
                problems.append(f"The key cannot use {model} (status {reply.status_code}).")
    return problems


async def serve_practice_site() -> int:
    """The site with planted defects from this repository. It shows the ownership code, as a customer would upload it."""
    import uvicorn
    from backend.app.db.models import DomainVerification
    from backend.app.db.session import get_admin_session
    from backend.proving_ground.app import proving_ground_app
    from fastapi.responses import PlainTextResponse
    from sqlalchemy import select

    @proving_ground_app.get("/.well-known/crowdlens-verification.txt")
    async def ownership() -> PlainTextResponse:
        async with get_admin_session() as db:
            code = await db.scalar(select(DomainVerification.token).where(DomainVerification.target_host == "127.0.0.1:8765")
                                   .order_by(DomainVerification.created_at.desc()).limit(1))
        return PlainTextResponse(code or "", status_code=200 if code else 404)

    await uvicorn.Server(uvicorn.Config(proving_ground_app, port=8765, log_level="warning")).serve()
    return 0


def busy(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


async def missing_parts() -> list[str]:
    from backend.app.config import get_settings
    from playwright.async_api import async_playwright

    settings = get_settings()
    problems = [f"{name.upper()} is empty in .env." for name in (
        "anthropic_api_key", "google_client_id", "google_client_secret") if not getattr(settings, name)]
    problems += [f"Port {port} ({name}) is in use. Close that program first." for port, name in PORTS.items() if busy(port)]
    if not (ROOT / "apps/web/node_modules/next").is_dir():
        problems.append("The web application is not installed. Run: npm ci --prefix apps/web")
    if not (ROOT / "packages/node-engines/node_modules").is_dir():
        problems.append("The page checks are not installed. Run: npm ci --prefix packages/node-engines")
    async with async_playwright() as tools:
        gone = [kind.name for kind in (tools.chromium, tools.firefox, tools.webkit) if not Path(kind.executable_path).exists()]
    if gone:
        problems.append(f"Browsers are missing: {', '.join(gone)}. Run: python -m playwright install chromium firefox webkit")
    return problems


async def start() -> int:
    from backend.app.config import get_settings

    usual = prepare()
    problems = await missing_parts()
    if not problems:
        problems = await model_problems(get_settings().anthropic_api_key)
    if problems:
        print("Not started, and nothing was spent:\n- " + "\n- ".join(problems))
        return 1
    try:
        await create_database(usual)
    except Exception as error:
        print(f"Not started, and nothing was spent:\n- The database does not answer ({type(error).__name__}). Is it running?")
        return 1
    if await (await asyncio.create_subprocess_exec(sys.executable, "-m", "alembic", "upgrade", "head", cwd=ROOT)).wait():
        print("Not started, and nothing was spent:\n- The tables could not be created. The message is above.")
        return 1
    if await spent_in_an_earlier_month():
        print(f"Not started. This database already holds a run from an earlier month, and ${LIMIT_USD} was approved once.")
        return 1
    programs = {
        "practice site": [sys.executable, __file__, "site"],
        "API": [sys.executable, "-m", "uvicorn", "backend.app.main:app", "--port", "8000", "--log-level", "warning"],
        "web application": ["node", "apps/web/node_modules/next/dist/bin/next", "dev", "apps/web", "--port", "3000"],
    }
    running = {name: await asyncio.create_subprocess_exec(*command, cwd=ROOT) for name, command in programs.items()}
    try:
        for _ in range(120):
            if all(busy(port) for port in PORTS) or any(process.returncode is not None for process in running.values()):
                break
            await asyncio.sleep(1)
        print(f"\nReady. All runs together can cost ${LIMIT_USD} at most.\n1. Open http://localhost:3000 and sign in with Google.\n"
              f"2. Add this site: {SITE}\n3. On its page, press Get the code and then Check now. The practice site shows the code by itself.\n"
              f"4. Below that, allow the whole site to be read, and save.\n5. Start one run with {VISITORS} personas.\nPress Ctrl+C here when it has finished.\n", flush=True)
        while True:
            for name, process in running.items():
                if process.returncode is not None:
                    print(f"The {name} stopped. Everything ends now.")
                    return 1
            if await give_credits():
                print(f"Your workspace got {VISITORS} credits. Reload the page if it still shows 0.", flush=True)
            await asyncio.sleep(2)
    finally:
        for process in running.values():
            with contextlib.suppress(OSError):
                process.terminate()
        await asyncio.wait([asyncio.create_task(process.wait()) for process in running.values()], timeout=20)


async def report() -> int:
    from backend.app.db.models import AgentSession, Finding, LLMSpendAttempt, LLMSpendLedger, Run
    from backend.app.db.session import get_admin_session
    from sqlalchemy import select

    prepare()
    async with get_admin_session() as db:
        runs = list(await db.scalars(select(Run).order_by(Run.created_at)))
        if not runs:
            print("No run was started.")
        for run in runs:
            attempts = list(await db.scalars(select(LLMSpendAttempt).where(LLMSpendAttempt.run_id == run.id)))
            calls = list(await db.scalars(select(LLMSpendLedger).where(LLMSpendLedger.run_id == run.id)))
            sessions = list(await db.scalars(select(AgentSession).where(AgentSession.run_id == run.id)))
            findings = list(await db.scalars(select(Finding).where(Finding.run_id == run.id)))
            print(f"Run {run.id}: {run.status}, {run.agent_count} visitors, limit ${run.inference_ceiling_micros / 1e6:.6f}")
            print(f"  Cost: ${sum(float(call.cost_usd) for call in calls):.6f}")
            print(f"  Calls: {dict(Counter(call.model for call in calls))}")
            print(f"  Requests to Anthropic: {dict(Counter(attempt.status for attempt in attempts))}")
            print(f"  Visitors: {dict(Counter(f'{session.status}, goal reached: {session.outcome_verified}' for session in sessions))}")
            print(f"  Why visits ended: {(run.summary_json or {}).get('cohort', {}).get('terminations')}")
            print(f"  Findings: {dict(Counter(finding.engine for finding in findings))}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", nargs="?", choices=("start", "report", "site"), default="start")
    action = parser.parse_args().action
    os.chdir(ROOT)
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(asyncio.run({"start": start, "report": report, "site": serve_practice_site}[action]()))
