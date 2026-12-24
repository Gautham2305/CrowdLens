"""Persist the manager's exact read grants separately from page-derived destinations."""
from alembic import op

revision = "015_observe_reads"
down_revision = "014_admission_scope"
branch_labels = depends_on = None


def upgrade():
    # Fresh bootstrap uses current ORM metadata. Upgrades from 014 lack this column.
    op.execute("ALTER TABLE public.environments ADD COLUMN IF NOT EXISTS observe_read_paths jsonb NOT NULL DEFAULT '[]'::jsonb")
    op.execute("ALTER TABLE public.environments ALTER COLUMN observe_read_paths SET DEFAULT '[]'::jsonb")
    op.execute("ALTER TABLE public.environments ADD CONSTRAINT observe_reads_array CHECK (jsonb_typeof(observe_read_paths)='array')")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT FROM public.environments WHERE observe_read_paths != '[]'::jsonb)
      THEN RAISE EXCEPTION 'Preserve read grants before downgrade'; END IF;
    END $$""")
    op.execute("ALTER TABLE public.environments DROP COLUMN observe_read_paths")
