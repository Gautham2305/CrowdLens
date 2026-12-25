"""Read-only credit reconciliation. No provider access, ledger adjustments or automatic release."""
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from backend.app.db.models import CreditLedgerEntry as Entry
from backend.app.db.models import Organization


@dataclass(frozen=True)
class WorkspaceReconciliation:
    net_difference: int
    reserved_difference: int
    invalid_balance: bool
    missing_grants: int | None
    unexpected_grants: int | None
    duplicate_grants: int
    invalid_grants: int

    @property
    def local_match(self) -> bool:
        return not (self.net_difference or self.reserved_difference or self.invalid_balance
                    or self.duplicate_grants or self.invalid_grants)

    @property
    def complete_match(self) -> bool:
        return self.local_match and self.missing_grants == 0 and self.unexpected_grants == 0


async def reconcile_workspace(db: AsyncSession, org_id: UUID,
                              provider_payment_ids: frozenset[str] | None = None) -> WorkspaceReconciliation:
    """Use a trusted, complete grant-eligible payment inventory at the same cutoff, including reversed grants.

    The caller owns snapshot custody. An absent snapshot cannot support a provider match.
    Cross-workspace callers use a repeatable-read transaction at the same ledger cutoff.
    """
    if provider_payment_ids is not None and not all(
        isinstance(v, str) and v.startswith("pay_") and len(v) > 4 for v in provider_payment_ids
    ):
        raise ValueError("Invalid payment inventory.")
    settled = aliased(Entry)
    closed = select(settled.id).where(
        settled.org_id == Entry.org_id, settled.run_id == Entry.run_id,
        settled.entry_type == "settle_run",
    ).correlate(Entry).exists()
    net = select(func.coalesce(func.sum(Entry.delta), 0)).where(Entry.org_id == org_id).scalar_subquery()
    held = select(func.coalesce(func.sum(-Entry.delta), 0)).where(
        Entry.org_id == org_id, Entry.entry_type == "reserve_run", ~closed,
    ).scalar_subquery()
    paid = select(Entry.reference_id.label("ref")).where(
        Entry.org_id == org_id, Entry.entry_type.in_(("grant_subscription", "grant_topup")),
    ).subquery()
    inventory = select(func.array_agg(paid.c.ref)).scalar_subquery()
    row = (await db.execute(select(Organization.credit_balance, Organization.credit_debt,
                                   Organization.reserved_credits, net, held, inventory)
                            .where(Organization.id == org_id))).one_or_none()
    if row is None:
        raise LookupError("Workspace unavailable.")
    balance, debt, reserved, ledger_net, open_reservations, refs = row
    grants = [ref.removeprefix("whop_pay:") for ref in refs or []
              if ref and ref.startswith("whop_pay:pay_") and len(ref) > len("whop_pay:pay_")]
    unique = set(grants)
    return WorkspaceReconciliation(
        ledger_net - (balance - debt), open_reservations - reserved,
        bool(min(balance, debt, reserved) < 0 or (debt and balance)),
        None if provider_payment_ids is None else len(provider_payment_ids - unique),
        None if provider_payment_ids is None else len(unique - provider_payment_ids),
        len(grants) - len(unique), len(refs or []) - len(grants),
    )


async def reconcile_inventory(db: AsyncSession, expected_workspaces: frozenset[UUID],
                              payments: dict[UUID, frozenset[str]]) -> dict[UUID, WorkspaceReconciliation]:
    """Check the entire independently supplied cohort in one immutable database snapshot.

    Use a fresh transaction from a trusted reconciliation caller. No role elevation,
    provider request, mutation, or implied empty inventory for an absent workspace.
    """
    from sqlalchemy import text

    if not expected_workspaces or set(payments) != expected_workspaces:
        raise ValueError("Incomplete workspace inventory.")
    seen: set[str] = set()
    for ids in payments.values():
        if seen.intersection(ids):
            raise ValueError("A payment cannot belong to multiple workspaces.")
        seen.update(ids)
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    return {org: await reconcile_workspace(db, org, payments[org]) for org in sorted(expected_workspaces)}
