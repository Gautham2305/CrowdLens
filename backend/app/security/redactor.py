"""Multi-layer secret, token, and PII redaction across text, HARs, logs, and screenshots."""

from __future__ import annotations

import io
import re
from collections.abc import Iterable
from typing import Any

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
        if "postData" in req and isinstance(req["postData"], dict):
            if "text" in req["postData"]:
                req["postData"]["text"] = redact_text(str(req["postData"]["text"]), secret_list)
        if "url" in req:
            req["url"] = redact_text(str(req["url"]), secret_list)

        if "headers" in res:
            res["headers"] = _scrub_headers(res["headers"])
        if "cookies" in res:
            res["cookies"] = [{"name": c.get("name", ""), "value": "[REDACTED]"} for c in res["cookies"]]
        if "content" in res and isinstance(res["content"], dict) and "text" in res["content"]:
            res["content"]["text"] = redact_text(str(res["content"]["text"]), secret_list)

    return har_data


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
