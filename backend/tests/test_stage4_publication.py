import base64
import xml.etree.ElementTree as ET

import pytest

from backend.app.agent.journey import Action, Journey
from backend.app.browser.network import ResourceJournal
from backend.app.evidence.confirmation import VERIFICATION_KEY, publication_v2, summary_v2
from backend.app.reporting.exporters import generate_junit_xml, generate_sarif_report
from backend.app.security.egress_proxy import EgressProxyServer, EgressScopePolicy
from backend.evals.blind_v2 import digest, score


def test_replay_has_no_diagnostic_authority():
    metrics = {VERIFICATION_KEY: {"version": 1, "kind": "unnamed_control_replay", "sha256": "a"*64},
               "fresh_browser_replay": "same_unnamed_control", "independently_verified": True}
    refs = [{"kind": "evidence_json", "sha256": "a"*64}]
    row = publication_v2("reproduced", "accessibility", metrics, refs)
    assert row["disposition"] == "reproduced_candidate" and row["severity"] == "unrated"
    assert row["independent_verification"] == "not_attempted"
    row.update(category="accessibility", engine="accessibility", title="Control", summary="Missing label",
               id="1", confidence=1, metrics=metrics)
    assert ET.fromstring(generate_junit_xml("run", [row])).get("failures") == "0"
    assert generate_sarif_report("run", "https://example.invalid", [row])["runs"][0]["results"][0]["level"] == "note"
    assert publication_v2("reproduced", "accessibility", metrics, [])["disposition"] == "unconfirmed_candidate"
    metrics["policy_blocked"] = True
    assert publication_v2("reproduced", "accessibility", metrics, refs)["disposition"] == "testing_limitation"
    before = {"finding_verification": {"confirmed_defects": 124}}
    after = summary_v2(before)["finding_verification"]
    assert after["precision"] is None and after["confirmed_defects"] == 0
    assert before["finding_verification"]["confirmed_defects"] == 124


def test_proxy_challenge_and_retired_credentials():
    proxy = EgressProxyServer()
    policy = EgressScopePolicy("job", set())
    proxy.register_run(policy)
    headers = {"proxy-authorization": "Basic " + base64.b64encode(("job:" + proxy.password_for("job")).encode()).decode()}
    assert proxy._extract_run_id(headers) == "job"
    assert proxy._extract_run_id({"x-crowdlens-run-id": "job"}) is None
    proxy.unregister_run("job")
    proxy.register_run(policy)
    assert proxy._extract_run_id(headers) is None


def test_layout_quarantine_and_explicit_origin_failure():
    journal = ResourceJournal()
    journal.add("https://example.invalid/font", "font", "third_party_restricted")
    assert journal.layout_limitation(0)["testing_limitation"]
    journal.add("https://example.invalid/app.css", "stylesheet", "http_failure", 404)
    assert not journal.layout_limitation(1)
    assert publication_v2("measured", "accessibility", {"advisory": True}, [])["disposition"] == "advisory"


def test_stall_budget_distinguishes_navigation_and_keyboard_traversal():
    journey = Journey()
    for i in range(10):
        journey.record(Action(i, "x", "x", "x", "Tab", str(i), "", "changed", "focus"))
    assert journey.stalled_decisions == 0
    for i in range(5):
        journey.record(Action(i+10, "x", "x", "x", "activate", str(i), "", "changed", "viewport"))
    assert journey.stalled_decisions == 5
    journey.record(Action(15, "x", "x", "y", "activate", "a", "", "changed", "content"))
    assert journey.stalled_decisions == 0


def test_blind_scoring_rejects_leakage_and_lost_denominators():
    target = {"class": "layout", "target": "button#save", "viewport": "narrow"}
    unit = {**target, "id": "u", "state": "form", "disposition": "reproduced"}
    app = {"snapshot_sha256": "a"*64, "journeys": ["p"]}
    plan = {"version": 2, "apps": [{**app, "id": "a", "clean": False,
            "labels": [{**target, "states": ["form"], "id": "l", "tier": "R1"}]},
            {**app, "id": "b", "clean": True, "labels": []}]}
    sealed = digest(plan)
    results = {"a": {"journeys": {"p": "verified"}, "units": [unit], "decisions": {"u":{"kind":"matched","label":"l"}}},
               "b": {"journeys": {"p": "unattempted"}, "units": [unit], "decisions": {"u":{"kind":"false_positive"}}}}
    pooled = score(plan, results, sealed)["pooled"]
    assert pooled["journeys"]["value"] == pooled["precision_published"]["value"] == .5
    assert pooled["precision_confirmed"]["value"] is None and pooled["recall"]["denominator"] == 1
    with pytest.raises(ValueError):
        score(plan, {"a":results["a"]}, sealed)
    with pytest.raises(ValueError):
        score({**plan, "changed":True}, results, sealed)
    unit["target"] = "other"
    with pytest.raises(ValueError):
        score(plan, results, sealed)
