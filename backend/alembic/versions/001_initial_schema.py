"""Initial complete schema with PostgreSQL Row-Level Security."""

from __future__ import annotations

from collections.abc import Sequence

import backend.app.db.models  # noqa: F401
import sqlalchemy as sa
from backend.app.db.base import Base
from backend.app.db.rls import (
    TENANT_SCOPED_TABLES,
    build_disable_rls_statements,
    build_enable_rls_statements,
)

from alembic import op

revision: str = "001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)
    for stmt in build_enable_rls_statements():
        op.execute(sa.text(stmt))

    # Grant crowdlens_app least-privilege access on all tables so RLS applies strictly
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crowdlens_app') THEN
                    GRANT USAGE ON SCHEMA public TO crowdlens_app;
                    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO crowdlens_app;
                    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO crowdlens_app;
                END IF;
            END
            $$;
            """
        )
    )


def downgrade() -> None:
    for stmt in build_disable_rls_statements():
        op.execute(sa.text(stmt))
    for table in reversed(TENANT_SCOPED_TABLES):
        op.drop_table(table)
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind)
