"""Workspace-authorized Observe reads. Renderer content cannot grant authority."""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from backend.app.security.effects import STATIC_TYPES, state_change_signal

PATH = re.compile(r"/[A-Za-z0-9_./~%@:+,-]{0,511}")
HOST = re.compile(r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
MAX_READ_BODY = 64 * 1024
# The tokens of the GraphQL specification: block strings, strings, comments, blanks, braces, names, and numbers with punctuation.
GRAPHQL = re.compile(r'''"""(?:\\"""|[^"]|"(?!""))*+"""|"(?!"")(?:\\[^\r\n]|[^"\\\r\n])*+"|#[^\r\n]*+|[ \t\r\n,\ufeff]++'''
                     r'''|(?P<brace>[{}])|(?P<name>[_A-Za-z][_0-9A-Za-z]*+)|[-+.0-9!$&():=@\[\]|]''')


def _path(value: str) -> str:
    if (not PATH.fullmatch(value) or "//" in value
            or any(part in {".", ".."} for part in unquote(unquote(value)).split("/")) or "%2f" in value.lower()):
        raise ValueError("Observe reads require exact origin-relative paths")
    return value


def _under(path: str, prefix: str) -> bool:
    return prefix == "/" or path == prefix.rstrip("/") or path.startswith(prefix.rstrip("/") + "/")


def _only_queries(document: str) -> bool:
    """Read the document as GraphQL does. Text that the grammar does not know is refused, never skipped."""
    position = depth = 0
    while position < len(document):
        token = GRAPHQL.match(document, position)
        if token is None:
            return False
        position = token.end()
        if token["brace"]:
            depth += 1 if token["brace"] == "{" else -1
            if depth < 0:
                return False
        elif depth == 0 and token["name"] in {"mutation", "subscription"}:
            return False
    return depth == 0


def _single_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) < len(pairs):
        raise ValueError("Servers differ in which of two equal keys they read")
    return dict(pairs)


def graphql_read(body: bytes | str | None) -> bool:
    """Accept a body only when every GraphQL operation in it is a plain query."""
    if not body or len(body) > MAX_READ_BODY:
        return False
    try:
        payload = json.loads(body.decode() if isinstance(body, bytes) else body, object_pairs_hook=_single_keys)
    except (ValueError, RecursionError):
        return False
    operations = payload if isinstance(payload, list) else [payload]
    # A persisted operation, named by an id beside or instead of the document, hides what it does.
    return bool(operations) and all(
        isinstance(item, dict) and not set(item) - {"query", "operationName", "variables", "extensions"}
        and isinstance(item.get("query"), str) and _only_queries(item["query"]) for item in operations)


@dataclass(frozen=True)
class ReadScope:
    """What a verified owner attested can be read without changing anything."""
    origin: str
    exact: frozenset[str] = frozenset()
    prefixes: tuple[str, ...] = ()
    exclusions: tuple[str, ...] = ()
    asset_hosts: frozenset[str] = frozenset()
    graphql_paths: frozenset[str] = frozenset()

    def excludes(self, path: str) -> bool:
        return any(_under(unquote(path), prefix) or _under(path, prefix) for prefix in self.exclusions)

    def refusal(self, url: str, method: str = "GET", resource_type: str = "document",
                body: bytes | str | None = None) -> str | None:
        """Return why a request falls outside the grant, or None when it is inside."""
        url = urldefrag(url).url
        try:
            parts = urlsplit(url)
            same_origin = f"{parts.scheme}://{parts.netloc.lower()}" == self.origin
            host, port = (parts.hostname or "").lower(), parts.port
        except ValueError:
            return "invalid_url"
        if not same_origin:
            if parts.scheme != "https" or port not in {None, 443} or host not in self.asset_hosts or parts.username:
                return "other_origin"
            return None if method == "GET" and resource_type in STATIC_TYPES else "other_origin_data"
        path = parts.path or "/"
        if self.excludes(path):
            return "excluded"
        if method == "POST":
            allowed = resource_type in {"xhr", "fetch"} and path in self.graphql_paths and not parts.query
            return None if allowed and graphql_read(body) else "state_change"
        if method not in {"GET", "HEAD"}:
            return "state_change"
        if self.origin + path + ("?" + parts.query if parts.query else "") in self.exact:
            return None
        if not any(_under(path, prefix) for prefix in self.prefixes):
            return "not_granted"
        return "state_change" if state_change_signal(url, resource_type) else None

    def __contains__(self, url: object) -> bool:
        return isinstance(url, str) and self.refusal(url) is None

    def redirect_refusal(self, url: str, location: str | None, resource_type: str) -> str | None:
        return self.refusal(urljoin(url, location), "GET", resource_type) if location else "invalid_url"


NOTHING = ReadScope(origin="")


def read_scope(entry: str, paths: Iterable[str] = (), options: dict[str, Any] | None = None) -> ReadScope:
    """Validate an owner's grant. The entry document is always part of it."""
    parsed = urlsplit(entry)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
        raise ValueError("Invalid Observe origin")
    options = options or {}
    if unknown := set(options) - {"prefixes", "exclusions", "asset_hosts", "graphql_paths"}:
        raise ValueError(f"Unknown read scope setting: {sorted(unknown)[0]}")
    origin = parsed.scheme + "://" + parsed.netloc.lower()
    exclusions = tuple(sorted({_path(path) for path in options.get("exclusions", ())}))
    if any(_under(parsed.path or "/", path) for path in exclusions):
        raise ValueError("The excluded paths contain the entry page")
    hosts = frozenset(host.strip().lower() for host in options.get("asset_hosts", ()))
    if any(not HOST.fullmatch(host) for host in hosts):
        raise ValueError("Asset hosts must be exact public host names")
    return ReadScope(
        origin=origin,
        exact=frozenset({origin + (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")}
                        | {origin + _path(path) for path in paths}),
        prefixes=tuple(sorted({_path(path) for path in options.get("prefixes", ())})),
        exclusions=exclusions, asset_hosts=hosts - {(parsed.hostname or "").lower()},
        graphql_paths=frozenset(_path(path) for path in options.get("graphql_paths", ())),
    )


def approved_reads(entry: str, paths: list[str]) -> ReadScope:
    return read_scope(entry, paths)


def run_scope(env: Any, *, verified: bool) -> ReadScope:
    """Resolve the grant for one run. Only a current ownership proof carries more than the listed pages."""
    options = dict(env.observe_scope or {}) if verified else {}
    if verified and env.mode in {"sandbox", "load"} and not options:
        # An attested non-production copy may be read throughout.
        options = {"prefixes": ["/"]}
    return read_scope(env.base_url, env.observe_read_paths or (), options)


reads: ContextVar[ReadScope | None] = ContextVar("observe_reads", default=None)


@contextmanager
def authorized_reads(scope: ReadScope | None):
    token = reads.set(scope)
    try:
        yield
    finally:
        reads.reset(token)
