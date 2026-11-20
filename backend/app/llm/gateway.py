"""Model-agnostic LLMGateway with Anthropic Haiku/Sonnet 5.5, prompt caching, cost ledger & SpendGuard."""

from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar

import anthropic
from pydantic import BaseModel

from backend.app.config import get_settings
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
]

# Verified Nov 2026 Anthropic API pricing per 1M tokens (USD)
MODEL_PRICING_PER_MTOK: dict[str, dict[str, float]] = {
    "claude-haiku-5-5": {
        "input": 0.10,
        "input_over_100k": 0.50,
        "output": 0.50,
        "output_over_100k": 2.50,
        "cache_write_5m": 0.125,
        "cache_read": 0.01,
    },
    "claude-sonnet-5-5": {
        "input": 2.00,
        "input_over_100k": 2.00,
        "output": 10.00,
        "output_over_100k": 10.00,
        "cache_write_5m": 2.50,
        "cache_read": 0.10,
    },
    "claude-opus-5-5": {
        "input": 4.00,
        "input_over_100k": 4.00,
        "output": 20.00,
        "output_over_100k": 20.00,
        "cache_write_5m": 5.00,
        "cache_read": 0.20,
    },
}


class BudgetExceededError(RuntimeError):
    """Raised when a run or global experimentation spend ceiling would be exceeded."""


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


def calculate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> float:
    rates = MODEL_PRICING_PER_MTOK.get(model, MODEL_PRICING_PER_MTOK["claude-sonnet-5-5"])
    in_rate = rates["input_over_100k"] if input_tokens > 100_000 else rates["input"]
    out_rate = rates["output_over_100k"] if input_tokens > 100_000 else rates["output"]
    total = (
        (input_tokens / 1_000_000) * in_rate
        + (cache_write_tokens / 1_000_000) * rates["cache_write_5m"]
        + (cache_read_tokens / 1_000_000) * rates["cache_read"]
        + (output_tokens / 1_000_000) * out_rate
    )
    return round(total, 6)


class SpendTracker:
    """In-memory + DB-backed cumulative spend guardrail covering every bucket."""

    def __init__(self, experiment_cap_usd: float | None = None, run_cap_usd: float | None = None) -> None:
        settings = get_settings()
        self.experiment_cap_usd = experiment_cap_usd if experiment_cap_usd is not None else settings.max_experiment_budget_usd
        self.run_cap_usd = run_cap_usd if run_cap_usd is not None else settings.max_run_cost_usd
        self.total_experiment_usd: float = 0.0
        self.per_run_usd: dict[str, float] = {}
        self.entries: list[dict[str, Any]] = []

    def check_before_call(self, run_id: str | None, max_run_override: float | None = None) -> None:
        if self.total_experiment_usd >= self.experiment_cap_usd:
            raise BudgetExceededError(
                f"Global experimentation spend cap ${self.experiment_cap_usd:.2f} reached "
                f"(${self.total_experiment_usd:.4f} spent)."
            )
        if run_id:
            cap = max_run_override if max_run_override is not None else self.run_cap_usd
            spent = self.per_run_usd.get(run_id, 0.0)
            if spent >= cap:
                raise BudgetExceededError(
                    f"Run {run_id} spend cap ${cap:.2f} reached (${spent:.4f} spent)."
                )

    def record(
        self,
        *,
        org_id: str | None,
        run_id: str | None,
        bucket: CostBucket,
        result: LLMCallResult,
    ) -> None:
        self.total_experiment_usd += result.cost_usd
        if run_id:
            self.per_run_usd[run_id] = self.per_run_usd.get(run_id, 0.0) + result.cost_usd
        self.entries.append(
            {
                "org_id": org_id,
                "run_id": run_id,
                "provider": result.provider,
                "model": result.model,
                "bucket": bucket,
                "input_tokens": result.input_tokens,
                "cache_write_tokens": result.cache_write_tokens,
                "cache_read_tokens": result.cache_read_tokens,
                "output_tokens": result.output_tokens,
                "cost_usd": result.cost_usd,
                "latency_ms": result.latency_ms,
                "is_cached_replay": result.is_cached_replay,
            }
        )

    async def sync_from_db(self, run_id: str | None = None) -> None:
        """Load persisted LLM spend totals from PostgreSQL so caps survive process restarts."""
        from sqlalchemy import func, select

        from backend.app.db.models import LLMSpendLedger
        from backend.app.db.session import get_admin_session

        async with get_admin_session() as db:
            total = (
                await db.execute(select(func.coalesce(func.sum(LLMSpendLedger.cost_usd), 0)))
            ).scalar()
            self.total_experiment_usd = float(total or 0.0)
            if run_id:
                run_tot = (
                    await db.execute(
                        select(func.coalesce(func.sum(LLMSpendLedger.cost_usd), 0)).where(
                            LLMSpendLedger.run_id == uuid.UUID(run_id)
                        )
                    )
                ).scalar()
                self.per_run_usd[run_id] = float(run_tot or 0.0)

    async def persist_spend_entry(
        self,
        *,
        org_id: str | None,
        run_id: str | None,
        bucket: CostBucket,
        result: LLMCallResult,
    ) -> None:
        from backend.app.db.models import LLMSpendLedger
        from backend.app.db.session import get_admin_session

        async with get_admin_session() as db:
            db.add(
                LLMSpendLedger(
                    org_id=uuid.UUID(org_id) if org_id else None,
                    run_id=uuid.UUID(run_id) if run_id else None,
                    provider=result.provider,
                    model=result.model,
                    bucket=bucket,
                    input_tokens=result.input_tokens,
                    cache_write_tokens=result.cache_write_tokens,
                    cache_read_tokens=result.cache_read_tokens,
                    output_tokens=result.output_tokens,
                    cost_usd=result.cost_usd,
                    latency_ms=result.latency_ms,
                    is_cached_replay=result.is_cached_replay,
                )
            )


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

    def __init__(self, api_key: str) -> None:
        self._client = anthropic.AsyncAnthropic(api_key=api_key)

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

        system_blocks = [
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},
            }
        ]
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system_blocks,
            "messages": [{"role": "user", "content": content}],
        }
        if response_schema:
            kwargs["tools"] = [
                {
                    "name": "emit_structured_output",
                    "description": "Emit strictly schema-valid JSON output.",
                    "input_schema": response_schema,
                }
            ]
            kwargs["tool_choice"] = {"type": "tool", "name": "emit_structured_output"}

        resp = await self._client.messages.create(**kwargs)
        latency_ms = int((time.perf_counter() - t0) * 1000)

        parsed: dict[str, Any] | None = None
        text_parts: list[str] = []
        for block in resp.content:
            if getattr(block, "type", "") == "tool_use":
                parsed = dict(getattr(block, "input", {}) or {})
            elif getattr(block, "type", "") == "text":
                text_parts.append(str(getattr(block, "text", "")))

        usage = resp.usage
        in_tok = int(getattr(usage, "input_tokens", 0) or 0)
        cw_tok = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
        cr_tok = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        out_tok = int(getattr(usage, "output_tokens", 0) or 0)

        text_out = json.dumps(parsed) if parsed is not None else "\n".join(text_parts)
        return LLMCallResult(
            text=text_out,
            parsed=parsed,
            model=model,
            provider="anthropic",
            input_tokens=in_tok,
            cache_write_tokens=cw_tok,
            cache_read_tokens=cr_tok,
            output_tokens=out_tok,
            cost_usd=calculate_cost_usd(model, in_tok, out_tok, cw_tok, cr_tok),
            latency_ms=latency_ms,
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
    ) -> None:
        settings = get_settings()
        self._settings = settings
        self._adapter = adapter
        if self._adapter is None and settings.anthropic_api_key:
            self._adapter = AnthropicAdapter(settings.anthropic_api_key)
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
    ) -> tuple[T, LLMCallResult]:
        """Redact inputs, verify budget headroom, invoke adapter, and validate Pydantic output."""
        if self._adapter is None:
            raise RuntimeError(
                "No LLM API key configured (set ANTHROPIC_API_KEY in .env to execute live AI calls)."
            )

        self.spend_tracker.check_before_call(run_id, max_run_budget_override)

        safe_user = redact_text(user_text, extra_secrets)
        safe_sys = redact_text(system_prompt, extra_secrets)
        model = self.model_for_tier(tier)

        res = await self._adapter.complete(
            model=model,
            system_prompt=safe_sys,
            user_text=safe_user,
            image_png=image_png,
            response_schema=schema_model.model_json_schema(),
            max_tokens=max_tokens,
        )
        self.spend_tracker.record(org_id=org_id, run_id=run_id, bucket=bucket, result=res)
        payload = res.parsed if res.parsed is not None else json.loads(res.text)
        validated = schema_model.model_validate(payload)
        return validated, res
