"""PostgreSQL Row-Level Security (RLS) policy helpers."""

from __future__ import annotations

TENANT_SCOPED_TABLES: tuple[str, ...] = (
    "memberships",
    "whop_account_links",
    "subscriptions",
    "credit_ledger_entries",
    "projects",
    "environments",
    "domain_verifications",
    "load_authorizations",
    "credential_sets",
    "app_models",
    "state_understanding_cache",
    "runs",
    "personas",
    "agent_sessions",
    "agent_steps",
    "artifacts",
    "finding_clusters",
    "findings",
    "coverage_items",
    "load_tests",
    "scheduled_runs",
    "webhooks",
    "human_companion_tasks",
)


def build_enable_rls_statements() -> list[str]:
    """Generate idempotent SQL statements enabling FORCE ROW LEVEL SECURITY per org_id."""
    stmts: list[str] = []
    for table in TENANT_SCOPED_TABLES:
        policy_name = f"rls_tenant_{table}"
        stmts.append(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        stmts.append(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;")
        stmts.append(f"DROP POLICY IF EXISTS {policy_name} ON {table};")
        stmts.append(
            f"""
            CREATE POLICY {policy_name} ON {table}
            USING (
                NULLIF(current_setting('app.current_org_id', true), '')::uuid = org_id
            )
            WITH CHECK (
                NULLIF(current_setting('app.current_org_id', true), '')::uuid = org_id
            );
            """.strip()
        )
    return stmts


def build_disable_rls_statements() -> list[str]:
    stmts: list[str] = []
    for table in TENANT_SCOPED_TABLES:
        policy_name = f"rls_tenant_{table}"
        stmts.append(f"DROP POLICY IF EXISTS {policy_name} ON {table};")
        stmts.append(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY;")
        stmts.append(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY;")
    return stmts
