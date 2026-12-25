"""Owner-attested read scope: path areas, exclusions, asset hosts and GraphQL read endpoints."""
from alembic import op

revision = "018_observe_scope"
down_revision = "017_service_roles"
branch_labels = depends_on = None


def upgrade():
    op.execute("ALTER TABLE public.environments ADD COLUMN IF NOT EXISTS observe_scope jsonb NOT NULL DEFAULT '{}'::jsonb")
    op.execute("ALTER TABLE public.environments ADD CONSTRAINT observe_scope_object CHECK (jsonb_typeof(observe_scope)='object')")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT FROM public.environments WHERE observe_scope <> '{}'::jsonb)
      THEN RAISE EXCEPTION 'Read scopes exist. Clear them before the downgrade.'; END IF;
    END $$""")
    op.execute("ALTER TABLE public.environments DROP COLUMN observe_scope")
