"""The blind review of a live run: what reviewers may see, who decides, and how the grade is made."""
import json
import subprocess
import sys

import pytest
from backend.evals.live_trial import evaluate, freeze, sheet

LABELS = [{"id": "D1", "class": "functional", "tier": "major", "target": "#save", "viewport": "any", "states": ["default"]},
          {"id": "D2", "class": "accessibility", "tier": "minor", "target": "#menu", "viewport": "any", "states": ["open"]}]
PLAN = {"version": 2, "apps": [
    {"id": "shop", "clean": False, "snapshot_sha256": "a" * 64, "labels": LABELS, "journeys": ["s1", "s2", "s3"]},
    {"id": "calm", "clean": True, "snapshot_sha256": "b" * 64, "labels": [], "journeys": ["s1"]}]}


def export(findings, sessions):
    return {"id": "run", "status": "completed", "agent_count": len(sessions), "actual_cost_usd": 0.5, "manifest_verified": True,
            "findings_total": len(findings), "findings": findings,
            "personas": [{"id": f"p{n}", "mission": {"goal_description": "Find the opening hours"}} for n in range(len(sessions))],
            "sessions": [{"id": f"{n}", "persona_id": f"p{n}", "outcome": "succeeded", "outcome_verified": claimed, "ended_at": {"url": "https://shop.example/hours", "headings": ["Hours"]},
                          "steps": [{"url": "https://shop.example/", "action": "click", "target": "Hours", "outcome": "changed"}] if tried else []}
                         for n, (tried, claimed) in enumerate(sessions)]}


def finding(name, disposition):
    return {"id": name, "title": name, "summary": "What happened", "disposition": disposition, "engine": "ENGINE", "severity": "SEVERITY",
            "confidence": 0.123, "metrics": {"selector": "#save", "root_cause": "CAUSE", "independently_verified": True}, "affected": {}, "reproduction": {}}


def test_a_sheet_hides_the_verdict_and_the_score_needs_two_reviewers_and_a_judge(tmp_path):
    sha = freeze_plan(tmp_path)
    runs = {"shop": export([finding("Save does nothing", "confirmed_defect"), finding("Menu has no name", "unconfirmed_candidate"),
                            finding("Wrong", "reproduced_candidate"), finding("Tip", "advisory")], [(True, True), (True, True), (False, False)]),
            "calm": export([], [(True, False)])}
    names = {}
    for app in PLAN["apps"]:
        shown, key = sheet(app, runs[app["id"]])
        text = json.dumps(shown)
        assert not any(word in text for word in ("ENGINE", "SEVERITY", "0.123", "disposition", "confirmed", "verified", "CAUSE", "claimed", "Tip"))
        names |= {row["title"]: row["id"] for row in shown["findings"]}
        for kind, value in (("sheet", shown), ("key", key)):
            (tmp_path / f"{app['id']}.{kind}.json").write_text(json.dumps(value))
    ours = {names["Save does nothing"]: {"kind": "matched", "label": "D1", "caused_by_tool": False},
            names["Menu has no name"]: {"kind": "matched", "label": "D2", "caused_by_tool": False},
            names["Wrong"]: {"kind": "false_positive", "label": None, "caused_by_tool": False}, "s1": {"reached": True}, "s2": {"reached": False}}

    def answer(who, app, value):
        (tmp_path / f"{app}.{who}.json").write_text(json.dumps(value))

    for who in ("first", "second"):
        answer(who, "shop", ours)
        answer(who, "calm", {"s1": {"reached": True}})
    answer("second", "shop", ours | {"s2": {"reached": True}})
    with pytest.raises(SystemExit, match="exactly these items: s2"):
        evaluate(PLAN, sha, tmp_path)
    answer("final", "shop", {"s2": {"reached": False}})
    report = evaluate(PLAN, sha, tmp_path)
    counted = {name: (row["numerator"], row["denominator"]) for name, row in report["pooled"].items()}
    # The seat that never started stays in the denominator, and so does the wrong finding.
    assert counted == {"journeys": (2, 4), "precision_published": (2, 3), "precision_confirmed": (1, 1), "recall": (2, 2)}
    notes = report["notes"]["shop"]
    assert notes["false_claims_of_success"] == ["s2"] and notes["not_claims"] == {"advisory": 1} and notes["reviewer_agreement"] == 0.8
    assert report["cost_usd"] == 1.0

    answer("first", "calm", {"s1": {"reached": None}})
    answer("second", "calm", {"s1": {"reached": None}})
    with pytest.raises(SystemExit, match="no valid answer"):
        evaluate(PLAN, sha, tmp_path)


def freeze_plan(folder):
    (folder / "plan.json").write_text(json.dumps(PLAN))
    return freeze(folder / "plan.json")


def test_a_plan_cannot_change_and_a_sheet_is_never_replaced(tmp_path):
    sha = freeze_plan(tmp_path)
    (tmp_path / "run.json").write_text(json.dumps(export([], [(True, False)])))

    def call(*arguments):
        return subprocess.run([sys.executable, "-m", "backend.evals.live_trial", *map(str, arguments)], capture_output=True, text=True, check=False)

    prepare = ("sheet", tmp_path / "plan.json", sha, "calm", tmp_path / "run.json", tmp_path / "out")
    assert call(*prepare).returncode == 0 and "FileExistsError" in call(*prepare).stderr
    assert "different numbers of visitors" in call(*prepare[:3], "shop", *prepare[4:]).stderr
    (tmp_path / "plan.json").write_text(json.dumps(PLAN | {"apps": PLAN["apps"][1:]}))
    assert "not the one that was frozen" in call(*prepare).stderr
    assert "at least one with defects" in call("freeze", tmp_path / "plan.json").stderr
    loaded = "import sys, backend.evals.live_trial; print([m for m in sys.modules if m.startswith('backend.app')])"
    assert subprocess.run([sys.executable, "-c", loaded], capture_output=True, text=True, check=True).stdout.strip() == "[]"


@pytest.mark.parametrize("change", [{"status": "running"}, {"findings_total": 5}])
def test_an_unfinished_or_cut_export_is_refused(change):
    with pytest.raises(SystemExit, match="after it has finished"):
        sheet(PLAN["apps"][1], export([], [(True, False)]) | change)
