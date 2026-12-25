"""Let an owner invite, change and remove people, and let a person work in more than one workspace."""
from alembic import op

revision = "026_team"
down_revision = "025_evidence_pictures"
branch_labels = depends_on = None

FUNCTIONS = ("cl_acting_owner(uuid)", "cl_invite_member(uuid,text,text,text)", "cl_withdraw_invitation(uuid,uuid)",
             "cl_change_member(uuid,uuid,text)", "cl_join_workspace(uuid,text)", "cl_open_workspace(uuid,uuid)",
             "cl_workspaces(uuid)", "cl_members(uuid)")


def _if_role(role: str, statements: str) -> None:
    op.execute(f"DO $do$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN {statements} END IF; END $do$")  # noqa: S608 - fixed text


def upgrade() -> None:
    op.execute("""
    CREATE TABLE public.workspace_invitations (
      id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      org_id uuid NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
      email varchar(255) NOT NULL,
      role varchar(32) NOT NULL CHECK (role IN ('admin','member')),
      token_hash varchar(64) NOT NULL UNIQUE,
      created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
      expires_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP + interval '7 days',
      ended_at timestamptz)""")
    op.execute("CREATE UNIQUE INDEX uq_invitation_open ON public.workspace_invitations(org_id, email) WHERE ended_at IS NULL")
    op.execute("ALTER TABLE public.workspace_invitations ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.workspace_invitations FORCE ROW LEVEL SECURITY")
    op.execute("""CREATE POLICY rls_tenant_workspace_invitations ON public.workspace_invitations
      USING (NULLIF(current_setting('app.current_org_id', true), '')::uuid = org_id)
      WITH CHECK (NULLIF(current_setting('app.current_org_id', true), '')::uuid = org_id)""")
    # The application reads who was invited, but never the digest, and it changes nothing without these functions.
    _if_role("crowdlens_app", """
      GRANT SELECT (id, org_id, email, role, created_at, expires_at, ended_at) ON public.workspace_invitations TO crowdlens_app;""")
    _if_role("crowdlens_control", "GRANT SELECT, INSERT, UPDATE, DELETE ON public.workspace_invitations TO crowdlens_control;")
    for body in (
        """cl_acting_owner(p_session uuid) RETURNS TABLE(org uuid, person uuid) LANGUAGE sql STABLE {safe} AS $$
      SELECT m.org_id, m.user_id FROM public.user_sessions s
        JOIN public.memberships m ON m.user_id = s.user_id AND m.org_id = s.active_org_id AND m.role = 'owner'
        JOIN public.organizations o ON o.id = m.org_id AND o.status = 'active'
      WHERE s.id = p_session AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
        AND m.org_id = nullif(current_setting('app.current_org_id', true), '')::uuid $$""",
        """cl_invite_member(p_session uuid, p_email text, p_role text, p_digest text) RETURNS text LANGUAGE plpgsql {safe} AS $$
    DECLARE v_org uuid; v_user uuid; v_id uuid;
    BEGIN
      SELECT org, person INTO v_org, v_user FROM public.cl_acting_owner(p_session);
      IF v_org IS NULL THEN RETURN 'denied'; END IF;
      IF p_role NOT IN ('admin','member') OR length(p_digest) <> 64 OR length(p_email) > 255
         OR p_email <> lower(p_email) OR p_email !~ '^[^[:space:]@]+@[^[:space:]@]+[.][^[:space:]@]+$' THEN RETURN 'invalid'; END IF;
      -- One invitation at a time for each workspace, so the limit holds.
      PERFORM 1 FROM public.organizations WHERE id = v_org FOR UPDATE;
      IF EXISTS (SELECT 1 FROM public.memberships m JOIN public.users u ON u.id = m.user_id
                 WHERE m.org_id = v_org AND lower(u.email) = p_email) THEN RETURN 'member'; END IF;
      UPDATE public.workspace_invitations SET ended_at = CURRENT_TIMESTAMP
        WHERE org_id = v_org AND ended_at IS NULL AND (email = p_email OR expires_at <= CURRENT_TIMESTAMP);
      IF (SELECT count(*) FROM public.memberships WHERE org_id = v_org)
         + (SELECT count(*) FROM public.workspace_invitations WHERE org_id = v_org AND ended_at IS NULL) >= 25 THEN RETURN 'full'; END IF;
      INSERT INTO public.workspace_invitations(org_id, email, role, token_hash) VALUES (v_org, p_email, p_role, p_digest)
        RETURNING id INTO v_id;
      INSERT INTO public.audit_logs(id, org_id, user_id, action, resource_type, resource_id, details_json)
        VALUES (gen_random_uuid(), v_org, v_user, 'member.invited', 'invitation', v_id::text, jsonb_build_object('role', p_role));
      RETURN 'invited';
    END $$""",
        """cl_withdraw_invitation(p_session uuid, p_invitation uuid) RETURNS text LANGUAGE plpgsql {safe} AS $$
    DECLARE v_org uuid; v_user uuid;
    BEGIN
      SELECT org, person INTO v_org, v_user FROM public.cl_acting_owner(p_session);
      IF v_org IS NULL THEN RETURN 'denied'; END IF;
      UPDATE public.workspace_invitations SET ended_at = CURRENT_TIMESTAMP
        WHERE id = p_invitation AND org_id = v_org AND ended_at IS NULL;
      IF NOT FOUND THEN RETURN 'missing'; END IF;
      INSERT INTO public.audit_logs(id, org_id, user_id, action, resource_type, resource_id, details_json)
        VALUES (gen_random_uuid(), v_org, v_user, 'member.uninvited', 'invitation', p_invitation::text, '{}'::jsonb);
      RETURN 'withdrawn';
    END $$""",
        # Triggers on memberships end the person's sessions in this workspace, so a change applies at once.
        """cl_change_member(p_session uuid, p_person uuid, p_role text) RETURNS text LANGUAGE plpgsql {safe} AS $$
    DECLARE v_org uuid; v_user uuid; v_was text;
    BEGIN
      SELECT m.org_id, m.user_id INTO v_org, v_user FROM public.user_sessions s
        JOIN public.memberships m ON m.user_id = s.user_id AND m.org_id = s.active_org_id
        JOIN public.organizations o ON o.id = m.org_id AND o.status = 'active'
        WHERE s.id = p_session AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
          AND m.org_id = nullif(current_setting('app.current_org_id', true), '')::uuid
          AND (m.role = 'owner' OR (m.user_id = p_person AND p_role IS NULL));
      IF v_org IS NULL THEN RETURN 'denied'; END IF;
      IF p_role IS NOT NULL AND p_role NOT IN ('admin','member') THEN RETURN 'invalid'; END IF;
      SELECT role INTO v_was FROM public.memberships WHERE org_id = v_org AND user_id = p_person FOR UPDATE;
      IF v_was IS NULL THEN RETURN 'missing'; END IF;
      IF v_was = 'owner' THEN RETURN 'owner'; END IF;
      INSERT INTO public.audit_logs(id, org_id, user_id, action, resource_type, resource_id, details_json)
        VALUES (gen_random_uuid(), v_org, v_user, CASE WHEN p_role IS NULL THEN 'member.removed' ELSE 'member.role' END, 'user',
                p_person::text, jsonb_strip_nulls(jsonb_build_object('from', v_was, 'to', p_role)));
      IF p_role IS NULL THEN
        DELETE FROM public.whop_account_links WHERE org_id = v_org AND user_id = p_person;
        DELETE FROM public.memberships WHERE org_id = v_org AND user_id = p_person;
        RETURN 'removed';
      END IF;
      UPDATE public.memberships SET role = p_role WHERE org_id = v_org AND user_id = p_person;
      RETURN 'changed';
    END $$""",
        # The link alone is not enough: the person must have signed in with the address that was invited.
        """cl_join_workspace(p_session uuid, p_digest text) RETURNS text LANGUAGE plpgsql {safe} AS $$
    DECLARE v_user uuid; v_email text; v_invite public.workspace_invitations%ROWTYPE;
    BEGIN
      SELECT u.id, lower(u.email) INTO v_user, v_email FROM public.user_sessions s JOIN public.users u ON u.id = s.user_id AND u.is_active
        WHERE s.id = p_session AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP;
      IF v_user IS NULL THEN RETURN 'denied'; END IF;
      SELECT i.* INTO v_invite FROM public.workspace_invitations i JOIN public.organizations o ON o.id = i.org_id AND o.status = 'active'
        WHERE i.token_hash = p_digest AND i.ended_at IS NULL AND i.expires_at > CURRENT_TIMESTAMP FOR UPDATE OF i;
      IF v_invite.id IS NULL THEN RETURN 'missing'; END IF;
      IF v_invite.email <> v_email THEN RETURN 'other_address'; END IF;
      INSERT INTO public.memberships(id, org_id, user_id, role) VALUES (gen_random_uuid(), v_invite.org_id, v_user, v_invite.role)
        ON CONFLICT (org_id, user_id) DO NOTHING;
      UPDATE public.workspace_invitations SET ended_at = CURRENT_TIMESTAMP WHERE id = v_invite.id;
      UPDATE public.user_sessions SET active_org_id = v_invite.org_id WHERE id = p_session;
      INSERT INTO public.audit_logs(id, org_id, user_id, action, resource_type, resource_id, details_json)
        VALUES (gen_random_uuid(), v_invite.org_id, v_user, 'member.joined', 'invitation', v_invite.id::text,
                jsonb_build_object('role', v_invite.role));
      RETURN 'joined';
    END $$""",
        """cl_open_workspace(p_session uuid, p_org uuid) RETURNS boolean LANGUAGE plpgsql {safe} AS $$
    BEGIN
      UPDATE public.user_sessions s SET active_org_id = p_org
        FROM public.memberships m JOIN public.organizations o ON o.id = m.org_id AND o.status = 'active'
        WHERE s.id = p_session AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
          AND m.org_id = p_org AND m.user_id = s.user_id;
      RETURN FOUND;
    END $$""",
        """cl_workspaces(p_session uuid) RETURNS TABLE(id uuid, name text, role text) LANGUAGE sql STABLE {safe} AS $$
      SELECT o.id, o.name::text, m.role::text FROM public.user_sessions s
        JOIN public.memberships m ON m.user_id = s.user_id
        JOIN public.organizations o ON o.id = m.org_id AND o.status = 'active'
      WHERE s.id = p_session AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP ORDER BY lower(o.name), o.id LIMIT 100 $$""",
        """cl_members(p_session uuid) RETURNS TABLE(id uuid, name text, email text, role text, joined_at timestamptz)
      LANGUAGE sql STABLE {safe} AS $$
      SELECT u.id, u.name::text, u.email::text, m.role::text, m.created_at FROM public.user_sessions s
        JOIN public.memberships mine ON mine.user_id = s.user_id AND mine.org_id = s.active_org_id AND mine.role IN ('owner','admin')
        JOIN public.memberships m ON m.org_id = mine.org_id JOIN public.users u ON u.id = m.user_id
      WHERE s.id = p_session AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
        AND mine.org_id = nullif(current_setting('app.current_org_id', true), '')::uuid
      ORDER BY m.role <> 'owner', lower(u.name), u.id $$""",
    ):
        op.execute("CREATE FUNCTION public." + body.replace("{safe}", "SECURITY DEFINER SET search_path = pg_catalog, pg_temp"))
    for signature in FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC")
        if not signature.startswith("cl_acting_owner"):
            _if_role("crowdlens_app", f"GRANT EXECUTE ON FUNCTION public.{signature} TO crowdlens_app;")


def downgrade() -> None:
    for signature in FUNCTIONS:
        op.execute(f"DROP FUNCTION public.{signature}")
    op.execute("DROP TABLE public.workspace_invitations")
