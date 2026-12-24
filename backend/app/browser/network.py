"""Browser-side resource evidence with explicit attribution at the trusted route gate."""

from collections import deque
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import urldefrag, urlsplit

from backend.app.security.redactor import redact_evidence_url


def resource_identity(url: str) -> str:
    # Never match on a redacted display URL: query variants can carry different resources.
    return sha256(urldefrag(url).url.encode()).hexdigest()


@dataclass(frozen=True)
class ResourceEvent:
    sequence: int
    identity: str
    url: str
    resource_type: str
    outcome: str
    status: int | None = None
    method: str | None = None

    @property
    def site_failure(self) -> bool:
        return self.outcome == "http_failure"


class ResourceJournal:
    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        self._secrets = secrets
        self._events: deque[ResourceEvent] = deque(maxlen=4096)
        self.position = 0

    def add(self, url: str, resource_type: str, outcome: str, status: int | None = None, method: str | None = None) -> ResourceEvent:
        self.position += 1
        event = ResourceEvent(self.position, resource_identity(url), redact_evidence_url(url, self._secrets),
                              resource_type, outcome, status, method)
        self._events.append(event)
        return event

    def eligible_documents(self, origin: str) -> list[str]:
        root = urlsplit(origin)
        return list(dict.fromkeys(event.url for event in self._events
                    if event.method == "GET" and event.outcome == "response_ok" and event.resource_type == "document"
                    and event.status == 200 and event.identity == resource_identity(event.url)
                    and not urlsplit(event.url).query and not urlsplit(event.url).username
                    and (urlsplit(event.url).scheme, urlsplit(event.url).netloc) == (root.scheme, root.netloc)))[:12]

    def layout_limitation(self, after: int) -> dict:
        events = self.since(after)
        if self.position - after != len(events):
            return {"testing_limitation": True, "reason": "resource_journal_truncated"}
        if any(e.resource_type in {"stylesheet", "font", "image", "script"}
               and e.outcome not in {"response_ok", "http_failure"} for e in events):
            return {"testing_limitation": True, "reason": "restricted_or_unknown_layout_inputs"}
        return {}

    def since(self, after: int) -> tuple[ResourceEvent, ...]:
        return tuple(event for event in self._events if event.sequence > after)

    def match(self, url: str, after: int, resource_type: str) -> ResourceEvent | None:
        identity = resource_identity(url)
        return next((event for event in reversed(self._events) if event.sequence > after and
                     event.identity == identity and event.resource_type == resource_type), None)


def browser_failure(error: str) -> str:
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
