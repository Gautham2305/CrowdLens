"""Offline proofs for the model-specific financial admission boundary."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from backend.app.llm.gateway import LLMCallResult
from backend.app.llm.pricing import RequestEstimate, usage_micros
from backend.app.llm.structured import StructuredOutputError
from backend.evals.intelligence_pilot import (
    HAIKU,
    HOLD,
    OPUS,
    SONNET,
    IntelligenceLedger,
    PilotStop,
    validate_planner_reply,
)


def response(model):
    return LLMCallResult("", {}, model, "anthropic", 1_000, 0, 0, 100, 0, 0)


def test_serial_admission_uses_durable_lock_across_concurrent_clients(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    ledger = IntelligenceLedger(path, "bound")
    amount = RequestEstimate(16_000, 256, 3425)

    def compete(_):
        try:
            return IntelligenceLedger(path, "bound").reserve("tiddlywiki/A", 0, "routine", amount)
        except PilotStop:
            return None

    with ThreadPoolExecutor(max_workers=8) as clients:
        accepted = [item for item in clients.map(compete, range(20)) if item is not None]
    assert len(accepted) == 1
    assert ledger.rows()[0]["status"] == "reserved"
    ledger.settle(accepted[0], response(HAIKU))
    assert ledger.rows()[0]["actual"] == 150


def test_model_pricing_and_escalation_share_step_and_financial_limits(tmp_path):
    ledger = IntelligenceLedger(tmp_path / "ledger.sqlite3", "bound")
    assert [usage_micros(model, 1000, 100) for model in (HAIKU, SONNET, OPUS)] == [150, 3000, 6000]
    strong = RequestEstimate(16_000, 600, 70_000)
    lean = RequestEstimate(16_000, 256, 3425)
    with pytest.raises(PilotStop):
        ledger.reserve("tiddlywiki/B", 0, "complex", strong)
    for _ in range(2):
        ledger.settle(ledger.reserve("tiddlywiki/C", 0, "complex", strong), response(SONNET))
    with pytest.raises(PilotStop):
        ledger.reserve("tiddlywiki/C", 0, "complex", strong)
    for _ in range(2):
        ledger.settle(ledger.reserve("tiddlywiki/C", 0, "routine", lean), response(HAIKU))
    with pytest.raises(PilotStop):
        ledger.reserve("tiddlywiki/C", 0, "routine", lean)


def test_ambiguous_response_and_budget_exhaustion_survive_reopening(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    lean = RequestEstimate(16_000, 256, 3425)
    cap = HOLD + lean.micros
    ledger = IntelligenceLedger(path, "bound", cap=cap)
    attempt = ledger.reserve("tiddlywiki/A", 0, "routine", lean)
    ledger.settle(attempt, response(HAIKU))
    with pytest.raises(PilotStop):
        ledger.reserve("tiddlywiki/A", 1, "routine", lean)
    smaller = RequestEstimate(8_000, 256, 1728)
    attempt = ledger.reserve("tiddlywiki/A", 1, "routine", smaller)
    with pytest.raises(PilotStop):
        ledger.settle(attempt, error=TimeoutError())
    restarted = IntelligenceLedger(path, "bound", cap=cap)
    assert restarted.rows()[-1]["status"] == "ambiguous"
    assert restarted.rows()[-1]["reserved"] == 1728 and restarted.rows()[-1]["actual"] is None
    with pytest.raises(PilotStop):
        restarted.reserve("tiddlywiki/A", 1, "routine", smaller)


def test_overrun_is_durable_and_disallows_model_substitution(tmp_path):
    ledger = IntelligenceLedger(tmp_path / "ledger.sqlite3", "bound")
    strong = RequestEstimate(32_000, 1600, 144_000)
    attempt = ledger.reserve("tiddlywiki/B", -1, "master", strong)
    wrong = response(OPUS)
    with pytest.raises(PilotStop):
        ledger.settle(attempt, wrong)
    assert ledger.rows()[0]["status"] == "ambiguous"
    assert ledger.rows()[0]["reserved"] == 144_000


def test_planner_note_can_be_shortened_without_changing_the_authorized_action():
    settled = response(HAIKU)
    settled.parsed = {"choice": "open_16", "rationale": "x" * 300}
    assert validate_planner_reply(settled, {"open_16"}) == {"choice": "open_16", "rationale": "x" * 250}
    with pytest.raises(StructuredOutputError) as rejected:
        validate_planner_reply(settled, {"finish"})
    assert rejected.value.issues == [{"field": "choice", "type": "not_offered"}]


def test_malformed_reply_diagnostics_do_not_contain_provider_values():
    settled = response(HAIKU)
    settled.parsed = {"choice": 16, "unexpected string from provider": "fixture value must stay out of diagnostics"}
    with pytest.raises(StructuredOutputError) as rejected:
        validate_planner_reply(settled, {"open_16"})
    assert {(issue["field"], issue["type"]) for issue in rejected.value.issues} == {
        ("choice", "string_type"), ("<unknown>", "extra_forbidden"),
    }
