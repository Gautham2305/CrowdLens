"""PostgreSQL 16 integration tests: forced RLS isolation, cache isolation, Whop double-grant guard & job queue."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from backend.app.billing.ledger import (
    InsufficientCreditsError,
    process_whop_webhook_idempotently,
    reconcile_whop_payment_receipt,
    reserve_credits_for_run,
    settle_run_credits,
)
from backend.app.billing.whop import WhopBillingProvider, verify_whop_webhook_signature
from backend.app.config import get_settings
from backend.app.db.models import (
    Artifact,
    BillingCheckoutIntent,
    BillingWebhookEvent,
    CreditLedgerEntry,
    Environment,
    Organization,
    Project,
    Subscription,
    User,
)
from backend.app.db.session import get_admin_session, get_tenant_session, reset_engines
from backend.app.evidence.store import EvidenceStore, index_artifact
from backend.app.orchestrator.queue import DurableJobQueue
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError


def _sign_whop(webhook_id: str, ts: int, body: bytes, secret: str) -> dict[str, str]:
    msg = f"{webhook_id}.{ts}.".encode() + body
    sig = base64.b64encode(hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).digest()).decode("ascii")
    return {
        "webhook-id": webhook_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": f"v1,{sig}",
    }


@pytest.mark.integration
@pytest.mark.asyncio
async def test_postgres_forced_rls_and_whop_idempotency_and_credit_ledger(monkeypatch, tmp_path) -> None:
    reset_engines()
    uid_a = uuid.uuid4()
    uid_b = uuid.uuid4()
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    proj_a = uuid.uuid4()
    proj_b = uuid.uuid4()
    company_id = "biz_synthetic"
    plan_id = "plan_synthetic_builder"
    nonce = uuid.uuid4().hex
    monkeypatch.setattr(get_settings(), "whop_company_id", company_id)
    monkeypatch.setattr(get_settings(), "whop_plan_map_json", json.dumps({"builder": {"whop_plan_id": plan_id}}))

    async with get_admin_session() as db:
        db.add(User(id=uid_a, email=f"a-{uid_a.hex[:6]}@example.com", name="Org A Owner"))
        db.add(User(id=uid_b, email=f"b-{uid_b.hex[:6]}@example.com", name="Org B Owner"))
        await db.flush()
        db.add(Organization(id=org_a, name="Org A", slug=f"orga-{org_a.hex[:6]}", owner_user_id=uid_a, credit_balance=0))
        db.add(Organization(id=org_b, name="Org B", slug=f"orgb-{org_b.hex[:6]}", owner_user_id=uid_b, credit_balance=0))
        await db.flush()
        db.add(Project(id=proj_a, org_id=org_a, name="A Project", primary_url="https://a.example.com"))
        db.add(Project(id=proj_b, org_id=org_b, name="B Project", primary_url="https://b.example.com"))
        db.add(BillingCheckoutIntent(
            nonce_digest=hashlib.sha256(nonce.encode()).hexdigest(), org_id=org_a, user_id=uid_a,
            checkout_id=f"checkout_{org_a.hex}", plan_id=plan_id, plan_slug="builder",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        ))
        await db.flush()

    # 1. Verify forced PostgreSQL RLS as crowdlens_app (non-superuser, NOBYPASSRLS)
    async with get_tenant_session(org_a) as db_a:
        rows_a = (await db_a.execute(select(Project))).scalars().all()
        ids_a = {r.id for r in rows_a}
        assert proj_a in ids_a
        assert proj_b not in ids_a  # Tenant B is completely invisible!
        assert await db_a.get(Organization, org_b) is None
        assert not await db_a.scalar(text("SELECT has_table_privilege(current_user, 'users', 'SELECT')"))
        assert not await db_a.scalar(text("SELECT has_table_privilege(current_user, 'billing_checkout_intents', 'SELECT')"))

    with pytest.raises(IntegrityError):
        async with get_tenant_session(org_a) as db_a:
            db_a.add(Environment(
                org_id=org_a, project_id=proj_b, name="Synthetic mismatched parent",
                base_url="https://fixture.test", origin_host="fixture.test",
            ))

    async with get_tenant_session(org_b) as db_b:
        rows_b = (await db_b.execute(select(Project))).scalars().all()
        ids_b = {r.id for r in rows_b}
        assert proj_b in ids_b
        assert proj_a not in ids_b

    # 2. Verify Whop webhook double-grant prevention across payment.succeeded + membership.activated + duplicate replay
    secret = "ws_integration_secret_12345"
    now = int(time.time())
    pay_payload = json.dumps(
        {
            "type": "payment.succeeded",
            "data": {
                "id": f"pay_{org_a.hex[:10]}",
                "payment_id": f"pay_{org_a.hex[:10]}",
                "membership": {"id": f"mem_{org_a.hex[:10]}"},
                "company": {"id": company_id},
                "plan": {"id": plan_id},
                "checkout_configuration_id": f"checkout_{org_a.hex}",
                "subtotal": 49.00,
                "tax_amount": 8.82,
                "total": 57.82,
                "currency": "usd",
                "metadata": {
                    "crowdlens_org_id": str(org_a), "crowdlens_plan_slug": "builder", "crowdlens_link_nonce": nonce,
                },
            },
        }
    ).encode("utf-8")
    evt1 = verify_whop_webhook_signature(
        raw_body=pay_payload, headers=_sign_whop(f"wh_{org_a.hex[:8]}_1", now, pay_payload, secret), secret=secret, now_ts=now
    )

    act_payload = json.dumps(
        {
            "type": "membership.activated",
            "data": {
                "id": f"mem_{org_a.hex[:10]}",
                "membership_id": f"mem_{org_a.hex[:10]}",
                "company_id": company_id,
                "plan_id": plan_id,
                "payment_id": f"pay_{org_a.hex[:10]}",
                "metadata": {"crowdlens_org_id": str(org_a), "crowdlens_plan_slug": "builder"},
            },
        }
    ).encode("utf-8")
    evt2 = verify_whop_webhook_signature(
        raw_body=act_payload, headers=_sign_whop(f"wh_{org_a.hex[:8]}_2", now, act_payload, secret), secret=secret, now_ts=now
    )

    competing = verify_whop_webhook_signature(
        raw_body=pay_payload, headers=_sign_whop(f"wh_{org_a.hex[:8]}_3", now, pay_payload, secret), secret=secret, now_ts=now,
    )

    async def send(delivery, body):
        async with get_admin_session() as db:
            return await process_whop_webhook_idempotently(db, event=delivery, raw_body=body)

    outcomes = await asyncio.gather(send(evt1, pay_payload), send(competing, pay_payload))
    assert {outcome["status"] for outcome in outcomes} == {"processed", "duplicate_economic_event"}

    async with get_admin_session() as db:
        # Exact same webhook_id replayed -> ignored
        r1_dup = await process_whop_webhook_idempotently(db, event=evt1, raw_body=pay_payload)
        assert r1_dup["duplicate"] is True
        # Paired membership.activated -> updates subscription status WITHOUT double-granting 120 credits!
        r2 = await process_whop_webhook_idempotently(db, event=evt2, raw_body=act_payload)
        assert r2["processed"] is True
        receipt = {**json.loads(pay_payload)["data"], "status": "paid", "substatus": "succeeded",
                   "paid_at": datetime.now(UTC).isoformat(), "refunded_amount": 0}
        assert (await reconcile_whop_payment_receipt(db, receipt=receipt))["status"] == "duplicate_economic_event"
        assert (await reconcile_whop_payment_receipt(db, receipt=receipt))["duplicate"] is True

    async with get_admin_session() as db:
        org_row = (await db.execute(select(Organization).where(Organization.id == org_a))).scalar_one()
        assert org_row.credit_balance == 120
        assert org_row.plan_slug == "builder"

        # 3. Verify atomic reserve & refund settlement
        run_uuid = uuid.uuid4()
        from backend.app.db.models import Run

        env_a = Environment(org_id=org_a, project_id=proj_a, name="Stage", base_url="http://127.0.0.1:8765/saas", origin_host="127.0.0.1:8765")
        db.add(env_a)
        await db.flush()
        db.add(Run(id=run_uuid, org_id=org_a, project_id=proj_a, environment_id=env_a.id, agent_count=20))
        await db.flush()

        bal_after_res = await reserve_credits_for_run(db, org_id=org_a, run_id=run_uuid, credits_needed=20)
        assert bal_after_res == 100
        await settle_run_credits(db, org_id=org_a, run_id=run_uuid, credits_reserved=20, credits_consumed=12)
        org_row2 = (await db.execute(select(Organization).where(Organization.id == org_a))).scalar_one()
        assert org_row2.credit_balance == 108  # 8 unused refunded!

        with pytest.raises(InsufficientCreditsError):
            await reserve_credits_for_run(db, org_id=org_a, run_id=uuid.uuid4(), credits_needed=500)

        # A refund creation notification identifies the account and payment,
        # but does not establish a settled full refund.
        created_payload = json.dumps({
            "type": "refund.created",
            "data": {"id": "rf_pending", "account_id": company_id, "payment_id": f"pay_{org_a.hex[:10]}"},
        }).encode()
        created = verify_whop_webhook_signature(
            raw_body=created_payload, headers=_sign_whop(f"wh_{org_a.hex[:8]}_refund_created", now, created_payload, secret),
            secret=secret, now_ts=now,
        )
        assert (await process_whop_webhook_idempotently(db, event=created, raw_body=created_payload))["status"] == "pending_reconciliation"
        assert org_row2.credit_balance == 108

        # 4. Verify refund revokes exact granted amount (120)
        ref_payload = json.dumps(
            {
                "type": "payment.refunded",
                "data": {
                    "id": f"pay_{org_a.hex[:10]}",
                    "payment_id": f"pay_{org_a.hex[:10]}",
                    "membership_id": f"mem_{org_a.hex[:10]}",
                    "company_id": company_id,
                    "refund_status": "full",
                    "metadata": {"crowdlens_org_id": str(org_a)},
                },
            }
        ).encode("utf-8")
        evt_ref = verify_whop_webhook_signature(
            raw_body=ref_payload, headers=_sign_whop(f"wh_{org_a.hex[:8]}_4", now, ref_payload, secret), secret=secret, now_ts=now
        )
        assert (await process_whop_webhook_idempotently(db, event=evt_ref, raw_body=ref_payload))["status"] == "processed"
        second_refund = verify_whop_webhook_signature(
            raw_body=ref_payload, headers=_sign_whop(f"wh_{org_a.hex[:8]}_5", now, ref_payload, secret),
            secret=secret, now_ts=now,
        )
        assert (await process_whop_webhook_idempotently(db, event=second_refund, raw_body=ref_payload))["status"] == "duplicate_economic_event"
        org_row3 = (await db.execute(select(Organization).where(Organization.id == org_a))).scalar_one()
        assert org_row3.plan_slug == "instant_audit"
        assert org_row3.credit_balance == 0

    store = EvidenceStore(tmp_path)
    captured = store.put_bytes(
        org_id=str(org_a), run_id=str(run_uuid), kind="step_screenshot", content_type="image/png", data=b"synthetic",
    )
    async with get_tenant_session(org_a) as db_a:
        await index_artifact(db_a, org_id=org_a, run_id=run_uuid, artifact=captured)
        await index_artifact(db_a, org_id=org_a, run_id=run_uuid, artifact=captured)
        indexed = (await db_a.scalars(select(Artifact).where(Artifact.run_id == run_uuid))).one()
        assert store.verify_bytes(indexed.storage_key, indexed.sha256)
    async with get_tenant_session(org_b) as db_b:
        assert await db_b.scalar(select(Artifact).where(Artifact.run_id == run_uuid)) is None

    # 5. Verify DurableJobQueue SKIP LOCKED enqueue & claim
    jq = DurableJobQueue(worker_id="test-worker")
    jid = await jq.enqueue(org_id=org_a, run_id=None, job_type="test_ping", payload={"ok": True})
    claimed = await jq.claim_next_job()
    assert claimed is not None and claimed.id == jid
    await jq.complete_job(jid)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_signed_refund_notification_reconciles_only_verified_full_receipts(monkeypatch):
    from backend.app.main import create_app

    reset_engines()
    user_id, org_id = uuid.uuid4(), uuid.uuid4()
    nonce = uuid.uuid4().hex
    secret = "ws_offline_refund_test"
    company_id, plan_id = "biz_refundtest", "plan_refundtest"
    payment_id, membership_id, checkout_id = "pay_refundtest", "mem_refundtest", "ch_refundtest"
    monkeypatch.setattr(get_settings(), "whop_company_id", company_id)
    monkeypatch.setattr(get_settings(), "whop_webhook_secret", secret)
    monkeypatch.setattr(get_settings(), "whop_plan_map_json", json.dumps({"builder": {"whop_plan_id": plan_id}}))
    now = datetime.now(UTC)
    receipt = {"id": payment_id, "status": "paid", "substatus": "succeeded", "paid_at": now.isoformat(),
               "currency": "usd", "subtotal": 49, "tax_amount": 8.82, "total": 57.82, "refunded_amount": 0,
               "company": {"id": company_id}, "plan": {"id": plan_id}, "membership": {"id": membership_id},
               "checkout_configuration_id": checkout_id,
               "metadata": {"crowdlens_link_nonce": nonce, "crowdlens_org_id": str(org_id),
                            "crowdlens_user_id": str(user_id), "crowdlens_plan_slug": "builder"}}
    async with get_admin_session() as db:
        db.add(User(id=user_id, email=f"refund-{user_id.hex[:10]}@example.test", name="Refund test owner"))
        await db.flush()
        db.add(Organization(id=org_id, name="Refund test", slug=f"refund-{org_id.hex[:10]}", owner_user_id=user_id, credit_balance=20))
        await db.flush()
        db.add(BillingCheckoutIntent(nonce_digest=hashlib.sha256(nonce.encode()).hexdigest(), org_id=org_id,
                                    user_id=user_id, checkout_id=checkout_id, plan_id=plan_id, plan_slug="builder",
                                    expires_at=now + timedelta(minutes=10)))
        await db.flush()
        assert (await reconcile_whop_payment_receipt(db, receipt=receipt))["status"] == "processed"

    reads = []

    async def retrieve(_provider, identity):
        reads.append(identity)
        return receipt

    monkeypatch.setattr(WhopBillingProvider, "retrieve_payment", retrieve)
    event_id = f"msg_refund_{org_id.hex[:10]}"
    body = json.dumps({"type": "refund.updated", "data": {"account_id": company_id, "payment_id": payment_id}}).encode()
    headers = _sign_whop(event_id, int(now.timestamp()), body, secret)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://localhost") as client:
        url = "/api/webhooks/whop"
        assert (await client.post(url, content=body + b" ", headers=headers)).status_code == 400
        assert reads == []
        pending = (await client.post(url, content=body, headers=headers)).json()
        assert pending["status"] == "pending_reconciliation"
        receipt.update(substatus="refunded", refunded_amount=57.82, refunded_at=now.isoformat())
        settled = (await client.post(url, content=body, headers=headers)).json()
        assert settled["duplicate"] and settled["status"] == "reconciled_from_receipt"
        repeated = (await client.post(url, content=body, headers=headers)).json()
        assert repeated["duplicate"] and not repeated["conflicting_payload"]

    async with get_admin_session() as db:
        org = await db.get(Organization, org_id)
        subscription = (await db.scalars(select(Subscription).where(Subscription.org_id == org_id))).one()
        assert (org.plan_slug, org.credit_balance, subscription.status) == ("instant_audit", 20, "revoked")
        changes = (await db.scalars(select(CreditLedgerEntry.delta).where(CreditLedgerEntry.org_id == org_id))).all()
        assert sorted(changes) == [-120, 120]
        delivery = await db.get(BillingWebhookEvent, event_id)
        assert delivery.provider == "whop" and delivery.status == "reconciled_from_receipt"
