"""Multi-layer secret, token, and PII redaction across text, HARs, logs, and screenshots."""

from __future__ import annotations

import io
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from PIL import Image, ImageDraw

SENSITIVE_HEADER_NAMES = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-auth-token",
    "x-csrf-token",
    "x-xsrf-token",
}

TOKEN_PATTERNS = [
    re.compile(r"(sk_(?:live|test)_[0-9A-Za-z]{10,})"),
    re.compile(r"(whop_[0-9A-Za-z_-]{12,})"),
    re.compile(r"(ws_[0-9A-Za-z_-]{10,})"),
    re.compile(r"(sk-ant-[0-9A-Za-z_-]{12,})"),
    re.compile(r"(Bearer\s+[A-Za-z0-9._-]{16,})", re.IGNORECASE),
    re.compile(r"\b(\d{4}[-\s]?\d{4}[-\s]?\d{4}[-\s]?\d{4})\b"),
]


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub known secret patterns and runtime decrypted credentials from text."""
    out = text
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[REDACTED_SECRET]")
    for pat in TOKEN_PATTERNS:
        out = pat.sub("[REDACTED_TOKEN]", out)
    return out


def redact_evidence_url(url: str, extra_secrets: Iterable[str] = ()) -> str:
    """Keep the route for diagnostics without userinfo, query values or fragments."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
        return redact_text(urlunsplit((parsed.scheme, host, parsed.path, "", "")), extra_secrets)
    except ValueError:
        return "[invalid URL]"


_EMBEDDED_URL = re.compile(r"https?://[^\s<>\"']+", flags=re.IGNORECASE)
_PRIVATE_FIELDS = {
    "authorization", "cookie", "cookies", "password", "secret", "token", "input_value",
    "postdata", "querystring", "body", "html", "innerhtml", "outerhtml", "storage_state",
}


def redact_evidence(value: Any, extra_secrets: tuple[str, ...] = ()) -> Any:
    """Sanitize textual evidence before it reaches storage or an export."""
    if isinstance(value, str):
        without_url_values = _EMBEDDED_URL.sub(lambda match: redact_evidence_url(match[0], extra_secrets), value)
        return redact_text(without_url_values, extra_secrets)
    if isinstance(value, dict):
        return {
            redact_text(str(key), extra_secrets): (
                "[REDACTED]" if str(key).lower() in _PRIVATE_FIELDS else redact_evidence(item, extra_secrets)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_evidence(item, extra_secrets) for item in value]
    return value


_ATTEMPT_UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")


def redact_session_memory(memory: dict[str, Any], extra_secrets: tuple[str, ...] = ()) -> dict[str, Any]:
    """Scrub journey memory while preserving worker-issued ledger correlation."""
    cleaned = redact_evidence(memory, extra_secrets)
    # The runtime supplies this list from its trusted provider receipts. The
    # text scrubber can mistake the last 4+12 digits of a UUID for card data.
    # Free text and all other values still use the normal redaction policy.
    for raw, redacted in zip(memory.get("model_routing", []), cleaned.get("model_routing", []), strict=False):
        attempt_id = raw.get("attempt_id")
        if (isinstance(attempt_id, str) and _ATTEMPT_UUID.fullmatch(attempt_id)
                and not any(secret and len(secret) >= 4 and secret in attempt_id for secret in extra_secrets)):
            redacted["attempt_id"] = attempt_id
    return cleaned


def redact_har_dict(har_data: dict[str, Any], extra_secrets: Iterable[str] = ()) -> dict[str, Any]:
    """Deep-scrub sensitive headers, cookies, postData, and secret strings from HAR JSON."""
    secret_list = [s for s in extra_secrets if s and len(s) >= 4]

    def _scrub_headers(headers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        cleaned = []
        for h in headers:
            name = str(h.get("name", ""))
            if name.lower() in SENSITIVE_HEADER_NAMES:
                cleaned.append({"name": name, "value": "[REDACTED]"})
            else:
                cleaned.append({"name": name, "value": redact_text(str(h.get("value", "")), secret_list)})
        return cleaned

    log = har_data.get("log", {})
    for entry in log.get("entries", []):
        req = entry.get("request", {})
        res = entry.get("response", {})
        if "headers" in req:
            req["headers"] = _scrub_headers(req["headers"])
        if "cookies" in req:
            req["cookies"] = [{"name": c.get("name", ""), "value": "[REDACTED]"} for c in req["cookies"]]
        req.pop("postData", None)
        req.pop("queryString", None)
        if "url" in req:
            req["url"] = redact_evidence_url(str(req["url"]), secret_list)

        if "headers" in res:
            res["headers"] = _scrub_headers(res["headers"])
        if "cookies" in res:
            res["cookies"] = [{"name": c.get("name", ""), "value": "[REDACTED]"} for c in res["cookies"]]
        if isinstance(res.get("content"), dict):
            res["content"].pop("text", None)
        if res.get("redirectURL"):
            res["redirectURL"] = redact_evidence_url(str(res["redirectURL"]), secret_list)

    return redact_evidence(har_data, tuple(secret_list))


def mask_screenshot_boxes(
    png_bytes: bytes, sensitive_boxes: list[tuple[int, int, int, int]]
) -> bytes:
    """Black out password / payment / sensitive bounding boxes directly in screenshot pixels."""
    if not sensitive_boxes:
        return png_bytes
    img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    draw = ImageDraw.Draw(img)
    for x, y, w, h in sensitive_boxes:
        if w > 0 and h > 0:
            draw.rectangle([x, y, x + w, y + h], fill=(12, 14, 18, 255))
            draw.text((x + 4, y + 2), "REDACTED", fill=(180, 188, 200, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
