"""Preserve debt and require an explicit webhook project binding."""

from alembic import op

revision = "007_authority_and_debt"
down_revision = "006_agent_session_outcome_text"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Revision 001 materializes current metadata on fresh installations.
    op.execute("ALTER TABLE organizations ADD COLUMN IF NOT EXISTS credit_debt integer DEFAULT 0 NOT NULL")
    op.execute("ALTER TABLE organizations ADD CONSTRAINT ck_credit_debt CHECK (credit_debt >= 0)")
    op.execute("ALTER TABLE webhooks ADD COLUMN IF NOT EXISTS project_id uuid")
    op.execute("ALTER TABLE webhooks ALTER COLUMN secret_hmac TYPE text")
    op.execute("""ALTER TABLE webhooks ADD CONSTRAINT fk_webhook_project_scope
        FOREIGN KEY (org_id, project_id) REFERENCES projects(org_id, id) ON DELETE CASCADE""")
    op.execute("CREATE INDEX ix_webhooks_scope ON webhooks (org_id, project_id)")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM organizations WHERE credit_debt > 0)
          OR EXISTS (SELECT FROM webhooks WHERE project_id IS NOT NULL OR length(secret_hmac) > 128)
        THEN RAISE EXCEPTION 'Rollback would lose financial or webhook scope information'; END IF;
    END $$""")
    op.execute("ALTER TABLE webhooks DROP COLUMN project_id")
    op.execute("ALTER TABLE webhooks ALTER COLUMN secret_hmac TYPE varchar(128)")
    op.execute("ALTER TABLE organizations DROP COLUMN credit_debt")
