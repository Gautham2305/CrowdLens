"""Provider-independent BillingProvider protocol for CrowdLens commercial SaaS billing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol


@dataclass(frozen=True)
class CheckoutSessionResult:
    provider: str
    checkout_id: str
    checkout_url: str
    plan_slug: str
    sandbox: bool


@dataclass(frozen=True)
class VerifiedWebhookEvent:
    webhook_id: str
    timestamp: int
    event_type: str
    data: dict[str, Any]


@dataclass(frozen=True)
class VerifiedDisputeResolution:
    """Trusted settlement adapter output only. Never deserialize customer input here."""
    company_id: str
    payment_id: str
    dispute_id: str
    outcome: Literal["won", "lost"]
    membership_id: str = ""


class BillingProvider(Protocol):
    """Abstract interface decoupling CrowdLens billing ledger from specific payment providers."""

    provider_name: str

    async def create_checkout(
        self,
        *,
        org_id: str,
        user_id: str,
        plan_slug: str,
        customer_email: str,
        return_url: str,
        link_nonce: str,
    ) -> CheckoutSessionResult: ...

    async def cancel_subscription(self, external_membership_id: str) -> dict[str, Any]: ...

    async def refund_payment(self, external_payment_id: str, reason: str = "") -> dict[str, Any]: ...

    def verify_and_parse_webhook(
        self,
        *,
        raw_body: bytes,
        headers: dict[str, str],
        tolerance_seconds: int = 300,
    ) -> VerifiedWebhookEvent: ...
