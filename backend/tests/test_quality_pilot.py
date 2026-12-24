"""Quality profile spending and media gates use only local synthetic data."""

import base64
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend.app.llm.pricing import RequestEstimate, rates_for
from backend.app.perception.serializer import render_inference_layout
from backend.evals.intelligence_pilot import PilotStop
from backend.evals.quality_pilot import CAP, EXPECTED_CARRYOVER, LIMIT, PLAN, WORST_CASE, QualityLedger, validate_image


def reserved(role):
    model, inputs, outputs = PLAN[role]
    rate = rates_for(model, inputs)
    return RequestEstimate(inputs, outputs, int(inputs * rate.write_1h + outputs * rate.output))


def test_quality_envelope_counts_prior_pilot_and_worst_case_roles():
    assert LIMIT == 2 + 16 + 4
    assert sum(reserved(role).micros * count for role, count in (("master", 2), ("planner", 16), ("assist", 4))) == WORST_CASE
    assert EXPECTED_CARRYOVER + WORST_CASE < CAP


def test_new_role_concurrency_charges_prior_exposure_and_rejects_extra_attempts(tmp_path):
    cap = EXPECTED_CARRYOVER + reserved("planner").micros
    path = tmp_path / "quality.sqlite3"
    ledger = QualityLedger(path, "trial", cap=cap, carryover=EXPECTED_CARRYOVER)

    def reserve(_):
        try:
            return ledger.reserve("tiddlywiki/quality", 0, "planner", reserved("planner"))
        except PilotStop:
            return None

    with ThreadPoolExecutor(max_workers=6) as clients:
        accepted = [value for value in clients.map(reserve, range(12)) if value is not None]
    assert len(accepted) == 1
    with pytest.raises(PilotStop):
        ledger.settle(accepted[0], error=TimeoutError())
    assert ledger.rows()[0]["status"] == "ambiguous"
    assert ledger.rows()[0]["reserved"] + EXPECTED_CARRYOVER == cap
    with pytest.raises(PilotStop):
        ledger.reserve("todomvc/quality", 1, "assist", reserved("assist"))


def test_layout_only_envelope():
    image = render_inference_layout([], width=1280, height=800)
    assert validate_image(base64.b64encode(image).decode()) == image
    with pytest.raises(PilotStop):
        validate_image("x" * 121_000)
