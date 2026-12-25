"""Recorded payment amounts, operator corrections, running spend totals and bounded persona interviews."""
# ruff: noqa: S608 - every interpolated fragment is a constant in this file
from alembic import op

revision = "020_money_controls"
down_revision = "019_data_lifecycle"
branch_labels = None
depends_on = None


def _if_role(role: str, body: str) -> None:
    op.execute(f"""DO $do$ BEGIN
      IF EXISTS (SELECT FROM pg_roles WHERE rolname='{role}') THEN {body} END IF;
    END $do$""")


def _can_commit(settled: str, open_holds: str) -> None:
    op.execute(f"""
    CREATE OR REPLACE FUNCTION public.cl_can_commit(tenant uuid, amount bigint, global_limit bigint, local_limit bigint)
    RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
      WITH active AS (
        SELECT id,org_id,inference_ceiling_micros FROM public.runs
        WHERE status IN ('queued','running') AND inference_ceiling_micros > 0
      ), costs AS (
        SELECT org_id,inference_ceiling_micros::numeric AS micros FROM active
        UNION ALL {settled}
        UNION ALL {open_holds}
      )
      SELECT tenant = nullif(current_setting('app.current_org_id', true),'')::uuid
        AND amount > 0 AND coalesce(sum(micros),0)+amount <= global_limit
        AND coalesce(sum(micros) FILTER (WHERE org_id=tenant),0)+amount <= local_limit
      FROM costs
    $$""")


def upgrade():
    op.execute("ALTER TABLE public.billing_webhook_events ADD COLUMN IF NOT EXISTS amount_cents bigint")
    op.execute("ALTER TABLE public.billing_webhook_events ADD COLUMN IF NOT EXISTS currency varchar(8)")
    op.execute("""
    CREATE TABLE public.credit_adjustments (
      id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      org_id uuid NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
      delta integer NOT NULL CHECK (delta <> 0 AND abs(delta) <= 100000),
      reason text NOT NULL CHECK (length(reason) BETWEEN 8 AND 500),
      reference varchar(100) NOT NULL UNIQUE,
      status varchar(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','applied','rejected')),
      requested_by uuid NOT NULL,
      decided_by uuid,
      created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
      decided_at timestamptz)""")
    op.execute("CREATE INDEX ix_credit_adjustments_org ON public.credit_adjustments(org_id)")
    op.execute("""
    CREATE TABLE public.persona_interviews (
      id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      org_id uuid NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
      run_id uuid NOT NULL REFERENCES public.runs(id) ON DELETE CASCADE,
      session_id uuid NOT NULL REFERENCES public.agent_sessions(id) ON DELETE CASCADE,
      question varchar(600) NOT NULL,
      answer_json jsonb,
      status varchar(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','answered','failed')),
      created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    op.execute("CREATE INDEX ix_persona_interviews_run ON public.persona_interviews(run_id, session_id)")
    op.execute("CREATE INDEX ix_persona_interviews_org ON public.persona_interviews(org_id)")
    op.execute("CREATE INDEX ix_persona_interviews_session ON public.persona_interviews(session_id)")
    for table in ("credit_adjustments", "persona_interviews"):
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
    op.execute("""CREATE POLICY rls_tenant_persona_interviews ON public.persona_interviews
      USING (NULLIF(current_setting('app.current_org_id', true), '')::uuid = org_id)
      WITH CHECK (NULLIF(current_setting('app.current_org_id', true), '')::uuid = org_id)""")
    _if_role("crowdlens_app", "GRANT SELECT, INSERT ON public.persona_interviews TO crowdlens_app;")
    _if_role("crowdlens_billing", """
      CREATE POLICY svc_billing_credit_adjustments ON public.credit_adjustments TO crowdlens_billing USING (true) WITH CHECK (true);
      GRANT SELECT, INSERT, UPDATE (status, decided_by, decided_at) ON public.credit_adjustments TO crowdlens_billing;""")
    _if_role("crowdlens_control", """
      GRANT SELECT, INSERT, UPDATE, DELETE ON public.credit_adjustments, public.persona_interviews TO crowdlens_control;""")

    # Running totals. Spend checks read a handful of rows, so their cost does not grow with history.
    op.execute("""
    CREATE TABLE public.llm_spend_totals (
      scope varchar(16) NOT NULL, key uuid NOT NULL, period date NOT NULL, micros numeric NOT NULL DEFAULT 0,
      PRIMARY KEY (scope, key, period))""")
    op.execute("""
    CREATE FUNCTION public.cl_spend_add(p_kind text, p_org uuid, p_run uuid, p_period date, p_micros numeric)
    RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
      INSERT INTO public.llm_spend_totals(scope, key, period, micros)
      SELECT p_kind || s.suffix, s.key, p_period, p_micros
      FROM (VALUES ('_all', '00000000-0000-0000-0000-000000000000'::uuid, 1), ('_org', p_org, 2), ('_run', p_run, 3))
           AS s(suffix, key, ord)
      WHERE s.key IS NOT NULL AND p_micros <> 0 ORDER BY s.ord
      ON CONFLICT (scope, key, period) DO UPDATE SET micros = llm_spend_totals.micros + excluded.micros
    $$""")
    op.execute("""
    CREATE FUNCTION public.cl_spend_settled() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp AS $$ BEGIN
      IF TG_OP <> 'INSERT' THEN
        PERFORM public.cl_spend_add('settled', OLD.org_id, OLD.run_id,
          (date_trunc('month', OLD.created_at AT TIME ZONE 'UTC'))::date, -OLD.cost_usd * 1000000);
      END IF;
      IF TG_OP <> 'DELETE' THEN
        PERFORM public.cl_spend_add('settled', NEW.org_id, NEW.run_id,
          (date_trunc('month', NEW.created_at AT TIME ZONE 'UTC'))::date, NEW.cost_usd * 1000000);
      END IF;
      RETURN NULL;
    END $$""")
    op.execute("""
    CREATE FUNCTION public.cl_spend_open() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp AS $$ BEGIN
      IF TG_OP <> 'INSERT' AND OLD.status IN ('reserved','ambiguous') THEN
        PERFORM public.cl_spend_add('open', OLD.org_id, OLD.run_id, '1970-01-01', -OLD.reserved_micros);
      END IF;
      IF TG_OP <> 'DELETE' AND NEW.status IN ('reserved','ambiguous') THEN
        PERFORM public.cl_spend_add('open', NEW.org_id, NEW.run_id, '1970-01-01', NEW.reserved_micros);
      END IF;
      RETURN NULL;
    END $$""")
    op.execute("LOCK TABLE public.llm_spend_ledger, public.llm_spend_attempts IN SHARE ROW EXCLUSIVE MODE")
    for scope, key in (("_all", "'00000000-0000-0000-0000-000000000000'::uuid"), ("_org", "org_id"), ("_run", "run_id")):
        op.execute(f"""INSERT INTO public.llm_spend_totals(scope, key, period, micros)
          SELECT 'settled{scope}', {key}, (date_trunc('month', created_at AT TIME ZONE 'UTC'))::date, sum(cost_usd) * 1000000
          FROM public.llm_spend_ledger WHERE {key} IS NOT NULL GROUP BY 2, 3""")
        op.execute(f"""INSERT INTO public.llm_spend_totals(scope, key, period, micros)
          SELECT 'open{scope}', {key}, '1970-01-01', sum(reserved_micros) FROM public.llm_spend_attempts
          WHERE status IN ('reserved','ambiguous') GROUP BY 2""")
    op.execute("""CREATE TRIGGER cl_spend_settled AFTER INSERT OR UPDATE OR DELETE ON public.llm_spend_ledger
      FOR EACH ROW EXECUTE FUNCTION public.cl_spend_settled()""")
    op.execute("""CREATE TRIGGER cl_spend_open AFTER INSERT OR UPDATE OR DELETE ON public.llm_spend_attempts
      FOR EACH ROW EXECUTE FUNCTION public.cl_spend_open()""")
    op.execute("REVOKE ALL ON FUNCTION public.cl_spend_add(text,uuid,uuid,date,numeric) FROM PUBLIC")
    month = "(date_trunc('month', statement_timestamp() AT TIME ZONE 'UTC'))::date"
    # Active runs count at their whole commitment, so what they already spent or hold is taken back out.
    # The global row has no workspace, so the workspace rows are used and add up to the same amount.
    _can_commit(
        f"""SELECT key, micros FROM public.llm_spend_totals WHERE scope='settled_org' AND period={month}
        UNION ALL SELECT a.org_id, -t.micros FROM active a JOIN public.llm_spend_totals t
          ON t.scope='settled_run' AND t.key=a.id AND t.period={month}""",
        """SELECT key, micros FROM public.llm_spend_totals WHERE scope='open_org'
        UNION ALL SELECT a.org_id, -t.micros FROM active a JOIN public.llm_spend_totals t ON t.scope='open_run' AND t.key=a.id""")
    _if_role("crowdlens_control", "GRANT SELECT ON public.llm_spend_totals TO crowdlens_control;")
    _if_role("crowdlens_platform", "GRANT SELECT ON public.llm_spend_totals TO crowdlens_platform;")


def downgrade():
    _can_commit(
        """SELECT org_id,cost_usd * 1000000 FROM public.llm_spend_ledger l
        WHERE created_at >= date_trunc('month',statement_timestamp(),'UTC') AND NOT EXISTS (SELECT FROM active WHERE id=l.run_id)""",
        """SELECT org_id,reserved_micros FROM public.llm_spend_attempts t
        WHERE status IN ('reserved','ambiguous') AND NOT EXISTS (SELECT FROM active WHERE id=t.run_id)""")
    op.execute("DROP TRIGGER cl_spend_settled ON public.llm_spend_ledger")
    op.execute("DROP TRIGGER cl_spend_open ON public.llm_spend_attempts")
    for signature in ("cl_spend_settled()", "cl_spend_open()", "cl_spend_add(text,uuid,uuid,date,numeric)"):
        op.execute(f"DROP FUNCTION public.{signature}")
    for table in ("llm_spend_totals", "persona_interviews", "credit_adjustments"):
        op.execute(f"DROP TABLE public.{table}")
    op.execute("ALTER TABLE public.billing_webhook_events DROP COLUMN amount_cents, DROP COLUMN currency")
