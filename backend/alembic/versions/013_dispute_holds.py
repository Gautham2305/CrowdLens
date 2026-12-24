"""Separate outstanding payment disputes from irreversible posted reversals."""
from alembic import op

revision = "013_dispute_holds"
down_revision = "012_run_progress"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
    CREATE TABLE public.billing_dispute_holds (
        case_digest varchar(64) PRIMARY KEY,
        org_id uuid NOT NULL REFERENCES public.organizations(id),
        payment_id varchar(128) NOT NULL,
        membership_id varchar(128) NOT NULL,
        status text NOT NULL CHECK (status IN ('open','lost','won')),
        opened_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
        resolved_at timestamptz,
        CHECK ((status='open') = (resolved_at IS NULL))
    )""")
    op.execute("CREATE INDEX ix_dispute_org_status ON public.billing_dispute_holds(org_id,status)")
    op.execute("ALTER TABLE public.billing_dispute_holds ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.billing_dispute_holds FORCE ROW LEVEL SECURITY")
    op.execute("""
    CREATE POLICY read_own_hold ON public.billing_dispute_holds FOR SELECT
    USING (org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid)""")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='crowdlens_app') THEN
        REVOKE ALL ON public.billing_dispute_holds FROM crowdlens_app;
        GRANT SELECT (org_id,status) ON public.billing_dispute_holds TO crowdlens_app;
      END IF;
    END $$""")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM public.billing_dispute_holds) THEN
        RAISE EXCEPTION 'Dispute records require preserved reconciliation history';
      END IF;
    END $$""")
    op.execute("DROP TABLE public.billing_dispute_holds")
