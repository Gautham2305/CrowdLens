"""Record server-created checkout bindings and enforce economic idempotence."""

import sqlalchemy as sa
from backend.app.db.models import BillingCheckoutIntent

from alembic import op

revision = "005_billing_intent"
down_revision = "004_tenant_boundaries"


def upgrade() -> None:
    BillingCheckoutIntent.__table__.create(op.get_bind(), checkfirst=True)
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
