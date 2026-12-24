"""Bind tenant-owned rows to tenant-owned parents and narrow the application role."""

from __future__ import annotations

from alembic import op

revision = "004_tenant_boundaries"
down_revision = "003_oauth_challenges"

# Existing single-column relationships still own their delete actions. The
# additional checks validate the final transaction after those actions run.
PARENT_KEYS = {
    "projects": "org_id,id",
    "environments": "org_id,id;org_id,project_id,id",
    "app_models": "org_id,project_id,environment_id,id",
    "runs": "org_id,id;org_id,project_id,id",
    "personas": "org_id,run_id,id",
    "agent_sessions": "org_id,run_id,id",
    "finding_clusters": "org_id,id",
    "load_authorizations": "org_id,id",
}
RELATIONSHIPS = (
    ("environments", "org_id,project_id", "projects", "org_id,id"),
    ("domain_verifications", "org_id,environment_id", "environments", "org_id,id"),
    ("load_authorizations", "org_id,environment_id", "environments", "org_id,id"),
    ("credential_sets", "org_id,environment_id", "environments", "org_id,id"),
    ("app_models", "org_id,project_id,environment_id", "environments", "org_id,project_id,id"),
    ("state_understanding_cache", "org_id,project_id,environment_id", "environments", "org_id,project_id,id"),
    ("runs", "org_id,project_id,environment_id", "environments", "org_id,project_id,id"),
    ("runs", "org_id,project_id,environment_id,app_model_id", "app_models", "org_id,project_id,environment_id,id"),
    ("runs", "org_id,project_id,baseline_run_id", "runs", "org_id,project_id,id"),
    ("scheduled_runs", "org_id,project_id,environment_id", "environments", "org_id,project_id,id"),
    ("credit_ledger_entries", "org_id,run_id", "runs", "org_id,id"),
    ("durable_jobs", "org_id,run_id", "runs", "org_id,id"),
    ("personas", "org_id,run_id", "runs", "org_id,id"),
    ("agent_sessions", "org_id,run_id,persona_id", "personas", "org_id,run_id,id"),
    ("agent_steps", "org_id,run_id,session_id", "agent_sessions", "org_id,run_id,id"),
    ("artifacts", "org_id,run_id", "runs", "org_id,id"),
    ("finding_clusters", "org_id,project_id", "projects", "org_id,id"),
    ("findings", "org_id,run_id", "runs", "org_id,id"),
    ("findings", "org_id,cluster_id", "finding_clusters", "org_id,id"),
    ("coverage_items", "org_id,run_id", "runs", "org_id,id"),
    ("load_tests", "org_id,run_id", "runs", "org_id,id"),
    ("load_tests", "org_id,authorization_id", "load_authorizations", "org_id,id"),
    ("human_companion_tasks", "org_id,run_id", "runs", "org_id,id"),
)


def upgrade() -> None:
    for table, definitions in PARENT_KEYS.items():
        for index, columns in enumerate(definitions.split(";")):
            op.execute(f"ALTER TABLE {table} ADD CONSTRAINT uq_boundary_{table}_{index} UNIQUE ({columns})")
    for index, (table, columns, parent, target) in enumerate(RELATIONSHIPS):
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT fk_boundary_{index} FOREIGN KEY ({columns}) "
            f"REFERENCES {parent} ({target}) DEFERRABLE INITIALLY DEFERRED"
        )
    for table, id_column in (("organizations", "id"), ("durable_jobs", "org_id")):
        tenant_check = f"{id_column} = NULLIF(current_setting('app.current_org_id', true), '')::uuid"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY rls_boundary_{table} ON {table} USING ({tenant_check}) WITH CHECK ({tenant_check})")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crowdlens_app') THEN
                REVOKE ALL ON users, user_sessions, audit_logs, billing_webhook_events, oauth_challenges,
                    llm_spend_attempts, llm_spend_ledger, organizations, durable_jobs FROM crowdlens_app;
                GRANT SELECT ON organizations TO crowdlens_app;
                GRANT UPDATE (credit_balance, reserved_credits, updated_at) ON organizations TO crowdlens_app;
                GRANT SELECT, INSERT, UPDATE ON durable_jobs TO crowdlens_app;
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    for index, (table, _, _, _) in reversed(list(enumerate(RELATIONSHIPS))):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT fk_boundary_{index}")
    for table, definitions in reversed(list(PARENT_KEYS.items())):
        for index, _ in enumerate(definitions.split(";")):
            op.execute(f"ALTER TABLE {table} DROP CONSTRAINT uq_boundary_{table}_{index}")
    for table in ("organizations", "durable_jobs"):
        op.execute(f"DROP POLICY rls_boundary_{table} ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crowdlens_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON users, user_sessions, audit_logs,
                    billing_webhook_events, organizations, durable_jobs TO crowdlens_app;
            END IF;
        END
        $$;
    """)
