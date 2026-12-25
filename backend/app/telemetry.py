"""Structured logs without private values, and the metrics that every service shares."""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from datetime import UTC, datetime
from typing import Any

from prometheus_client import Counter, Gauge, Histogram
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.app.config import get_settings
from backend.app.security.redactor import redact_evidence

# Without the first condition a long word costs the square of its length.
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL_LOGIN = re.compile(r"(?<=://)[^/\s:@]{1,256}:[^@\s]{1,1024}(?=@)")
_STANDARD = frozenset(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "taskName", "color_message"}

REQUESTS = Counter("crowdlens_http_requests", "API responses", ["method", "route", "status"])
LATENCY = Histogram("crowdlens_http_request_seconds", "Time to the first byte of a response", ["route"],
                    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10))
REFUSED = Counter("crowdlens_http_refused", "Requests refused before a route ran", ["reason"])
STREAMS = Gauge("crowdlens_open_streams", "Open live progress streams")
ARTIFACT_ERRORS = Counter("crowdlens_artifact_errors", "Evidence that could not be stored, read or matched to its digest", ["reason"])


def clean(value: Any) -> Any:
    """No address, credential or query value may enter a log."""
    if isinstance(value, str):
        return _EMAIL.sub("[email]", redact_evidence(_URL_LOGIN.sub("[login]", value)))
    return redact_evidence(value)


class JsonLines(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        row: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"), "level": record.levelname.lower(),
            "service": self.service, "logger": record.name, "message": clean(record.getMessage()),
        }
        if record.exc_info:
            row["error"] = clean(self.formatException(record.exc_info))[-6000:]
        row |= {key: clean(value) for key, value in record.__dict__.items() if key not in _STANDARD and not key.startswith("_")}
        return json.dumps(row, ensure_ascii=False, default=lambda value: clean(str(value)))


def configure_logging(service: str) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonLines(service))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    # The access log repeats what the metrics hold, with full URLs. Client libraries log each request.
    for name in ("uvicorn.access", "httpx", "httpcore", "botocore", "boto3", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)


class RequestMetrics:
    """Outermost layer. It counts by route template, so an identifier never becomes a label."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started, status = time.perf_counter(), 500

        async def observed(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                LATENCY.labels(getattr(scope.get("route"), "path", "none")).observe(time.perf_counter() - started)
            await send(message)

        try:
            await self.app(scope, receive, observed)
        finally:
            REQUESTS.labels(scope["method"] if scope["method"].isalpha() and len(scope["method"]) < 8 else "other",
                            getattr(scope.get("route"), "path", "none"), str(status)).inc()


def metrics_allowed(authorization: str | None) -> bool:
    """The API is the one public service, so its metrics need a token. Without one they stay closed in production."""
    import hmac
    token = get_settings().metrics_token
    if not token:
        return get_settings().app_env != "production"
    return hmac.compare_digest((authorization or "").encode(), f"Bearer {token}".encode())
