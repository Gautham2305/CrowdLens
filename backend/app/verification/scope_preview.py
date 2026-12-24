"""Suggest a read scope from the entry page. A suggestion grants nothing until the owner saves it."""
from __future__ import annotations

from collections import Counter
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

from backend.app.browser.capabilities import HOST
from backend.app.security.effects import state_change_signal
from backend.app.security.http_client import pinned_http_client

MAX_BYTES = 2 * 1024 * 1024


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.assets: list[str] = []
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        if tag in {"script", "img", "source"}:
            self.assets += [values["src"]] if values.get("src") else []
            self.assets += [item.split()[0] for item in values.get("srcset", "").split(",") if item.strip()]
        elif tag == "link" and {"stylesheet", "icon", "preload", "modulepreload", "preconnect"} & set(values.get("rel", "").lower().split()):
            self.assets.append(values.get("href", ""))
        elif tag == "a" and values.get("href"):
            self.links.append(values["href"])


def suggest(entry: str, html: str) -> dict[str, Any]:
    page = _Page()
    page.feed(html)
    base = urlsplit(entry)
    hosts: Counter[str] = Counter()
    for value in page.assets:
        try:
            host = (urlsplit(urljoin(entry, value)).hostname or "").lower()
        except ValueError:
            continue
        if host and host != base.hostname and HOST.fullmatch(host):
            hosts[host] += 1
    areas: Counter[str] = Counter()
    refused: set[str] = set()
    for value in page.links:
        try:
            target = urlsplit(urljoin(entry, value))
        except ValueError:
            continue
        if (target.scheme, target.netloc) != (base.scheme, base.netloc):
            continue
        if state_change_signal(target.geturl()):
            refused.add(target.path[:200])
            continue
        first = target.path.split("/")[1] if target.path.count("/") else ""
        areas["/" + first if target.path.count("/") > 1 else target.path or "/"] += 1
    return {"asset_hosts": [host for host, _ in hosts.most_common(30)],
            "areas": [area for area, _ in areas.most_common(40)], "always_refused": sorted(refused)[:40],
            # A server that sends an empty shell reveals its assets and routes only in a browser.
            "client_rendered": not page.links and any(page.assets)}


async def preview_scope(entry: str) -> dict[str, Any]:
    body = bytearray()
    async with pinned_http_client(entry, request_timeout=8.0) as client, client.stream("GET", entry) as response:
        if response.status_code != 200:
            raise ValueError(f"The entry page answered with HTTP {response.status_code}.")
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > MAX_BYTES:
                break
        encoding = response.encoding or "utf-8"
    return suggest(entry, bytes(body[:MAX_BYTES]).decode(encoding, errors="replace"))
