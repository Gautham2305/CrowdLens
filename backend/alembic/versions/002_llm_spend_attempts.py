"""Persist provider admission and unresolved financial exposure."""

import sqlalchemy as sa

from alembic import op

revision = "002_llm_spend_attempts"
down_revision = "001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The original migration imports current metadata and may already have built
    # this table on a fresh install. Older deployed schemas still need this DDL.
    op.create_table(
        "llm_spend_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("model", sa.String(80), nullable=False),
        sa.Column("bucket", sa.String(32), nullable=False),
        sa.Column("tariff", sa.String(48), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("reserved_micros", sa.Integer(), nullable=False),
        sa.Column("max_input_tokens", sa.Integer(), nullable=False),
        sa.Column("max_output_tokens", sa.Integer(), nullable=False),
        sa.Column("provider_request_id", sa.String(128)),
        sa.Column("reconciliation_reference", sa.String(200)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        if_not_exists=True,
    )
    for column in ("org_id", "run_id", "status"):
        op.create_index(f"ix_llm_spend_attempts_{column}", "llm_spend_attempts", [column], if_not_exists=True)
    # A fresh-install 001 grants all tables to the app role. Spend reservations
    # and reconciliation are owned by the finance boundary.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crowdlens_app') THEN
                REVOKE ALL ON llm_spend_attempts FROM crowdlens_app;
                REVOKE ALL ON llm_spend_ledger FROM crowdlens_app;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crowdlens_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON llm_spend_ledger TO crowdlens_app;
            END IF;
        END $$;
    """)
    op.drop_table("llm_spend_attempts")
