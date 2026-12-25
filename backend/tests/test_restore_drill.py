"""The disaster drill: an encrypted backup, a lost database, and a restore to the minute before the loss."""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ.get("PGBIN", "/usr/lib/postgresql/16/bin"))
pytestmark = [pytest.mark.integration, pytest.mark.skipif(
    not (shutil.which("pgbackrest") and (BIN / "initdb").exists()) or os.geteuid() == 0, reason="needs pgBackRest and PostgreSQL, not as root")]
CANARY = "canary-customer-name-that-must-stay-encrypted"

SEED = '''
import asyncio, sys, uuid
from backend.app.billing.ledger import grant_credits
from backend.app.db.models import Artifact, Environment, Organization, Project, Run, User
from backend.app.db.session import get_admin_session
from backend.app.evidence.store import evidence_store, sign_run_manifest

async def main(name, body):
    org = uuid.uuid4()
    async with get_admin_session() as db:
        user = User(email=f"{org}@drill.example", name="Drill"); db.add(user); await db.flush()
        db.add(Organization(id=org, name=name, slug=str(org), owner_user_id=user.id))
        await db.flush()
        await grant_credits(db, org_id=org, delta=100, entry_type="grant", reference_id=f"drill:{org}", description="drill")
        project = Project(org_id=org, name="p", primary_url="https://site.example"); db.add(project); await db.flush()
        env = Environment(org_id=org, project_id=project.id, name="e", base_url="https://site.example", origin_host="site.example"); db.add(env); await db.flush()
        run = Run(org_id=org, project_id=project.id, environment_id=env.id, status="completed", mode="observe"); db.add(run); await db.flush()
        saved = evidence_store().put_bytes(org_id=str(org), run_id=str(run.id), kind="evidence_json", content_type="text/plain", data=body.encode())
        db.add(Artifact(org_id=org, run_id=run.id, sha256=saved.sha256, kind="evidence_json", content_type="text/plain",
                        byte_size=saved.byte_size, storage_key=saved.storage_key))
        run.manifest_json = {"org_id": str(org), "run_id": str(run.id), "artifacts": [
            {"kind": "evidence_json", "sha256": saved.sha256, "storage_key": saved.storage_key}]}
        run.manifest_signature = sign_run_manifest(run.manifest_json)
asyncio.run(main(*sys.argv[1:]))
'''


def test_a_lost_database_returns_to_the_minute_before_the_loss(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = str(probe.getsockname()[1])
    # Socket paths have a short limit.
    base = Path(f"/tmp/cl-drill-{port}")
    base.mkdir(mode=0o700)
    log = base / "server.log"
    data, repo, secrets = base / "data", base / "repo", base / "secrets"
    for folder in (repo, secrets, base / "tool"):
        folder.mkdir()
    (secrets / "backup_key").write_text("drill-only-cipher-key-0123456789abcdef")
    # The shipped configuration, pointed at this throwaway cluster.
    conf = (ROOT / "deploy/database/pgbackrest.conf").read_text().replace("/var/lib/pgbackrest", str(repo)) \
        .replace("/var/lib/postgresql/data", str(data)).replace("/var/run/postgresql", str(base)) + f"pg1-port={port}\npg1-user=owner\n"
    (base / "pgbackrest.conf").write_text(conf)
    tool = [str(ROOT / "deploy/database/crowdlens-pgbackrest.sh")]
    dsn = f"postgresql+asyncpg://{{}}:x@127.0.0.1:{port}/postgres"
    env = {**os.environ, "PATH": f"{BIN}:{os.environ['PATH']}", "SECRETS_DIR": str(secrets), "PGBACKREST_CONFIG": str(base / "pgbackrest.conf"),
           "PGBACKREST_LOCK_PATH": str(base / "tool"), "PGBACKREST_SPOOL_PATH": str(base / "tool"), "PGHOST": str(base), "PGPORT": port, "PGUSER": "owner",
           "PGDATABASE": "postgres", "ARTIFACTS_DIR": str(base / "artifacts"), "DATABASE_ADMIN_URL": dsn.format("crowdlens_control"),
           "DATABASE_URL": dsn.format("crowdlens_app"), **{f"POSTGRES_{role}_PASSWORD": "x" for role in ("APP", "CONTROL", "AUTH", "BILLING", "PLATFORM")}}

    def run(*command, check=True, **extra):
        done = subprocess.run([str(part) for part in command], cwd=ROOT, env={**env, **extra}, capture_output=True, text=True, errors="replace", timeout=120, check=False)
        assert not check or done.returncode == 0, f"{command}: {done.stdout[-1500:]}{done.stderr[-3000:]}{log.read_text()[-3000:] if log.exists() else ''}"
        return done

    sql = lambda query: run("psql", "-XAtc", query).stdout.strip()  # noqa: E731
    options = (f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories={base} -c archive_mode=on -c archive_timeout=300 "
               f"-c archive_command='{' '.join(tool)} archive-push %p'")
    start = lambda: run("pg_ctl", "-D", data, "-w", "-t", "60", "-l", log, "-o", options, "start")  # noqa: E731
    seed = lambda name, body: run(sys.executable, "-c", SEED, name, body)  # noqa: E731
    digest = "SELECT md5(string_agg(t::text, '|' ORDER BY id)) FROM (SELECT * FROM public.credit_ledger_entries) t"
    try:
        run("initdb", "-D", data, "-U", "owner", "--auth=trust", "-E", "UTF8")
        start()
        run("psql", "-Xqf", ROOT / "deploy/postgres-roles.sql")
        run(sys.executable, "-m", "alembic", "upgrade", "head", DATABASE_ADMIN_URL=dsn.format("owner"))
        run(*tool, "stanza-create")
        seed(CANARY, "before the backup")
        run(*tool, "--type=full", "backup")
        # Only the change log holds this one.
        seed("after the backup", "between backups")
        expected, moment = sql(digest), sql("SELECT now()")
        time.sleep(1.2)
        sql("DELETE FROM public.credit_ledger_entries WHERE ctid = (SELECT min(ctid) FROM public.credit_ledger_entries)")
        sql("SELECT pg_switch_wal()")
        damaged = run(sys.executable, "-m", "backend.app.orchestrator.verify_restore", check=False)
        assert damaged.returncode == 1 and json.loads(damaged.stdout)["ledger_differences"]
        run(*tool, "check")
        # The daily loop reads this exact line.
        verify = (*tool, "--output=text", "--verbose", "verify")
        assert "status: ok" in run(*verify).stdout
        page = next(path for path in repo.rglob("*.zst") if "/backup/" in str(path) and path.stat().st_size > 5000)
        content = page.read_bytes()
        page.chmod(0o600)
        page.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
        assert "status: ok" not in run(*verify, check=False).stdout
        page.write_bytes(content)
        run("pg_ctl", "-D", data, "-m", "immediate", "-w", "stop")
        shutil.rmtree(data)

        stored = [path for path in repo.rglob("*") if path.is_file()]
        assert stored and not any(CANARY.encode() in path.read_bytes() for path in stored)
        (secrets / "backup_key").rename(secrets / "kept")
        (secrets / "backup_key").write_text("another-key")
        data.mkdir(mode=0o700)
        assert run(*tool, "restore", check=False).returncode != 0, "the wrong key must not open a backup"
        (secrets / "kept").replace(secrets / "backup_key")

        began = time.monotonic()
        run(*tool, "--type=time", f"--target={moment}", "--target-action=promote", "restore")
        start()
        while sql("SELECT pg_is_in_recovery()") == "t":
            assert time.monotonic() - began < 60
            time.sleep(0.2)
        took = time.monotonic() - began
        result = json.loads(run(sys.executable, "-m", "backend.app.orchestrator.verify_restore").stdout)
        assert result["ok"] and result["artifacts"] == 2 and result["manifests"] == 2 and sql(digest) == expected
        print(f"restored in {took:.1f} s")

        changed = next(path for path in (base / "artifacts").rglob("*") if path.is_file())
        changed.chmod(0o600)
        changed.write_bytes(b"changed")
        broken = run(sys.executable, "-m", "backend.app.orchestrator.verify_restore", check=False)
        assert broken.returncode == 1 and json.loads(broken.stdout)["artifacts_missing_or_changed"]
    finally:
        run("pg_ctl", "-D", data, "-m", "immediate", "stop", check=False)
        shutil.rmtree(base, ignore_errors=True)
