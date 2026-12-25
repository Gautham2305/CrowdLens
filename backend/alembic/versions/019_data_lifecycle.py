"""Workspace closure, evidence expiry, webhook delivery log, companion submissions and operator alerts."""
import re

from alembic import op

revision = "019_data_lifecycle"
down_revision = "018_observe_scope"
branch_labels = depends_on = None

FUNCTIONS = {
    "cl_close_workspace(uuid)": "crowdlens_app",
    "cl_companion(text)": "crowdlens_app",
    "cl_companion_submit(text,text,jsonb)": "crowdlens_app",
}
NEW_TABLES = ("workspace_closures", "webhook_deliveries", "companion_submissions", "operational_alerts")


def _if_role(role: str, body: str) -> None:
    op.execute(f"""DO $do$ BEGIN
      IF EXISTS (SELECT FROM pg_roles WHERE rolname='{role}') THEN {body} END IF;
    END $do$""")


def _script(sql: str) -> None:
    """The driver accepts one statement at a time. Statements start at the block's own indentation."""
    for statement in re.split(r";\n(?=    (?:ALTER|CREATE|UPDATE|INSERT|--))", sql.strip("\n")):
        op.execute(statement)


def upgrade():
    _script("""
    ALTER TABLE public.organizations
      ADD COLUMN IF NOT EXISTS status varchar(16) NOT NULL DEFAULT 'active';
    ALTER TABLE public.organizations DROP CONSTRAINT IF EXISTS ck_organization_status;
    ALTER TABLE public.organizations
      ADD CONSTRAINT ck_organization_status CHECK (status IN ('active','closing','closed'));
    ALTER TABLE public.runs ADD COLUMN IF NOT EXISTS evidence_expired_at timestamptz;
    ALTER TABLE public.human_companion_tasks
      ADD COLUMN IF NOT EXISTS expires_at timestamptz,
      ADD COLUMN IF NOT EXISTS revoked_at timestamptz;
    UPDATE public.human_companion_tasks SET expires_at = created_at + interval '7 days' WHERE expires_at IS NULL;
    CREATE TABLE IF NOT EXISTS public.workspace_closures (
      org_id uuid PRIMARY KEY,
      requested_by uuid NOT NULL,
      state varchar(16) NOT NULL DEFAULT 'requested'
        CHECK (state IN ('requested','cancelling','erasing','retained','purged')),
      provider_receipts jsonb NOT NULL DEFAULT '{}'::jsonb,
      erased jsonb NOT NULL DEFAULT '{}'::jsonb,
      attempts integer NOT NULL DEFAULT 0,
      last_error varchar(200),
      next_attempt_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
      purge_after timestamptz,
      created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
      updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS public.webhook_deliveries (
      id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      org_id uuid NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
      webhook_id uuid NOT NULL REFERENCES public.webhooks(id) ON DELETE CASCADE,
      event varchar(64) NOT NULL,
      dedupe_key varchar(160) NOT NULL,
      payload jsonb NOT NULL,
      status varchar(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','delivered','abandoned','cancelled')),
      attempts integer NOT NULL DEFAULT 0,
      next_attempt_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
      response_status integer,
      last_error varchar(120),
      delivered_at timestamptz,
      created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
      UNIQUE (webhook_id, dedupe_key)
    );
    CREATE INDEX IF NOT EXISTS ix_webhook_deliveries_due
      ON public.webhook_deliveries (next_attempt_at) WHERE status = 'pending';
    CREATE INDEX IF NOT EXISTS ix_webhook_deliveries_org ON public.webhook_deliveries (org_id, created_at DESC);
    CREATE TABLE IF NOT EXISTS public.companion_submissions (
      id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      org_id uuid NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
      task_id uuid NOT NULL REFERENCES public.human_companion_tasks(id) ON DELETE CASCADE,
      source_digest varchar(64) NOT NULL,
      payload jsonb NOT NULL CHECK (pg_column_size(payload) <= 8192),
      created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS ix_companion_submissions_task ON public.companion_submissions (task_id, created_at);
    CREATE TABLE IF NOT EXISTS public.operational_alerts (
      code varchar(48) NOT NULL,
      scope varchar(96) NOT NULL DEFAULT '',
      detail varchar(400) NOT NULL,
      first_seen_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
      last_seen_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
      notified_at timestamptz,
      resolved_at timestamptz,
      PRIMARY KEY (code, scope)
    );
    INSERT INTO public.companion_submissions(org_id, task_id, source_digest, payload, created_at)
      SELECT t.org_id, t.id, 'imported', item, t.updated_at
      FROM public.human_companion_tasks t, jsonb_array_elements(t.submissions_json) item
      WHERE pg_column_size(item) <= 8192;
    """)
    for table in ("webhook_deliveries", "companion_submissions"):
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY rls_tenant_{table} ON public.{table}
          USING (NULLIF(current_setting('app.current_org_id', true), '')::uuid = org_id)
          WITH CHECK (NULLIF(current_setting('app.current_org_id', true), '')::uuid = org_id)""")
    # A closing workspace has no usable session and cannot start one.
    _script("""
    CREATE OR REPLACE FUNCTION public.cl_session(p_hash text)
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
            JOIN public.organizations o ON o.id = m.org_id AND o.status = 'active'
            WHERE s.token_hash = p_hash AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
              AND s.updated_at > CURRENT_TIMESTAMP - interval '8 hours'
              AND m.role IN ('owner','admin','member');
    END $$;
    CREATE FUNCTION public.cl_close_workspace(p_session uuid)
    RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE v_org uuid; v_user uuid; v_signed_in timestamptz;
    BEGIN
      SELECT m.org_id, s.user_id, s.created_at INTO v_org, v_user, v_signed_in
        FROM public.user_sessions s
        JOIN public.memberships m ON m.user_id = s.user_id AND m.org_id = s.active_org_id AND m.role = 'owner'
        WHERE s.id = p_session AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
          AND m.org_id = nullif(current_setting('app.current_org_id', true), '')::uuid;
      IF v_org IS NULL THEN RETURN 'denied'; END IF;
      IF v_signed_in <= CURRENT_TIMESTAMP - interval '15 minutes' THEN RETURN 'stale'; END IF;
      UPDATE public.organizations SET status = 'closing', updated_at = CURRENT_TIMESTAMP
        WHERE id = v_org AND status = 'active';
      IF NOT FOUND THEN RETURN 'closing'; END IF;
      INSERT INTO public.workspace_closures(org_id, requested_by) VALUES (v_org, v_user);
      UPDATE public.scheduled_runs SET enabled = false WHERE org_id = v_org;
      UPDATE public.webhooks SET enabled = false WHERE org_id = v_org;
      UPDATE public.runs SET cancel_requested = true WHERE org_id = v_org AND status = 'running';
      UPDATE public.user_sessions SET revoked_at = CURRENT_TIMESTAMP
        WHERE active_org_id = v_org AND revoked_at IS NULL;
      RETURN 'accepted';
    END $$;
    -- The share link is a capability for one task: it can read the instructions and add one bounded row.
    CREATE FUNCTION public.cl_companion(p_token text)
    RETURNS TABLE(title text, instructions text, submissions bigint)
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
      SELECT t.task_title::text, t.task_instructions,
             (SELECT count(*) FROM public.companion_submissions c WHERE c.task_id = t.id)
      FROM public.human_companion_tasks t JOIN public.organizations o ON o.id = t.org_id AND o.status = 'active'
      WHERE t.share_token = p_token AND t.revoked_at IS NULL AND t.expires_at > CURRENT_TIMESTAMP
    $$;
    CREATE FUNCTION public.cl_companion_submit(p_token text, p_source text, p_payload jsonb)
    RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE v_task uuid; v_org uuid;
    BEGIN
      SELECT t.id, t.org_id INTO v_task, v_org
        FROM public.human_companion_tasks t JOIN public.organizations o ON o.id = t.org_id AND o.status = 'active'
        WHERE t.share_token = p_token AND t.revoked_at IS NULL AND t.expires_at > CURRENT_TIMESTAMP
        FOR UPDATE OF t;
      IF v_task IS NULL THEN RETURN 'missing'; END IF;
      IF jsonb_typeof(p_payload) <> 'object' OR length(p_source) <> 64 THEN RETURN 'invalid'; END IF;
      IF (SELECT count(*) FROM public.companion_submissions WHERE task_id = v_task) >= 100 THEN RETURN 'full'; END IF;
      IF (SELECT count(*) FROM public.companion_submissions WHERE task_id = v_task AND source_digest = p_source
            AND created_at > CURRENT_TIMESTAMP - interval '1 hour') >= 60 THEN RETURN 'throttled'; END IF;
      INSERT INTO public.companion_submissions(org_id, task_id, source_digest, payload)
        VALUES (v_org, v_task, p_source, p_payload);
      RETURN 'recorded';
    END $$;
    """)
    for signature, role in FUNCTIONS.items():
        op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC")
        _if_role(role, f"GRANT EXECUTE ON FUNCTION public.{signature} TO {role};")
    _if_role("crowdlens_app", """
      GRANT SELECT, INSERT ON public.webhook_deliveries TO crowdlens_app;
      GRANT SELECT ON public.companion_submissions TO crowdlens_app;""")
    _if_role("crowdlens_control", "".join(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO crowdlens_control;" for table in NEW_TABLES))
    _if_role("crowdlens_platform", """
      GRANT SELECT ON public.operational_alerts, public.workspace_closures TO crowdlens_platform;""")


def downgrade():
    for signature in FUNCTIONS:
        op.execute(f"DROP FUNCTION public.{signature}")
    op.execute("""
    CREATE OR REPLACE FUNCTION public.cl_session(p_hash text)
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
    for table in NEW_TABLES:
        op.execute(f"DROP TABLE public.{table}")
    op.execute("ALTER TABLE public.organizations DROP CONSTRAINT ck_organization_status, DROP COLUMN status")
    op.execute("ALTER TABLE public.runs DROP COLUMN evidence_expired_at")
    op.execute("ALTER TABLE public.human_companion_tasks DROP COLUMN expires_at, DROP COLUMN revoked_at")
