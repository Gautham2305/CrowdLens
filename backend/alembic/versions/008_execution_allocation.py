"""Bind inference exposure to funded workloads and personas."""

from alembic import op

revision = "008_execution_allocation"
down_revision = "007_authority_and_debt"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS inference_ceiling_micros integer NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE llm_spend_attempts ADD COLUMN IF NOT EXISTS persona_id uuid")
    op.execute("CREATE INDEX ix_attempt_wallet ON llm_spend_attempts(run_id, persona_id, bucket)")
    op.execute("CREATE INDEX ix_spend_period ON llm_spend_ledger(created_at, org_id)")
    op.execute("CREATE INDEX ix_running_commitments ON runs(org_id) WHERE status IN ('queued','running')")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM runs WHERE inference_ceiling_micros <> 0)
           OR EXISTS (SELECT FROM llm_spend_attempts WHERE persona_id IS NOT NULL)
        THEN RAISE EXCEPTION 'Cannot discard recorded spending allocations'; END IF;
    END $$""")
    op.execute("DROP INDEX ix_running_commitments")
    op.execute("DROP INDEX ix_spend_period")
    op.execute("ALTER TABLE llm_spend_attempts DROP COLUMN persona_id")
    op.execute("ALTER TABLE runs DROP COLUMN inference_ceiling_micros")
