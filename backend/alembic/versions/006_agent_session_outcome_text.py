"""Allow full verified or failed journey outcomes in persisted sessions."""

import sqlalchemy as sa

from alembic import op

revision = "006_agent_session_outcome_text"
down_revision = "005_billing_intent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("agent_sessions", "outcome", existing_type=sa.String(48), type_=sa.Text())


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM agent_sessions WHERE length(outcome) > 48)
        THEN RAISE EXCEPTION 'Existing session outcomes exceed 48 characters'; END IF; END $$""")
    op.alter_column("agent_sessions", "outcome", existing_type=sa.Text(), type_=sa.String(48))
