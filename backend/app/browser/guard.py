"""One decision for every request a read-only browser makes, enforced below the page.

Playwright's routing misses requests that belong to no tracked page load: redirects outside the first tab,
shared workers, downloads, deferred fetches and sockets opened inside workers. A read-only Chromium session
therefore owns its whole browser process and is also intercepted at browser level.
"""
from __future__ import annotations

import asyncio
import contextlib
from typing import Any
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Browser, CDPSession
from playwright.async_api import Error as BrowserError

from backend.app.browser.capabilities import ReadScope
from backend.app.browser.network import ResourceJournal
from backend.app.security.effects import STATIC_TYPES
from backend.app.security.ssrf import destination_in_scope

REDIRECTS = frozenset({301, 302, 303, 307, 308})
LOCAL = ("data:", "blob:", "about:")
# Sockets carry writes that no request rule can see. Pages may add stricter policies but cannot lift this one.
NO_SOCKETS = "connect-src http: https: data: blob:"
NO_SPECULATION = """(() => {
  const strip = root => { for (const node of root.querySelectorAll?.('script') || []) drop(node); };
  const drop = node => { if (node.nodeName === 'SCRIPT' && /speculation/i.test(node.type || '')) node.remove(); };
  const watch = root => new MutationObserver(records => {
    for (const record of records) for (const node of record.addedNodes) { drop(node); strip(node); if (node.shadowRoot) enter(node.shadowRoot); }
  }).observe(root, {childList: true, subtree: true});
  const enter = root => { strip(root); watch(root); };
  watch(document);
  const attach = Element.prototype.attachShadow;
  Element.prototype.attachShadow = function (options) { const root = attach.call(this, options); enter(root); return root; };
})();"""


class ReadGuard:
    def __init__(self, scope: ReadScope | None, hosts: set[str], resources: ResourceJournal) -> None:
        self.scope, self.hosts, self.resources = scope, hosts, resources
        self.armed = False

    def refusal(self, url: str, method: str, resource_type: str, body: bytes | str | None = None,
                *, redirected: bool = False) -> str | None:
        if url.lower().startswith(LOCAL):
            return None
        if urlsplit(url).scheme not in {"http", "https"}:
            return "scheme"
        if self.scope is not None:
            return self.scope.refusal(url, method, resource_type, body)
        if method not in {"GET", "HEAD", "OPTIONS"}:
            return "state_change"
        if redirected and self.armed:
            return "unattested_redirect"
        return None if destination_in_scope(url, self.hosts) else "other_origin"

    def outcome(self, url: str, reason: str) -> str:
        host = (urlsplit(url).hostname or "").lower()
        own = host in {item.split(":", 1)[0] for item in self.hosts}
        return "third_party_restricted" if reason.startswith("other_origin") and not own else "policy_rejected"

    def deny(self, url: str, method: str, resource_type: str, reason: str) -> str:
        outcome = self.outcome(url, reason)
        self.resources.add(url, resource_type, outcome, method=method, reason=reason)
        return outcome

    async def attach(self, browser: Browser) -> None:
        """Intercept the whole browser process. Only valid when this session owns it."""
        session = await browser.new_browser_cdp_session()
        pending: set[asyncio.Task[None]] = set()

        def paused(event: dict[str, Any]) -> None:
            task = asyncio.create_task(self._paused(session, event))
            pending.add(task)
            task.add_done_callback(pending.discard)

        session.on("Fetch.requestPaused", paused)
        await session.send("Fetch.enable", {"patterns": [
            {"urlPattern": "*", "requestStage": "Request"},
            *({"urlPattern": "*", "requestStage": "Response", "resourceType": kind} for kind in ("Document", "Script", "Other")),
        ]})

    async def _paused(self, session: CDPSession, event: dict[str, Any]) -> None:
        identity = {"requestId": event["requestId"]}
        try:
            if "responseStatusCode" in event:
                headers = [item for item in event.get("responseHeaders", []) if item["name"].lower() != "speculation-rules"]
                if event["responseStatusCode"] in REDIRECTS:
                    await session.send("Fetch.continueRequest", identity)
                    return
                await session.send("Fetch.continueResponse", {
                    **identity, "responseCode": event["responseStatusCode"],
                    "responseHeaders": [*headers, {"name": "Content-Security-Policy", "value": NO_SOCKETS}],
                })
                return
            if "responseErrorReason" in event:
                await session.send("Fetch.continueRequest", identity)
                return
            request = event["request"]
            kind = event["resourceType"].lower()
            reason = self.refusal(request["url"], request["method"], kind, request.get("postData"),
                                  redirected="redirectedRequestId" in event)
            if reason is None:
                await session.send("Fetch.continueRequest", identity)
                return
            self.deny(request["url"], request["method"], kind, reason)
            await session.send("Fetch.failRequest", {
                **identity, "errorReason": "Aborted" if kind == "document" else "BlockedByClient"})
        except (BrowserError, KeyError):
            # Fail closed. An unanswered request stays paused and never reaches the network.
            with contextlib.suppress(BrowserError):
                await session.send("Fetch.failRequest", {**identity, "errorReason": "BlockedByClient"})

    async def fetch_one_hop(self, route: Any) -> str | None:
        """Engines without browser-level interception follow no redirect the scope has not admitted."""
        request = route.request
        response = await route.fetch(max_redirects=0)
        if response.status in REDIRECTS:
            target = urljoin(request.url, response.headers.get("location", ""))
            if reason := self.refusal(target, "GET", request.resource_type, redirected=True):
                return reason
        await route.fulfill(response=response)
        return None


def is_static(resource_type: str) -> bool:
    return resource_type in STATIC_TYPES
