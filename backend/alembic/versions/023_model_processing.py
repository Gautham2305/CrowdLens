"""Let a workspace stop sending page content to a model provider."""
from alembic import op

revision = "023_model_processing"
down_revision = "022_operations"
branch_labels = depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE public.organizations ADD COLUMN model_processing boolean NOT NULL DEFAULT true")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crowdlens_app') THEN
        GRANT UPDATE (model_processing) ON public.organizations TO crowdlens_app;
      END IF;
    END $$""")


def downgrade() -> None:
    op.execute("ALTER TABLE public.organizations DROP COLUMN model_processing")
