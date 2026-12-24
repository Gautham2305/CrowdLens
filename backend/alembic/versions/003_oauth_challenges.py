"""Bind one-use OAuth state to the initiating browser and session."""

import sqlalchemy as sa

from alembic import op

revision = "003_oauth_challenges"
down_revision = "002_llm_spend_attempts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "oauth_challenges",
        sa.Column("state_digest", sa.String(64), primary_key=True),
        sa.Column("browser_digest", sa.String(64), nullable=False),
        sa.Column("flow", sa.String(32), nullable=False),
        sa.Column("verifier", sa.String(128)),
        sa.Column("redirect_to", sa.String(512)),
        sa.Column("session_id", sa.Uuid()),
        sa.Column("org_id", sa.Uuid()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        if_not_exists=True,
    )
    op.create_index("ix_oauth_challenges_expires_at", "oauth_challenges", ["expires_at"], if_not_exists=True)
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crowdlens_app') THEN
                REVOKE ALL ON oauth_challenges FROM crowdlens_app;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.drop_table("oauth_challenges")
