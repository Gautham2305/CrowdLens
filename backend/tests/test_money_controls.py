"""Payments that arrive late, discounted, changed or refused; operator corrections; and spend checks that stay fast."""
import asyncio
import json
import random
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from backend.app.billing import sync
from backend.app.billing.entitlements import resolve_access
from backend.app.billing.ledger import process_whop_webhook_idempotently, reconcile_whop_payment_receipt
from backend.app.billing.provider import VerifiedWebhookEvent
from backend.app.billing.whop import WhopBillingProvider
from backend.app.config import get_settings
from backend.app.db.models import (
    AuditLog,
    BillingCheckoutIntent,
    BillingWebhookEvent,
    CreditLedgerEntry,
    LLMSpendAttempt,
    LLMSpendLedger,
    Organization,
    Persona,
    Run,
    Subscription,
)
from backend.app.db.session import get_admin_session, get_tenant_session
from backend.app.llm import spending
from backend.app.llm.allocation import COMPLEX, MASTER, MIN_DECISIONS, VERIFICATION
from backend.app.llm.pricing import TARIFF_VERSION, estimate_from_token_limits
from backend.app.orchestrator import health, interviews
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from sqlalchemy import func, select, text

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
NOW = datetime.now(UTC)


class Shop:
    """One synthetic membership on a two-plan catalogue."""

    def __init__(self, org, monkeypatch):
        self.org = org
        self.company, self.builder, self.pro, self.member, self.nonce, self.checkout = (uuid4().hex for _ in range(6))
        monkeypatch.setattr(get_settings(), "whop_company_id", self.company)
        monkeypatch.setattr(get_settings(), "whop_plan_map_json", json.dumps({
            "builder": {"whop_plan_id": self.builder}, "pro_team": {"whop_plan_id": self.pro}}))

    async def open_checkout(self, expires):
        async with get_admin_session() as db:
            owner = (await db.get(Organization, self.org)).owner_user_id
            db.add(BillingCheckoutIntent(nonce_digest=sha256(self.nonce.encode()).hexdigest(), org_id=self.org, user_id=owner,
                                         checkout_id=self.checkout, plan_id=self.builder, plan_slug="builder", expires_at=expires))

    def receipt(self, *, paid=NOW, plan=None, amount=49, days=30, start=None, **extra):
        start = start or paid
        return {"id": "pay_" + uuid4().hex, "status": "paid", "substatus": "succeeded", "company_id": self.company,
                "plan_id": plan or self.builder, "membership_id": self.member, "currency": "usd", "subtotal": amount,
                "total": amount, "refunded_amount": 0, "paid_at": paid.isoformat(),
                "checkout_configuration_id": self.checkout, "metadata": {"crowdlens_link_nonce": self.nonce},
                "renewal_period_start": start.isoformat(), "renewal_period_end": (start + timedelta(days=days)).isoformat(), **extra}

    async def deliver(self, data, kind="payment.succeeded"):
        event = VerifiedWebhookEvent(uuid4().hex, int(NOW.timestamp()), kind, data)
        async with get_admin_session() as db:
            return (await process_whop_webhook_idempotently(db, event=event, raw_body=json.dumps(data).encode()))["status"]

    async def state(self):
        async with get_admin_session() as db:
            org = await db.get(Organization, self.org)
            sub = await db.scalar(select(Subscription).where(Subscription.org_id == self.org))
            return org.credit_balance, sub

    async def access(self, when):
        async with get_tenant_session(self.org) as db:
            return (await resolve_access(db, self.org, now=when)).plan_slug


async def test_a_payment_delivered_after_the_checkout_expired_still_counts(workspaces, monkeypatch):
    _, [(org, *_), _] = workspaces
    shop = Shop(org, monkeypatch)
    await shop.open_checkout(NOW - timedelta(hours=8))  # Opened 32 h ago, paid 2 h later, delivered now.
    assert await shop.deliver(shop.receipt(paid=NOW - timedelta(hours=30))) == "processed"
    assert (await shop.state())[0] == 123


async def test_coupons_are_granted_recorded_and_flagged_but_deep_cuts_wait(workspaces, monkeypatch):
    _, [(org, *_), _] = workspaces
    shop = Shop(org, monkeypatch)
    await shop.open_checkout(NOW + timedelta(hours=1))
    for changes, note in (({"amount": 10}, "amount_review"), ({"currency": "eur"}, "currency_review"), ({"plan": "other"}, None)):
        assert await shop.deliver(shop.receipt(**changes)) in {"pending_reconciliation", "ignored_checkout_mismatch"}, note
    assert (await shop.state())[0] == 3
    coupon = shop.receipt(amount=39.2)
    assert await shop.deliver(coupon) == "processed"
    async with get_admin_session() as db:
        event = await db.scalar(select(BillingWebhookEvent).where(BillingWebhookEvent.payment_id == coupon["id"]))
        assert (event.amount_cents, event.currency, event.error_detail) == (3920, "usd", "amount_variance")
    assert "payment_variance" in await health.run_checks(notify=silent)


def silent(*_args, **_kwargs):
    raise AssertionError("No alert channel is configured.")


async def test_plan_change_failed_renewal_grace_and_recovery(workspaces, monkeypatch):
    _, [(org, *_), _] = workspaces
    shop = Shop(org, monkeypatch)
    first = NOW - timedelta(days=30)
    await shop.open_checkout(first + timedelta(hours=1))
    assert await shop.deliver(shop.receipt(paid=first)) == "processed"

    failure = {"id": "pay_" + uuid4().hex, "company_id": shop.company, "plan_id": shop.builder,
               "membership_id": shop.member, "updated_at": NOW.isoformat()}
    assert await shop.deliver({**failure, "updated_at": (first - timedelta(days=1)).isoformat()}, "payment.failed") == "ignored_stale_payment_failure"
    assert await shop.deliver(failure, "payment.failed") == "processed"
    balance, sub = await shop.state()
    assert (balance, sub.status) == (123, "past_due")  # Nothing is clawed back.
    end = sub.current_period_end
    assert await shop.access(end + timedelta(days=4)) == "builder"
    assert await shop.access(end + timedelta(days=6)) == "instant_audit"

    # The renewal clears on the larger plan and still carries the first checkout's metadata.
    upgrade = shop.receipt(plan=shop.pro, amount=149)
    assert await shop.deliver(upgrade) == "processed"
    balance, sub = await shop.state()
    assert (balance, sub.status, sub.plan_slug, sub.external_plan_id) == (523, "active", "pro_team", shop.pro)
    assert sub.metadata_json["plan_history"][0]["from"] == "builder" and "past_due_since" not in sub.metadata_json
    # A late copy of an older period adds its credits and leaves the newer plan alone.
    assert await shop.deliver(shop.receipt(paid=first - timedelta(days=31), start=first - timedelta(days=30))) == "processed"
    balance, sub = await shop.state()
    assert (balance, sub.plan_slug, sub.current_period_start) == (643, "pro_team", datetime.fromisoformat(upgrade["renewal_period_start"]))
    # A failure notice for a charge that later cleared changes nothing.
    assert await shop.deliver({**failure, "id": upgrade["id"]}, "payment.failed") == "ignored_stale_payment_failure"


async def test_the_poller_finds_a_dropped_payment_once_and_later_its_refund(workspaces, monkeypatch):
    _, [(org, *_), _] = workspaces
    shop = Shop(org, monkeypatch)
    await shop.open_checkout(NOW + timedelta(hours=1))
    receipt = shop.receipt()
    reads = []

    class Provider:
        async def list_payments(self, *, created_after):
            return [receipt, {**receipt, "id": "pay_other", "status": "open"}, {"id": None}]

        async def retrieve_payment(self, payment):
            reads.append(payment)
            return receipt

    assert [await sync.recent_payments(Provider()) for _ in range(3)] == [1, 0, 0]
    assert reads == [receipt["id"]] and (await shop.state())[0] == 123
    receipt.update(substatus="partially_refunded", refunded_amount=24.5, refunded_at=NOW.isoformat())
    assert [await sync.recent_payments(Provider()) for _ in range(2)] == [1, 0]
    assert (await shop.state())[0] == 63


async def test_payment_listing_follows_pages_and_refuses_partial_results(monkeypatch):
    import httpx
    monkeypatch.setattr(WhopBillingProvider, "_headers", lambda self: {})
    monkeypatch.setattr(get_settings(), "whop_company_id", "biz_x")
    asked = []

    async def get(self, url, *, headers, params):
        asked.append(params)
        more = "after" not in params
        return httpx.Response(200, json={"data": [{"id": f"pay_{len(asked)}"}],
                                         "page_info": {"has_next_page": more, "end_cursor": "c1" if more else None}})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    provider = WhopBillingProvider()
    assert [row["id"] for row in await provider.list_payments(created_after="2026-01-01T00:00:00Z")] == ["pay_1", "pay_2"]
    assert asked[1]["after"] == "c1" and asked[0]["account_id"] == "biz_x"
    asked.clear()
    with pytest.raises(Exception, match="page limit"):
        await provider.list_payments(created_after="2026-01-01T00:00:00Z", max_pages=1)


async def test_operator_corrections_need_a_second_person_above_the_limit(workspaces, monkeypatch):
    client, [(org, _, _, headers), _] = workspaces
    monkeypatch.setattr(get_settings(), "admin_emails", "one@example.test,two@example.test")
    admins = []
    for name in ("one", "two"):
        session = (await client.post("/api/auth/test-session", json={"email": f"{name}@example.test", "role": "admin"})).json()
        admins.append({"Authorization": f"Bearer {session['token']}"})
        client.cookies.clear()
    base = "/api/admin/credits/adjustments"
    small = {"org_id": str(org), "delta": 40, "reason": "Goodwill for an outage", "reference": f"case-{uuid4()}"}
    assert (await client.post(base, json=small, headers=headers)).status_code == 403
    first = (await client.post(base, json=small, headers=admins[0])).json()
    again = (await client.post(base, json=small, headers=admins[0])).json()
    assert first["status"] == again["status"] == "applied" and again["duplicate"] and first["id"] == again["id"]
    assert (await client.post(base, json={**small, "delta": 41}, headers=admins[0])).status_code == 409
    large = {**small, "delta": -500, "reference": f"case-{uuid4()}"}
    pending = (await client.post(base, json=large, headers=admins[0])).json()
    assert pending["status"] == "pending"
    decide = f"{base}/{pending['id']}/approve"
    assert (await client.post(decide, headers=admins[0])).status_code == 403
    assert (await client.post(decide, headers=admins[1])).json() == {"status": "applied"}
    assert (await client.post(decide, headers=admins[1])).status_code == 404
    async with get_admin_session() as db:
        row = await db.get(Organization, org)
        assert (row.credit_balance, row.credit_debt) == (0, 457)
        assert await db.scalar(select(func.count()).select_from(CreditLedgerEntry).where(
            CreditLedgerEntry.org_id == org, CreditLedgerEntry.entry_type == "admin_adjustment")) == 2
        assert await db.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.org_id == org, AuditLog.action.like("admin.credits.%"))) == 4
        event = BillingWebhookEvent(webhook_id=uuid4().hex, event_type="refund.created", payload_hash="x", status="pending_reconciliation")
        db.add(event)
    close = {"webhook_id": event.webhook_id, "reason": "Refund failed at the provider"}
    assert (await client.post("/api/admin/billing/close-event", json=close, headers=admins[0])).json() == {"closed": True}
    assert (await client.post("/api/admin/billing/close-event", json=close, headers=admins[0])).status_code == 404


async def test_a_new_workspace_reconciles_with_its_ledger(workspaces):
    client, [(shortcut, *_), _] = workspaces
    session = (await client.post("/api/auth/test-session", json={"email": f"{uuid4().hex}@example.test"})).json()
    async with get_admin_session() as db:
        gaps = {scope for scope, _ in await db.execute(text(health.CHECKS["ledger_mismatch"]))}
        assert str(shortcut) in gaps  # The fixture sets a balance without a ledger row, and the check sees it.
        assert session["org_id"] not in gaps


async def commercial(monkeypatch, **changes):
    policy = get_settings().model_copy(update={"app_env": "production", "inference_micros_per_credit": 400_000,
                                               "max_run_cost_usd": 50.0, "max_workspace_cost_usd": 50.0,
                                               "max_experiment_budget_usd": 1000.0, **changes})
    monkeypatch.setattr(spending, "get_settings", lambda: policy)


async def funded_run(org, project, env, seats=1):
    async with get_admin_session() as db:
        run = Run(org_id=org, project_id=project, environment_id=env, status="running", agent_count=seats,
                  credits_reserved=seats, inference_ceiling_micros=MASTER + VERIFICATION + seats * MIN_DECISIONS * COMPLEX)
        db.add(run)
        await db.flush()
        return run.id


SMALL = estimate_from_token_limits("claude-opus-5-5", 1000, 100)


def attempt(org, run):
    return spending.reserve_attempt(org_id=str(org), run_id=str(run), model="claude-opus-5-5", bucket="discovery",
                                    estimate=SMALL, run_budget_override=None)


async def test_an_overrun_pauses_its_own_workspace_until_it_spreads(workspaces, monkeypatch):
    _, [(org, project, env, _), (peer, peer_project, peer_env, _)] = workspaces
    await commercial(monkeypatch)
    run, other = await funded_run(org, project, env), await funded_run(peer, peer_project, peer_env)

    async def overrun(owner, job):
        async with get_admin_session() as db:
            db.add(LLMSpendAttempt(org_id=owner, run_id=job, model="m", bucket="discovery", tariff=TARIFF_VERSION,
                                   status="overrun", reserved_micros=1, max_input_tokens=1, max_output_tokens=1))
    await overrun(org, run)
    with pytest.raises(spending.BudgetExceededError, match="Reconciliation"):
        await attempt(org, run)
    await attempt(peer, other)
    strays = [uuid4(), uuid4()]
    for stray in strays:
        await overrun(stray, uuid4())
    with pytest.raises(spending.BudgetExceededError, match="platform-wide"):
        await attempt(peer, other)
    async with get_admin_session() as db:
        await db.execute(text("DELETE FROM llm_spend_attempts WHERE org_id = ANY(:o)"), {"o": [org, *strays]})


async def test_paid_credits_raise_the_workspace_cap(workspaces, monkeypatch):
    _, [(org, project, env, _), _] = workspaces
    await commercial(monkeypatch, max_workspace_cost_usd=0.000001)
    run = await funded_run(org, project, env)
    async with get_admin_session() as db:
        (await db.get(Organization, org)).credit_balance = 1000
        assert await spending.workspace_cap(db, org, 1, 400_000) == 1000 * (400_000 + MASTER + VERIFICATION)
    await attempt(org, run)
    async with get_admin_session() as db:
        (await db.get(Organization, org)).credit_balance = 0
    with pytest.raises(spending.BudgetExceededError, match="workspace"):
        await attempt(org, run)


async def test_totals_match_the_ledger_and_checks_do_not_scan_history(workspaces, monkeypatch):
    _, [(org, project, env, _), _] = workspaces
    await commercial(monkeypatch, max_experiment_budget_usd=1_000_000.0, max_workspace_cost_usd=1_000_000.0)
    run = await funded_run(org, project, env)
    async with get_admin_session() as db:
        await db.execute(text("""INSERT INTO llm_spend_ledger(id, org_id, run_id, provider, model, bucket, input_tokens,
            cache_write_tokens, cache_read_tokens, output_tokens, cost_usd, latency_ms, is_cached_replay, created_at)
            SELECT gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'history', 'm', 'inference', 1, 0, 0, 1, 0, 1, false,
                   CURRENT_TIMESTAMP - (n % 60) * interval '1 day' FROM generate_series(1, :rows) n"""), {"rows": 20_000})
    try:
        durations = []
        for _ in range(30):
            started = time.perf_counter()
            await attempt(org, run)
            durations.append(time.perf_counter() - started)
        assert sorted(durations)[27] < .1  # Generous for a loaded CI host. The plan below is the real guard.
        async with get_admin_session() as db:
            await db.execute(text("SET LOCAL enable_seqscan = off"))
            plan = "\n".join((await db.scalars(text("EXPLAIN SELECT sum(micros) FROM llm_spend_totals WHERE (scope, key) IN "
                                                    "(('settled_all', :k), ('open_all', :k))"), {"k": org})).all())
        assert "llm_spend_totals_pkey" in plan
    finally:
        async with get_admin_session() as db:
            await db.execute(text("DELETE FROM llm_spend_ledger WHERE provider = 'history'"))
            await db.execute(text("DELETE FROM llm_spend_attempts WHERE run_id = :r"), {"r": run})


async def test_random_spend_activity_keeps_totals_equal_to_their_source(workspaces):
    _, [(org, *_), _] = workspaces
    rng, runs = random.Random(7), [uuid4() for _ in range(4)]  # noqa: S311 - reproducible test data
    async with get_admin_session() as db:
        for _ in range(120):
            row = LLMSpendAttempt(org_id=org, run_id=rng.choice(runs), model="m", bucket="inference", tariff="t",
                                  status="reserved", reserved_micros=rng.randint(1, 9999), max_input_tokens=1, max_output_tokens=1)
            db.add(row)
            await db.flush()
            row.status = rng.choice(["reserved", "ambiguous", "released", "settled"])
            if row.status == "settled":
                db.add(LLMSpendLedger(id=row.id, org_id=org, run_id=row.run_id, provider="p", model="m", bucket="inference",
                                      cost_usd=Decimal(rng.randint(1, 9999)) / 1_000_000,
                                      created_at=NOW - timedelta(days=rng.randint(0, 70))))
            await db.flush()
        for scope, source in {
            "settled_org": "SELECT sum(cost_usd) * 1000000 FROM llm_spend_ledger WHERE org_id = :o",
            "open_org": "SELECT sum(reserved_micros) FROM llm_spend_attempts WHERE org_id = :o AND status IN ('reserved','ambiguous')",
        }.items():
            total = await db.scalar(text("SELECT sum(micros) FROM llm_spend_totals WHERE scope = :s AND key = :o"), {"s": scope, "o": org})
            assert total == await db.scalar(text(source), {"o": org}) > 0
        await db.execute(text("DELETE FROM llm_spend_attempts WHERE org_id = :o"), {"o": org})
        await db.execute(text("DELETE FROM llm_spend_ledger WHERE org_id = :o"), {"o": org})
        assert await db.scalar(text("SELECT coalesce(sum(abs(micros)), 0) FROM llm_spend_totals WHERE key = ANY(:k)"),
                               {"k": [org, *runs]}) == 0


async def test_concurrent_reservations_from_many_workspaces_never_pass_the_global_cap(workspaces, monkeypatch):
    _, [(org, project, env, _), (peer, peer_project, peer_env, _)] = workspaces
    jobs = [(org, await funded_run(org, project, env)) for _ in range(25)]
    jobs += [(peer, await funded_run(peer, peer_project, peer_env)) for _ in range(25)]
    async with get_admin_session() as db:
        used = (await spending._exposure(db, org, jobs[0][1])).global_micros
    room = 17
    await commercial(monkeypatch, max_experiment_budget_usd=(used + room * SMALL.micros) / 1_000_000)
    async with get_admin_session() as db:
        used = (await spending._exposure(db, org, jobs[0][1])).global_micros
    await commercial(monkeypatch, max_experiment_budget_usd=(used + room * SMALL.micros) / 1_000_000)
    results = await asyncio.gather(*(attempt(*job) for job in jobs), return_exceptions=True)
    accepted = [r for r in results if not isinstance(r, BaseException)]
    assert len(accepted) == room and all(isinstance(r, spending.BudgetExceededError) for r in results if isinstance(r, BaseException))
    async with get_admin_session() as db:
        await db.execute(text("DELETE FROM llm_spend_attempts WHERE run_id = ANY(:r)"), {"r": [job for _, job in jobs]})


async def test_a_finished_run_includes_ten_questions_answered_by_the_worker(workspaces, monkeypatch):
    from backend.app.agent.runtime import InterviewReply
    from backend.app.db.models import AgentSession, AgentStep, DurableJob
    client, [(org, project, env, headers), (_, _, _, stranger)] = workspaces
    run = await funded_run(org, project, env)
    async with get_admin_session() as db:
        persona = Persona(org_id=org, run_id=run, name="P", segment_id="s", narrative_json={}, behavioral_profile_json={}, mission_json={})
        db.add(persona)
        await db.flush()
        session = AgentSession(org_id=org, run_id=run, persona_id=persona.id, status="completed")
        db.add(session)
        await db.flush()
        db.add(AgentStep(org_id=org, run_id=run, session_id=session.id, step_index=3, state_signature="s", url="https://x.test/",
                         action_type="click", action_payload_json={}, locator_bundle_json={}, policy_decision_json={}))
    url = f"/api/runs/{run}/agents/{session.id}/interview"
    ask = {"question": "Why did you stop?"}
    assert (await client.post(url, json=ask, headers=headers)).status_code == 409
    async with get_admin_session() as db:
        (await db.get(Run, run)).status = "completed"
    assert (await client.post(url, json=ask, headers=stranger)).status_code == 404
    monkeypatch.setattr(interviews, "LLMGateway", lambda: SimpleNamespace(is_live_configured=True))
    monkeypatch.setattr(interviews, "interview_persona", lambda **_: _reply(InterviewReply(answer="I stopped.", cited_step_indices=[3, 99])))
    results = await asyncio.gather(*(client.post(url, json=ask, headers=headers) for _ in range(12)))
    assert sorted(r.status_code for r in results) == [202] * 10 + [402] * 2
    # The finished run's wallet funds the questions and nothing else.
    await commercial(monkeypatch)
    ask_model = {"org_id": str(org), "run_id": str(run), "model": "claude-haiku-5-5", "run_budget_override": None}
    await spending.reserve_attempt(bucket="interview", estimate=estimate_from_token_limits("claude-haiku-5-5", 1000, 100), **ask_model)
    with pytest.raises(spending.BudgetExceededError):
        await spending.reserve_attempt(bucket="inference", estimate=estimate_from_token_limits("claude-haiku-5-5", 1000, 100), **ask_model)
    async with get_admin_session() as db:
        jobs = (await db.scalars(select(DurableJob).where(DurableJob.org_id == org, DurableJob.job_type == interviews.JOB))).all()
    await interviews.answer(jobs[0])

    async def refuse(**_):
        raise RuntimeError("synthetic outage")
    monkeypatch.setattr(interviews, "interview_persona", refuse)
    await interviews.answer(jobs[1])
    body = (await client.get(url, headers=headers)).json()
    states = [message["status"] for message in body["messages"]]
    assert (states.count("answered"), states.count("failed"), body["remaining"]) == (1, 1, 1)
    assert next(m for m in body["messages"] if m["status"] == "answered")["answer"]["cited_step_indices"] == [3]
    async with get_admin_session() as db:
        for job in jobs:
            await db.delete(await db.get(DurableJob, job.id))


async def _reply(value):
    return value


async def test_unlinked_failed_checkout_is_not_left_for_an_operator(workspaces, monkeypatch):
    _, [(org, *_), _] = workspaces
    shop = Shop(org, monkeypatch)
    data = {"id": "pay_" + uuid4().hex, "company_id": shop.company, "plan_id": shop.builder}
    assert await shop.deliver(data, "payment.failed") == "ignored_unpaid_checkout"
    with pytest.raises(ValueError):
        async with get_admin_session() as db:
            await reconcile_whop_payment_receipt(db, receipt={**shop.receipt(), "substatus": "pending"})
