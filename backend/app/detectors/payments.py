"""Compare advertised prices on any site, and exercise a checkout only on a controlled sandbox.

Price comparison only reads pages, so it needs no permission. Card entry needs a sandbox that the owner attested, and the
owner's own words for a paid and a declined result. Without them the report says that active payment checks did not run.
"""

from __future__ import annotations

import contextlib
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse, urlsplit

from playwright.async_api import Error as BrowserError

from backend.app.agent.completion import normalize_visible_text
from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.network import usable_document
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.config import get_settings
from backend.app.security.http_client import http_origin
from backend.app.security.policy_gate import EnvironmentMode
from backend.app.security.ssrf import is_proving_ground_allowed

MAX_PAGES = 12
MAX_LINKED = 6

# A price belongs to the closest heading, provided that no other heading competes for it.
PLANS_JS = r"""() => {
  const amount = /(?:(US\$|A\$|C\$|[$€£¥₹]|\b(?:USD|EUR|GBP|INR|JPY|AUD|CAD|CHF|SEK|NOK|DKK|PLN|BRL)\b)\s*(\d[\d.,\u00a0 ]*\d|\d))|(?:(\d[\d.,\u00a0 ]*\d|\d)\s*([€£¥₹]|\b(?:USD|EUR|GBP|INR|JPY|AUD|CAD|CHF|SEK|NOK|DKK|PLN|BRL)\b|kr\b|zł))/;
  const every = new RegExp(amount.source, 'g');
  const clean = el => (el.innerText || '').replace(/\s+/g, ' ').trim();
  const shown = el => el.getClientRects().length && el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
  const crossed = el => { for (let up = el; up; up = up.parentElement) if (/line-through/.test(getComputedStyle(up).textDecorationLine)) return true; return false; };
  const rows = [], heads = 'h1,h2,h3,h4,h5,h6,[role=heading],[itemprop=name]';
  for (const el of [...document.querySelectorAll('body *')].slice(0, 6000)) {
    if (rows.length >= 60) break;
    if (!['SCRIPT', 'STYLE', 'OPTION'].includes(el.tagName) && shown(el) && !crossed(el)) {
      const own = clean(el), all = own.match(every) || [];
      if (all.length !== 1 || own.length > 120 || [...el.children].some(child => amount.test(clean(child)) && !crossed(child))) continue;
      let box = el, names = [];
      while (box.parentElement && !names.length) { box = box.parentElement; names = [...box.querySelectorAll(heads)].filter(h => shown(h) && !h.contains(el) && !amount.test(clean(h))); }
      const others = new Set((clean(box).match(every) || []).map(x => x.replace(/\s/g, '')));
      if (names.length !== 1 || box === document.body || box.tagName === 'MAIN' && others.size > 1) continue;
      const near = clean(el.parentElement).slice(0, 160), hit = all[0].match(amount);
      rows.push({plan: clean(names[0]).slice(0, 80), currency: hit[1] || hit[4], amount: hit[2] || hit[3], competing: others.size, context: own.length > hit[0].length + 2 ? own : near,
        text: hit[0].trim()});
    }
  }
  return rows;
}"""
# What a link promises, and what the page behind it asks for when that page shows a single amount.
LINKED_JS = r"""() => {
  const amount = /(?:(US\$|A\$|C\$|[$€£¥₹]|\b(?:USD|EUR|GBP|INR|JPY|AUD|CAD|CHF|SEK|NOK|DKK|PLN|BRL)\b)\s*(\d[\d.,\u00a0 ]*\d|\d))|(?:(\d[\d.,\u00a0 ]*\d|\d)\s*([€£¥₹]|\b(?:USD|EUR|GBP|INR|JPY|AUD|CAD|CHF|SEK|NOK|DKK|PLN|BRL)\b|kr\b|zł))/;
  const every = new RegExp(amount.source, 'g');
  const clean = el => (el.innerText || '').replace(/\s+/g, ' ').trim();
  const links = [...document.querySelectorAll('a[href]')].filter(el => el.getClientRects().length).map(el => ({text: clean(el), url: el.href.split('#')[0]}))
    .filter(row => row.text.length <= 80 && (row.text.match(every) || []).length === 1 && !/\b(from|starting|save|off|up to|as low as)\b/i.test(row.text)).slice(0, 20)
    .map(row => { const hit = row.text.match(amount); return {...row, currency: hit[1] || hit[4], amount: hit[2] || hit[3], context: row.text}; });
  const lines = clean(document.body).length ? document.body.innerText.split('\n').map(line => line.replace(/\s+/g, ' ').trim()).filter(line => amount.test(line)) : [];
  const due = lines.find(line => line.length <= 80 && /\b(total|due|pay|charge[ds]?)\b/i.test(line) && (line.match(every) || []).length === 1);
  const same = new Set(lines.flatMap(line => line.match(every)).map(text => text.replace(/\s/g, '')));
  const hit = due && same.size === 1 ? due.match(amount) : null;
  return {links, due: hit ? {currency: hit[1] || hit[4], amount: hit[2] || hit[3], context: lines.join(' ')} : null};
}"""
_PERIODS = (("year", r"/\s*y(?:ea)?r\b|\b(?:per|a|each) year\b|\byearly\b|\bannual(?:ly)?\b|\bp\.a\.|/\s*an\b|/\s*jahr\b|/\s*año\b"),
            ("month", r"/\s*mo(?:nth)?\b|\b(?:per|a|each) month\b|\bmonthly\b|/\s*mois\b|/\s*monat\b|/\s*mes\b"),
            ("week", r"/\s*w(?:ee)?k\b|\b(?:per|a|each) week\b|\bweekly\b"))


@dataclass(frozen=True)
class SandboxCheckout:
    """What the owner says a buyer sees. We never guess it from words on the page."""

    paid_text: str
    declined_text: str | None = None


def amount_value(text: str) -> float | None:
    """Read 1,299.00 and 1.299,00 as the same number."""
    digits = re.sub(r"[\s\u00a0]", "", text)
    last = max(digits.rfind("."), digits.rfind(","))
    if last >= 0 and len(digits) - last - 1 in {1, 2}:
        whole, part = re.sub(r"[.,]", "", digits[:last]), digits[last + 1:]
        digits = f"{whole}.{part}"
    else:
        digits = re.sub(r"[.,]", "", digits)
    try:
        return round(float(digits), 2)
    except ValueError:
        return None


def billing_period(context: str) -> str:
    found = [name for name, pattern in _PERIODS if re.search(pattern, context, re.IGNORECASE)]
    return found[0] if len(found) == 1 else "mixed" if found else "unstated"


def price_conflicts(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A plan conflicts with itself when two pages state one clear, different amount for the same currency and period."""
    seen: dict[tuple[str, str, str], dict[str, set[float]]] = defaultdict(lambda: defaultdict(set))
    names: dict[tuple[str, str, str], str] = {}
    for page in pages:
        for row in page["plans"]:
            value, period = amount_value(row["amount"]), billing_period(row["context"])
            plan = normalize_visible_text(row["plan"])
            if value is None or period == "mixed" or not plan:
                continue
            identity = (plan, row["currency"].strip(), period)
            names.setdefault(identity, row["plan"])
            seen[identity][page["url"]].add(value)
    conflicts = []
    for identity, by_page in seen.items():
        # Two amounts for one plan on one page is a choice of sizes or terms, not a contradiction.
        clear = {url: next(iter(values)) for url, values in by_page.items() if len(values) == 1}
        if len(clear) >= 2 and len(set(clear.values())) > 1:
            conflicts.append({"plan": names[identity], "currency": identity[1], "period": identity[2], "prices": [
                {"url": url, "amount": value} for url, value in sorted(clear.items())]})
    return conflicts


def linked_conflicts(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A link names a price, and the page it opens asks for another one. The link itself ties the two together."""
    due = {page["url"].split("#")[0]: page["due"] for page in pages if page.get("due")}
    conflicts, seen = [], set()
    for page in pages:
        for link in page.get("links", []):
            asked = due.get(link["url"])
            if not asked or link["url"] == page["url"].split("#")[0] or link["currency"].strip() != asked["currency"].strip():
                continue
            promised, charged = amount_value(link["amount"]), amount_value(asked["amount"])
            periods = {billing_period(link["context"]), billing_period(asked["context"])}
            key = (link["text"], link["url"])
            if promised is None or charged is None or promised == charged or key in seen or len(periods - {"unstated"}) > 1 or "mixed" in periods:
                continue
            seen.add(key)
            conflicts.append({"plan": link["text"], "link": link["text"], "currency": link["currency"].strip(), "period": next(iter(periods - {"unstated"}), "unstated"),
                              "prices": [{"url": page["url"], "amount": promised}, {"url": link["url"], "amount": charged}]})
    return conflicts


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


async def compare_prices(*, run_id: str, hosts: set[str], urls: list[str]) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Read every price that belongs to a named plan and report the plans that disagree with themselves."""
    pages: list[dict[str, Any]] = []
    unread: list[str] = []
    spec = BrowserSessionSpec(run_id=run_id, session_id=f"det_price_{run_id[:6]}", allowed_primary_hosts=hosts, read_only=True, record_har=False, record_video=False)
    async with get_browser_pool().open_session(spec) as session:
        queue, linked = list(dict.fromkeys(urls))[:MAX_PAGES], 0
        for url in queue:  # Grows while pages name links that carry a price.
            try:
                response = await session.page.goto(url, wait_until="domcontentloaded", timeout=15_000)
                with contextlib.suppress(BrowserError):
                    await session.page.wait_for_load_state("networkidle", timeout=1500)
                if usable_document(response, session.page.url, url):
                    pages.append({"url": url, "plans": await session.page.evaluate(PLANS_JS), **await session.page.evaluate(LINKED_JS)})
                    for link in pages[-1]["links"]:
                        # Discovery keeps one address per page, so the exact page that a buyer lands on may be missing.
                        if linked < MAX_LINKED and link["url"] not in queue and urlsplit(link["url"]).netloc.lower() in hosts:
                            queue.append(link["url"])
                            linked += 1
                    continue
            except BrowserError:
                pass
            unread.append(url)
    conflicts = price_conflicts(pages) + linked_conflicts(pages)
    findings = []
    for conflict in conflicts:
        stated = " and ".join(f"{conflict['currency']}{row['amount']:g} on {urlsplit(row['url']).path or '/'}" for row in conflict["prices"][:3])
        period = "" if conflict["period"] == "unstated" else f" per {conflict['period']}"
        findings.append(CandidateFinding(
            category="payments", engine="payments", title=f"\"{conflict['plan']}\" " + (
                "opens a page that asks for a different price" if conflict.get("link") else "has different prices on different pages"),
            summary=f"The price is {stated}{period}.", provenance="measured", severity_hint="high", confidence=0.85, url=conflict["prices"][-1]["url"],
            step_index=None, persona_id="detector:payments:prices", persona_name="Price Consistency", device_name="desktop_1440", modality="pointer",
            evidence_detail={"root_cause": "price_conflict", **conflict}))
    return findings, {"pages_read": len(pages), "plans_read": len({normalize_visible_text(row["plan"]) for page in pages for row in page["plans"]}),
                      "pages_unread": unread, "conflicts": conflicts}


async def run_payments_engine(
    *,
    run_id: str,
    entry_url: str,
    discovered_states: list[dict[str, Any]],
    fingerprint: dict[str, Any],
    mode: EnvironmentMode,
    checkout: SandboxCheckout | None = None,
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Compare prices everywhere. Enter a test card only on a controlled sandbox that the owner described."""
    origin = http_origin(entry_url)
    controlled = (mode == "sandbox" and get_settings().app_env == "test" and is_proving_ground_allowed(origin[1], origin[2])
                  and not fingerprint.get("live_payment_detected"))
    host = urlparse(entry_url).netloc.lower()
    urls = [str(state["url"]) for state in discovered_states if http_origin(str(state["url"])) == origin]
    findings, prices = await compare_prices(run_id=run_id, hosts={host}, urls=urls)
    meta: dict[str, Any] = {
        "prices": prices, "sandbox_verified": controlled, "active_workload_allowed": controlled and checkout is not None,
        "live_payment_detected": bool(fingerprint.get("live_payment_detected")), "card_entry_executed": False, "cancellation_steps": 0,
        "active_checks": "ready" if controlled and checkout else "not_authorized",
    }
    if not controlled or checkout is None:
        return findings, meta

    def report(title: str, summary: str, cause: str, shot: bytes, url: str, **detail: Any) -> None:
        findings.append(CandidateFinding(
            category="payments", engine="payments", title=title, summary=summary, provenance="measured", severity_hint="high", confidence=0.95, url=url,
            step_index=None, persona_id="detector:payments", persona_name="Payments and Billing", device_name="desktop_1440", modality="pointer",
            screenshot_png=shot, evidence_detail={"root_cause": cause, **detail}))

    spec = BrowserSessionSpec(run_id=run_id, read_only=False, session_id=f"det_pay_{run_id[:6]}", allowed_primary_hosts={host}, record_har=False, record_video=False)
    card = "input[autocomplete*='cc-number' i], input[name*='card' i]"

    async def pay(page, url: str, number: str) -> bool:
        """Submit the form that holds the card field, after checking the page again for a live key."""
        response = await page.goto(url, wait_until="domcontentloaded", timeout=15_000)
        html = await page.content()
        if re.search(r"pk_live_[0-9A-Za-z]+", html):
            meta["live_payment_detected"] = True
            return False
        if not usable_document(response, page.url, url) or not re.search(r"pk_test_[0-9A-Za-z]+", html) or http_origin(page.url) != origin:
            return False
        field = page.locator(card).first
        if await field.count() == 0:
            return False
        meta["card_entry_executed"] = True
        await field.fill(number)
        submit = page.locator("form").filter(has=page.locator(card)).locator("button[type=submit], button:not([type]), input[type=submit]").first
        if await submit.count() == 0:
            return False
        await submit.click()
        await page.wait_for_timeout(900)
        return True

    async with get_browser_pool().open_session(spec) as session:
        page = session.page
        for url in urls[:MAX_PAGES]:
            with contextlib.suppress(BrowserError):
                before = None
                if await pay(page, url, "4000000000000002"):
                    before = normalize_visible_text(await page.inner_text("body"))
                    told = any(text.strip() for text in await page.locator("[role=alert]").all_inner_texts())
                    if checkout.declined_text:
                        told = normalize_visible_text(checkout.declined_text) in before
                    if not told:
                        report("A declined card gives the buyer no message", "The test card was declined, and the page announced nothing.",
                               "silent_decline", await page.screenshot(type="png"), url)
                if before is not None and await pay(page, url, "4242424242424242"):
                    if normalize_visible_text(checkout.paid_text) not in normalize_visible_text(await page.inner_text("body")):
                        report("A successful payment does not unlock what was bought",
                               f"The sandbox payment succeeded, and the page does not show \"{checkout.paid_text}\".",
                               "entitlement_not_granted", await page.screenshot(type="png"), page.url, expected_text=checkout.paid_text)
            if meta["card_entry_executed"]:
                break

        for url in [value for value in urls if "cancel" in urlsplit(value).path.lower()][:1]:
            with contextlib.suppress(BrowserError):
                await page.goto(url, wait_until="domcontentloaded", timeout=15_000)
                steps = 0
                while steps < 10:
                    following = page.locator("a:has-text('Cancel'), a:has-text('Continue'), button:has-text('Cancel')").first
                    if await following.count() == 0:
                        break
                    steps += 1
                    await following.click()
                    await page.wait_for_timeout(200)
                meta["cancellation_steps"] = steps
                if steps >= 4:
                    report(f"Cancelling takes {steps} steps", f"The cancellation flow asked for {steps} confirmations in a row.", "cancellation_friction",
                           await page.screenshot(type="png"), url, cancellation_steps=steps)
    return findings, meta
