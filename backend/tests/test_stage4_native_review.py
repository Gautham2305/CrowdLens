"""Offline independent accessibility decision and receipt binding."""
from hashlib import sha256
from types import SimpleNamespace

import pytest
from backend.app.api.runs_routes import _finding_labels
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.evidence.confirmation import VERIFICATION_KEY
from backend.app.evidence.native_review import KIND, NativeReview, native_name, receipt
from backend.app.reporting.exporters import generate_playwright_spec


@pytest.mark.asyncio
async def test_browser_native_name_controls():
    pool = get_browser_pool()
    spec = BrowserSessionSpec(run_id="native", session_id="control", allowed_primary_hosts=set(),
                              record_har=False, record_video=False)
    try:
        async with pool.open_session(spec) as session:
            await session.page.set_content(
                '<button id="empty"></button><button id="text">Go</button>'
                '<button id="aria" aria-label="Go"></button><button id="off" disabled></button>'
            )
            assert await native_name(session.cdp, "#empty") == "independently_verified"
            for selector in ("#text", "#aria"):
                assert await native_name(session.cdp, selector) == "contradicted"
            for selector in ("button", "#missing", "#off"):
                assert await native_name(session.cdp, selector) == "unconfirmed"
    finally:
        await pool.shutdown()
    review = NativeReview("native", {"example.org"})
    assert await review.inspect("https://example.org", "#x", dynamic=True) == "unsupported"
    assert await review.inspect("https://outside.invalid", "#x") == "policy_blocked"
    assert review.contexts == 0


def fixture(status="independently_verified"):
    url = "https://example.org/"
    digest = "a" * 64
    proof = sha256(receipt("org", "run", url, "#empty", digest, status)).hexdigest()
    finding = SimpleNamespace(
        org_id="org", run_id="run", engine="accessibility", category="accessibility",
        provenance="reproduced", affected_json={"url": url, "selector": "#empty"},
        metrics_json={"rule_id": "button-name", "target_path": ["#empty"], "selector": "#empty",
                      "fresh_browser_replay": "same_rule_and_target",
                      VERIFICATION_KEY: {"version": 1, "kind": "exact_axe_target_replay", "sha256": digest}},
        evidence_refs_json=[{"kind": "evidence_json", "sha256": digest}, {"kind": KIND, "sha256": proof}])
    return finding, {("evidence_json", digest), (KIND, proof)}


def test_receipt_binding_and_policy_veto():
    finding, signed = fixture()
    published = {"category": finding.category, "metrics": finding.metrics_json}
    row = {**published, **_finding_labels(finding, signed)}
    assert row["disposition"] == "confirmed_defect"
    assert "toHaveAccessibleName" in generate_playwright_spec([row])
    for kind, digest in signed:
        invalid = signed - {(kind, digest)} | {("other", digest)}
        row = {**published, **_finding_labels(finding, invalid)}
        assert row["disposition"] != "confirmed_defect"
        assert "toHaveAccessibleName" not in generate_playwright_spec([row])
    for key in ("org_id", "run_id", "engine"):
        finding, signed = fixture()
        setattr(finding, key, "other")
        assert _finding_labels(finding, signed)["disposition"] != "confirmed_defect"
    for key in ("selector", "url"):
        finding, signed = fixture()
        finding.affected_json[key] += "2"
        assert _finding_labels(finding, signed)["disposition"] != "confirmed_defect"
    finding, signed = fixture()
    finding.metrics_json["policy_induced"] = True
    assert _finding_labels(finding, signed)["disposition"] == "testing_limitation"


@pytest.mark.parametrize("status", ["contradicted", "unconfirmed", "verification_budget_exhausted",
                                    "unsupported", "policy_blocked"])
def test_nonpositive_verdict(status):
    row = _finding_labels(*fixture(status))
    assert row["independent_verification"] == status
    assert row["disposition"] == ("testing_limitation" if status == "policy_blocked" else "reproduced_candidate")
