"""Project the active session and permit narrowly scoped authority audit writes."""
from alembic import op

revision = "009_session_boundary"
down_revision = "008_execution_allocation"
branch_labels = None
depends_on = None


def upgrade():
    # No user-supplied role or tenant identifiers in the session lookup.
    op.execute("""
    CREATE FUNCTION public.cl_session(p_hash text)
    RETURNS TABLE(session_id uuid, user_id uuid, org_id uuid, member_role text,
                  email text, display_name text, avatar text, platform_role text)
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        UPDATE public.user_sessions s SET updated_at = CURRENT_TIMESTAMP
         WHERE s.token_hash = p_hash AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
           AND s.updated_at > CURRENT_TIMESTAMP - interval '8 hours'
           AND s.updated_at < CURRENT_TIMESTAMP - interval '1 minute';
        RETURN QUERY SELECT s.id, u.id, m.org_id, m.role::text, u.email::text, u.name::text,
                            u.avatar_url::text, u.role::text
            FROM public.user_sessions s
            JOIN public.users u ON u.id = s.user_id AND u.is_active
            JOIN public.memberships m ON m.org_id = s.active_org_id AND m.user_id = u.id
            WHERE s.token_hash = p_hash AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
              AND s.updated_at > CURRENT_TIMESTAMP - interval '8 hours'
              AND m.role IN ('owner','admin','member');
    END $$""")
    op.execute("REVOKE ALL ON FUNCTION public.cl_session(text) FROM PUBLIC")
    op.execute("""
    CREATE FUNCTION public.cl_authority_event(p_session uuid, p_env uuid, p_statement text)
    RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
      INSERT INTO public.audit_logs(id, org_id, user_id, action, resource_type, resource_id, details_json)
      SELECT gen_random_uuid(), e.org_id, s.user_id,
         CASE WHEN p_statement IS NULL THEN 'environment.revoked' ELSE 'environment.sandbox_attested' END,
         'environment', e.id::text, jsonb_build_object('statement', left(p_statement, 2048))
      FROM public.environments e
      JOIN public.user_sessions s ON s.active_org_id = e.org_id
      JOIN public.memberships m ON m.user_id = s.user_id AND m.org_id = e.org_id
      WHERE s.id = p_session AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
        AND e.id = p_env AND e.org_id = current_setting('app.current_org_id')::uuid
        AND m.role IN ('owner','admin');
      IF NOT FOUND THEN RAISE EXCEPTION 'Authority event denied'; END IF;
    END $$""")
    op.execute("REVOKE ALL ON FUNCTION public.cl_authority_event(uuid,uuid,text) FROM PUBLIC")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='crowdlens_app') THEN
        GRANT EXECUTE ON FUNCTION public.cl_session(text), public.cl_authority_event(uuid,uuid,text) TO crowdlens_app;
      END IF;
    END $$""")


def downgrade():
    op.execute("DROP FUNCTION public.cl_authority_event(uuid,uuid,text)")
    op.execute("DROP FUNCTION public.cl_session(text)")
