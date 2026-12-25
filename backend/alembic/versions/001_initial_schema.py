"""Initial complete schema with PostgreSQL Row-Level Security.

The statements are those of the first release, kept as text. This revision once built tables from the current models, so each
model change silently rewrote history and a fresh database differed from an upgraded one.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa

from alembic import op

revision: str = "001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RELEASED = Path(__file__).resolve().parents[1] / "schema" / "001_released.sql"


def statements() -> list[str]:
    text = "\n".join(line for line in RELEASED.read_text(encoding="utf-8").splitlines() if not line.startswith("--"))
    return [part.strip() for part in text.split(";\n") if part.strip()]


def upgrade() -> None:
    bind = op.get_bind()
    for statement in statements():
        bind.exec_driver_sql(statement.rstrip(";"))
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
    for statement in reversed(statements()):
        if statement.startswith("CREATE TABLE "):
            op.execute(f"DROP TABLE IF EXISTS {statement.split()[2]} CASCADE")
