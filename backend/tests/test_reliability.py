import asyncio
from types import SimpleNamespace

import pytest
from backend.app.browser import resources
from backend.app.llm.gateway import AnthropicAdapter
from backend.app.llm.structured import StructuredOutputError, validate_output
from backend.evals.reliability import Navigation, navigation_contract, review_contract, run_trial
from backend.evals.usability_fixtures import SCENARIOS
from backend.evals.usability_validation import Choice as MeasuredChoice


def test_strict_decisions_normalize_only_unambiguous_display_fields():
    assert validate_output(MeasuredChoice, {"action": " Activate ", "control": "2", "reason": "x" * 200},
                           enum_fields={"action": frozenset({"activate"})}, numeric_fields=("control",),
                           short_notes={"reason": 160}).control == 2
    with pytest.raises(StructuredOutputError) as raised:
        validate_output(MeasuredChoice, {"action": "activate", "control": 2.5, "private-content": "not retained"})
    assert [{"field": item["field"], "type": item["type"]} for item in raised.value.issues] == [{"field": "control", "type": "int_type"},
                                  {"field": "<unknown>", "type": "extra_forbidden"}]
    assert "not retained" not in str(raised.value)
    with pytest.raises(StructuredOutputError):
        validate_output(MeasuredChoice, {"action": "activate", "control": True})


def test_decision_contract_rejects_unbound_shortcuts_and_reviewer_echoes():
    controls = [{"number": 1, "shortcut": "Alt+h"}, {"number": 2, "shortcut": ""},
                {"number": 3, "shortcut": "Alt+c", "repeated": True}]
    choices, schema = navigation_contract(controls, "power")
    assert schema["required"] == ["choice"]
    assert schema["properties"]["choice"]["enum"] == list(choices)
    assert choices["shortcut_1"] == ("shortcut", 1)
    assert "shortcut_2" not in choices and "activate_3" not in choices
    novice, _ = navigation_contract([{"number": 1, "shortcut": "Alt+h"}], "novice")
    assert "shortcut_1" not in novice
    hops, schema = review_contract([{"reference": "the-stable-element", "destination": "Observed title"}])
    assert hops == {"h1": "the-stable-element"}
    observation = schema["$defs"]["NavigationObservation"]
    assert observation["required"] == ["hop", "detail"]
    assert observation["properties"]["hop"]["enum"] == ["h1"]


@pytest.mark.asyncio
async def test_strict_provider_contract_keeps_usage_for_unusable_tool_output(monkeypatch):
    adapter = AnthropicAdapter("synthetic-offline", strict_tool=True, cache_system_prompt=False)
    invocations = []

    async def complete(**kwargs):
        invocations.append(kwargs)
        return SimpleNamespace(model="claude-haiku-5-5", stop_reason="max_tokens",
                               content=[SimpleNamespace(type="tool_use", name="emit_structured_output", input={"choice": "activate_1"})],
                               usage=SimpleNamespace(input_tokens=123, output_tokens=45))

    monkeypatch.setattr(adapter._client.messages, "create", complete)
    try:
        schema = adapter.strict_schema(Navigation.model_json_schema())
        outcome = await adapter.complete(model="claude-haiku-5-5", system_prompt="fixture", user_text="fixture",
                                         image_png=None, response_schema=schema, max_tokens=384)
    finally:
        await adapter.close()
    assert len(invocations) == 1 and invocations[0]["tools"][0]["strict"] is True
    assert invocations[0]["tool_choice"]["disable_parallel_tool_use"] is True
    assert outcome.parsed is None and outcome.stop_reason == "max_tokens"
    assert outcome.input_tokens == 123 and outcome.output_tokens == 45


@pytest.mark.asyncio
async def test_browser_slots_reduce_concurrency_without_evicting_active_contexts(monkeypatch):
    current = [1600 * resources.MIB]
    monkeypatch.setattr(resources, "available_memory", lambda: current[0])
    slots = resources.BrowserSlots(8)
    await slots.acquire(wait_seconds=0)
    await slots.acquire(wait_seconds=0)
    current[0] = 940 * resources.MIB
    with pytest.raises(resources.BrowserCapacityError):
        await slots.acquire(wait_seconds=0)
    assert slots.active == 2
    slots.release()
    slots.release()
    current[0] = 1200 * resources.MIB
    await slots.acquire(wait_seconds=0)
    assert slots.active == 1


@pytest.mark.asyncio
async def test_schema_failure_is_local_and_visited_page_evidence_survives():
    class RecordedDecisions:
        def __init__(self):
            self.halt = asyncio.Event()
            self.requests = []

        async def request(self, trial, step, schema, system, payload, receipts):
            self.requests.append((trial, step))
            if schema["title"] == "Review":
                findings = [{"detail": "A submitted claim without a usable route"}] if "harbor" in trial else []
                return SimpleNamespace(parsed={"findings": findings})
            if "harbor" in trial and step == 3:
                return SimpleNamespace(parsed={"choice": "shortcut_2"})
            return SimpleNamespace(parsed={"choice": "activate_1" if step < 4 else "finish",
                                           "answer": "Cedar Desk closes at 3:25 pm"})

    provider = RecordedDecisions()
    first = await run_trial(SCENARIOS[0], "novice", provider, "preflight")
    assert first["termination"] == "invalid_response" and not first["verified"]
    assert first["validation_failure"]["issues"] == [{"field": "choice", "type": "not_offered"}]
    assert [step for _, step in provider.requests].count(3) == 1
    assert not provider.halt.is_set()
    assert first["confirmed"] == ["harbor.silent-retry", "harbor.unnamed-feedback"]
    assert any(not proof["no_effect"] for proof in first["diagnostic_probes"])
    assert sum(result["defect"] is None for result in first["claims"]) == 1
    second = await run_trial(SCENARIOS[1], "novice", provider, "preflight")
    assert second["verified"] and not second["claims"] and second["error"] is None
