"""Durable tenant-scoped progress receipts and read-only stream authorization."""
from alembic import op

revision = "012_run_progress"
down_revision = "011_privilege_rotation"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
    CREATE TABLE public.run_progress (
      org_id uuid NOT NULL, run_id uuid NOT NULL, position bigint NOT NULL CHECK (position > 0),
      event_key varchar(96) NOT NULL, payload jsonb NOT NULL CHECK (octet_length(payload::text) <= 1024),
      created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY(org_id, run_id, position), UNIQUE(org_id, run_id, event_key),
      FOREIGN KEY(org_id, run_id) REFERENCES public.runs(org_id,id) ON DELETE CASCADE
    )""")
    op.execute("ALTER TABLE public.run_progress ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.run_progress FORCE ROW LEVEL SECURITY")
    op.execute("""
    CREATE POLICY run_progress_scope ON public.run_progress
    USING (org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid)
    WITH CHECK (org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid)""")
    op.execute("""
    CREATE FUNCTION public.cl_stream_active(p_session uuid, p_actor uuid)
    RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
      SELECT EXISTS(
        SELECT 1 FROM public.user_sessions s
        JOIN public.users u ON u.id = s.user_id AND u.is_active
        JOIN public.memberships m ON m.user_id = s.user_id AND m.org_id = s.active_org_id
        WHERE s.id = p_session AND s.user_id = p_actor AND s.revoked_at IS NULL
          AND s.active_org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid
          AND s.expires_at > CURRENT_TIMESTAMP AND s.updated_at > CURRENT_TIMESTAMP - interval '8 hours'
          AND m.role IN ('owner','admin','member')
      )
    $$""")
    op.execute("REVOKE ALL ON FUNCTION public.cl_stream_active(uuid,uuid) FROM PUBLIC")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='crowdlens_app') THEN
        REVOKE ALL ON public.run_progress FROM crowdlens_app;
        GRANT SELECT, INSERT ON public.run_progress TO crowdlens_app;
        GRANT EXECUTE ON FUNCTION public.cl_stream_active(uuid,uuid) TO crowdlens_app;
      END IF;
    END $$""")


def downgrade():
    op.execute("DROP FUNCTION public.cl_stream_active(uuid,uuid)")
    op.execute("DROP TABLE public.run_progress")
