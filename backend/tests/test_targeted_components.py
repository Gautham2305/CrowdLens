import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from uuid import uuid4

import pytest
from backend.app.agent.journey import Action, Journey, page_context
from backend.app.agent.objectives import ObjectiveCondition, ObjectiveContract
from backend.app.agent.runtime import verify_journey_completion
from backend.app.appintel.intelligence import observed_objectives
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.detectors.accessibility import run_accessibility_engine
from backend.app.detectors.responsive import run_responsive_engine
from backend.app.evidence.confirmation import VERIFICATION_KEY, finding_disposition
from backend.app.evidence.pipeline import compute_cluster_signature, verify_and_assemble_findings
from backend.app.evidence.probe_replay import _match_probes
from backend.app.evidence.store import EvidenceStore
from backend.app.orchestrator.coordination import DeterministicAdviser, Inspection, State, coordinate
from backend.app.perception.serializer import capture_observation
from backend.app.security.policy_gate import PolicyContext
from backend.app.security.redactor import redact_evidence_url
from backend.evals.component_validation import score_discovery, score_end_to_end, score_execution, score_precision


def test_objective_admission_exact_transition_and_three_separate_scores():
    entry = "https://example.test/guides"
    destination = entry + "#archival-receipts"
    goal = ObjectiveContract(id="independent-control", goal="Find the rule for keeping old receipts.", start_url=entry,
                             kind="journey", feasibility="independently_specified", compatible_modalities=("keyboard_only",),
                             completion=(ObjectiveCondition(type="url_exact", value=destination),
                                         ObjectiveCondition(type="heading_exact", value="Keeping old receipts")))
    policy = PolicyContext(mode="observe", allowed_origins={"example.test"}, test_inbox_domains=set(),
                           payment_sandbox_verified=False, live_payment_detected=False)
    goal.admit(policy, "keyboard_only", sealed=False, require_journey=True)
    with pytest.raises(ValueError, match="incompatible"):
        goal.admit(policy, "touch", sealed=False, require_journey=True)
    wrong_scope = goal.model_copy(update={"start_url": "https://other.test/guides"})
    with pytest.raises(ValueError, match="outside"):
        wrong_scope.admit(policy, "keyboard_only", sealed=False)
    explore = ObjectiveContract(id="walkthrough", goal="Explore the guide index.", start_url=entry,
                               kind="exploration", feasibility="observed_surface")
    with pytest.raises(ValueError, match="exploration"):
        explore.admit(policy, "keyboard_only", sealed=False, require_journey=True)

    states = [{"state_signature": "intro", "url": entry, "headings": ["Guides"], "title": "Guides", "forms": [], "element_count": 3},
              {"state_signature": "section", "url": destination, "headings": ["Guides", "Keeping old receipts"],
               "fragment_heading": "Keeping old receipts", "title": "Guides", "forms": [], "element_count": 3}]
    discovered = observed_objectives(states, [{"from": "intro", "to": "section", "label": "Old receipts"}])
    assert discovered[0].destination_heading == "Keeping old receipts"
    rows = [{"kind": "journey", "destination_context": goal.destination_context}]
    assert score_discovery([goal], rows, [])["generated"] == [goal.id]
    assert score_discovery([goal], rows, [])["assigned"] == []
    assert redact_evidence_url(destination) == redact_evidence_url(entry)

    initial = SimpleNamespace(url=entry, headings=["Guides"])
    final = SimpleNamespace(url=destination, headings=["Keeping old receipts"])
    session = SimpleNamespace(page_errors=[], response_events=[])
    journey = Journey()
    journey.record(Action(1, "intro", "a", "b", "activate", "link", "Old receipts", "changed", "focus", goal.destination_context))
    conditions = [item.model_dump() for item in goal.completion]
    assert not verify_journey_completion(conditions, initial, final, session, journey, require_attested_effect=True)[0]
    journey.record(Action(2, "intro", "a", "b", "activate", "link", "Old receipts", "changed", "navigation", goal.destination_context))
    assert verify_journey_completion(conditions, initial, final, session, journey, require_attested_effect=True)[0]
    assert not verify_journey_completion(conditions, final, final, session, journey, require_attested_effect=True)[0]
    checkpoint = {"status": "completed", "outcome_verified": True, "memory": {"completion_evidence": {
        "entry_context": page_context(entry), "result_context": goal.destination_context, "result_state": "b",
        "condition_contexts": [item.evidence_context for item in goal.completion],
    }, "action_history": [{"outcome": "changed", "effect": "navigation", "intent": "activate", "result_context": goal.destination_context}]}}
    assert score_execution(goal, checkpoint, manifest_verified=True) == "pass"
    assert score_execution(goal, checkpoint, manifest_verified=False) == "missing_verified_evidence"
    assert score_end_to_end(goal, {"kind": "exploration"}, checkpoint, manifest_verified=True) == "assignment_mismatch"
    assert score_end_to_end(goal, rows[0], checkpoint, manifest_verified=True) == "pass"
    checkpoint["memory"]["completion_evidence"]["condition_contexts"].pop()
    assert score_execution(goal, checkpoint, manifest_verified=True) == "completion_condition_unproven"


def test_precision_keeps_unreviewed_candidates_and_checks_signed_proof():
    scores = score_precision(["one", "two", "three", "one"], ["one"], {"one": True, "two": False})
    assert scores["candidate_precision"] == {"supported": 1, "denominator": 3, "reviewed": 2, "unreviewed": 1, "complete": False}
    assert scores["confirmed_precision"]["denominator"] == 1
    metrics = {"rule_id": "image-alt", "target_path": ["#marked"], "fresh_browser_replay": "same_rule_and_target",
               VERIFICATION_KEY: {"version": 1, "kind": "exact_axe_target_replay", "sha256": "a" * 64}}
    assert finding_disposition("reproduced", "accessibility", metrics, []) == "unconfirmed_candidate"
    assert finding_disposition("reproduced", "accessibility", metrics, [{"kind": "evidence_json", "sha256": "a" * 64}]) == "confirmed_defect"
    assert finding_disposition("observed", "accessibility", {"qualitative_observation": True}, []) == "qualitative_observation"


@pytest.mark.asyncio
async def test_target_size_confirmation_requires_same_target_after_font_fallback(monkeypatch):
    from backend.app.evidence import probe_replay

    async def install(page, source):
        pass

    class Page:
        url = "https://example.test/guide"
        fallback = False

        async def add_style_tag(self, *, content):
            assert "sans-serif" in content
            self.fallback = True

        async def evaluate(self, script, rules=None):
            if rules is None:
                return True
            if self.fallback:
                return [["target-size", ["#stable"]], ["target-size", ["#neighbor"]]]
            return [["target-size", ["#stable"]], ["target-size", ["#sensitive"]], ["image-alt", ["#image"]]]

    monkeypatch.setattr(probe_replay, "install_axe", install)
    probes = [(index, "exact_axe_target_replay", {"rule_id": rule, "target_path": [selector]})
              for index, (rule, selector) in enumerate((("target-size", "#stable"), ("target-size", "#sensitive"),
                                                        ("target-size", "#neighbor"), ("image-alt", "#image")))]
    page = Page()
    assert await _match_probes(page, page.url, probes, 390, "axe", True) == {
        0: "target_size_layout_replay", 3: "exact_axe_target_replay",
    }
    page = Page()
    assert await _match_probes(page, page.url, probes, 390, "axe", False) == {3: "exact_axe_target_replay"}
    assert not page.fallback


def test_switch_holdout_scope_and_budget_are_bounded(monkeypatch):
    from backend.app.security import validation_scope
    from backend.app.security.apg_diagnostic import (
        APG_CONTINUATION_COUNTS,
        APG_CONTINUATION_LIMITS,
        APG_ORIGIN,
        APG_SWITCH_ENTRY,
        APG_SWITCH_MAX_NEW,
        apg_stages,
    )

    settings = SimpleNamespace(validation_apg_profile=True, validation_apg_continuation=True,
                               validation_apg_switch_holdout=True, validation_apg_layout_holdout=False, validation_apg_heldout_documents=False)
    monkeypatch.setattr(validation_scope, "get_settings", lambda: settings)
    allowed = validation_scope.validation_request_allowed
    assert apg_stages(True, True) == {(APG_SWITCH_ENTRY, 5): "J"}
    assert allowed(APG_SWITCH_ENTRY, "GET", "document")
    assert allowed(APG_ORIGIN + "/patterns/switch/examples/switch.html", "GET", "document")
    assert not allowed(APG_SWITCH_ENTRY, "POST", "document")
    assert not allowed(APG_ORIGIN + "/patterns/library/benchmark.json", "GET", "document")
    assert not allowed(APG_ORIGIN + "/patterns/slider/slider-pattern.html", "GET", "document")
    assert sum(count * limit[2] for count, limit in zip(APG_CONTINUATION_COUNTS["J"], APG_CONTINUATION_LIMITS.values())) == APG_SWITCH_MAX_NEW  # noqa: B905


@pytest.mark.asyncio
async def test_follow_up_checks_only_the_applicable_unvisited_interaction_state():
    url = "https://example.test/guides"
    baseline = State(url, "Guide", 5)
    interaction = State(url, "Measurements open", 1, "#measure", ("responsive",))
    executed = []

    async def inspect(task, state):
        executed.append((state, task.check))
        return Inspection(({"variant": "opened", "findings": 0},))

    async def cancel():
        return False

    result = await coordinate(mode="deterministic", org_id="tenant", run_id="isolated-cohort", states=(baseline, interaction),
                              first_wave={"responsive": {baseline.id}, "accessibility": {baseline.id, interaction.id}},
                              checks=("accessibility", "responsive"), adviser=DeterministicAdviser(), execute=inspect,
                              cancel=cancel, trusted_origins={("https", "example.test", 443)})
    assert executed == [(interaction, "responsive")]
    assert result.tasks[0]["status"] == "completed" and len(result.evidence) == 1


class ComponentSite(BaseHTTPRequestHandler):
    def do_GET(self):
        target = self.path in {"/affected", "/restricted-layout"}
        stylesheet = ('<link rel="stylesheet" href="https://assets.invalid/layout.css">'
                      if self.path == "/restricted-layout" else "")
        viewport = '<meta name="viewport" content="width=device-width, initial-scale=1">' if target else ""
        images = ''.join(f'<img id="mark-{n}" src="/shape.svg" {"" if target else "alt=Shape"}>' for n in range(1, 6))
        controls = ''.join(f'<input id="field-{n}" {"" if target else f"aria-label=Field-{n}"}>' for n in range(1, 6))
        headings = ''.join(f'<h2>Part {number}</h2>' for number in range(1, 14)) if target else ""
        html = f'''<!doctype html><html lang="en"><head><title>Repair notes</title>{viewport}{stylesheet}
        <style>button:not(.tiny),input{{min-width:32px; min-height:32px}}
        a {{display:inline-block;padding:8px}} button:focus {{outline:0; background:gold}}
        .article-headline {{font-size:1.25rem;font-weight:bold}}
        .tiny {{padding:0; width:10px;height:10px;overflow:hidden}}
        img {{width:40px;height:20px}} {'#wide{width:720px;height:10px}' if target else ''}</style></head>
        <body><main><h1>Repair notes</h1><a href="#assembly">Assembly steps</a>
        <button id="early" {'onfocus="this.blur()"' if target else ''}>Return to index</button>
        {'<p class="article-headline" id="semantic">Replacing a spring</p>' if target else '<h2>Replacing a spring</h2>'}
        <div id="wide"></div>{images}{controls}<details><summary id="measure">Measurements</summary>
        <button id="detail-action">{' ' if target else 'Open table'}</button></details>
        {'<div><button class="tiny" id="tight-a" aria-label="Plus">+</button><button class="tiny" id="tight-b" aria-label="Minus">-</button></div>' if target else ''}
        <div style="margin:40px"><button class="tiny" id="spaced" aria-label="More">+</button></div>
        {headings}<h3>Appendix</h3><h4 id="assembly">Assembly steps</h4></main></body></html>'''
        body = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><rect width="1" height="1"/></svg>'
                if self.path == "/shape.svg" else html.encode())
        self.send_response(200)
        self.send_header("Content-Type", "image/svg+xml" if self.path == "/shape.svg" else "text/html")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


@pytest.mark.asyncio
async def test_new_browser_controls_cover_exact_targets_dynamic_state_and_negative_controls(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 8765), ComponentSite)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root = "http://127.0.0.1:8765"
    affected, clean = root + "/affected", root + "/clean"
    run, org = str(uuid4()), str(uuid4())
    hosts = {"127.0.0.1:8765"}
    try:
        async with get_browser_pool().open_session(BrowserSessionSpec(run, "fragment", allowed_primary_hosts=hosts)) as session:
            await session.page.goto(affected)
            await session.page.locator('a[href="#assembly"]').click()
            observed = await capture_observation(session.page, include_screenshot=False)
            assert observed.url == affected + "#assembly" and observed.headings[0] == "Assembly steps"

        a11y, meta = await run_accessibility_engine(run_id=run, entry_url=affected,
            discovered_states=[{"url": affected}, {"url": clean}], agent_outcomes=[])
        responsive_limits, completed_states = [], set()
        states = [{"url": affected}, {"url": clean}]
        dynamic = next(row for row in meta["interaction_states"] if row["url"] == affected)
        assert dynamic["status"] == "observed"
        states.append({"url": dynamic["url"], "disclosure": dynamic["selector"]})
        responsive = await run_responsive_engine(run_id=run, entry_url=affected, discovered_states=states,
                                                 completed_urls=completed_states, coverage_limits=responsive_limits)
        assert dynamic["state_id"] in completed_states
        assert any(row["url"] == clean and row["reason"] == "different_css_viewport" for row in responsive_limits)
        assert any(item.url == affected and item.evidence_detail.get("root_cause") == "horizontal_overflow" for item in responsive)
        assert not any(item.url == clean and item.evidence_detail.get("root_cause") == "horizontal_overflow" for item in responsive)
        assert not any(item.evidence_detail.get("target_path") == ["#spaced"] for item in responsive)
        assert any(item.evidence_detail.get("rule_id") == "target-size"
                   and item.evidence_detail.get("target_path") in (["#tight-a"], ["#tight-b"]) for item in responsive)

        keys = {(item.evidence_detail.get("rule_id"), tuple(item.evidence_detail.get("target_path", ()))): item
                for item in a11y if item.url == affected}
        images = [keys["image-alt", (f"#mark-{n}",)] for n in (4, 5)]
        assert compute_cluster_signature(images[0]) != compute_cluster_signature(images[1])
        assert ("label", ("#field-5",)) in keys
        assert keys["button-name", ("#detail-action",)].evidence_detail["disclosure"] == "#measure"
        negative = [item.evidence_detail for item in a11y if item.url == clean and (
            item.evidence_detail.get("root_cause") in {"keyboard_focus_dropped", "visual_heading_no_role"}
            or item.evidence_detail.get("rule_id") in {"image-alt", "label", "button-name"})]
        assert negative == []
        mismatched_target = replace(images[0], canonical_defect=None,
                                    evidence_detail={"rule_id": "image-alt", "selector": "#absent", "target_path": ["#absent"]})
        restricted_url = root + "/restricted-layout"
        restricted = [replace(item, url=restricted_url, canonical_defect=None) for item in (
            next(item for item in responsive if item.evidence_detail.get("root_cause") == "horizontal_overflow"),
            next(item for item in responsive if item.evidence_detail.get("rule_id") == "target-size"),
            images[1],
        )]
        stats = {}
        findings, artifacts = await verify_and_assemble_findings(run_id=run, org_id=org, entry_url=affected,
            candidates=a11y + responsive + [mismatched_target] + restricted, total_personas=1,
            allowed_primary_hosts=hosts, store=EvidenceStore(tmp_path),
            verify_browser_controls=True, allow_media=False, stats=stats)
        proofs = {item.metrics.get("selector"): item.metrics.get(VERIFICATION_KEY, {}).get("kind") for item in findings}
        assert proofs["#early"] == "keyboard_focus_drop_replay"
        assert proofs["#mark-5"] == proofs["#detail-action"] == "exact_axe_target_replay"
        assert "#semantic" in proofs and proofs["#semantic"] is None
        assert "#absent" in proofs and proofs["#absent"] is None
        assert stats["layout_probes_with_restricted_assets"] == 2
        limits = [item for item in findings if item.metrics.get("verification_limit", "").startswith("Browser policy")]
        assert len(limits) == 2 and all(VERIFICATION_KEY not in item.metrics for item in limits)
        assert stats["confirmed_defects"] >= 6 and any(artifact.kind == "candidate_assessment_json" for artifact in artifacts)
    finally:
        await get_browser_pool().shutdown()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
