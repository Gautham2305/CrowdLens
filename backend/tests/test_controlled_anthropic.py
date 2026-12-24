"""Synthetic use of the durable one-shot provider experiment journal."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import httpx2
import pytest
from backend.app.agent.runtime import LegalActionChoice
from backend.app.llm.gateway import AnthropicAdapter, LLMCallResult
from backend.app.orchestrator.coordination import Advice
from backend.evals.controlled_anthropic import CAP_MICROS, _read_anthropic_key, reserve, settle

MODEL = "claude-haiku-5-5"


def receipt(output_tokens: int) -> LLMCallResult:
    return LLMCallResult(
        text="", parsed=None, model=MODEL, provider="anthropic", input_tokens=500, cache_write_tokens=0,
        cache_read_tokens=0, output_tokens=output_tokens, cost_usd=0.0, latency_ms=42,
    )


def test_reservation_survives_interruption_and_cannot_be_reopened(tmp_path):
    path = tmp_path / "receipt.sqlite"
    with pytest.raises(RuntimeError, match="ceiling"):
        reserve(path, MODEL, CAP_MICROS + 1, 10_000)
    assert not path.exists()
    reserve(path, MODEL, 2_000, 10_000)
    with pytest.raises(RuntimeError, match="already contains"):
        reserve(path, MODEL, 2_000, 10_000)
    stats = settle(path, MODEL, receipt(100))
    assert stats["list_rate_cost_usd"] == 0.0001
    assert stats["provider_latency_ms"] == 42
    with pytest.raises(RuntimeError, match="already contains"):
        reserve(path, MODEL, 2_000, 10_000)


def test_overrun_is_recorded_before_abort(tmp_path):
    path = tmp_path / "receipt.sqlite"
    reserve(path, MODEL, 2_000, 10_000)
    with pytest.raises(RuntimeError, match="exceeded"):
        settle(path, MODEL, receipt(300))
    with closing(sqlite3.connect(path)) as db:
        status, data = db.execute("SELECT state, receipt FROM experiment").fetchone()
    assert status == "overrun"
    assert '"output_tokens": 300' in data


def test_pre_dispatch_reconciliation_can_claim_only_the_same_reservation_once(tmp_path):
    path = tmp_path / "receipt.sqlite"
    reserve(path, MODEL, 2_000, 10_000)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE experiment SET state = 'pre_dispatch_failed' WHERE id = 1")
    with pytest.raises(RuntimeError, match="already contains"):
        reserve(path, MODEL, 2_000, 10_000)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO pre_dispatch_reconciliations VALUES (1, 'Synthetic local setup failure')")
    with pytest.raises(RuntimeError, match="already contains"):
        reserve(path, MODEL, 2_001, 10_000)
    reserve(path, MODEL, 2_000, 10_000)
    with pytest.raises(RuntimeError, match="already contains"):
        reserve(path, MODEL, 2_000, 10_000)


def test_dotenv_reader_loads_only_one_literal_anthropic_key(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-ambient-value")
    config = tmp_path / "fixture.env"
    config.write_text('OTHER_SETTING="synthetic-other-value"\nexport ANTHROPIC_API_KEY="synthetic-pilot-value" # comment\n')
    assert _read_anthropic_key(config) == "synthetic-pilot-value"


@pytest.mark.parametrize("contents", ["UNRELATED=example\n", "ANTHROPIC_API_KEY=one\nANTHROPIC_API_KEY=two\n"])
def test_dotenv_reader_rejects_missing_or_duplicate_keys(tmp_path, contents):
    config = tmp_path / "fixture.env"
    config.write_text(contents)
    with pytest.raises(RuntimeError, match="Expected one valid"):
        _read_anthropic_key(config)


@pytest.mark.asyncio
async def test_anthropic_client_can_initialize_with_pilot_transport():
    adapter = AnthropicAdapter("synthetic-offline-value", cache_system_prompt=False, timeout=25.0)
    try:
        assert adapter._client.max_retries == 0
        assert not adapter._client._client.follow_redirects
        assert not adapter._client._client.trust_env
    finally:
        await adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["end_turn", "max_tokens", "refusal"])
async def test_sonnet_advice_uses_native_json_with_a_single_request(monkeypatch, stop_reason):
    model = "claude-sonnet-5-5"
    advice = {"task_ids": ["observed-task"]}
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx2.Response(200, json={"id": "msg_offline", "type": "message", "role": "assistant", "model": model,
                                        "content": [{"type": "text", "text": json.dumps(advice)}],
                                        "stop_reason": stop_reason, "usage": {"input_tokens": 40, "output_tokens": 12}})

    def mock_client(**kwargs):
        return httpx2.AsyncClient(transport=httpx2.MockTransport(respond), **kwargs)

    monkeypatch.setattr("backend.app.llm.gateway.anthropic.DefaultAsyncHttpxClient", mock_client)
    adapter = AnthropicAdapter("synthetic-offline-value", strict_tool=True, cache_system_prompt=False)
    try:
        result = await adapter.complete(model=model, system_prompt="Rank objectives", user_text="An observed task",
                                        image_png=None, response_schema=Advice.model_json_schema(), max_tokens=256)
    finally:
        await adapter.close()
    request, = requests
    assert request["max_tokens"] == 256 and "tools" not in request and "tool_choice" not in request
    assert "thinking" not in request
    assert request["output_config"]["format"]["type"] == "json_schema"
    assert request["output_config"]["format"]["schema"]["additionalProperties"] is False
    if stop_reason == "end_turn":
        assert Advice.model_validate(result.parsed).task_ids == ["observed-task"]
    else:
        assert result.parsed is None and result.text == ""
    assert result.input_tokens == 40 and result.output_tokens == 12


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name,stop_reason", [("emit_structured_output", "tool_use"),
                                                     ("emit_structured_output", "refusal"), ("wrong_tool", "tool_use")])
async def test_haiku_wire_uses_one_strict_enum_bound_tool(monkeypatch, tool_name, stop_reason):
    model = "claude-haiku-5-5"
    choice = {"choice": "open_0", "rationale": "Visible link"}
    payload = LegalActionChoice.model_json_schema()
    payload["properties"]["choice"]["enum"] = ["open_0", "finish"]
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx2.Response(200, json={"id": "msg_offline", "type": "message", "role": "assistant", "model": model,
                                        "content": [{"type": "text", "text": json.dumps(choice)},
                                                    {"type": "tool_use", "id": "toolu_offline", "name": tool_name, "input": choice}],
                                        "stop_reason": stop_reason, "usage": {"input_tokens": 40, "output_tokens": 12}})

    def mock_client(**kwargs):
        return httpx2.AsyncClient(transport=httpx2.MockTransport(respond), **kwargs)

    monkeypatch.setattr("backend.app.llm.gateway.anthropic.DefaultAsyncHttpxClient", mock_client)
    adapter = AnthropicAdapter("synthetic-offline-value", strict_tool=True, cache_system_prompt=False)
    try:
        result = await adapter.complete(model=model, system_prompt="Choose offered action", user_text="One link",
                                        image_png=None, response_schema=adapter.strict_schema(payload), max_tokens=256)
    finally:
        await adapter.close()
    request, = requests
    tool, = request["tools"]
    assert tool["strict"] and tool["input_schema"]["properties"]["choice"]["enum"] == ["open_0", "finish"]
    assert request["tool_choice"] == {"type": "tool", "name": "emit_structured_output", "disable_parallel_tool_use": True}
    assert request["max_tokens"] == 256 and "output_config" not in request
    if stop_reason == "tool_use" and tool_name == "emit_structured_output":
        assert result.parsed == choice
    else:
        assert result.parsed is None and result.text == ""
