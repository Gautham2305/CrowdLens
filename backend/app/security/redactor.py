"""Multi-layer secret, token, and PII redaction across text, HARs, logs, and screenshots."""

from __future__ import annotations

import io
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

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

# Reserved domains (RFC 2606) cannot belong to a person, so the sample data that a persona types stays readable.
# A match may start only where a word starts. Otherwise a long word on a page costs the square of its length.
_EMAIL = re.compile(r"(?<![A-Z0-9._%+-])[A-Z0-9._%+-]+@(?!(?:[A-Z0-9-]+\.)*(?:example\.(?:com|org|net)|example|test|invalid)\b)"
                    r"(?:[A-Z0-9-]+\.)+(?!(?:png|jpe?g|gif|svg|webp|avif|css|js)\b)[A-Z]{2,24}\b", re.IGNORECASE)
_GAP = r"[ \u00a0.-]"
_PHONES = re.compile("|".join((
    rf"(?<![\w.+/-])(?:\+?1{_GAP}?)?(?:\(\d{{3}}\){_GAP}?|\d{{3}}{_GAP})\d{{3}}{_GAP}\d{{4}}(?![\w-])",
    r"(?<![\w.+/-])\+\d(?:[ \u00a0().-]{0,2}\d){7,14}(?!\w)",
    rf"(?<![\w.+/-])0\d{{2,4}}{_GAP}\d{{3,4}}{_GAP}?\d{{3,4}}(?![\w-])",
    r"(?<![\w.+/-])[6-9]\d{4} \d{5}(?![\w-])",
    r"(?<=tel:)[+\d().-]{6,}",
)))
_NATIONAL_ID = re.compile(r"(?<![\w-])\d{3}-\d{2}-\d{4}(?![\w-])")


_SECRET_NAME = re.compile(r"sess|sid\b|auth|token|csrf|xsrf|jwt|secret|remember|connect\.|__host-|__secure-", re.IGNORECASE)
_PUBLIC_COOKIE = re.compile(r"^(?:_ga|_gid|_gcl|_fbp|ajs_|optimizely|amplitude|locale|lang|theme|consent)", re.IGNORECASE)


class ObservedSecrets:
    """Values that the target issued during this run. No configuration can list them in advance."""

    def __init__(self) -> None:
        self.values: dict[str, None] = {}
        self.typed: set[str] = set()
        self._personal: dict[str, None] = {}
        self._pattern: re.Pattern[str] | None = None

    def add(self, name: str, value: str | None) -> None:
        """Keep a value that acts as a credential. Short values such as "true" would blank ordinary text."""
        for item in {value or "", unquote(value or "")}:
            named = bool(_SECRET_NAME.search(name))
            if len(item) >= (8 if named else 20) and not item.isalpha() and not _PUBLIC_COOKIE.match(name) and len(self.values) < 400:
                self.values[item] = None

    def add_exact(self, value: str) -> None:
        """Keep a value that CrowdLens itself put into a page."""
        if len(value) >= 4:
            self.values[value] = None

    def add_personal(self, kind: str, value: str) -> None:
        """Keep what a form already knew about a person. A name has no pattern, so its field is the only sign of it."""
        value = " ".join(value.split())
        if any(value and value in typed for typed in self.typed):
            return
        parts = [value, *(value.split() if kind == "name" else ())]
        for part in parts:
            if len(part) >= 3 and len(self._personal) < 200 and part not in self._personal:
                self._personal[part] = None
                self._pattern = None

    def hide_personal(self, text: str) -> str:
        if not self._personal:
            return text
        if self._pattern is None:
            self._pattern = re.compile(r"(?<!\w)(?:" + "|".join(
                re.escape(item) for item in sorted(self._personal, key=len, reverse=True)) + r")(?!\w)")
        return self._pattern.sub("[PERSONAL]", text)

    def from_headers(self, request: dict[str, str], response: dict[str, str]) -> None:
        for line in response.get("set-cookie", "").splitlines():
            name, _, rest = line.partition("=")
            self.add(name.strip(), rest.split(";", 1)[0].strip('" '))
        for pair in request.get("cookie", "").split(";"):
            name, _, value = pair.partition("=")
            self.add(name.strip(), value.strip('" '))
        for headers in (request, response):
            for name, value in headers.items():
                if name in SENSITIVE_HEADER_NAMES - {"cookie", "set-cookie", "proxy-authorization"}:
                    self.add("token", value.rpartition(" ")[2])


_observed: ContextVar[ObservedSecrets | None] = ContextVar("observed_secrets", default=None)


def observed_secrets() -> ObservedSecrets:
    """Return the registry of the current run. Tasks that the run starts share it."""
    current = _observed.get()
    if current is None:
        current = ObservedSecrets()
        _observed.set(current)
    return current


@contextmanager
def redact_observed_secrets() -> Iterator[ObservedSecrets]:
    token = _observed.set(ObservedSecrets())
    try:
        yield observed_secrets()
    finally:
        _observed.reset(token)


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub known secret patterns and runtime decrypted credentials from text."""
    out = text
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[REDACTED_SECRET]")
    observed = _observed.get()
    if observed is not None:
        for secret in sorted(observed.values, key=len, reverse=True):
            out = out.replace(secret, "[REDACTED_SECRET]")
        out = observed.hide_personal(out)
    for pat in TOKEN_PATTERNS:
        out = pat.sub("[REDACTED_TOKEN]", out)
    return redact_personal(out)


def redact_personal(text: str) -> str:
    """Hide contact details and national numbers that have a recognisable shape."""
    return _NATIONAL_ID.sub("[ID_NUMBER]", _PHONES.sub("[PHONE]", _EMAIL.sub("[EMAIL]", text) if "@" in text else text))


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
