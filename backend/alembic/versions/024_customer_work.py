"""Work a customer asks for after a run: a PDF, a load test and the state of a checkout."""
from alembic import op

revision = "024_customer_work"
down_revision = "023_model_processing"
branch_labels = depends_on = None


def _if_role(role: str, body: str) -> None:
    op.execute(f"""DO $do$ BEGIN
      IF EXISTS (SELECT FROM pg_roles WHERE rolname='{role}') THEN {body} END IF;
    END $do$""")


def upgrade() -> None:
    op.execute("""
    CREATE TABLE public.report_exports (
      run_id uuid NOT NULL,
      org_id uuid NOT NULL,
      format varchar(8) NOT NULL CHECK (format = 'pdf'),
      status varchar(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','ready','failed')),
      sha256 varchar(64),
      byte_size integer,
      statement_json jsonb,
      signature varchar(128),
      requested_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
      completed_at timestamptz,
      PRIMARY KEY (run_id, format),
      FOREIGN KEY (org_id, run_id) REFERENCES public.runs(org_id, id) ON DELETE CASCADE,
      CHECK (status <> 'ready' OR (sha256 IS NOT NULL AND signature IS NOT NULL)))""")
    op.execute("CREATE INDEX ix_report_exports_org ON public.report_exports(org_id, run_id)")
    op.execute("ALTER TABLE public.report_exports ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.report_exports FORCE ROW LEVEL SECURITY")
    op.execute("""CREATE POLICY rls_tenant_report_exports ON public.report_exports
      USING (NULLIF(current_setting('app.current_org_id', true), '')::uuid = org_id)
      WITH CHECK (NULLIF(current_setting('app.current_org_id', true), '')::uuid = org_id)""")
    # The application asks for a document. Only the worker may say that one is ready.
    _if_role("crowdlens_app", """
      GRANT SELECT ON public.report_exports TO crowdlens_app;""")
    _if_role("crowdlens_control", "GRANT SELECT, INSERT, UPDATE, DELETE ON public.report_exports TO crowdlens_control;")
    op.execute("""
    CREATE FUNCTION public.cl_request_export(p_run uuid) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE owner uuid := nullif(current_setting('app.current_org_id', true), '')::uuid; known text;
    BEGIN
      PERFORM 1 FROM public.runs WHERE id = p_run AND org_id = owner FOR UPDATE;
      IF NOT FOUND THEN RETURN 'missing'; END IF;
      SELECT status INTO known FROM public.report_exports WHERE run_id = p_run AND format = 'pdf';
      IF known = 'pending' THEN RETURN 'pending'; END IF;
      INSERT INTO public.report_exports(run_id, org_id, format) VALUES (p_run, owner, 'pdf')
        ON CONFLICT (run_id, format) DO UPDATE SET status = 'pending', sha256 = NULL, byte_size = NULL,
          statement_json = NULL, signature = NULL, requested_at = CURRENT_TIMESTAMP, completed_at = NULL;
      RETURN 'queued';
    END $$""")
    op.execute("REVOKE ALL ON FUNCTION public.cl_request_export(uuid) FROM PUBLIC")
    _if_role("crowdlens_app", "GRANT EXECUTE ON FUNCTION public.cl_request_export(uuid) TO crowdlens_app;")

    op.execute("ALTER TABLE public.load_tests ADD COLUMN abort_requested boolean NOT NULL DEFAULT false")
    # A run has at most one load test under way, whichever API process received the request.
    op.execute("UPDATE public.load_tests SET status = 'failed' WHERE status IN ('pending','queued','running')")
    op.execute("""CREATE UNIQUE INDEX uq_load_tests_active ON public.load_tests(run_id)
      WHERE status IN ('queued','running')""")

    op.execute("ALTER TABLE public.billing_checkout_intents ADD COLUMN payment_seen_at timestamptz, "
               "ADD COLUMN payment_failed_at timestamptz")
    _if_role("crowdlens_billing",
             "GRANT UPDATE (payment_seen_at, payment_failed_at) ON public.billing_checkout_intents TO crowdlens_billing;")
    op.execute("""
    CREATE FUNCTION public.cl_checkout_state(p_checkout text) RETURNS TABLE(state text, plan_slug text, expires_at timestamptz)
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
      SELECT CASE WHEN i.used_payment_id IS NOT NULL THEN 'credited'
                  WHEN i.payment_seen_at IS NOT NULL THEN 'paid_pending_credit'
                  WHEN i.payment_failed_at IS NOT NULL THEN 'failed'
                  WHEN i.expires_at <= CURRENT_TIMESTAMP THEN 'expired'
                  ELSE 'awaiting_payment' END, i.plan_slug::text, i.expires_at
      FROM public.billing_checkout_intents i
      WHERE i.checkout_id = p_checkout
        AND i.org_id = nullif(current_setting('app.current_org_id', true), '')::uuid
    $$""")
    op.execute("REVOKE ALL ON FUNCTION public.cl_checkout_state(text) FROM PUBLIC")
    _if_role("crowdlens_app", "GRANT EXECUTE ON FUNCTION public.cl_checkout_state(text) TO crowdlens_app;")

    # A customer may learn how long a run would wait. Nothing here tells whose work is ahead.
    op.execute("""
    CREATE FUNCTION public.cl_queue_outlook() RETURNS TABLE(waiting bigint, running bigint, workers bigint, typical_seconds double precision)
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
      SELECT (SELECT count(*) FROM public.durable_jobs WHERE status = 'pending' AND job_type = 'execute_run'),
             (SELECT count(*) FROM public.durable_jobs WHERE status = 'running' AND job_type = 'execute_run'),
             (SELECT count(*) FROM public.service_heartbeats
              WHERE service = 'worker' AND seen_at > CURRENT_TIMESTAMP - interval '1 minute'),
             (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM completed_at - started_at)) FROM (
                SELECT started_at, completed_at FROM public.runs
                WHERE status = 'completed' AND completed_at > CURRENT_TIMESTAMP - interval '7 days' AND started_at IS NOT NULL
                ORDER BY completed_at DESC LIMIT 100) recent)
    $$""")
    op.execute("REVOKE ALL ON FUNCTION public.cl_queue_outlook() FROM PUBLIC")
    _if_role("crowdlens_app", "GRANT EXECUTE ON FUNCTION public.cl_queue_outlook() TO crowdlens_app;")


def downgrade() -> None:
    op.execute("DROP FUNCTION public.cl_queue_outlook()")
    op.execute("DROP FUNCTION public.cl_checkout_state(text)")
    op.execute("ALTER TABLE public.billing_checkout_intents DROP COLUMN payment_seen_at, DROP COLUMN payment_failed_at")
    op.execute("DROP INDEX public.uq_load_tests_active")
    op.execute("ALTER TABLE public.load_tests DROP COLUMN abort_requested")
    op.execute("DROP FUNCTION public.cl_request_export(uuid)")
    op.execute("DROP TABLE public.report_exports")
