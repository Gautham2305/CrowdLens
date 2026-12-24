"""Expire prior session grants on membership and account authority changes."""
from alembic import op

revision = "011_privilege_rotation"
down_revision = "010_membership_events"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
    CREATE FUNCTION public.cl_logout(p_hash text, p_all boolean)
    RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE principal uuid;
    BEGIN
      SELECT user_id INTO principal FROM public.cl_session(p_hash);
      IF principal IS NOT NULL THEN
        UPDATE public.user_sessions SET revoked_at = CURRENT_TIMESTAMP
          WHERE user_id = principal AND revoked_at IS NULL AND (p_all OR token_hash = p_hash);
      END IF;
    END $$""")
    op.execute("REVOKE ALL ON FUNCTION public.cl_logout(text,boolean) FROM PUBLIC")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='crowdlens_app') THEN
        GRANT EXECUTE ON FUNCTION public.cl_logout(text,boolean) TO crowdlens_app;
        GRANT UPDATE (retention_days) ON public.organizations TO crowdlens_app;
      END IF;
    END $$""")
    op.execute("""
    CREATE FUNCTION public.cl_revoke_previous_grants()
    RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
      IF TG_TABLE_NAME = 'memberships' THEN
        UPDATE public.user_sessions SET revoked_at = CURRENT_TIMESTAMP
          WHERE user_id = OLD.user_id AND active_org_id = OLD.org_id AND revoked_at IS NULL;
      ELSE
        UPDATE public.user_sessions SET revoked_at = CURRENT_TIMESTAMP
          WHERE user_id = OLD.id AND revoked_at IS NULL;
      END IF;
      RETURN NULL;
    END $$""")
    op.execute("REVOKE ALL ON FUNCTION public.cl_revoke_previous_grants() FROM PUBLIC")
    op.execute("""
    CREATE TRIGGER cl_rotate_membership AFTER UPDATE ON public.memberships
    FOR EACH ROW WHEN ((OLD.user_id, OLD.org_id, OLD.role) IS DISTINCT FROM (NEW.user_id, NEW.org_id, NEW.role))
    EXECUTE FUNCTION public.cl_revoke_previous_grants()""")
    op.execute("""
    CREATE TRIGGER cl_end_membership AFTER DELETE ON public.memberships
    FOR EACH ROW EXECUTE FUNCTION public.cl_revoke_previous_grants()""")
    op.execute("""
    CREATE TRIGGER cl_rotate_user AFTER UPDATE ON public.users
    FOR EACH ROW WHEN ((OLD.role, OLD.is_active, OLD.email, OLD.google_sub)
        IS DISTINCT FROM (NEW.role, NEW.is_active, NEW.email, NEW.google_sub))
    EXECUTE FUNCTION public.cl_revoke_previous_grants()""")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='crowdlens_app') THEN
        REVOKE UPDATE (retention_days) ON public.organizations FROM crowdlens_app;
      END IF;
    END $$""")
    op.execute("DROP FUNCTION public.cl_logout(text,boolean)")
    op.execute("DROP TRIGGER cl_rotate_user ON public.users")
    op.execute("DROP TRIGGER cl_end_membership ON public.memberships")
    op.execute("DROP TRIGGER cl_rotate_membership ON public.memberships")
    op.execute("DROP FUNCTION public.cl_revoke_previous_grants()")
