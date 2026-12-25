"""The scorer must not reward wording, repeats or noise, and must not depend on the product that it judges."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace

from backend.evals import scorer
from backend.evals.run_benchmark import MANIFEST_PATH

ROOT = Path(__file__).resolve().parents[1]
DEFECTS = [
    {"id": "A", "engine": "functional", "route": "/a", "match": {"causes": ["uncaught_exception"], "target": "toggle"}},
    {"id": "B", "engine": "functional", "route": "/a", "match": {"causes": ["failed_request"]}},
    {"id": "C", "engine": "functional", "route": "/a", "match": {"causes": ["lost_input"]}, "requires": "a form submission"},
    {"id": "D", "engine": "functional", "route": "/a", "match": {"causes": ["never_built"]}, "seeded": False},
]


def finding(url="http://x.test/a", title="", **detail):
    return SimpleNamespace(engine="functional", url=url, title=title, summary=title, evidence_detail=detail)


def test_only_structure_earns_a_match():
    hit = finding(root_cause="uncaught_exception", selector="#toggle")
    wordy = finding(title="TypeError in toggle on /a, HTTP 500 failed request", root_cause="unresponsive_control", selector="#toggle")
    elsewhere = finding("http://x.test/b?next=/a", root_cause="uncaught_exception", selector="#toggle")
    note = finding(root_cause="uncaught_exception", advisory=True)
    noise = finding(root_cause="failed_request", status=404)
    result = scorer.score(DEFECTS, [hit, hit, wordy, elsewhere, note], [noise])
    assert result["found_ids"] == ["A"] and result["missed_ids"] == ["B"]
    assert (result["inventory"], result["testable"], result["repeated"], result["unmatched_on_seeded"], result["false_positives_on_clean"]) == (3, 2, 1, 2, 1)
    # The finding on the clean page lowers precision, and defects that were out of reach lower only the full recall.
    assert result["precision"] == round(2 / 5, 3) and result["recall_testable"] == 0.5 and result["recall_all"] == 0.333
    assert result["not_exercised"] == {"C": "a form submission"}
    assert scorer.score([], [], [])["precision"] is None


def test_scorer_never_imports_the_product_it_judges():
    names = [node.module or "" for node in ast.walk(ast.parse((ROOT / "evals/scorer.py").read_text())) if isinstance(node, ast.ImportFrom)]
    assert not any(name.startswith("backend") for name in names)
    assert len(scorer.scorer_digest()) == 64


def test_product_code_holds_no_benchmark_literal():
    """A detector that knows an answer from the fixture would score well and find nothing on a real site."""
    manifest = json.loads(MANIFEST_PATH.read_text())
    literals = {row["id"].lower() for row in manifest["defects"] + manifest["held_out_defects"]}
    literals |= {row["match"]["target"].lower() for row in manifest["defects"] + manifest["held_out_defects"] if len(row["match"].get("target", "")) > 8}
    literals |= {"workspacesaas", "commerceflow", "bookingportal", "cliniccare", "entitlement not updated", "free tier", "copay", "__undefinedtoggle", "secret_query_leak"}
    for path in (ROOT / "app").rglob("*.py"):
        text = path.read_text().lower()
        assert not [word for word in literals if word in text], path
