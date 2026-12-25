"""Every way to reach the current schema must end in the same schema."""
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import asyncpg
import backend.app.db.models  # noqa: F401
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from backend.app.db.base import Base
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).parent / "fixtures"
KEPT = uuid.UUID(int=7)
OWNER = os.environ.get("MIGRATION_DATABASE_URL", "")
pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.skipif(not OWNER, reason="needs the schema owner's address")]


def upgrade(url, target="head", command="upgrade"):
    run = subprocess.run([sys.executable, "-m", "alembic", command, target], cwd=ROOT, env={**os.environ, "DATABASE_ADMIN_URL": url},
                         capture_output=True, text=True, timeout=90, check=False)
    assert run.returncode == 0, run.stderr[-2000:]


async def connect(url):
    parsed = make_url(url)
    return await asyncpg.connect(host=parsed.host, port=parsed.port, user=parsed.username, password=parsed.password, database=parsed.database)


async def catalog(url):
    connection = await connect(url)
    try:
        rows = [row[0] for row in await connection.fetch((FIXTURES / "catalog.sql").read_text().rstrip().rstrip(";"))]
    finally:
        await connection.close()
    named = [re.sub(r"\bplain_owner\b", "crowdlens_owner", row) for row in rows]
    # PostgreSQL prints the predicate of an index or trigger with other brackets and casts after a dump and restore.
    named = [re.sub(r"[()\[\]]|::text|::character varying", "", row) if row.startswith(("idx ", "trg ")) else row for row in named]
    # A list of grants is a set. Its order follows the owner's name.
    return {re.sub(r"\S+=\w*/\S+$", lambda grants: ",".join(sorted(grants[0].split(","))), row) for row in named}


async def test_an_upgraded_installation_equals_a_fresh_one_and_the_models(monkeypatch):
    base = make_url(OWNER)
    admin = await connect(OWNER)
    names = ("path_fresh", "path_upgraded")
    plain = base.set(username="plain_owner", password="plain_test", database="path_fresh").render_as_string(hide_password=False)
    upgraded = base.set(database="path_upgraded").render_as_string(hide_password=False)
    try:
        for name in names:
            await admin.execute(f"DROP DATABASE IF EXISTS {name}")
        await admin.execute("DROP ROLE IF EXISTS plain_owner")
        await admin.execute("CREATE ROLE plain_owner LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD 'plain_test'")
        await admin.execute("CREATE DATABASE path_fresh OWNER plain_owner")
        await admin.execute("CREATE DATABASE path_upgraded")
        # A managed database gives its owner no superuser right, so the fresh path must work without one.
        prepare = await connect(base.set(database="path_fresh").render_as_string(hide_password=False))
        await prepare.execute("ALTER SCHEMA public OWNER TO plain_owner")
        await prepare.close()
        upgrade(plain)

        older = await connect(upgraded)
        await older.execute((FIXTURES / "release_016.sql").read_text())
        await older.execute("INSERT INTO alembic_version VALUES ('016_checkout_scope')")
        await older.execute("INSERT INTO users (id, email, name, role, is_active) VALUES ($1, 'kept@example.test', 'Kept', 'user', true)", KEPT)
        await older.execute("INSERT INTO organizations (id, name, slug, plan_slug, credit_balance, reserved_credits, retention_days, owner_user_id) "
                            "VALUES ($1, 'Kept', 'kept', 'builder', 7, 0, 90, $1)", KEPT)
        await older.close()
        upgrade(upgraded)
        older = await connect(upgraded)
        kept = await older.fetchrow("SELECT name, credit_balance FROM organizations")
        await older.close()
        assert tuple(kept) == ("Kept", 7)

        fresh, later = await catalog(plain), await catalog(upgraded)
        assert not fresh ^ later, sorted(fresh ^ later)[:20]
        assert len(fresh) > 900

        engine = create_async_engine(plain)
        async with engine.connect() as connection:
            drift = await connection.run_sync(lambda sync: compare_metadata(MigrationContext.configure(sync), Base.metadata))
        await engine.dispose()
        # Migrations also hold tenant keys, partial indexes and tables that only SQL uses. The models must not expect more than exists.
        flat = [item for entry in drift for item in (entry if isinstance(entry, list) else [entry])]
        missing = [item for item in flat if item[0] not in {"remove_table", "remove_index", "remove_constraint", "remove_fk"}]
        assert not missing, missing[:10]
        upgrade(plain, "016_checkout_scope", "downgrade")
        upgrade(plain)
        assert await catalog(plain) == fresh
    finally:
        for name in names:
            await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        await admin.execute("DROP ROLE IF EXISTS plain_owner")
        await admin.close()
