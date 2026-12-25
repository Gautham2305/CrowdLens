"""Versioned Claude Messages list rates and conservative local usage estimates."""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Any

from PIL import Image

TARIFF_VERSION = "anthropic-standard-2026-12-02"
MICROS_PER_DOLLAR = 1_000_000
MAX_OUTPUT_TOKENS = 4096
CONTEXT_WINDOW = 1_000_000


@dataclass(frozen=True)
class Rates:
    input: Decimal
    output: Decimal
    write_5m: Decimal
    write_1h: Decimal
    read: Decimal


def _rates(values: str) -> Rates:
    return Rates(*map(Decimal, values.split()))


def _one_rate(values: str) -> tuple[Rates, Rates]:
    return _rates(values), _rates(values)


# USD per MTok is numerically equal to microdollars per token.
# When prices change, add a version and keep the old ones: a request is settled at the prices it started with.
TARIFFS: dict[str, dict[str, tuple[Rates, Rates]]] = {
    "anthropic-standard-2026-12-02": {
        "claude-haiku-5-5": (
            _rates("0.10 0.50 0.125 0.20 0.01"), _rates("0.50 2.50 0.625 1.00 0.05"),
        ),
        "claude-sonnet-5-5": _one_rate("2 10 2.50 4 0.10"),
        "claude-opus-5-5": _one_rate("4 20 5 8 0.20"),
    },
}
MODEL_PRICES = TARIFFS[TARIFF_VERSION]


def rates_for(model: str, total_input: int, tariff: str | None = None) -> Rates:
    prices = TARIFFS.get(tariff or TARIFF_VERSION, {})
    if model not in prices:
        raise ValueError("No verified Anthropic tariff for the configured model.")
    return prices[model][int(total_input > 100_000)]


def usage_micros(
    model: str, input_tokens: int, output_tokens: int, cache_write_tokens: int = 0,
    cache_read_tokens: int = 0, cache_write_1h_tokens: int = 0, tariff: str | None = None,
) -> int:
    if min(input_tokens, output_tokens, cache_write_tokens, cache_read_tokens, cache_write_1h_tokens) < 0:
        raise ValueError("Provider usage cannot be negative.")
    if cache_write_1h_tokens > cache_write_tokens:
        raise ValueError("Provider cache usage does not reconcile.")
    rate = rates_for(model, input_tokens + cache_write_tokens + cache_read_tokens, tariff)
    total = (
        input_tokens * rate.input + output_tokens * rate.output + cache_read_tokens * rate.read
        + (cache_write_tokens - cache_write_1h_tokens) * rate.write_5m + cache_write_1h_tokens * rate.write_1h
    )
    return int(total.to_integral_value(rounding=ROUND_CEILING))


@dataclass(frozen=True)
class RequestEstimate:
    input_tokens: int
    output_tokens: int
    micros: int


def estimate_request(
    model: str, system: str, user: str, schema: dict[str, Any], image_png: bytes | None, output_limit: int, *, cache_ttl: str = "1h",
) -> RequestEstimate:
    if not 1 <= output_limit <= MAX_OUTPUT_TOKENS:
        raise ValueError(f"Requests must cap output at 1 to {MAX_OUTPUT_TOKENS} tokens.")
    # Count serialized bytes and leave extra room for framing and provider-added
    # instructions. Vision uses a denser pixel allowance than the published estimate.
    payload = json.dumps([system, user, schema], ensure_ascii=True, separators=(",", ":"))
    # ensure_ascii serializes every character to one byte or an escaped sequence.
    # Retain at least one token per serialized byte and 4096 tokens for provider framing.
    input_ceiling = len(payload) + 4096
    if image_png is not None:
        if not image_png or len(image_png) > 16 * 1024 * 1024:
            raise ValueError("Unsupported image size for spend estimation.")
        with Image.open(io.BytesIO(image_png)) as image:
            if image.format != "PNG" or image.width > 4096 or image.height > 4096:
                raise ValueError("Unsupported image format or dimensions for spend estimation.")
            input_ceiling += (image.width * image.height + 127) // 128 + 1024
    if input_ceiling + output_limit > CONTEXT_WINDOW:
        raise ValueError("Request exceeds the supported context window.")
    return estimate_from_token_limits(model, input_ceiling, output_limit, cache_ttl=cache_ttl)


def estimate_from_token_limits(model: str, input_ceiling: int, output_limit: int, *, cache_ttl: str = "1h") -> RequestEstimate:
    if not 1 <= output_limit <= MAX_OUTPUT_TOKENS or not 0 < input_ceiling <= CONTEXT_WINDOW - output_limit:
        raise ValueError("Invalid spending-estimate token limits.")
    rate = rates_for(model, input_ceiling)
    exposure = {"none": rate.input, "5m": max(rate.input, rate.write_5m),
                "1h": max(rate.input, rate.write_5m, rate.write_1h)}[cache_ttl]
    micros = int((input_ceiling * exposure + output_limit * rate.output).to_integral_value(rounding=ROUND_CEILING))
    return RequestEstimate(input_ceiling, output_limit, micros)
