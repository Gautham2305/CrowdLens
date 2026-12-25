"""Let a workspace choose to keep masked pictures of the elements that findings are about. Off until its owner asks for it."""
from alembic import op

revision = "025_evidence_pictures"
down_revision = "024_customer_work"
branch_labels = depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE public.organizations ADD COLUMN evidence_pictures boolean NOT NULL DEFAULT false")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crowdlens_app') THEN
        GRANT UPDATE (evidence_pictures) ON public.organizations TO crowdlens_app;
      END IF;
    END $$""")


def downgrade() -> None:
    op.execute("ALTER TABLE public.organizations DROP COLUMN evidence_pictures")
