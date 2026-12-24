from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace

import pytest
from backend.app.detectors.links import inspect_section_links
from backend.app.llm.gateway import LLMCallResult
from backend.app.llm.pricing import RequestEstimate
from backend.app.llm.spending import BudgetExceededError
from backend.app.orchestrator.coordination import DeterministicAdviser, Inspection, State, coordinate
from backend.evals.hierarchy_bridge import HAIKU, SONNET, PilotLedger, RelayError
from backend.evals.hierarchy_cases import CASES
from backend.evals.hierarchy_study import budget_bounds, validate_rendered_truth


@pytest.mark.asyncio
async def test_scope_reference_fencing_and_advisory_rejection():
    async def cancelled():
        return False

    visited = State("https://app.test/first", "First", 2)
    unattended = State("https://app.test/second", "Second", 4)
    rejected = State("https://different.test/locked", "Other scope", 20)
    calls = []

    async def execute(task, state):
        calls.append((task.task_id, state.url))
        return Inspection(({"sample": 1, "observed": True},))

    class BadAdviser:
        async def rank(self, objectives):
            assert all("url" not in task.model_dump() for task in objectives)
            return ["another-tenant-task"]

    common = dict(mode="sonnet", states=(visited, unattended, rejected), first_wave={"navigation": {visited.id}},
                  checks=("links",), execute=execute, cancel=cancelled, adviser=BadAdviser(),
                  trusted_origins={("https", "app.test", 443)})
    first = await coordinate(org_id="one", run_id="run", **common)
    second = await coordinate(org_id="two", run_id="run", **common)
    assert first.fallback == "invalid_advice"
    assert [url for _, url in calls[:2]] == [unattended.url, visited.url]
    assert all(record["status"] == "completed" for record in first.tasks)
    assert set(first.evidence).isdisjoint(second.evidence)
    assert all(ref in first.evidence for record in first.tasks for ref in record["evidence"])


@pytest.mark.asyncio
async def test_task_failure_isolation_and_budget_stop():
    async def cancelled():
        return False

    def state(i):
        return State(f"https://app.test/p{i}", str(i), i)

    async def execute(task, current):
        if current.controls == 3:
            raise TimeoutError()
        return Inspection(({"proof": True},))

    common = dict(mode="deterministic", org_id="org", run_id="run", states=tuple(state(i) for i in range(4)),
                  first_wave={}, checks=("links",), execute=execute, cancel=cancelled,
                  trusted_origins={("https", "app.test", 443)}, max_rounds=2)
    result = await coordinate(adviser=DeterministicAdviser(), **common)
    assert [task["round"] for task in result.tasks] == [1, 1, 2, 2]
    assert [task["status"] for task in result.tasks] == ["timed_out", "completed", "completed", "completed"]
    assert len(result.evidence) == 3

    class Underfunded:
        async def rank(self, objectives):
            raise BudgetExceededError("Budget gate")

    with pytest.raises(BudgetExceededError):
        await coordinate(adviser=Underfunded(), **common)


def test_ledger_keeps_pending_reservations_and_binds_model(tmp_path):
    assert sum(row["maximum_aggregate_micros"] for row in budget_bounds().values()) == 441_984
    ledger = PilotLedger(tmp_path / "study.sqlite3", "test")
    with pytest.raises(FileExistsError):
        PilotLedger(tmp_path / "study.sqlite3", "other")
    with pytest.raises(RelayError, match="token envelope"):
        ledger.reserve("morrow/legacy", HAIKU, RequestEstimate(12_801, 256, 3000))
    with pytest.raises(RelayError, match="aggregate"):
        ledger.reserve("morrow/legacy", HAIKU, RequestEstimate(12_800, 256, 500_001))
    attempt = ledger.reserve("morrow/sonnet", SONNET, RequestEstimate(6000, 256, 27_000))
    with pytest.raises(RelayError, match="aggregate"):
        ledger.reserve("loam/legacy", HAIKU, RequestEstimate(6000, 256, 2000))
    result = LLMCallResult(text="", parsed={}, model=SONNET, provider="anthropic", input_tokens=2000,
                           output_tokens=50, cache_write_tokens=0, cache_read_tokens=0, cost_usd=float(Decimal("0.0045")),
                           latency_ms=10, stop_reason="tool_use")
    ledger.settle(attempt, result)
    assert ledger.receipts()[0]["actual"] == 4500
    with pytest.raises(RelayError, match="aggregate"):
        ledger.reserve("morrow/sonnet", SONNET, RequestEstimate(6000, 256, 27_000))


def test_continuation_reuses_authorization_and_rejects_replay(tmp_path):
    original = PilotLedger(tmp_path / "study.sqlite3", "test")
    estimate = RequestEstimate(6000, 256, 2000)
    attempt = original.reserve("morrow/legacy", HAIKU, estimate)
    options = dict(excluded=frozenset({"morrow"}), remaining=frozenset({"loam", "silva"}),
                   worst_cost=294_656, worst_count=74)
    with pytest.raises(RelayError, match="unresolved"):
        PilotLedger.continue_untouched(original.path, "test", "remaining", **options)
    original.settle(attempt, LLMCallResult(text="", parsed={}, model=HAIKU, provider="anthropic", input_tokens=1000,
                                          output_tokens=50, cache_write_tokens=0, cache_read_tokens=0, cost_usd=0.000125,
                                          latency_ms=10, stop_reason="tool_use"))
    with pytest.raises(RelayError, match="original authorization"):
        PilotLedger.continue_untouched(original.path, "test", "remaining", **{**options, "worst_cost": 500_000})
    continued = PilotLedger.continue_untouched(original.path, "test", "remaining", **options)
    with pytest.raises(RelayError, match="outside"):
        continued.reserve("morrow/sonnet", SONNET, estimate)
    with pytest.raises(RelayError, match="already started"):
        PilotLedger.continue_untouched(original.path, "test", "remaining", **options)
    assert continued.reserve("loam/legacy", HAIKU, estimate) == attempt + 1
    assert len(original.receipts()) == 2


def test_frozen_truth_gate_rejects_self_target_annotated_as_missing():
    morrow, loam, silva = CASES
    validate_rendered_truth((morrow, silva))
    with pytest.raises(RelayError, match="destinations differ.*loam"):
        validate_rendered_truth((loam,))


@pytest.mark.asyncio
async def test_link_investigation_does_not_count_an_already_current_fragment(monkeypatch):
    source = "https://app.test/guide#current"

    class Page:
        async def goto(self, url, **_):
            self.url = url
            return SimpleNamespace(status=200)

        async def wait_for_load_state(self, *_args, **_kwargs):
            pass

        async def wait_for_timeout(self, _):
            pass

        async def inner_text(self, **_):
            return "Guide"

        def locator(self, _):
            return self

        def nth(self, index):
            self.target = ("current", "missing", "intercepted")[index]
            return self

        async def count(self):
            return 1

        async def get_attribute(self, name):
            return f"#{self.target}" if name == "href" else None

        async def click(self, **_):
            if self.target != "intercepted":
                self.url = self.url.split("#")[0] + f"#{self.target}"

        async def evaluate(self, _):
            return [{"control": label, "index": index, "present": False, "target": label, "href": f"#{label}", "label": label}
                    for index, label in enumerate(("current", "missing", "intercepted"))]

    @asynccontextmanager
    async def open_session(_):
        yield SimpleNamespace(page=Page())

    monkeypatch.setattr("backend.app.detectors.links.get_browser_pool", lambda: SimpleNamespace(open_session=open_session))
    evidence, findings = await inspect_section_links(run_id="run", url=source, task_id="find-guide-sections")
    assert [item["controls"][0]["route_check"] for item in evidence] == ["already_current", "already_current"]
    assert [item["controls"][2]["route_check"] for item in evidence] == ["inconclusive", "inconclusive"]
    assert [finding.evidence_detail["target"] for finding in findings] == ["missing"]
