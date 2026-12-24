import pytest

from backend.app.config import Settings
from backend.app.llm.gateway import LLMCallResult
from backend.app.llm.pricing import RequestEstimate
from backend.evals.launch_product import CAP, MODEL, OUTPUT, LaunchStop, Ledger, request_fields


def test_new_budget_holds_ambiguous_attempts_then_allows_only_settled_headroom(tmp_path):
    path = tmp_path / "launch.sqlite3"
    ledger = Ledger(path, "approved")
    amount = RequestEstimate(1000, OUTPUT, CAP)
    ident = ledger.reserve("cohort/cyberchef", amount)
    with pytest.raises(LaunchStop, match="cannot fund"):
        ledger.reserve("cohort/todomvc", RequestEstimate(1000, OUTPUT, 1))
    with pytest.raises(LaunchStop, match="unresolved"):
        Ledger(path, "approved")
    result = LLMCallResult(text="", parsed={}, model=MODEL, provider="anthropic", input_tokens=1000,
                           output_tokens=20, cache_read_tokens=0, cache_write_tokens=0, latency_ms=10,
                           cost_usd=0.00011)
    assert ledger.complete(ident, result=result) == 110
    with pytest.raises(LaunchStop, match="cannot fund"):
        ledger.reserve("cohort/todomvc", RequestEstimate(1000, OUTPUT, CAP - 109))
    assert Ledger(path, "approved").reserve("workload/cyberchef", RequestEstimate(1000, OUTPUT, CAP - 110)) == 2


def test_navigation_scope_and_production_storage_fail_closed():
    positive = {"operation": "infer", "system": "You are simulating persona 'Reader'.",
                "prompt": "Step 1/4 | URL: http://127.0.0.1:8765/index.html | Frustration: 0.00"}
    assert request_fields(positive)[1] == positive["prompt"]
    with pytest.raises(LaunchStop, match="local scope"):
        request_fields({**positive, "prompt": positive["prompt"].replace("127.0.0.1:8765", "external.invalid")})
    with pytest.raises(RuntimeError, match="implemented local filesystem store"):
        Settings(app_env="production", storage_backend="s3").validate_production_readiness()
