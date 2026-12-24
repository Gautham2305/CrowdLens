"""Apply 010 to the pre-existing webhook table shape in a disposable, transaction-local schema."""
import os
from importlib import import_module
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.tests.test_run_admission_integration import workspaces  # noqa: F401


@pytest.mark.asyncio
async def test_additive_membership_upgrade(workspaces, monkeypatch):
    migration = import_module("backend.alembic.versions.010_membership_events")

    def upgrade(connection):
        context = MigrationContext.configure(connection)
        monkeypatch.setattr(migration, "op", Operations(context))
        migration.upgrade()
        migration.upgrade()

    # DDL belongs to the migration owner; the runtime control role rightly cannot create schemas.
    engine = create_async_engine(os.environ.get("MIGRATION_DATABASE_URL") or os.environ["DATABASE_ADMIN_URL"])
    async with AsyncSession(engine) as db:
        if await db.scalar(text("SELECT current_database()")) != "phase0_crowdlens":
            pytest.fail("Isolated database required")
        async with db.begin_nested() as sandbox:
            name = "fixture_" + uuid4().hex
            await db.execute(text("CREATE SCHEMA " + name))
            await db.execute(text("SET LOCAL search_path TO " + name))
            await db.execute(text("CREATE TABLE billing_webhook_events (webhook_id varchar PRIMARY KEY, status varchar)"))
            await db.execute(text("INSERT INTO billing_webhook_events VALUES ('w', 'pending_reconciliation')"))
            await (await db.connection()).run_sync(upgrade)
            result = await db.execute(text("SELECT webhook_id,status,membership_digest,transition_json FROM billing_webhook_events"))
            assert tuple(result.one()) == ("w", "pending_reconciliation", None, None)
            await sandbox.rollback()
    await engine.dispose()
