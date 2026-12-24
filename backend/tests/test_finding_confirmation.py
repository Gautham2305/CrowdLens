import json
import xml.etree.ElementTree as ET

from backend.app.evidence.confirmation import VERIFICATION_KEY, evidence_status, published_provenance
from backend.app.reporting.exporters import generate_junit_xml, generate_sarif_report
from backend.app.security.validation_scope import validation_request_allowed
from backend.evals.final_live import finances, score_site


def test_archive_claims_and_unlinked_proofs_are_never_confirmed():
    digest = "a" * 64
    finding = {"provenance": "reproduced", "category": "functional", "engine": "functional", "title": "Review",
               "severity": "high", "cluster_signature": digest, "summary": "Fragment has no destination",
               "confidence": 0.99, "evidence_status": "browser_reproduced", "evidence_refs": [],
               "metrics": {"root_cause": "missing_fragment_target", "route_check": "already_current"}}
    assert evidence_status("reproduced", "functional", finding["metrics"]) == "needs_review"
    assert published_provenance("reproduced", "functional", finding["metrics"]) == "observed"
    assert ET.fromstring(generate_junit_xml("archive", [finding])).attrib["failures"] == "0"
    item = generate_sarif_report("archive", "https://example.test/", [finding])["runs"][0]["results"][0]
    assert item["level"] == "note" and "needs_review" in json.dumps(item)
    finding["metrics"].update({"route_check": "unchanged", "distinct_fragment_transition": True,
                               "control": "nav", "target": "faq", "independent_samples": [1, 2],
                               VERIFICATION_KEY: {"version": 1, "kind": "section_transition_twice", "sha256": digest}})
    assert evidence_status("reproduced", "functional", finding["metrics"], []) == "needs_review"
    finding["evidence_refs"].append({"sha256": digest, "kind": "evidence_json"})
    assert ET.fromstring(generate_junit_xml("verified", [finding])).attrib["failures"] == "1"
    finding["metrics"]["route_check"] = "already_current"
    assert ET.fromstring(generate_junit_xml("contradicted", [finding])).attrib["failures"] == "0"


def test_validation_scopes_and_exact_financial_envelopes():
    assert validation_request_allowed("https://automationexercise.com/product_details/1", "GET", "document")
    assert validation_request_allowed("https://books.toscrape.com/static/main.css", "GET", "stylesheet")
    assert not validation_request_allowed("https://automationexercise.com/add_to_cart/1", "GET", "document")
    assert not validation_request_allowed("https://automationexercise.com/products?add=1", "GET", "document")
    assert not validation_request_allowed("https://automationexercise.com/product_details/1", "POST", "document")
    assert not validation_request_allowed("https://example.test/product_details/1", "GET", "document")
    plan = finances(175713)
    assert plan["no_cache_combined_local_bound_micros"] == 15092553
    assert plan["conservative_combined_local_bound_micros"] == 27259553
    assert plan["paid_dispatch_authorized"] is False


def test_scoring_requires_changed_action_and_exact_frozen_browser_evidence():
    entry, route = "https://books.toscrape.com/", "https://books.toscrape.com/catalogue/page-2.html"
    site = {"entry": entry, "id": "books", "goals": [{"id": "next", "path": "/catalogue/page-2.html", "heading": "Books"}],
            "label": {"id": "rating"}}
    report = {"id": "run", "manifest_verified": True, "manifest_scope": "complete", "findings": [],
              "personas": [{"id": "reader", "mission": {"postconditions": [{"type": "url_exact", "value": route}]}}]}
    memory = {"completion_evidence": {"entry_url": entry, "entry_state": "before", "result_url": route,
                                      "result_state": "after", "result_headings": ["Books"]},
              "action_history": [{"outcome": "changed", "intent": "activate"}]}
    capture = {"report": report, "peer_denied": True, "provider_receipts": [], "ambiguous_attempts": [],
               "signed_checkpoints": [{"persona_id": "reader", "status": "completed", "outcome_verified": True, "memory": memory}]}
    result = score_site(site, capture, {"run_id": "run", "findings": []}, 10)
    assert result["journey_numerator"] == 1 and result["scheduled"] == 10
    assert result["precision"] == [0, 0] and result["recall"] == [0, 1]
    memory["completion_evidence"]["entry_url"] = route
    assert score_site(site, capture, {"run_id": "run", "findings": []}, 10)["journey_numerator"] == 0
