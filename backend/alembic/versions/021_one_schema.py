"""Bring every upgrade path to one schema: a missing foreign key, two defaults and the control role's access."""
from alembic import op

revision = "021_one_schema"
down_revision = "020_money_controls"
branch_labels = depends_on = None


def upgrade() -> None:
    # A hook whose project is gone can never be delivered. Without the key such rows could exist.
    op.execute("DELETE FROM public.webhooks w WHERE w.project_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM public.projects p WHERE p.id = w.project_id)")
    op.execute("ALTER TABLE public.webhooks DROP CONSTRAINT IF EXISTS webhooks_project_id_fkey")
    op.execute("ALTER TABLE public.webhooks ADD CONSTRAINT webhooks_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE")
    op.execute("ALTER TABLE public.environments ALTER COLUMN observe_scope SET DEFAULT '{}'::jsonb")
    op.execute("ALTER TABLE public.llm_spend_attempts ALTER COLUMN created_at SET DEFAULT CURRENT_TIMESTAMP")
    # The role script grants this through default privileges, which PostgreSQL applies only to tables created afterwards.
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crowdlens_control') THEN
        GRANT USAGE ON SCHEMA public TO crowdlens_control;
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO crowdlens_control;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO crowdlens_control;
      END IF;
    END $$;""")


def downgrade() -> None:
    """Nothing to undo. Revision 020 works with the stricter schema."""
