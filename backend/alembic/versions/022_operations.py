"""Service heartbeats, request windows that every API replica shares, and change notices for live progress."""
from alembic import op

revision = "022_operations"
down_revision = "021_one_schema"
branch_labels = depends_on = None

CREATE = [
    """CREATE TABLE public.service_heartbeats (
      service varchar(16) NOT NULL,
      instance varchar(80) NOT NULL,
      started_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
      seen_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY (service, instance)
    )""",
    # Losing these counts in a crash is harmless, so they stay out of the write-ahead log.
    """CREATE UNLOGGED TABLE public.request_windows (
      bucket varchar(64) NOT NULL,
      opened_at timestamptz NOT NULL,
      hits integer NOT NULL,
      PRIMARY KEY (bucket, opened_at)
    )""",
    "ALTER TABLE public.service_heartbeats ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE public.request_windows ENABLE ROW LEVEL SECURITY",
    """CREATE FUNCTION public.cl_request_hit(p_bucket text, p_seconds integer) RETURNS integer
    LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
      INSERT INTO public.request_windows AS w (bucket, opened_at, hits)
      VALUES (left(p_bucket, 64), date_bin(make_interval(secs => greatest(p_seconds, 1)), clock_timestamp(), 'epoch'::timestamptz), 1)
      ON CONFLICT (bucket, opened_at) DO UPDATE SET hits = w.hits + 1
      RETURNING hits
    $$""",
    "REVOKE ALL ON FUNCTION public.cl_request_hit(text, integer) FROM PUBLIC",
    # A notice names a row and carries none of its data. Readers still pass row security to see anything.
    """CREATE FUNCTION public.cl_notice() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
      PERFORM pg_notify('crowdlens_changes', TG_ARGV[0] || ':' ||
        CASE TG_ARGV[0] WHEN 'run' THEN (CASE TG_TABLE_NAME WHEN 'run_progress' THEN to_jsonb(NEW)->>'run_id' ELSE to_jsonb(NEW)->>'id' END)
                        ELSE to_jsonb(NEW)->>'id' END);
      RETURN NULL;
    END $$""",
    "REVOKE ALL ON FUNCTION public.cl_notice() FROM PUBLIC",
    """CREATE TRIGGER cl_notice_progress AFTER INSERT ON public.run_progress
      FOR EACH ROW EXECUTE FUNCTION public.cl_notice('run')""",
    """CREATE TRIGGER cl_notice_run AFTER UPDATE OF status ON public.runs
      FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status) EXECUTE FUNCTION public.cl_notice('run')""",
    """CREATE TRIGGER cl_notice_session AFTER UPDATE OF revoked_at, active_org_id ON public.user_sessions
      FOR EACH ROW WHEN (NEW.revoked_at IS NOT NULL OR OLD.active_org_id IS DISTINCT FROM NEW.active_org_id)
      EXECUTE FUNCTION public.cl_notice('session')""",
]


def upgrade() -> None:
    for statement in CREATE:
        op.execute(statement)
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crowdlens_app') THEN
        REVOKE ALL ON public.service_heartbeats, public.request_windows FROM crowdlens_app;
        GRANT EXECUTE ON FUNCTION public.cl_request_hit(text, integer) TO crowdlens_app;
      END IF;
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crowdlens_control') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.service_heartbeats, public.request_windows TO crowdlens_control;
      END IF;
    END $$""")


def downgrade() -> None:
    for name, table in (("session", "user_sessions"), ("run", "runs"), ("progress", "run_progress")):
        op.execute(f"DROP TRIGGER cl_notice_{name} ON public.{table}")
    op.execute("DROP FUNCTION public.cl_notice()")
    op.execute("DROP FUNCTION public.cl_request_hit(text, integer)")
    op.execute("DROP TABLE public.request_windows")
    op.execute("DROP TABLE public.service_heartbeats")
