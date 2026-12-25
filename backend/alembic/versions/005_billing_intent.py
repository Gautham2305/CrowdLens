"""Record server-created checkout bindings and enforce economic idempotence."""

import sqlalchemy as sa

from alembic import op

revision = "005_billing_intent"
down_revision = "004_tenant_boundaries"


def upgrade() -> None:
    # The table as this release created it. Later columns belong to later migrations.
    op.execute("""
    CREATE TABLE IF NOT EXISTS billing_checkout_intents (
      nonce_digest varchar(64) NOT NULL PRIMARY KEY,
      org_id uuid NOT NULL REFERENCES organizations(id),
      user_id uuid NOT NULL REFERENCES users(id),
      checkout_id varchar(128) NOT NULL UNIQUE,
      plan_id varchar(128) NOT NULL,
      plan_slug varchar(64) NOT NULL,
      expires_at timestamptz NOT NULL,
      used_payment_id varchar(128) UNIQUE)""")
    op.execute("ALTER TABLE billing_webhook_events ADD COLUMN IF NOT EXISTS payment_id varchar(128)")
    op.create_index("ix_billing_webhook_events_payment_id", "billing_webhook_events", ["payment_id"])
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crowdlens_app') THEN
                REVOKE ALL ON billing_checkout_intents FROM crowdlens_app;
            END IF;
        END
        $$;
    """)
    op.create_index(
        "uq_whop_credit_economic_reference", "credit_ledger_entries", ["reference_id"], unique=True,
        postgresql_where=sa.text("left(reference_id, 9) IN ('whop_pay:', 'whop_rev:')"),
    )


def downgrade() -> None:
    op.drop_index("uq_whop_credit_economic_reference", table_name="credit_ledger_entries")
    op.drop_index("ix_billing_webhook_events_payment_id", table_name="billing_webhook_events")
    op.drop_column("billing_webhook_events", "payment_id")
    op.drop_table("billing_checkout_intents")
