"""Replace the row-security bypass on request paths with narrow service roles.

crowdlens_auth      sign-in and account linking
crowdlens_billing   verified payment processing and the credit ledger
crowdlens_platform  read-only founder console, plus audit inserts

None of them can bypass row security: each table a service may touch has an explicit
policy and grant, and every other tenant table stays invisible to it. The tenant role
loses writes it never needed (memberships, subscriptions, ledger history, revisions).
"""
from alembic import op

revision = "017_service_roles"
down_revision = "016_checkout_scope"
branch_labels = depends_on = None

GRANTS = {
    "crowdlens_auth": {
        "users": "SELECT, INSERT, UPDATE",
        "user_sessions": "SELECT, INSERT",
        "oauth_challenges": "SELECT, INSERT, DELETE",
        "organizations": "SELECT, INSERT",
        "memberships": "SELECT, INSERT",
        "whop_account_links": "SELECT, INSERT, UPDATE",
        "audit_logs": "INSERT",
    },
    "crowdlens_billing": {
        "billing_webhook_events": "SELECT, INSERT, UPDATE",
        "billing_checkout_intents": "SELECT, UPDATE (used_payment_id)",
        "billing_dispute_holds": "SELECT, INSERT, UPDATE (status, resolved_at)",
        "credit_ledger_entries": "SELECT, INSERT",
        "organizations": "SELECT, UPDATE (credit_balance, credit_debt, reserved_credits, plan_slug, updated_at)",
        "subscriptions": "SELECT, INSERT, UPDATE",
        "runs": "SELECT, UPDATE (cancel_requested, updated_at)",
        "audit_logs": "SELECT, INSERT",
    },
    "crowdlens_platform": {
        "users": "SELECT (id, email, role, is_active, created_at, last_login_at)",
        "user_sessions": "SELECT (id, user_id, created_at, expires_at, revoked_at)",
        "organizations": "SELECT",
        "subscriptions": "SELECT",
        "runs": "SELECT",
        "agent_sessions": "SELECT",
        "durable_jobs": "SELECT",
        "llm_spend_ledger": "SELECT",
        "llm_spend_attempts": "SELECT",
        "billing_webhook_events": "SELECT",
        "billing_dispute_holds": "SELECT",
        "credit_ledger_entries": "SELECT",
        "audit_logs": "SELECT, INSERT",
    },
}
ROW_SECURED = {
    "organizations", "memberships", "whop_account_links", "billing_dispute_holds", "credit_ledger_entries",
    "subscriptions", "runs", "agent_sessions", "durable_jobs",
}
# (table, removed table privileges, remaining column grant)
TENANT_REDUCTIONS = (
    ("alembic_version", "ALL", None),
    ("memberships", "INSERT, UPDATE, DELETE", None),
    ("whop_account_links", "INSERT, UPDATE, DELETE", None),
    ("subscriptions", "INSERT, UPDATE, DELETE", "UPDATE (cancel_at_period_end, updated_at)"),
    ("credit_ledger_entries", "UPDATE, DELETE", None),
    ("runs", "DELETE", None),
    ("load_authorizations", "DELETE", None),
    ("domain_verifications", "DELETE", None),
)


def _if_role(role: str, body: str) -> None:
    op.execute(f"""DO $do$ BEGIN
      IF EXISTS (SELECT FROM pg_roles WHERE rolname='{role}') THEN {body} END IF;
    END $do$""")


def upgrade():
    for role, tables in GRANTS.items():
        # On an existing cluster the operator enables login afterwards: ALTER ROLE ... LOGIN PASSWORD ...
        op.execute(f"""DO $do$ BEGIN
          IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='{role}') THEN
            CREATE ROLE {role} NOLOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOBYPASSRLS;
          END IF;
        END $do$""")
        statements = [f"GRANT USAGE ON SCHEMA public TO {role};"]
        for table, privileges in tables.items():
            statements.append(f"GRANT {privileges} ON public.{table} TO {role};")
            if table in ROW_SECURED:
                writes = "INSERT" in privileges or "UPDATE" in privileges
                command = "ALL" if writes else "SELECT"
                check = " WITH CHECK (true)" if writes else ""
                statements.append(f"CREATE POLICY svc_{role.removeprefix('crowdlens_')} ON public.{table} "
                                  f"FOR {command} TO {role} USING (true){check};")
        _if_role(role, "\n".join(statements))
    for table, removed, kept in TENANT_REDUCTIONS:
        body = f"REVOKE {removed} ON public.{table} FROM crowdlens_app;"
        if kept:
            body += f" GRANT {kept} ON public.{table} TO crowdlens_app;"
        _if_role("crowdlens_app", body)
    # A refund released into an indebted workspace first reduces that debt.
    _if_role("crowdlens_app", "GRANT UPDATE (credit_debt) ON public.organizations TO crowdlens_app;")
    op.execute("""
    CREATE FUNCTION public.cl_audit(p_session uuid, p_action text, p_type text, p_id text, p_details jsonb)
    RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
      IF p_action !~ '^[a-z_]{2,40}\\.[a-z_]{2,40}$' OR length(p_type) > 64 OR length(p_id) > 128
         OR pg_column_size(p_details) > 4096 THEN
        RAISE EXCEPTION 'Invalid audit event';
      END IF;
      INSERT INTO public.audit_logs(id, org_id, user_id, action, resource_type, resource_id, details_json)
      SELECT gen_random_uuid(), m.org_id, s.user_id, p_action, p_type, p_id, coalesce(p_details, '{}'::jsonb)
      FROM public.user_sessions s
      JOIN public.memberships m ON m.user_id = s.user_id AND m.org_id = s.active_org_id
      WHERE s.id = p_session AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
        AND m.org_id = nullif(current_setting('app.current_org_id', true), '')::uuid;
      IF NOT FOUND THEN RAISE EXCEPTION 'Audit event denied'; END IF;
    END $$""")
    op.execute("REVOKE ALL ON FUNCTION public.cl_audit(uuid,text,text,text,jsonb) FROM PUBLIC")
    _if_role("crowdlens_app", "GRANT EXECUTE ON FUNCTION public.cl_audit(uuid,text,text,text,jsonb) TO crowdlens_app;")


def downgrade():
    op.execute("DROP FUNCTION public.cl_audit(uuid,text,text,text,jsonb)")
    _if_role("crowdlens_app", "REVOKE UPDATE (credit_debt) ON public.organizations FROM crowdlens_app;")
    for table, removed, kept in TENANT_REDUCTIONS:
        body = f"REVOKE {kept} ON public.{table} FROM crowdlens_app;" if kept else ""
        restored = "SELECT, INSERT, UPDATE, DELETE" if removed == "ALL" else removed
        _if_role("crowdlens_app", f"{body} GRANT {restored} ON public.{table} TO crowdlens_app;")
    for role, tables in GRANTS.items():
        for table in tables:
            if table in ROW_SECURED:
                op.execute(f"DROP POLICY IF EXISTS svc_{role.removeprefix('crowdlens_')} ON public.{table}")
            _if_role(role, f"REVOKE ALL ON public.{table} FROM {role};")
