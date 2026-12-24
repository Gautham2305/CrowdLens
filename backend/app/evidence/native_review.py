"""Independent non-media check for exact, accessible button-name claims.

The detector uses axe in the page. The reviewer reads Chromium's native accessibility
tree via the DevTools protocol in another context. No page-supplied verdict is used.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections import Counter
from typing import Any

from playwright.async_api import Error as BrowserError

from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.browser.resources import BrowserCapacityError
from backend.app.security.ssrf import destination_in_scope

KIND = "native_ax_review_v2"
OUTCOMES = ("independently_verified", "contradicted", "unconfirmed", "policy_blocked",
            "unsupported", "verification_budget_exhausted")
MAX_CONTEXTS = 4
# No dynamic frames, shadow selectors, user-authored selector dialects or script execution.
SIMPLE = re.compile(r"[a-zA-Z0-9_#. >:+()\-]{1,180}")


def receipt(org, run, url, selector, evidence, status):
    return json.dumps({"version": 2, "org": str(org), "run": str(run), "url": url,
                       "rule": "button-name", "selector": selector, "evidence": evidence,
                       "check": "chromium_native_ax_focusable_button", "status": status},
                      sort_keys=True, separators=(",", ":")).encode()


async def native_name(cdp, selector: str) -> str:
    if not SIMPLE.fullmatch(selector):
        return "unsupported"
    root = await cdp.send("DOM.getDocument", {"depth": 0})
    ids = await cdp.send("DOM.querySelectorAll", {"nodeId": root["root"]["nodeId"], "selector": selector})
    if len(ids["nodeIds"]) != 1:
        return "unconfirmed"
    node = ids["nodeIds"][0]
    box = await cdp.send("DOM.getBoxModel", {"nodeId": node})
    if min(box["model"]["width"], box["model"]["height"]) <= 0:
        return "unconfirmed"
    data = await cdp.send("Accessibility.getPartialAXTree", {"nodeId": node, "fetchRelatives": False})
    if len(data["nodes"]) != 1:
        return "unconfirmed"
    ax = data["nodes"][0]
    props = {p["name"]: p["value"].get("value") for p in ax.get("properties", [])}
    if (ax.get("ignored") is not False or ax.get("role", {}).get("value") != "button"
            or props.get("focusable") is not True or props.get("disabled")):
        return "unconfirmed"
    name = ax.get("name", {}).get("value")
    if not isinstance(name, str):
        return "unconfirmed"
    return "contradicted" if name.strip() else "independently_verified"


class NativeReview:
    def __init__(self, run_id: str, hosts: set[str]):
        self.run_id, self.hosts = run_id, hosts
        self.counts: Counter[str] = Counter()
        self.contexts = 0
        self.elapsed = 0.0

    async def inspect(self, url, selector, *, dynamic=False):
        if dynamic or not isinstance(selector, str) or not SIMPLE.fullmatch(selector):
            return "unsupported"
        if not destination_in_scope(url, self.hosts):
            return "policy_blocked"
        if self.contexts >= MAX_CONTEXTS or self.elapsed >= 24:
            return "verification_budget_exhausted"
        spec = BrowserSessionSpec(run_id=self.run_id, session_id=uuid.uuid4().hex, engine="chromium",
                                  read_only=True, allowed_primary_hosts=self.hosts, record_har=False, record_video=False)
        self.contexts += 1
        start = asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout(min(8, 24-self.elapsed)), get_browser_pool().open_session(spec) as session:
                page = session.page
                response = await page.goto(url, wait_until="load", timeout=6000)
                if not response or response.status != 200 or page.url != url or not session.cdp:
                    return "unconfirmed"
                first = await native_name(session.cdp, selector)
                await page.wait_for_timeout(300)
                second = await native_name(session.cdp, selector)
                events = session.resources.since(0)
                if (session.resources.position != len(events)
                        or any(e.outcome != "response_ok" for e in events)):
                    return "policy_blocked" if any(e.outcome in {"policy_rejected", "third_party_restricted"}
                                                   for e in events) else "unconfirmed"
                return first if page.url == url and first == second and not session.page_errors else "unconfirmed"
        except (BrowserError, BrowserCapacityError, TimeoutError):
            return "unconfirmed"
        finally:
            self.elapsed += asyncio.get_running_loop().time() - start


def apply_review(row: dict[str, Any], finding, signed: set[tuple[str, str]]) -> None:
    """Recompute the entire typed receipt using persisted scope and signed evidence references."""
    metrics = finding.metrics_json or {}
    affected = finding.affected_json or {}
    if (finding.engine != "accessibility" or finding.category != "accessibility"
            or metrics.get("rule_id") != "button-name" or not affected.get("url")
            or row["disposition"] in {"testing_limitation", "advisory"}):
        return
    evidence = [ref["sha256"] for ref in row["evidence_refs"] if ref["kind"] == "evidence_json"]
    proofs = [ref["sha256"] for ref in row["evidence_refs"] if ref["kind"] == KIND]
    if len(evidence) != 1 or len(proofs) != 1 or (KIND, proofs[0]) not in signed:
        return
    selector = affected.get("selector")
    if not selector or selector != metrics.get("selector") or metrics.get("target_path") != [selector]:
        return
    for status in OUTCOMES:
        body = receipt(finding.org_id, finding.run_id, affected["url"], selector, evidence[0], status)
        if hashlib.sha256(body).hexdigest() != proofs[0]:
            continue
        row["independent_verification"] = status
        if status == "policy_blocked":
            row["disposition"] = "testing_limitation"
        if status == "independently_verified" and row["disposition"] == "reproduced_candidate":
            row.update(disposition="confirmed_defect", severity="medium",
                       title="Focusable button has no accessible name",
                       summary="Chromium exposes this button without a name. Screen reader users cannot identify its purpose.",
                       affected={"url": affected["url"], "selector": selector, "browser": "Chromium"},
                       confidence=None, standards=[], severity_breakdown={"impact": "Unnamed focusable control"},
                       reproduction={"steps": ["Open the affected URL.", "Locate " + selector,
                                               "Inspect the button name in the accessibility tree."],
                                     "expected": "A meaningful accessible name", "actual": "Empty name"},
                       recommendation={"fix": "Add visible button text or a purpose-specific accessible label."})
        return
