"""Bounded Playwright Browser Pool, CDP screencasting, artifact capture, and memory safety."""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psutil
from playwright.async_api import Browser, BrowserContext, CDPSession, Page, Playwright
from playwright.async_api import Error as BrowserError

from backend.app.browser.capabilities import reads
from backend.app.browser.driver import browser_environment, start_browser_driver
from backend.app.browser.network import ResourceJournal, browser_failure, origin_response, resource_identity
from backend.app.browser.resources import BrowserSlots
from backend.app.config import get_settings
from backend.app.security.apg_diagnostic import APG_HOST
from backend.app.security.egress_proxy import EgressScopePolicy, get_global_egress_proxy, isolated_egress_proxy
from backend.app.security.process_sandbox import PROXY_PORT, target_process_isolation_required
from backend.app.security.redactor import redact_evidence_url, redact_text
from backend.app.security.ssrf import destination_in_scope
from backend.app.security.validation_fixture import apg_resources, heldout_resources
from backend.app.security.validation_scope import HELDOUT_HOST, validation_request_allowed


@dataclass
class BrowserSessionSpec:
    run_id: str
    session_id: str
    engine: str = "chromium"  # chromium | firefox | webkit
    viewport: dict[str, int] = field(default_factory=lambda: {"width": 1440, "height": 900})
    device_scale_factor: float = 1.0
    has_touch: bool = False
    is_mobile: bool = False
    locale: str = "en-US"
    timezone_id: str = "UTC"
    reduced_motion: bool = False
    vision_deficiency: str | None = None
    zoom_percent: int = 100
    read_only: bool = True
    allowed_primary_hosts: set[str] = field(default_factory=set)
    allowed_third_party_hosts: set[str] = field(default_factory=set)
    record_har: bool = True
    record_video: bool = True
    enable_screencast: bool = False
    screencast_callback: Callable[[bytes], Coroutine[Any, Any, None]] | None = None
    storage_state: dict[str, Any] | None = None
    extra_secrets: tuple[str, ...] = ()
    # Armed by the trusted executor before an observed interactive event.
    action_documents: set[str] | None = None


@dataclass
class ManagedBrowserSession:
    spec: BrowserSessionSpec
    context: BrowserContext
    page: Page
    cdp: CDPSession | None
    temp_dir: Path
    har_path: Path | None
    console_events: list[dict[str, Any]] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    network_failures: list[dict[str, Any]] = field(default_factory=list)
    response_events: list[dict[str, Any]] = field(default_factory=list)
    resources: ResourceJournal = field(default_factory=ResourceJournal)
    proxy_challenges: int = 0
    _closed: bool = False

    async def attach_observers(self) -> None:
        def failed(req) -> None:
            recorded = self._denied.pop(req, None)
            outcome = recorded or browser_failure(req.failure or "")
            if not recorded:
                self.resources.add(req.url, req.resource_type, outcome)
            self.network_failures.append({"url": redact_evidence_url(req.url, self.spec.extra_secrets),
                                          "method": req.method, "resource_type": req.resource_type, "failure": outcome})

        def response(res) -> None:
            # Firefox exposes the 407 handshake separately from the authenticated origin response.
            if res.status == 407:
                self.proxy_challenges += 1
                return
            req = res.request
            outcome = origin_response(res.url, res.status)
            self.resources.add(res.url, req.resource_type, outcome, res.status, req.method)
            previous = req.redirected_from
            while previous is not None:
                self.resources.add(previous.url, req.resource_type, outcome, res.status)
                previous = previous.redirected_from
            if res.status >= 400 or res.url.endswith(".map"):
                self.response_events.append({"url": redact_evidence_url(res.url, self.spec.extra_secrets),
                                             "status": res.status, "content_type": res.headers.get("content-type", ""),
                                             "outcome": outcome, "resource_type": req.resource_type,
                                             "resource_id": resource_identity(res.url)})

        self.page.on(
            "console",
            lambda msg: self.console_events.append(
                {"type": msg.type, "text": redact_text(msg.text, self.spec.extra_secrets)}
            ),
        )
        self.page.on("pageerror", lambda exc: self.page_errors.append(redact_text(str(exc), self.spec.extra_secrets)))
        self.page.on("requestfailed", failed)
        self.page.on("response", response)

    _denied: dict[Any, str] = field(default_factory=dict, repr=False)


class BoundedBrowserPool:
    """Concurrency-bounded Playwright pool safe for 16 GB Windows laptops and lean VPS hosts."""

    def __init__(self, max_concurrent: int | None = None) -> None:
        settings = get_settings()
        self._max_concurrent = max_concurrent or settings.max_concurrent_browsers
        self._recycle_after = settings.browser_recycle_after_sessions
        self._semaphore = BrowserSlots(self._max_concurrent)
        self._heavy_task_lock = asyncio.Lock()
        self._driver_lock = asyncio.Lock()
        self._pw: Playwright | None = None
        self._browsers: dict[str, Browser] = {}
        self._session_counts: dict[str, int] = {}
        self._active_sessions: dict[str, int] = {}
        self._browser_locks: dict[str, asyncio.Lock] = {
            "chromium": asyncio.Lock(),
            "firefox": asyncio.Lock(),
            "webkit": asyncio.Lock(),
        }

    async def _ensure_playwright(self) -> Playwright:
        async with self._driver_lock:
            if self._pw is None:
                self._pw = await start_browser_driver()
            return self._pw

    async def _get_browser(self, engine: str) -> Browser:
        lock = self._browser_locks.setdefault(engine, asyncio.Lock())
        async with lock:
            pw = await self._ensure_playwright()
            count = self._session_counts.get(engine, 0)
            active = self._active_sessions.get(engine, 0)
            browser = self._browsers.get(engine)
            # Only recycle an existing browser when zero sibling contexts are actively using it
            if browser is not None and count >= self._recycle_after and active == 0:
                with contextlib.suppress(Exception):
                    await browser.close()
                browser = None
                self._session_counts[engine] = 0

            if browser is None or not browser.is_connected():
                browser = await self._launch(pw, engine, isolated=False)
                self._browsers[engine] = browser
                self._session_counts[engine] = 0

            self._session_counts[engine] = self._session_counts.get(engine, 0) + 1
            self._active_sessions[engine] = self._active_sessions.get(engine, 0) + 1
            return browser

    @staticmethod
    async def _launch(pw: Playwright, engine: str, *, isolated: bool) -> Browser:
        args = []
        if engine == "chromium":
            args = [
                "--disable-dev-shm-usage", "--disable-background-timer-throttling",
                "--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            ]
        options: dict[str, Any] = {}
        if not isolated:
            options["env"] = browser_environment()
        return await getattr(pw, engine).launch(
            headless=True, args=args, chromium_sandbox=engine == "chromium", **options,
        )

    async def _release_browser_session(self, engine: str) -> None:
        lock = self._browser_locks.setdefault(engine, asyncio.Lock())
        async with lock:
            remaining = max(0, self._active_sessions.get(engine, 1) - 1)
            self._active_sessions[engine] = remaining
            if remaining == 0 and self._session_counts.get(engine, 0) >= self._recycle_after:
                browser = self._browsers.pop(engine, None)
                if browser is not None:
                    with contextlib.suppress(Exception):
                        await browser.close()
                self._session_counts[engine] = 0

    @contextlib.asynccontextmanager
    async def heavy_task_slot(self):
        """Serialize memory-heavy tasks (Lighthouse, cross-browser sweeps) on constrained hardware."""
        async with self._heavy_task_lock:
            yield

    async def check_memory_headroom(self, max_used_gb: float = 13.8) -> None:
        mem = psutil.virtual_memory()
        used_gb = (mem.total - mem.available) / (1024**3)
        if used_gb > max_used_gb:
            # Recycle only idle browsers (zero active contexts) to reclaim RAM safely
            for engine in list(self._browsers.keys()):
                if self._active_sessions.get(engine, 0) == 0:
                    b = self._browsers.pop(engine, None)
                    if b:
                        with contextlib.suppress(Exception):
                            await b.close()
                    self._session_counts[engine] = 0
            await asyncio.sleep(0.3)

    @contextlib.asynccontextmanager
    async def open_session(self, spec: BrowserSessionSpec):
        """Acquire a concurrency slot and open an isolated, SSRF-proxied BrowserContext."""
        await self._semaphore.acquire()
        session: ManagedBrowserSession | None = None
        browser_acquired = False
        context: BrowserContext | None = None
        cleanup = contextlib.AsyncExitStack()
        temp_dir = Path(tempfile.mkdtemp(prefix=f"cl_sess_{spec.session_id[:8]}_"))
        isolated = target_process_isolation_required()
        allow_raw_capture = not isolated and not spec.extra_secrets
        tracing = allow_raw_capture
        try:
            await self.check_memory_headroom()
            settings = get_settings()
            fixture = None
            if settings.validation_heldout_profile or settings.validation_apg_profile:
                if settings.validation_heldout_profile and settings.validation_apg_profile:
                    raise RuntimeError("Validation browser profiles are mutually exclusive.")
                fixture_host = APG_HOST if settings.validation_apg_profile else HELDOUT_HOST
                allowed_fixture_authorities = {fixture_host, f"{fixture_host}:443"}
                if (not settings.live_validation_admission or not isolated or not spec.read_only
                        or not spec.allowed_primary_hosts or not spec.allowed_primary_hosts <= allowed_fixture_authorities
                        or spec.allowed_third_party_hosts
                        or spec.storage_state or spec.extra_secrets or spec.engine != "chromium"):
                    raise RuntimeError("The held-out bundle requires a credential-free sealed Chromium session.")
                fixture = apg_resources() if settings.validation_apg_profile else heldout_resources()
            policy = EgressScopePolicy(
                run_id=spec.run_id,
                primary_hosts=set(spec.allowed_primary_hosts) if fixture is None else set(),
                third_party_allowlist=set(spec.allowed_third_party_hosts),
            )
            if isolated:
                proxy, proxy_socket = await cleanup.enter_async_context(isolated_egress_proxy(policy))
                driver = await start_browser_driver(proxy_socket)
                cleanup.push_async_callback(driver.stop)
                browser = await self._launch(driver, spec.engine, isolated=True)
                cleanup.push_async_callback(browser.close)
                proxy_port = PROXY_PORT
            else:
                proxy = await get_global_egress_proxy()
                proxy.register_run(policy)
                browser = await self._get_browser(spec.engine)
                browser_acquired = True
                proxy_port = proxy.port
            har_path = temp_dir / "session.har" if spec.record_har and allow_raw_capture else None
            video_dir = str(temp_dir / "video") if spec.record_video and allow_raw_capture else None

            ctx_kwargs: dict[str, Any] = {
                "viewport": spec.viewport,
                "device_scale_factor": spec.device_scale_factor,
                "has_touch": spec.has_touch,
                "is_mobile": spec.is_mobile,
                "locale": spec.locale,
                "timezone_id": spec.timezone_id,
                "reduced_motion": "reduce" if spec.reduced_motion else "no-preference",
                "accept_downloads": False,
                "service_workers": "block",
                "proxy": {"server": f"http://127.0.0.1:{proxy_port}", "username": spec.run_id, "password": proxy.password_for(spec.run_id)},
            }
            if har_path:
                ctx_kwargs["record_har_path"] = str(har_path)
                ctx_kwargs["record_har_content"] = "embed"
            if video_dir:
                ctx_kwargs["record_video_dir"] = video_dir
                ctx_kwargs["record_video_size"] = spec.viewport
            if spec.storage_state:
                ctx_kwargs["storage_state"] = spec.storage_state

            context = await browser.new_context(**ctx_kwargs)
            resources = ResourceJournal(spec.extra_secrets)
            grants = reads.get()
            if spec.read_only and settings.app_env == "production" and not settings.live_validation_admission and grants is None:
                grants = frozenset()
            denied: dict[Any, str] = {}

            async def refuse(route: Any, outcome: str) -> None:
                req = route.request
                if len(denied) >= 4096:
                    denied.pop(next(iter(denied)))
                denied[req] = outcome
                # Record before abort so absence of a browser callback cannot promote a denial.
                resources.add(req.url, req.resource_type, outcome)
                await route.abort("blockedbyclient")

            # Secondary route guard for non-HTTP schemes & strict origin checks inside Playwright too
            async def _route_guard(route: Any) -> None:
                req = route.request
                if spec.read_only and req.method not in {"GET", "HEAD", "OPTIONS"}:
                    await refuse(route, "policy_rejected")
                    return
                if grants is not None and (req.method != "GET" or req.url not in grants):
                    await refuse(route, "policy_rejected")
                    return
                url_lower = req.url.lower()
                if url_lower.startswith(("data:image/", "blob:", "about:blank")):
                    await route.continue_()
                    return
                if not url_lower.startswith(("http://", "https://", "ws://", "wss://")):
                    await refuse(route, "policy_rejected")
                    return
                if spec.read_only and spec.action_documents is not None:
                    # Allow new documents only when the executor has admitted that exact target.
                    # Other requests require a previous successful GET of the same static resource
                    # or the sealed validation asset policy. A handler cannot turn an image into an
                    # arbitrary GET. Retain this gate for delayed callbacks and newly opened pages.
                    document = req.resource_type == "document" and req.url in spec.action_documents
                    if document:
                        try:
                            document = req.is_navigation_request() and req.frame == page.main_frame
                        except BrowserError:
                            document = False
                    static = req.resource_type in {"image", "font", "script", "stylesheet"}
                    approved_static = static and (grants is not None or (
                        settings.live_validation_admission and validation_request_allowed(req.url, req.method, req.resource_type)))
                    if document:
                        spec.action_documents.discard(req.url)
                    if req.method not in {"GET", "HEAD"} or not (document or approved_static):
                        await refuse(route, "policy_rejected")
                        return
                if spec.read_only and spec.action_documents is not None and req.resource_type == "document":
                    from backend.app.security.policy_gate import PolicyContext, ProposedAction, evaluate_action
                    if not evaluate_action(
                        ProposedAction("navigate", req.url),
                        PolicyContext("observe", spec.allowed_primary_hosts, set(), False, False),
                    ).allowed:
                        await refuse(route, "policy_rejected")
                        return
                if settings.live_validation_admission and not validation_request_allowed(req.url, req.method, req.resource_type):
                    await refuse(route, "policy_rejected")
                    return
                if fixture is not None:
                    asset = fixture.get(req.url) or fixture.get(urlsplit(req.url).path)
                    if asset is None:
                        await refuse(route, "policy_rejected")
                    else:
                        mime, body = asset
                        headers = ({"Access-Control-Allow-Origin": f"https://{APG_HOST}"}
                                   if settings.validation_apg_playground_workload else {})
                        await route.fulfill(status=200, content_type=mime, headers=headers,
                                            body=body if req.method == "GET" else b"")
                    return
                if destination_in_scope(req.url, policy.primary_hosts | policy.third_party_allowlist):
                    await route.continue_()
                else:
                    cause = "policy_rejected" if (urlsplit(req.url).hostname or "").lower() in {
                        host.split(":", 1)[0] for host in policy.primary_hosts
                    } else "third_party_restricted"
                    await refuse(route, cause)

            await context.route("**/*", _route_guard)
            if spec.read_only:
                async def refuse_websocket(websocket: Any) -> None:
                    resources.add(websocket.url, "websocket", "policy_rejected")
                    await websocket.close(code=1008, reason="Observe mode")

                await context.route_web_socket("**/*", refuse_websocket)
            if tracing:
                await context.tracing.start(screenshots=True, snapshots=True, sources=False)
            page = await context.new_page()

            cdp: CDPSession | None = None
            if spec.engine == "chromium":
                cdp_sess = await context.new_cdp_session(page)
                cdp = cdp_sess
                if spec.read_only and fixture is None:
                    async def guard_redirect(parameters):
                        request_id = parameters["requestId"]
                        try:
                            # Chromium can follow a redirect without a second Playwright route callback.
                            if (grants is not None or spec.action_documents is not None) and parameters.get("responseStatusCode") in {301, 302, 303, 307, 308}:
                                resources.add(parameters["request"]["url"], parameters["resourceType"].lower(), "policy_rejected")
                                await cdp_sess.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
                            else:
                                await cdp_sess.send("Fetch.continueRequest", {"requestId": request_id})
                        except BrowserError:
                            if not page.is_closed():
                                with contextlib.suppress(BrowserError):
                                    await cdp_sess.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})

                    cdp_sess.on("Fetch.requestPaused", lambda parameters: asyncio.create_task(guard_redirect(parameters)))
                    await cdp_sess.send("Fetch.enable", {"patterns": [
                        {"urlPattern": "http*", "requestStage": "Response"},
                    ]})
                if spec.vision_deficiency and spec.vision_deficiency != "none":
                    with contextlib.suppress(Exception):
                        await cdp_sess.send("Emulation.setEmulatedVisionDeficiency", {"type": spec.vision_deficiency})
                if spec.enable_screencast and spec.screencast_callback and allow_raw_capture:
                    cb = spec.screencast_callback

                    async def _on_frame(params: dict[str, Any]) -> None:
                        import base64

                        with contextlib.suppress(Exception):
                            await cdp_sess.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
                            await cb(base64.b64decode(params["data"]))

                    cdp_sess.on("Page.screencastFrame", lambda p: asyncio.create_task(_on_frame(p)))
                    await cdp_sess.send("Page.startScreencast", {"format": "jpeg", "quality": 55, "everyNthFrame": 2})

            if spec.zoom_percent != 100:
                await page.add_init_script(f"""(() => {{
                    const zoom = () => {{ if (document.documentElement) document.documentElement.style.zoom = '{spec.zoom_percent}%'; }};
                    if (document.documentElement) zoom();
                    else document.addEventListener('DOMContentLoaded', zoom, {{once: true}});
                }})();""")

            session = ManagedBrowserSession(
                spec=spec,
                context=context,
                page=page,
                cdp=cdp,
                temp_dir=temp_dir,
                har_path=har_path,
                resources=resources,
                _denied=denied,
            )
            await session.attach_observers()
            yield session
        finally:
            if session is not None and not session._closed:
                session._closed = True
                if session.cdp:
                    with contextlib.suppress(Exception):
                        await session.cdp.send("Page.stopScreencast")
                if tracing:
                    with contextlib.suppress(Exception):
                        await session.context.tracing.stop(path=str(temp_dir / "trace.zip"))
            if context is not None:
                with contextlib.suppress(Exception):
                    await context.close()
            if session is not None:
                if session.har_path and session.har_path.exists():
                    try:
                        import json

                        from backend.app.security.redactor import redact_har_dict

                        har_obj = json.loads(session.har_path.read_text(encoding="utf-8"))
                        scrubbed = redact_har_dict(har_obj, extra_secrets=spec.extra_secrets)
                        session.har_path.write_text(json.dumps(scrubbed), encoding="utf-8")
                    except Exception:
                        with contextlib.suppress(OSError):
                            session.har_path.unlink(missing_ok=True)
                        session.har_path = None
            try:
                await cleanup.aclose()
                if browser_acquired:
                    await self._release_browser_session(spec.engine)
            finally:
                if not allow_raw_capture:
                    with contextlib.suppress(OSError):
                        temp_dir.rmdir()
                self._semaphore.release()

    async def shutdown(self) -> None:
        for b in list(self._browsers.values()):
            with contextlib.suppress(Exception):
                await b.close()
        self._browsers.clear()
        if self._pw is not None:
            await self._pw.stop()
            self._pw = None


_pool: BoundedBrowserPool | None = None


def get_browser_pool() -> BoundedBrowserPool:
    global _pool
    if _pool is None:
        _pool = BoundedBrowserPool()
    return _pool
