"""Expose a bounded admission verdict without cross-tenant ledger reads."""
from alembic import op

revision = "014_admission_scope"
down_revision = "013_dispute_holds"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
    CREATE FUNCTION public.cl_can_commit(tenant uuid, amount bigint, global_limit bigint, local_limit bigint)
    RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
      WITH active AS (
        SELECT id,org_id,inference_ceiling_micros FROM public.runs
        WHERE status IN ('queued','running') AND inference_ceiling_micros > 0
      ), costs AS (
        SELECT org_id,inference_ceiling_micros AS micros FROM active
        UNION ALL
        SELECT org_id,cost_usd * 1000000 FROM public.llm_spend_ledger l
        WHERE created_at >= date_trunc('month',statement_timestamp(),'UTC')
          AND NOT EXISTS (SELECT FROM active WHERE id=l.run_id)
        UNION ALL
        SELECT org_id,reserved_micros FROM public.llm_spend_attempts t
        WHERE status IN ('reserved','ambiguous')
          AND NOT EXISTS (SELECT FROM active WHERE id=t.run_id)
      )
      SELECT tenant = nullif(current_setting('app.current_org_id', true),'')::uuid
        AND amount > 0 AND coalesce(sum(micros),0)+amount <= global_limit
        AND coalesce(sum(micros) FILTER (WHERE org_id=tenant),0)+amount <= local_limit
      FROM costs
    $$""")
    op.execute("REVOKE ALL ON FUNCTION public.cl_can_commit(uuid,bigint,bigint,bigint) FROM PUBLIC")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT FROM pg_roles WHERE rolname='crowdlens_app') THEN
        GRANT EXECUTE ON FUNCTION public.cl_can_commit(uuid,bigint,bigint,bigint) TO crowdlens_app;
      END IF;
    END $$""")


def downgrade():
    op.execute("DROP FUNCTION public.cl_can_commit(uuid,bigint,bigint,bigint)")
