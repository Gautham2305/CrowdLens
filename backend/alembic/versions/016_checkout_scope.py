"""Scoped, insert-only checkout binding. The application cannot browse intents."""
from alembic import op

revision = "016_checkout_scope"
down_revision = "015_observe_reads"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
    CREATE FUNCTION public.cl_checkout(sid uuid, digest text, checkout text, plan text, slug text)
    RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
      WITH written AS (
        INSERT INTO public.billing_checkout_intents
          (nonce_digest,org_id,user_id,checkout_id,plan_id,plan_slug,expires_at)
        SELECT digest, s.active_org_id, s.user_id, checkout, plan, slug, statement_timestamp()+interval '24 hours'
        FROM public.user_sessions s
        JOIN public.memberships m ON m.user_id=s.user_id AND m.org_id=s.active_org_id
        JOIN public.users u ON u.id=s.user_id AND u.is_active
        WHERE s.id=sid AND s.revoked_at IS NULL AND s.expires_at>statement_timestamp()
          AND s.active_org_id=nullif(current_setting('app.current_org_id',true),'')::uuid
          AND m.role IN ('owner','admin') AND digest ~ '^[0-9a-f]{64}$'
          AND length(checkout)>0 AND length(plan)>0 AND length(slug)>0
        RETURNING 1
      ) SELECT EXISTS(SELECT FROM written)
    $$""")
    op.execute("REVOKE ALL ON FUNCTION public.cl_checkout(uuid,text,text,text,text) FROM PUBLIC")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT FROM pg_roles WHERE rolname='crowdlens_app') THEN
        GRANT EXECUTE ON FUNCTION public.cl_checkout(uuid,text,text,text,text) TO crowdlens_app;
      END IF;
    END $$""")


def downgrade():
    op.execute("DROP FUNCTION public.cl_checkout(uuid,text,text,text,text)")
