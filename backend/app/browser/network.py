"""Browser-side resource evidence with explicit attribution at the trusted route gate."""

import re
from collections import deque
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import urldefrag, urlsplit

from backend.app.security.redactor import redact_evidence_url


def resource_identity(url: str) -> str:
    # Never match on a redacted display URL: query variants can carry different resources.
    return sha256(urldefrag(url).url.encode()).hexdigest()


def route_template(path: str) -> str:
    """Give /orders/18 and /orders/42 one name, so that a list of records counts as one endpoint."""
    return re.sub(r"/(?:\d+|[0-9a-fA-F-]{16,}|(?=[\w-]*\d)[\w-]{20,})(?=/|$)", "/:id", path or "/")


@dataclass(frozen=True)
class ResourceEvent:
    sequence: int
    identity: str
    url: str
    resource_type: str
    outcome: str
    status: int | None = None
    method: str | None = None
    reason: str | None = None

    @property
    def site_failure(self) -> bool:
        return self.outcome == "http_failure"


class ResourceJournal:
    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        self._secrets = secrets
        self._events: deque[ResourceEvent] = deque(maxlen=4096)
        self.position = 0

    def add(self, url: str, resource_type: str, outcome: str, status: int | None = None, method: str | None = None,
            reason: str | None = None) -> ResourceEvent:
        self.position += 1
        event = ResourceEvent(self.position, resource_identity(url), redact_evidence_url(url, self._secrets),
                              resource_type, outcome, status, method, reason)
        self._events.append(event)
        return event

    def eligible_documents(self, origin: str) -> list[str]:
        root = urlsplit(origin)
        return list(dict.fromkeys(event.url for event in self._events
                    if event.method == "GET" and event.outcome == "response_ok" and event.resource_type == "document"
                    and event.status == 200 and event.identity == resource_identity(event.url)
                    and not urlsplit(event.url).query and not urlsplit(event.url).username
                    and (urlsplit(event.url).scheme, urlsplit(event.url).netloc) == (root.scheme, root.netloc)))[:12]

    def read_endpoints(self, origin: str) -> list[str]:
        """Same-origin documents and data that were read with GET and answered, one address for each route template."""
        root = urlsplit(origin)
        chosen: dict[tuple[bool, str], str] = {}
        for event in self._events:
            parts = urlsplit(event.url)
            # A redacted address no longer matches its own identity, and it must not be replayed.
            if (event.method == "GET" and event.outcome == "response_ok" and event.status == 200 and event.resource_type in {"document", "fetch", "xhr"}
                    and (parts.scheme, parts.netloc) == (root.scheme, root.netloc) and not parts.query and not parts.username
                    and event.identity == resource_identity(event.url)):
                chosen.setdefault((event.resource_type == "document", route_template(parts.path)), event.url)
        return list(chosen.values())[:12]

    def layout_limitation(self, after: int) -> dict:
        events = self.since(after)
        if self.position - after != len(events):
            return {"testing_limitation": True, "reason": "resource_journal_truncated"}
        if any(e.resource_type in {"stylesheet", "font", "image", "script"}
               and e.outcome not in {"response_ok", "http_failure"} for e in events):
            return {"testing_limitation": True, "reason": "restricted_or_unknown_layout_inputs"}
        return {}

    def caused_by_refusal(self, error: str) -> bool:
        """A script that reports a failed request after we refused one is describing our boundary, not a defect."""
        return bool(re.search(r"failed to fetch|networkerror|load failed|network request failed|err_blocked", error, re.IGNORECASE)
                    and any(event.reason for event in self._events))

    def refusals(self) -> list[dict[str, object]]:
        """Summarize what the read-only boundary refused, so an owner can see and widen the scope."""
        groups: dict[tuple[str, str, str, str], int] = {}
        for event in self._events:
            if event.reason:
                parts = urlsplit(event.url)
                path = re.sub(r"/(?:\d+|[0-9a-fA-F-]{16,})(?=/|$)", "/:id", parts.path or "/")
                key = event.reason, parts.netloc, path[:160], event.resource_type
                groups[key] = groups.get(key, 0) + 1
        return [{"reason": reason, "host": host, "path": path, "type": kind, "count": count}
                for (reason, host, path, kind), count in sorted(groups.items(), key=lambda item: -item[1])[:60]]

    def since(self, after: int) -> tuple[ResourceEvent, ...]:
        return tuple(event for event in self._events if event.sequence > after)

    def match(self, url: str, after: int, resource_type: str) -> ResourceEvent | None:
        identity = resource_identity(url)
        return next((event for event in reversed(self._events) if event.sequence > after and
                     event.identity == identity and event.resource_type == resource_type), None)


def browser_failure(error: str) -> str:
    if "BLOCKED_BY_CLIENT" in error:
        return "policy_rejected"
    if "ERR_ABORTED" in error:
        return "browser_cancelled"
    if any(value in error for value in ("TIMED_OUT", "ERR_CONNECTION_", "ERR_NETWORK_CHANGED", "ERR_NAME_NOT_RESOLVED")):
        return "network_failure"
    return "unverified"


def origin_response(url: str, status: int) -> str:
    if status < 400:
        return "response_ok"
    # Plain HTTP proxy responses cannot be distinguished from origin 403/502 here.
    if urlsplit(url).scheme == "http" and status in {403, 502}:
        return "unverified"
    return "http_failure"


def usable_document(response, actual_url: str, requested_url: str) -> bool:
    """Exclude server error pages and redirected contexts from route-specific checks."""
    return actual_url == requested_url and (response is None or response.status < 400)
