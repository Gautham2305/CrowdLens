"""Engine 7: Sandbox Billing, Checkout, Payments & Cancellation-Friction Engine."""

from __future__ import annotations

import contextlib
import re
from typing import Any
from urllib.parse import urlparse

from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.network import usable_document
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.config import get_settings
from backend.app.security.http_client import http_origin
from backend.app.security.policy_gate import EnvironmentMode
from backend.app.security.ssrf import is_proving_ground_allowed

PRICE_REGEX = re.compile(r"\$\s*(\d+(?:\.\d{2})?)")


def passive_offer_checks(states):
    """Compare prices explicitly attached to the same SKU and currency on observed documents."""
    observations = {}
    for state in states:
        for offer in state.get("offers", []):
            identity = (offer["sku"], offer["currency"])
            observations.setdefault(identity, set()).add((state["url"], offer["price"]))
    return [{"sku": sku, "currency": currency, "observations": sorted(values),
             "different_amounts": len({float(price) for _, price in values}) > 1}
            for (sku, currency), values in observations.items()]


async def run_payments_engine(
    *,
    run_id: str,
    entry_url: str,
    discovered_states: list[dict[str, Any]],
    fingerprint: dict[str, Any],
    mode: EnvironmentMode,
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Test checkout price consistency, decline handling, post-pay entitlement & cancellation friction.

    HARD GUARD: Strictly refuses card input if live payment mode is detected OR mode != 'sandbox'.
    """
    parsed = urlparse(entry_url)
    origin = http_origin(entry_url)
    controlled_fixture = (
        mode == "sandbox" and get_settings().app_env == "test"
        and is_proving_ground_allowed(origin[1], origin[2])
        and not fingerprint.get("live_payment_detected")
    )
    primary_host = (
        f"{parsed.hostname}:{parsed.port}" if parsed.port else (parsed.hostname or "")
    ).lower()
    pool = get_browser_pool()
    findings: list[CandidateFinding] = []
    meta: dict[str, Any] = {
        "sandbox_verified": controlled_fixture,
        "active_workload_allowed": controlled_fixture,
        "live_payment_detected": bool(fingerprint.get("live_payment_detected")),
        "card_entry_executed": False,
        "displayed_prices": [],
        "checkout_prices": [],
        "cancellation_steps": 0,
    }

    pricing_urls = [s["url"] for s in discovered_states if "pricing" in s["url"].lower()]
    checkout_urls = [s["url"] for s in discovered_states if "checkout" in s["url"].lower() or "copay" in s["url"].lower() or "pay" in s["url"].lower()]
    cancel_urls = [s["url"] for s in discovered_states if "cancel" in s["url"].lower()]

    spec = BrowserSessionSpec(
        run_id=run_id,
        read_only=not controlled_fixture,
        session_id=f"det_pay_{run_id[:6]}",
        allowed_primary_hosts={primary_host, (parsed.hostname or "").lower()},
        record_har=False,
        record_video=False,
    )

    async with pool.open_session(spec) as sess:
        page = sess.page

        # 1. Read-only price extraction from pricing pages
        for purl in pricing_urls[:3]:
            with contextlib.suppress(Exception):
                response = await page.goto(purl, wait_until="domcontentloaded", timeout=15000)
                if usable_document(response, page.url, purl):
                    txt = await page.inner_text("body")
                    meta["displayed_prices"].extend(PRICE_REGEX.findall(txt))

        # 2. Check checkout pages (read-only first + live key detection on the actual page!)
        for curl in checkout_urls[:3]:
            try:
                response = await page.goto(curl, wait_until="domcontentloaded", timeout=15000)
            except Exception:
                continue
            if not usable_document(response, page.url, curl):
                continue
            html = await page.content()
            live_key_on_page = bool(re.search(r"pk_live_[0-9A-Za-z]+", html))
            test_key_on_page = bool(re.search(r"pk_test_[0-9A-Za-z]+", html))

            txt = await page.inner_text("body")
            checkout_prices = PRICE_REGEX.findall(txt)
            meta["checkout_prices"].extend(checkout_prices)
            if live_key_on_page or fingerprint.get("live_payment_detected") or not controlled_fixture:
                meta["live_payment_detected"] = meta["live_payment_detected"] or live_key_on_page
                # Hard stop: NEVER enter card numbers into live or un-attested checkouts!
                continue

            if not test_key_on_page or http_origin(page.url) != origin:
                continue

            # Price consistency check
            if meta["displayed_prices"] and checkout_prices:
                if meta["displayed_prices"][0] != checkout_prices[0]:
                    shot = await page.screenshot(type="png")
                    findings.append(
                        CandidateFinding(
                            category="payments",
                            engine="payments",
                            title=f"Price mismatch: displayed ${meta['displayed_prices'][0]} vs checkout ${checkout_prices[0]}",
                            summary=(
                                f"Pricing page advertised ${meta['displayed_prices'][0]}, whereas checkout page "
                                f"{curl} charges ${checkout_prices[0]}."
                            ),
                            provenance="measured",
                            severity_hint="critical",
                            confidence=0.99,
                            url=curl,
                            step_index=None,
                            persona_id="detector:payments",
                            persona_name="Payments & Billing Engine",
                            device_name="desktop_1440",
                            modality="pointer",
                            screenshot_png=shot,
                            evidence_detail={"pricing": meta["displayed_prices"], "checkout": checkout_prices},
                        )
                    )

            # Test official Stripe/sandbox decline card (4000000000000002)
            card_input = page.locator("input[name*='card' i], input[autocomplete*='cc-number' i]").first
            if await card_input.count() > 0:
                meta["card_entry_executed"] = True
                await card_input.fill("4000000000000002")
                submit_btn = page.locator("button[type='submit'], button:has-text('Pay')").first
                if await submit_btn.count() > 0:
                    await submit_btn.click()
                    await page.wait_for_timeout(600)
                alert_txt = ""
                alert_loc = page.locator("[role='alert'], #pay-result").first
                if await alert_loc.count() > 0:
                    alert_txt = (await alert_loc.inner_text()).strip()
                if not alert_txt:
                    shot = await page.screenshot(type="png")
                    findings.append(
                        CandidateFinding(
                            category="payments",
                            engine="payments",
                            title="Declined test card fails silently without user-facing error recovery",
                            summary=f"Submitting official test decline card on {curl} rendered no visible alert/error guidance.",
                            provenance="measured",
                            severity_hint="high",
                            confidence=0.95,
                            url=curl,
                            step_index=None,
                            persona_id="detector:payments",
                            persona_name="Payments & Billing Engine",
                            device_name="desktop_1440",
                            modality="pointer",
                            screenshot_png=shot,
                        )
                    )

                # Test official sandbox success card (4242...) + entitlement check
                await page.goto(curl, wait_until="domcontentloaded", timeout=15000)
                card_input2 = page.locator("input[name*='card' i], input[autocomplete*='cc-number' i]").first
                if await card_input2.count() > 0:
                    await card_input2.fill("4242424242424242")
                    sub2 = page.locator("button[type='submit'], button:has-text('Pay')").first
                    if await sub2.count() > 0:
                        await sub2.click()
                        await page.wait_for_timeout(700)
                        body_after = (await page.inner_text("body")).lower()
                        if "entitlement not updated" in body_after or ("free tier" in body_after and "billing" in page.url.lower()):
                            shot = await page.screenshot(type="png")
                            findings.append(
                                CandidateFinding(
                                    category="payments",
                                    engine="payments",
                                    title="Paid subscription entitlement failed to activate after successful sandbox payment",
                                    summary=f"Post-checkout page {page.url} still displayed Free Tier / un-updated entitlement.",
                                    provenance="measured",
                                    severity_hint="critical",
                                    confidence=0.97,
                                    url=page.url,
                                    step_index=None,
                                    persona_id="detector:payments",
                                    persona_name="Payments & Billing Engine",
                                    device_name="desktop_1440",
                                    modality="pointer",
                                    screenshot_png=shot,
                                )
                            )

        # 3. Cancellation-friction measurement (clicks to cancel vs subscribe)
        for cancel_url in (cancel_urls[:1] if controlled_fixture else []):
            with contextlib.suppress(Exception):
                if http_origin(cancel_url) != origin:
                    continue
                await page.goto(cancel_url, wait_until="domcontentloaded", timeout=15000)
                steps = 0
                for _ in range(10):
                    cont = page.locator("a:has-text('Cancel'), a:has-text('Continue'), button:has-text('Cancel')").first
                    if await cont.count() == 0:
                        break
                    steps += 1
                    await cont.click()
                    await page.wait_for_timeout(200)
                meta["cancellation_steps"] = steps
                if steps >= 4:
                    shot = await page.screenshot(type="png")
                    findings.append(
                        CandidateFinding(
                            category="payments",
                            engine="payments",
                            title=f"Excessive cancellation friction ({steps} steps required vs 1 to subscribe)",
                            summary=f"Cancellation flow at {cancel_url} forced {steps} sequential confirmation steps.",
                            provenance="measured",
                            severity_hint="medium",
                            confidence=0.96,
                            url=cancel_url,
                            step_index=None,
                            persona_id="detector:payments",
                            persona_name="Payments & Billing Engine",
                            device_name="desktop_1440",
                            modality="pointer",
                            screenshot_png=shot,
                            evidence_detail={"cancellation_steps": steps},
                        )
                    )

    return findings, meta
