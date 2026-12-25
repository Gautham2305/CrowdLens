"""Model-agnostic LLMGateway with Anthropic Haiku/Sonnet 5.5, prompt caching, cost ledger & SpendGuard."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar

import anthropic
from pydantic import BaseModel

from backend.app.config import get_settings
from backend.app.llm.pricing import MICROS_PER_DOLLAR, estimate_request, usage_micros
from backend.app.llm.spending import BudgetExceededError, mark_ambiguous, reserve_attempt, settle_attempt
from backend.app.llm.structured import StructuredOutputError, validate_output
from backend.app.security.redactor import redact_text

T = TypeVar("T", bound=BaseModel)

CostBucket = Literal[
    "discovery",
    "personas",
    "inference",
    "escalation",
    "retry",
    "cache_write",
    "cache_read",
    "judge",
    "interview",
    "report",
    "orchestration",
]

@dataclass
class LLMCallResult:
    text: str
    parsed: dict[str, Any] | None
    model: str
    provider: str
    input_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int
    is_cached_replay: bool = False
    cache_write_1h_tokens: int = 0
    provider_request_id: str | None = None
    stop_reason: str | None = None
    attempt_id: str | None = None


def calculate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_1h_tokens: int = 0,
) -> float:
    """Display the provider list-rate estimate. Admission uses integer microdollars."""
    return usage_micros(
        model, input_tokens, output_tokens, cache_write_tokens, cache_read_tokens, cache_write_1h_tokens,
    ) / MICROS_PER_DOLLAR


class SpendTracker:
    """Per-gateway telemetry mirror. Admission and settlement live in PostgreSQL."""

    def __init__(self) -> None:
        self.per_run_usd: dict[str, float] = {}

    def record(self, run_id: str | None, result: LLMCallResult) -> None:
        if run_id is not None:
            self.per_run_usd[run_id] = self.per_run_usd.get(run_id, 0.0) + result.cost_usd


class LLMProviderAdapter(Protocol):
    async def complete(
        self,
        *,
        model: str,
        system_prompt: str,
        user_text: str,
        image_png: bytes | None,
        response_schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> LLMCallResult: ...


class AnthropicAdapter:
    """Official Anthropic SDK adapter with ephemeral prompt caching and structured JSON enforcement."""

    def __init__(self, api_key: str, *, cache_system_prompt: bool = True, timeout: float = 60.0,
                 strict_tool: bool = False) -> None:
        self._cache_system_prompt = cache_system_prompt
        self._strict_tool = strict_tool
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key, base_url="https://api.anthropic.com", max_retries=0, timeout=timeout,
            http_client=anthropic.DefaultAsyncHttpxClient(trust_env=False, follow_redirects=False, timeout=timeout),
        )

    async def close(self) -> None:
        await self._client.close()

    @staticmethod
    def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
        return anthropic.transform_schema(schema)

    async def complete(
        self,
        *,
        model: str,
        system_prompt: str,
        user_text: str,
        image_png: bytes | None,
        response_schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> LLMCallResult:
        t0 = time.perf_counter()
        content: list[dict[str, Any]] = []
        if image_png:
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": base64.b64encode(image_png).decode("ascii"),
                    },
                }
            )
        content.append({"type": "text", "text": user_text})

        system_block: dict[str, Any] = {"type": "text", "text": system_prompt}
        if self._cache_system_prompt:
            system_block["cache_control"] = {"type": "ephemeral"}
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": [system_block],
            "messages": [{"role": "user", "content": content}],
        }
        native_json = response_schema is not None and model in {"claude-sonnet-5-5", "claude-opus-5-5"}
        strict_tools = self._strict_tool or bool(response_schema and response_schema.get("title") == "LegalActionChoice")
        if native_json and response_schema is not None:
            kwargs["output_config"] = {"format": {"type": "json_schema", "schema": self.strict_schema(response_schema)}}
        elif response_schema:
            kwargs["tools"] = [
                {
                    "name": "emit_structured_output",
                    "description": "Emit strictly schema-valid JSON output.",
                    "input_schema": response_schema,
                }
            ]
            choice: dict[str, Any] = {"type": "tool", "name": "emit_structured_output"}
            kwargs["tool_choice"] = choice
            if strict_tools:
                kwargs["tools"][0]["input_schema"] = self.strict_schema(response_schema)
                kwargs["tools"][0]["strict"] = True
                choice["disable_parallel_tool_use"] = True

        resp = await self._client.messages.create(**kwargs)
        latency_ms = int((time.perf_counter() - t0) * 1000)

        parsed: dict[str, Any] | None = None
        text_parts: list[str] = []
        matching_tools = 0
        for block in resp.content:
            if getattr(block, "type", "") == "tool_use":
                if not strict_tools or getattr(block, "name", None) == "emit_structured_output":
                    matching_tools += 1
                    tool_input = getattr(block, "input", None)
                    parsed = dict(tool_input) if isinstance(tool_input, dict) else None
            elif getattr(block, "type", "") == "text":
                text_parts.append(str(getattr(block, "text", "")))
        stop_reason = getattr(resp, "stop_reason", None)
        text_out = "\n".join(text_parts)
        if native_json:
            parsed = None
            if stop_reason == "end_turn" and not matching_tools:
                with contextlib.suppress(json.JSONDecodeError):
                    response_json = json.loads(text_out)
                    if isinstance(response_json, dict):
                        parsed = response_json
            # Keep rejected or truncated output out of the generic text parser.
            text_out = ""
        elif strict_tools and (matching_tools != 1 or stop_reason != "tool_use"):
            parsed = None
            text_out = ""

        usage = resp.usage
        in_tok = int(getattr(usage, "input_tokens", 0) or 0)
        cw_tok = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
        cr_tok = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        cw_1h = int(getattr(getattr(usage, "cache_creation", None), "ephemeral_1h_input_tokens", 0) or 0)
        out_tok = int(getattr(usage, "output_tokens", 0) or 0)

        return LLMCallResult(
            text=json.dumps(parsed) if parsed is not None else text_out,
            parsed=parsed,
            model=resp.model,
            provider="anthropic",
            input_tokens=in_tok,
            cache_write_tokens=cw_tok,
            cache_read_tokens=cr_tok,
            output_tokens=out_tok,
            cost_usd=calculate_cost_usd(resp.model, in_tok, out_tok, cw_tok, cr_tok, cw_1h),
            latency_ms=latency_ms,
            cache_write_1h_tokens=cw_1h,
            provider_request_id=getattr(resp, "_request_id", None),
            stop_reason=stop_reason,
        )


class OpenAICompatibleAdapter:
    """Provider-independent OpenAI-compatible HTTP adapter for fallback routing."""

    def __init__(self, api_key: str, base_url: str = "https://api.openai.com/v1") -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    async def complete(
        self,
        *,
        model: str,
        system_prompt: str,
        user_text: str,
        image_png: bytes | None,
        response_schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> LLMCallResult:
        import httpx

        t0 = time.perf_counter()
        user_content: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
        if image_png:
            b64 = base64.b64encode(image_png).decode("ascii")
            user_content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        if response_schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "structured_output", "schema": response_schema},
            }
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                f"{self._base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self._api_key}"},
                json=body,
            )
            resp.raise_for_status()
            data = resp.json()
        latency_ms = int((time.perf_counter() - t0) * 1000)
        msg_text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        in_tok = int(usage.get("prompt_tokens", 0))
        out_tok = int(usage.get("completion_tokens", 0))
        parsed = json.loads(msg_text) if response_schema else None
        return LLMCallResult(
            text=msg_text,
            parsed=parsed,
            model=model,
            provider="openai",
            input_tokens=in_tok,
            cache_write_tokens=0,
            cache_read_tokens=0,
            output_tokens=out_tok,
            cost_usd=round((in_tok / 1_000_000) * 1.5 + (out_tok / 1_000_000) * 6.0, 6),
            latency_ms=latency_ms,
        )


class GeminiAdapter:
    """Provider-independent Google Gemini REST API adapter."""

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    async def complete(
        self,
        *,
        model: str,
        system_prompt: str,
        user_text: str,
        image_png: bytes | None,
        response_schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> LLMCallResult:
        import httpx

        t0 = time.perf_counter()
        parts: list[dict[str, Any]] = [{"text": f"{system_prompt}\n\n{user_text}"}]
        if image_png:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "image/png",
                        "data": base64.b64encode(image_png).decode("ascii"),
                    }
                }
            )
        gen_cfg: dict[str, Any] = {"maxOutputTokens": max_tokens}
        if response_schema:
            gen_cfg["responseMimeType"] = "application/json"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(url, params={"key": self._api_key}, json={"contents": [{"parts": parts}], "generationConfig": gen_cfg})
            resp.raise_for_status()
            data = resp.json()
        latency_ms = int((time.perf_counter() - t0) * 1000)
        text_out = data["candidates"][0]["content"]["parts"][0]["text"]
        usage = data.get("usageMetadata", {})
        in_tok = int(usage.get("promptTokenCount", 0))
        out_tok = int(usage.get("candidatesTokenCount", 0))
        parsed = json.loads(text_out) if response_schema else None
        return LLMCallResult(
            text=text_out,
            parsed=parsed,
            model=model,
            provider="gemini",
            input_tokens=in_tok,
            cache_write_tokens=0,
            cache_read_tokens=0,
            output_tokens=out_tok,
            cost_usd=round((in_tok / 1_000_000) * 0.5 + (out_tok / 1_000_000) * 2.0, 6),
            latency_ms=latency_ms,
        )


class CassetteAdapter:
    """Deterministic cassette replay adapter exclusively for isolated APP_ENV=test suites."""

    def __init__(self, cassette_dir: Path, handler: Any | None = None) -> None:
        self.cassette_dir = cassette_dir
        self.cassette_dir.mkdir(parents=True, exist_ok=True)
        self.handler = handler

    async def complete(
        self,
        *,
        model: str,
        system_prompt: str,
        user_text: str,
        image_png: bytes | None,
        response_schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> LLMCallResult:
        if self.handler is not None:
            out = self.handler(model=model, system_prompt=system_prompt, user_text=user_text, image_png=image_png)
            parsed = out if isinstance(out, dict) else None
            text = json.dumps(out) if parsed is not None else str(out)
            return LLMCallResult(
                text=text,
                parsed=parsed,
                model=model,
                provider="cassette",
                input_tokens=len(user_text.split()) * 2,
                cache_write_tokens=0,
                cache_read_tokens=len(system_prompt.split()) * 2,
                output_tokens=max(40, len(text.split()) * 2),
                cost_usd=0.0,
                latency_ms=5,
                is_cached_replay=True,
            )

        digest = hashlib.sha256(f"{model}::{system_prompt[:200]}::{user_text}".encode()).hexdigest()[:16]
        cassette_file = self.cassette_dir / f"{digest}.json"
        if not cassette_file.exists():
            raise RuntimeError(f"Missing test cassette {cassette_file}")
        data = json.loads(cassette_file.read_text(encoding="utf-8"))
        return LLMCallResult(
            text=json.dumps(data),
            parsed=data if isinstance(data, dict) else None,
            model=model,
            provider="cassette",
            input_tokens=1000,
            cache_write_tokens=0,
            cache_read_tokens=2000,
            output_tokens=150,
            cost_usd=0.0,
            latency_ms=5,
            is_cached_replay=True,
        )


class LLMGateway:
    """Centralized gateway enforcing secret redaction, model routing, spend caps, and structured outputs."""

    def __init__(
        self,
        *,
        adapter: LLMProviderAdapter | None = None,
        spend_tracker: SpendTracker | None = None,
        use_configured_provider: bool = True,
    ) -> None:
        settings = get_settings()
        self._settings = settings
        self._adapter = adapter
        if self._adapter is None and use_configured_provider and settings.anthropic_api_key:
            if settings.app_env == "test":
                raise RuntimeError("Live inference is disabled in the test environment.")
            self._adapter = AnthropicAdapter(settings.anthropic_api_key, strict_tool=settings.unified_intelligence,
                                               cache_system_prompt=not settings.unified_intelligence)
        if isinstance(self._adapter, (OpenAICompatibleAdapter, GeminiAdapter)):
            raise RuntimeError("This provider has no verified spending tariff.")
        if settings.app_env == "test" and isinstance(self._adapter, AnthropicAdapter):
            raise RuntimeError("Live inference is disabled in the test environment.")
        self.spend_tracker = spend_tracker or SpendTracker()

    @property
    def is_live_configured(self) -> bool:
        return self._adapter is not None

    def model_for_tier(self, tier: Literal["fast", "smart"]) -> str:
        return self._settings.anthropic_model_fast if tier == "fast" else self._settings.anthropic_model_smart

    async def generate_structured(
        self,
        *,
        tier: Literal["fast", "smart"],
        bucket: CostBucket,
        system_prompt: str,
        user_text: str,
        schema_model: type[T],
        image_png: bytes | None = None,
        org_id: str | None = None,
        run_id: str | None = None,
        max_run_budget_override: float | None = None,
        extra_secrets: tuple[str, ...] = (),
        max_tokens: int = 1600,
        schema_override: dict[str, Any] | None = None,
        model_override: str | None = None,
    ) -> tuple[T, LLMCallResult]:
        """Redact inputs, verify budget headroom, invoke adapter, and validate Pydantic output."""
        if self._adapter is None:
            raise RuntimeError(
                "No LLM API key configured (set ANTHROPIC_API_KEY in .env to execute live AI calls)."
            )

        safe_user = redact_text(user_text, extra_secrets)
        safe_sys = redact_text(system_prompt, extra_secrets)
        if extra_secrets:
            image_png = None
        model = model_override or self.model_for_tier(tier)
        schema = schema_override if schema_override is not None else schema_model.model_json_schema()
        attempt_id = None
        if not isinstance(self._adapter, CassetteAdapter):
            cache_ttl = ("5m" if self._adapter._cache_system_prompt else "none") if type(self._adapter) is AnthropicAdapter else "1h"
            estimate = estimate_request(model, safe_sys, safe_user, schema, image_png, max_tokens, cache_ttl=cache_ttl)
            attempt_id = await reserve_attempt(
                org_id=org_id, run_id=run_id, model=model, bucket=bucket, estimate=estimate,
                run_budget_override=max_run_budget_override,
            )
        try:
            res = await self._adapter.complete(
                model=model, system_prompt=safe_sys, user_text=safe_user, image_png=image_png,
                response_schema=schema, max_tokens=max_tokens,
            )
            if attempt_id is not None:
                actual_micros, overrun = await settle_attempt(attempt_id, res)
                res.cost_usd = actual_micros / MICROS_PER_DOLLAR
                res.attempt_id = str(attempt_id)
                if overrun:
                    raise BudgetExceededError("Provider usage exceeded the admitted estimate.")
        except (Exception, asyncio.CancelledError) as exc:
            if attempt_id is not None:
                with contextlib.suppress(Exception):
                    await mark_ambiguous(attempt_id, getattr(exc, "request_id", None))
            raise
        self.spend_tracker.record(run_id, res)
        payload = res.parsed
        if payload is None:
            with contextlib.suppress(json.JSONDecodeError):
                payload = json.loads(res.text)
        try:
            if bucket in {"inference", "escalation", "orchestration"} or model_override is not None:
                validated = validate_output(schema_model, payload, numeric_fields=("element_index",),
                                            short_notes={"think_aloud": 500, "rationale": 250 if schema_model.__name__ == "LegalActionChoice" else 400})
            else:
                validated = schema_model.model_validate(payload)
        except StructuredOutputError as exc:
            exc.correlation = {"model": model, "attempt_id": str(attempt_id or "offline")}
            request = res.provider_request_id
            if isinstance(request, str) and request.startswith("req_") and request[4:].replace("-", "").replace("_", "").isalnum() and len(request) <= 128:
                exc.correlation["provider_request_id"] = request
            if res.stop_reason in {"tool_use", "end_turn", "max_tokens", "refusal", "stop_sequence"}:
                exc.correlation["stop_reason"] = res.stop_reason
            raise
        return validated, res
