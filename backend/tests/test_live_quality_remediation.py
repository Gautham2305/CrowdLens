import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.app.agent.journey import Action, Journey, page_context
from backend.app.agent.runtime import verify_journey_completion
from backend.app.appintel.explorer import route_family
from backend.app.appintel.intelligence import destination_heading
from backend.app.browser.network import ResourceJournal, browser_failure, origin_response
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.config import get_settings
from backend.app.detectors.functional import run_functional_engine
from backend.app.detectors.rating import unnamed_visual_ratings
from backend.app.llm.routing import FAST_MODEL, REASONING_MODEL, route_production_persona
from backend.app.orchestrator.runner import specialist_states
from backend.evals.final_live import score_site
from backend.evals.component_validation import review_visual_rating


def test_exact_normalized_completion_requires_the_executed_destination():
    entry = SimpleNamespace(url="https://shop.test/", headings=["Home"])
    target = SimpleNamespace(url="https://shop.test/items", headings=["  ITEM\u00a0CATALOG "])
    goal = [{"type": "url_exact", "value": target.url}, {"type": "heading_exact", "value": "Item Catalog"}]
    session = SimpleNamespace(response_events=[], page_errors=[])
    route = page_context(target.url)
    journey = Journey()
    journey.record(Action(1, "entry", "a", "a", "Tab", "", "", "changed", "focus", route))
    assert not verify_journey_completion(goal, entry, target, session, journey)[0]
    journey.record(Action(2, "entry", "a", "b", "activate", "item", "Items", "changed", "navigation", route))
    assert verify_journey_completion(goal, entry, target, session, journey)[0]
    assert not verify_journey_completion(goal, target, target, session, journey)[0]
    for wrong in (SimpleNamespace(url=target.url + "/other", headings=target.headings),
                  SimpleNamespace(url=target.url, headings=["Old Item Catalog"]),
                  SimpleNamespace(url=target.url, headings=["Catalog"] )):
        assert not verify_journey_completion(goal, entry, wrong, session, journey)[0]


def test_recovery_for_ineffective_scroll_and_cycles_preserves_focus_progress():
    def reason(actions, slots=0):
        return route_production_persona(complexity="simple", interaction="navigation", step=len(actions) + 1,
                                        state="a", actions=actions, recovery_decisions=slots, last_model=FAST_MODEL).reason

    failed = [Action(i, "page", "a", "a", "scroll", "", "", "unchanged", "none") for i in (1, 2)]
    assert reason(failed) == "recovery" and reason(failed, 2) == "routine"
    focus = [Action(i, "page", "a", "a", "Tab", "", "", "changed", "focus") for i in (1, 2)]
    assert reason(focus) == "routine"
    cycle = [Action(i, "page", before, after, "activate", "", "", "changed", "navigation")
             for i, (before, after) in enumerate([( "a", "b"), ("b", "a")] * 2, 1)]
    assert reason(cycle) == "recovery"
    assert REASONING_MODEL != FAST_MODEL


def test_discovery_prioritizes_distinctive_heading_and_groups_route_families():
    assert destination_heading(["Category", "Brands"], ["CATEGORY", "BRANDS", "PAPER PRODUCTS"], "Paper") == "PAPER PRODUCTS"
    assert route_family("https://example.test/shop/items/1") == route_family("https://example.test/shop/items/2")
    assert route_family("https://example.test/shop/items/2") != route_family("https://example.test/help")


def test_specialists_admit_only_new_attested_routes_inside_the_sealed_scope():
    entry = "https://automationexercise.com/products"
    known = {"url": entry}
    routes = [entry, "https://other.example/product_details/1", f"{entry}?query=secret",
              "https://automationexercise.com/login", "https://automationexercise.com/product_details/1",
              "https://automationexercise.com/product_details/2"]
    outcome = SimpleNamespace(memory={"inspected_documents": dict.fromkeys(routes, 1)})
    planned = specialist_states(entry, [known], [outcome], sealed_scope=True)
    assert planned == [known, {"url": routes[4], "source": "persona_browser_document"}]


def test_versioned_independent_scorer_requires_matching_attested_navigation():
    entry, target = "https://example.test/", "https://example.test/catalog"
    site = {"id": "catalog", "entry": entry, "goals": [{"id": "catalog", "path": "/catalog", "heading": "Our Catalog"}],
            "label": {"id": "label"}}
    mission = {"postconditions": [{"type": "url_exact", "value": target}]}
    report = {"id": "run", "manifest_verified": True, "manifest_scope": "complete", "findings": [],
              "personas": [{"id": "p", "mission": mission}]}
    action = {"outcome": "changed", "intent": "activate", "effect": "focus", "result_context": page_context(target)}
    checkpoint = {"status": "completed", "outcome_verified": True, "persona_id": "p", "memory": {
        "completion_evidence": {"entry_url": entry, "entry_state": "a", "result_state": "b", "result_url": target,
                                "result_headings": ["OUR  CATALOG"]}, "action_history": [action]}}
    capture = {"report": report, "peer_denied": True, "signed_checkpoints": [checkpoint], "provider_receipts": [],
               "ambiguous_attempts": []}
    adjudication = {"run_id": "run", "findings": []}

    def score(**kwargs):
        return score_site(site, capture, adjudication, 1, **kwargs)["personas"][0]["journey_pass"]

    assert not score()
    options = {"heading_comparison": "normalized_exact", "require_attested_transition": True}
    assert not score(**options)
    action.update(effect="navigation", result_context=page_context(entry))
    assert not score(**options)
    action["result_context"] = page_context(target)
    assert score(**options)


def test_resource_evidence_does_not_merge_query_variants_or_count_proxy_responses_as_origin_failures():
    log = ResourceJournal()
    log.add("https://shop.test/image?v=1", "image", "policy_rejected")
    marker = log.position
    log.add("https://shop.test/image?v=2", "image", "http_failure", 404)
    assert log.match("https://shop.test/image?v=1", marker, "image") is None
    assert log.match("https://shop.test/image?v=2", marker, "image").site_failure
    assert origin_response("http://app.test/image", 502) == "unverified"
    assert browser_failure("net::ERR_ABORTED") == "browser_cancelled"
    assert browser_failure("net::ERR_CONNECTION_RESET") == "network_failure"


class ControlSite(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            content = b"""<!doctype html><html><head><meta charset='utf-8'><style>.star-rating i::before{content:'\xe2\x98\x85'}</style></head>
            <body><h1>Catalog</h1><img src='/denied'><img src='/missing'><img src='/invalid'>
            <section><p class='star-rating Three'><i class='icon-star'></i><i class='icon-star'></i><i class='icon-star'></i></p></section>
            <section><p class='star-rating Three' aria-label='3 out of 5'><i class='icon-star'></i><i class='icon-star'></i><i class='icon-star'></i></p></section>
            </body></html>"""
            status, mime = 200, "text/html"
        elif self.path == "/missing":
            status, mime, content = 404, "text/plain", b"missing"
        else:
            status, mime, content = 200, "image/png", b"invalid bytes"
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_):
        pass


@pytest.mark.asyncio
async def test_real_browser_keeps_denial_and_invalid_bytes_out_of_site_findings(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 8765), ControlSite)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    entry = "http://127.0.0.1:8765/"
    monkeypatch.setattr(get_settings(), "live_validation_admission", True)
    monkeypatch.setattr("backend.app.browser.pool.validation_request_allowed", lambda url, *_: not url.endswith("/denied"))
    run = str(uuid4())
    try:
        stats = {}
        findings = await run_functional_engine(run_id=run, entry_url=entry, discovered_states=[{"url": entry}],
                                               agent_outcomes=[], mode="observe", stats=stats)
        assert [finding.evidence_detail.get("image_src") for finding in findings] == [entry + "missing"]
        assert stats["resource_observations"] == {"policy_rejected": 1, "unverified": 1}
        async with get_browser_pool().open_session(BrowserSessionSpec(run, "rating", zoom_percent=200,
                                                    allowed_primary_hosts={"127.0.0.1:8765"})) as session:
            await session.page.goto(entry)
            assert not session.page_errors
            indicators = await unnamed_visual_ratings(session.page)
            assert len(indicators) == 1 and indicators[0]["mechanism"] == "stars"
            assert await review_visual_rating(session.page, indicators[0]["selector"], "stars") == "supported"
            assert await review_visual_rating(session.page, '[aria-label="3 out of 5"]', "stars") == "contradicted"
            assert await review_visual_rating(session.page, '#missing-rating', "stars") == "unresolved"
    finally:
        await get_browser_pool().shutdown()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
