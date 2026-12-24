from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from backend.app.agent.journey import Action, Journey, element_identity, page_context
from backend.app.agent.runtime import CandidateFinding
from backend.app.evidence import pipeline
from backend.app.evidence.pipeline import deduplicate_candidates, verify_and_assemble_findings
from backend.app.evidence.store import EvidenceStore


def test_repeated_activation_with_only_view_movement_exhausts_the_control():
    journey = Journey()
    context = page_context("https://fixture.test/help")
    element = element_identity(context, "#chapter", "link")
    journey.record(Action(1, context, "opening", "open", "activate", element, "Chapter", "changed", "content", context))
    journey.record(Action(2, context, "open", "open", "activate", element, "Chapter", "changed", "viewport", context))
    assert not journey.exhausted("open", "activate", element)
    journey.record(Action(3, context, "open", "open", "activate", element, "Chapter", "changed", "focus", context))
    assert journey.exhausted("open", "activate", element)
    assert not journey.exhausted("opening", "activate", element)
    assert not journey.exhausted("open", "activate", "different-control")
    assert all(action.outcome == "changed" for action in journey.actions)


@pytest.mark.asyncio
async def test_browser_evidence_survives_navigation_without_merging_controls_or_contexts(tmp_path):
    journey = Journey()
    first_url, second_url = "https://fixture.test/items/1", "https://fixture.test/items/2"
    first, second = page_context(first_url), page_context(second_url)
    a = element_identity(first, "#retry1", "button")
    b = element_identity(first, "#retry2", "button")
    c = element_identity(second, "#retry1", "button")
    for step in (1, 3):
        journey.record(Action(step, first, "same", "same", "activate", a, "Retry", "unchanged"))
    original = journey.watch("ineffective_activation", context=first, element=a, step=1, label="Retry", role="button")
    journey.record(Action(4, first, "same", "new", "activate", b, "Next", "changed"))
    assert journey.find(original.reference, "ineffective_activation") == original
    assert journey.find(original.reference, "unnamed_control") is None
    assert journey.exhausted("same", "activate", a) and not journey.exhausted("new", "activate", a)
    assert journey.planner_context("same", "keyboard")["recovery"] != journey.planner_context("same", "novice")["recovery"]

    def candidate(url, evidence):
        return CandidateFinding("functional", "functional", "Retry did nothing", "Cause observed", "observed", "medium",
                                0.95, url, evidence.step, "persona", "Persona", "desktop", "pointer",
                                browser_evidence=evidence, evidence_detail={"observed": True})

    f1 = candidate(first_url, original)
    f2 = candidate(first_url, journey.watch("ineffective_activation", context=first, element=b, step=2,
                                           label="Retry", role="button"))
    f3 = candidate(second_url, journey.watch("ineffective_activation", context=second, element=c, step=4,
                                            label="Retry", role="button"))
    assert sorted(map(len, deduplicate_candidates([f1, replace(f1, title="Unresponsive Retry"), f2, f3]))) == [1, 1, 2]
    forged = replace(f1, url=second_url)
    unsupported = replace(f1, browser_evidence=None, provenance="synthetic_behavioral",
                          evidence_detail={"recommendation": "Improve this screen"})
    findings, _ = await verify_and_assemble_findings(
        run_id="run", org_id="org", entry_url=first_url, candidates=[f1, f2, f3, forged, unsupported],
        total_personas=1, allowed_primary_hosts={"fixture.test"}, store=EvidenceStore(tmp_path), do_live_replay=False,
    )
    assert len(findings) == 3
    assert findings[0].evidence_refs[0]["reference"] == original.reference


@pytest.mark.asyncio
async def test_unnamed_replay_prioritizes_distinct_routes_and_rechecks_redirect(monkeypatch):
    root = "https://fixture.test"
    visited = []

    class Page:
        async def goto(self, url, **_):
            self.url = url
            visited.append(url)
            return SimpleNamespace(status=200)

        async def wait_for_load_state(self, *_, **__):
            if self.url.endswith("/redirects"):
                self.url = root + "/other"

    @asynccontextmanager
    async def open_session(spec):
        assert spec.read_only and not spec.record_har and not spec.record_video
        yield SimpleNamespace(page=Page())

    async def capture_observation(page, **_):
        return SimpleNamespace(elements=[SimpleNamespace(css="#control", role="button")])

    async def unnamed_controls(page, controls):
        return {control.reference for control in controls}

    def candidate(path, width):
        url = root + path
        context = page_context(url)
        evidence = Journey().watch("unnamed_control", context=context, element=element_identity(context, "#control", "button"),
                                   step=1, label="Unnamed", role="button")
        return CandidateFinding("accessibility", "accessibility", "Unnamed button", "Observation", "observed", "medium",
                                0.95, url, 1, "persona", "Persona", "desktop", "pointer", browser_evidence=evidence,
                                replay_view={"viewport": {"width": width, "height": 800}})

    monkeypatch.setattr(pipeline, "get_browser_pool", lambda: SimpleNamespace(open_session=open_session))
    monkeypatch.setattr(pipeline, "capture_observation", capture_observation)
    monkeypatch.setattr(pipeline, "unnamed_controls", unnamed_controls)
    paths = [candidate("/many-views", width) for width in range(640, 651)]
    second, redirected, query = candidate("/second", 800), candidate("/redirects", 800), candidate("/second?state=value", 800)
    checked, reproduced = await pipeline.reproduce_unnamed_controls("run", root, {"fixture.test"}, [*paths, second, redirected, query])
    assert visited[:3] == [root + "/many-views", root + "/second", root + "/redirects"] and len(visited) == 8
    assert checked == reproduced == {paths[0].browser_evidence.reference, second.browser_evidence.reference}


def test_responsive_followups_merge_only_for_the_same_document_viewport_and_state():
    overflow = CandidateFinding(
        "responsive", "responsive", "Horizontal overflow", "Content is wider than the viewport", "measured", "medium",
        0.9, "https://example.test/settings", None, "detector:responsive", "Responsive Audit", "mobile_390", "system",
        evidence_detail={"root_cause": "horizontal_overflow", "viewport": "mobile_390", "scrollWidth": 630},
        canonical_defect="initial-detector-identity",
    )
    followup = replace(overflow, canonical_defect="follow-up-identity", evidence_detail={
        **overflow.evidence_detail, "scrollWidth": 640,
    })
    tablet = replace(followup, evidence_detail={**followup.evidence_detail, "viewport": "tablet_768"})
    disclosure = replace(followup, evidence_detail={**followup.evidence_detail, "disclosure": "Account options"})
    other_document = replace(followup, url="https://example.test/billing")
    assert sorted(map(len, deduplicate_candidates([overflow, followup, tablet, disclosure, other_document]))) == [1, 1, 1, 2]


def test_axe_followups_group_the_same_rule_and_target_but_keep_distinct_viewports():
    violation = CandidateFinding(
        "accessibility", "accessibility", "Target size", "Touch target is too small", "measured", "medium",
        0.9, "https://example.test/settings", None, "detector:axe-core", "Accessibility", "desktop_1440", "system",
        evidence_detail={"rule_id": "target-size", "target_path": ["#enable"]}, canonical_defect="first-scan",
    )
    repeat = replace(violation, canonical_defect="followup")
    scoped = replace(repeat, evidence_detail={**repeat.evidence_detail, "viewport": "mobile_390"})
    other = replace(repeat, evidence_detail={**repeat.evidence_detail, "target_path": ["#disable"]})
    assert sorted(map(len, deduplicate_candidates([violation, repeat, scoped, other]))) == [1, 1, 2]

