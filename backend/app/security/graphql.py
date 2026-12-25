"""Decide whether a GraphQL request only reads. What cannot be seen in the request itself is refused."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

MAX_BODY = 64 * 1024
FIELDS = frozenset({"query", "operationName", "variables", "extensions"})
ENDPOINTS = frozenset({"graphql", "gql"})
# The tokens of the GraphQL specification: block strings, strings, comments, blanks, braces, names, and numbers with punctuation.
TOKEN = re.compile(r'''"""(?:\\"""|[^"]|"(?!""))*+"""|"(?!"")(?:\\[^\r\n]|[^"\\\r\n])*+"|#[^\r\n]*+|[ \t\r\n,\ufeff]++'''
                   r'''|(?P<brace>[{}])|(?P<name>[_A-Za-z][_0-9A-Za-z]*+)|[-+.0-9!$&():=@\[\]|]''')


def only_queries(document: str) -> bool:
    """Read the document as a server does. Text that the grammar does not know is refused, never skipped."""
    position = depth = selections = 0
    while position < len(document):
        token = TOKEN.match(document, position)
        if token is None:
            return False
        position = token.end()
        if token["brace"]:
            depth += 1 if token["brace"] == "{" else -1
            selections += 1
            if depth < 0:
                return False
        elif depth == 0 and token["name"] in {"mutation", "subscription"}:
            return False
    # An empty document makes a server look for a stored operation.
    return depth == 0 and selections > 0


def _single_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) < len(pairs):
        raise ValueError("Servers differ in which of two equal keys they read")
    return dict(pairs)


def _load(text: bytes | str) -> Any:
    return json.loads(text.decode() if isinstance(text, bytes) else text, object_pairs_hook=_single_keys)


def _names_only(extensions: Any, document: str) -> bool:
    """A stored operation may be named only by the hash of the document beside it."""
    if extensions is None:
        return True
    if not isinstance(extensions, dict):
        return False
    if "persistedQuery" not in extensions:
        return True
    stored = extensions["persistedQuery"]
    return (isinstance(stored, dict) and not set(stored) - {"version", "sha256Hash"}
            and stored.get("sha256Hash") == hashlib.sha256(document.encode("utf-8", "replace")).hexdigest())


def body_reads(body: bytes | str | None) -> bool:
    """Accept a body only when every operation in it is a plain query."""
    if not body or len(body) > MAX_BODY:
        return False
    try:
        payload = _load(body)
    except (ValueError, RecursionError):
        return False
    operations = payload if isinstance(payload, list) else [payload]
    return bool(operations) and all(
        isinstance(item, dict) and not set(item) - FIELDS
        and isinstance(item.get("query"), str) and only_queries(item["query"]) and _names_only(item.get("extensions"), item["query"])
        for item in operations)


def address_hides_change(parameters: list[tuple[str, str]], *, endpoint: bool = False) -> bool:
    """Tell whether the query of an address carries an operation that changes something, or one that nobody can see."""
    documents = [value for key, value in parameters if key == "query"]
    if endpoint and parameters:
        # Servers name a stored operation in many ways, such as id or documentId. So the document must be there, and nothing unknown.
        names = {key for key, _ in parameters}
        if len(names) < len(parameters) or names - FIELDS or not documents or not only_queries(documents[0]):
            return True
    if any("{" in value and "mutation" in value and not only_queries(value) for value in documents):
        return True
    for key, value in parameters:
        if key == "extensions" and "persisted" in value.lower():
            try:
                if len(documents) != 1 or not only_queries(documents[0]) or not _names_only(_load(value), documents[0]):
                    return True
            except (ValueError, RecursionError):
                return True
    return False
