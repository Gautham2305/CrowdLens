"""Exact, workspace-authorized Observe reads. Renderer content cannot grant authority."""
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit
import re


def approved_reads(entry: str, paths: list[str]) -> frozenset[str]:
    parsed = urlsplit(entry)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
        raise ValueError("Invalid Observe origin")
    origin = parsed.scheme + "://" + parsed.netloc.lower()
    urls = {origin + (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")}
    for path in paths:
        if (not re.fullmatch(r"/[A-Za-z0-9_./~-]{0,511}", path) or "//" in path
                or any(part in {".", ".."} for part in path.split("/"))):
            raise ValueError("Observe reads require exact origin-relative paths")
        urls.add(origin + path)
    return frozenset(urls)


reads: ContextVar[frozenset[str] | None] = ContextVar("observe_reads", default=None)


@contextmanager
def authorized_reads(urls: frozenset[str] | None):
    token = reads.set(urls)
    try:
        yield
    finally:
        reads.reset(token)
