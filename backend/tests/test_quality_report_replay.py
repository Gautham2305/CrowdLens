"""Replay published unnamed-control observations in independent local browser sessions."""

import json
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import pytest
from playwright.async_api import Error as PlaywrightError

from backend.app.agent.journey import element_identity, page_context
from backend.app.agent.observations import ObservedControl, unnamed_controls
from backend.app.browser.pool import get_browser_pool
from backend.app.perception.serializer import capture_observation
from backend.app.security.policy_gate import PolicyContext, ProposedAction, evaluate_action
from backend.evals.launch_apps import APPLICATIONS, serve_application
from backend.evals.quality_cases import CASES, HOST, seed_todos, spec


async def observe_controls(page, base_url, candidates, judgments):
    """Resolve redacted fragment context from same-document links at replay time."""
    scope = PolicyContext(mode="observe", allowed_origins={HOST}, test_inbox_domains=set(),
                          payment_sandbox_verified=False, live_payment_detected=False)
    pending = deque([base_url])
    queued = {base_url}
    while pending:
        url = pending.popleft()
        if not any(judgments[key] == "unconfirmed" for key, _ in candidates):
            break
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=8000)
            await page.wait_for_timeout(250)
            snapshot = await capture_observation(page, include_screenshot=False)
            context = page_context(page.url)
            identities = [ObservedControl(element_identity(context, element.css, element.role), element.css, element.role)
                          for element in snapshot.elements[:60] if element.css]
            observed = set(await unnamed_controls(page, identities))
        except PlaywrightError:
            continue
        for key, obs in candidates:
            if obs["context"] == context and obs["element"] in observed:
                judgments[key] = "reproduced_exact_unnamed_control_and_state"
        pending_contexts = {obs["context"] for key, obs in candidates if judgments[key] == "unconfirmed"}
        for item in snapshot.elements:
            if item.role != "link" or not item.href.startswith("#"):
                continue
            target = urljoin(base_url, item.href)
            decision = evaluate_action(ProposedAction(action_type="navigate", target_url=target, element_label=item.name), scope)
            if len(queued) < 12 and target not in queued and decision.allowed and page_context(target) in pending_contexts:
                queued.add(target)
                pending.append(target)


@pytest.mark.integration
async def test_replay_quality_report():
    archive = Path("/quality-report.json")
    if not archive.is_file():
        pytest.skip("Run with the isolated quality report review launcher.")
    data = json.loads(archive.read_text(encoding="utf8"))
    assert data["phase"] == "quality-live"
    pool = get_browser_pool()
    results = {}
    try:
        for cell in data["cells"]:
            if cell["state"] != "completed":
                continue
            case = cell["trial"].partition("/")[0]
            assert case in CASES
            packet = cell["report"]
            original = packet.get("independent_findings", {})
            judgments = results[case] = {}
            by_url = defaultdict(list)
            for item in packet["customer_report"]["findings"]:
                judgments[item["id"]] = original.get(item["id"], "unconfirmed")
                obs = item["metrics"].get("browser_observation", {})
                if obs.get("kind") != "unnamed_control" or judgments[item["id"]] != "unconfirmed":
                    continue
                parsed = urlsplit(item["affected"].get("url") or "")
                if (parsed.scheme, parsed.netloc, parsed.path, parsed.query) == ("http", HOST, "/index.html", ""):
                    by_url[parsed.geturl()].append((item["id"], obs))
            with serve_application(APPLICATIONS[case], Path("/launch-assets"), Path("/unmounted")) as entry:
                for touch in (False, True):
                    async with pool.open_session(spec(f"replay-{case}-{touch}", touch=touch)) as session:
                        page = session.page
                        await page.goto(entry, wait_until="domcontentloaded", timeout=8000)
                        if case == "todomvc":
                            await seed_todos(page)
                        for url, candidates in by_url.items():
                            await observe_controls(page, url, candidates, judgments)
    finally:
        await pool.shutdown()
    print("QUALITY_REVIEW " + json.dumps(results, sort_keys=True), flush=True)
