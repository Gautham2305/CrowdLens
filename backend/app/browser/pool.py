"""Bounded Playwright Browser Pool, artifact capture, and memory safety."""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from playwright.async_api import Browser, BrowserContext, CDPSession, Page, Playwright
from playwright.async_api import Error as BrowserError

from backend.app.browser.capabilities import NOTHING, reads
from backend.app.browser.driver import browser_environment, start_browser_driver
from backend.app.browser.guard import NO_SPECULATION, NOTE_UNSEEN, ReadGuard, SignInGuard, carries, is_static
from backend.app.browser.network import ResourceJournal, browser_failure, origin_response, resource_identity
from backend.app.browser.resources import MIB, BrowserSlots, SessionLimits, available_memory
from backend.app.config import get_settings
from backend.app.security.egress_proxy import EgressScopePolicy, get_global_egress_proxy, isolated_egress_proxy
from backend.app.security.process_sandbox import PROXY_PORT, target_process_isolation_required
from backend.app.security.redactor import observed_secrets, redact_evidence_url, redact_text
from backend.app.security.ssrf import destination_in_scope

# These engines let CrowdLens inspect every request of the whole browser. The others get stricter pages instead, see guard.py.
INTERCEPTED = frozenset({"chromium"})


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
    storage_state: dict[str, Any] | None = None
    # The visit that submits the stored sign-in form. Just before it presses, the executor names the page and what it typed.
    sign_in: str | None = None
    submit_from: str | None = None
    typed: str | None = field(default=None, repr=False)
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

    async def settle(self, *, quiet: float = 0.3, limit: float = 4.0) -> bool:
        """Wait for the effects of an interaction. A page's load state never becomes busy again after a click."""
        loop = asyncio.get_running_loop()
        deadline, since, seen = loop.time() + limit, loop.time(), self._activity
        while loop.time() < deadline:
            await asyncio.sleep(0.05)
            if self._inflight or self._activity != seen:
                since, seen = loop.time(), self._activity
            elif loop.time() - since >= quiet:
                return True
        return False

    async def attach_observers(self) -> None:
        # Streams stay open by design and say nothing about whether the page has settled.
        def started(req) -> None:
            self._activity += 1
            if req.resource_type not in {"eventsource", "websocket", "media", "ping"}:
                self._inflight.add(req)

        def ended(req) -> None:
            self._activity += 1
            self._inflight.discard(req)

        self._inflight.clear()
        self.page.on("request", started)
        self.page.on("requestfinished", ended)
        self.page.on("requestfailed", ended)
        self.page.on("framenavigated", lambda _: setattr(self, "_activity", self._activity + 1))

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

        def said(message) -> None:
            if self._limits.allow() and len(self.console_events) < KEPT_EVENTS:
                self.console_events.append({"type": message.type, "text": redact_text(message.text[:MESSAGE], self.spec.extra_secrets)})

        def threw(error) -> None:
            if self._limits.allow() and len(self.page_errors) < KEPT_EVENTS:
                self.page_errors.append(redact_text(str(error)[:MESSAGE], self.spec.extra_secrets))

        self.page.on("console", said)
        self.page.on("pageerror", threw)
        self.page.on("requestfailed", failed)
        self.page.on("response", response)

    _denied: dict[Any, str] = field(default_factory=dict, repr=False)
    _limits: SessionLimits = field(default_factory=lambda: SessionLimits(lambda _: None), repr=False)
    _inflight: set[Any] = field(default_factory=set, repr=False)
    _activity: int = 0


CLOSE_SECONDS = 15
KEPT_EVENTS, MESSAGE = 2000, 20_000


async def _finish(operation: Callable[[], Awaitable[Any]], seconds: float = CLOSE_SECONDS) -> bool:
    """Close something without waiting for ever. A renderer that hangs must not keep the session open."""
    try:
        async with asyncio.timeout(seconds):
            await operation()
    except TimeoutError:
        return False
    except Exception:
        return True
    return True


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
        self._open = 0
        self._stuck = False
        self._browser_locks: dict[str, asyncio.Lock] = {
            "chromium": asyncio.Lock(),
            "firefox": asyncio.Lock(),
            "webkit": asyncio.Lock(),
        }

    async def _ensure_playwright(self) -> Playwright:
        async with self._driver_lock:
            # A driver that has died, for example for want of memory, must not fail every later session too.
            dead = self._pw is not None and not getattr(self._pw, "running", lambda: True)()
            if self._pw is not None and (dead or self._stuck and self._open <= 1):
                # Or something under it did not close. Ending the driver ends every process it started.
                self._browsers.clear()
                self._session_counts.clear()
                await _finish(self._pw.stop)
                self._pw = None
            if self._pw is None:
                self._pw, self._stuck = await start_browser_driver(), False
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

    async def check_memory_headroom(self) -> None:
        if available_memory() < 1024 * MIB:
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
        from backend.app.browser.signin import account, restore_session_storage

        # Before the slot, because a first or renewed sign-in needs a slot itself.
        holder = account.get()
        lent = await holder.state() if holder and holder.hosts & spec.allowed_primary_hosts else None
        await self._semaphore.acquire()
        self._open += 1
        session: ManagedBrowserSession | None = None
        browser_acquired = False
        browser: Browser | None = None
        private: Playwright | None = None
        ending: set[asyncio.Task[Any]] = set()
        context: BrowserContext | None = None
        cleanup = contextlib.AsyncExitStack()
        temp_dir = Path(tempfile.mkdtemp(prefix=f"cl_sess_{spec.session_id[:8]}_"))
        isolated = target_process_isolation_required()
        allow_raw_capture = get_settings().raw_evidence_media and not isolated and not spec.extra_secrets and not lent and not spec.sign_in
        tracing = allow_raw_capture
        try:
            await self.check_memory_headroom()
            settings = get_settings()
            scope = reads.get() if spec.read_only or spec.sign_in else None
            if spec.read_only and scope is None and settings.app_env == "production":
                scope = NOTHING
            policy = EgressScopePolicy(
                run_id=spec.run_id,
                primary_hosts=set(spec.allowed_primary_hosts),
                third_party_allowlist=set(spec.allowed_third_party_hosts) | (scope.asset_hosts if scope else set()),
            )
            # Browser-wide interception needs a browser that no other session shares.
            guarded = (spec.read_only or spec.sign_in is not None) and spec.engine in INTERCEPTED
            if isolated:
                proxy, proxy_socket = await cleanup.enter_async_context(isolated_egress_proxy(policy))
                driver = private = await start_browser_driver(proxy_socket)
                cleanup.push_async_callback(_finish, driver.stop)
                browser = await self._launch(driver, spec.engine, isolated=True)
                cleanup.push_async_callback(_finish, browser.close)
                proxy_port = PROXY_PORT
            else:
                proxy = await get_global_egress_proxy()
                proxy.register_run(policy)
                if guarded:
                    browser = await self._launch(await self._ensure_playwright(), spec.engine, isolated=False)
                    cleanup.push_async_callback(self._close_guarded, browser)
                else:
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
            if spec.storage_state or lent:
                ctx_kwargs["storage_state"] = spec.storage_state or (lent or {})["storage"]

            context = await browser.new_context(**ctx_kwargs)
            resources = ResourceJournal(spec.extra_secrets)
            origin = f"https://{next(iter(sorted(spec.allowed_primary_hosts)), 'target')}/"

            def note_limit(limit: str) -> None:
                resources.add(origin, "session", "policy_rejected", reason=f"limit_{limit}")

            policy.on_limit = note_limit

            def end(reason: str) -> None:
                note_limit(reason)
                if private is not None:
                    private.kill()  # type: ignore[attr-defined]
                else:
                    ending.add(asyncio.ensure_future(_finish(browser.close if guarded else context.close)))

            limits = SessionLimits(end)
            if private is not None:
                ending.add(asyncio.create_task(limits.watch_memory(private.pid)))  # type: ignore[attr-defined]
            hosts = policy.primary_hosts | policy.third_party_allowlist
            guard = SignInGuard(scope, hosts, policy.primary_hosts, spec.sign_in, resources) if spec.sign_in else ReadGuard(scope, hosts, resources)
            denied: dict[Any, str] = {}
            if guarded:
                await guard.attach(browser)

            async def refuse(route: Any, reason: str) -> None:
                req = route.request
                if len(denied) >= 4096:
                    denied.pop(next(iter(denied)))
                # Record before abort so absence of a browser callback cannot promote a denial.
                denied[req] = guard.deny(req.url, req.method, req.resource_type, reason)
                # An aborted navigation leaves the visitor on the page it started from.
                await route.abort("aborted" if req.resource_type == "document" else "blockedbyclient")

            async def _route_guard(route: Any) -> None:
                if not limits.allow():
                    return
                try:
                    await _judge(route)
                except BrowserError:
                    # Thousands of requests can wait when a flooded browser ends. None of them is worth a log entry.
                    if not limits.reached:
                        raise

            async def _judge(route: Any) -> None:
                req = route.request
                if isinstance(guard, SignInGuard):
                    admission = (req.method, req.url) if req.method not in {"GET", "HEAD"} else None
                    if admission:
                        # One request for each press, on the verified host, and only the one that carries what was typed.
                        # The site knows no session before it arrives, so a page gains nothing by adding requests of its own.
                        try:
                            # The page that opens afterwards is an ordinary page and may change nothing.
                            from_form = req.frame.url == spec.submit_from
                        except BrowserError:
                            from_form = False
                        if from_form and req.method == "POST" and spec.typed and carries(req.post_data_buffer, spec.typed):
                            spec.typed = None
                            guard.admitted.append(admission)
                    if reason := guard.refusal(req.url, req.method, req.resource_type):
                        await refuse(route, reason)
                        return
                    if admission and guarded:
                        guard.admitted.append(admission)  # The browser-wide check asks once more.
                    await route.continue_()
                    return
                if not spec.read_only:
                    web = req.url.lower().startswith(("http://", "https://"))
                    if web and policy.third_party_allowlist and not destination_in_scope(req.url, policy.primary_hosts) and (
                            req.method not in {"GET", "HEAD"} or req.resource_type == "document"):
                        # Another host may supply assets to a page. It is never a place to visit or to change.
                        await refuse(route, "other_origin")
                        return
                    reason = None if req.url.lower().startswith(("ws://", "wss://")) else \
                        ReadGuard(None, guard.hosts, resources).refusal(req.url, "GET", req.resource_type)
                    await (refuse(route, reason) if reason else route.continue_())
                    return
                guard.armed = spec.action_documents is not None
                body = req.post_data_buffer if req.method == "POST" and scope is not None else None
                if reason := guard.refusal(req.url, req.method, req.resource_type, body):
                    await refuse(route, reason)
                    return
                if spec.action_documents is not None and not req.url.lower().startswith(("data:image/", "blob:", "about:blank")):
                    # An interaction may read what the owner granted. Without a grant it may only open the
                    # exact document the executor admitted, so a handler cannot turn a click into another GET.
                    # The window stays armed for delayed callbacks.
                    admitted = scope is not None and (is_static(req.resource_type) or req.resource_type in {"xhr", "fetch"})
                    if req.resource_type == "document" and (scope is not None or req.url in spec.action_documents):
                        try:
                            admitted = req.is_navigation_request() and req.frame == session_page()
                        except BrowserError:
                            admitted = False
                        spec.action_documents.discard(req.url)
                    if not admitted:
                        await refuse(route, "unattested_interaction")
                        return
                if guarded or req.url.lower().startswith(("data:", "blob:", "about:")):
                    await route.continue_()
                elif reason := await guard.fetch_one_hop(route):
                    await refuse(route, reason)

            def session_page() -> Any:
                return (session.page if session is not None else page).main_frame

            await context.route("**/*", _route_guard)
            if lent and (script := restore_session_storage(lent)):
                await context.add_init_script(script)
            if spec.read_only or spec.sign_in:
                async def refuse_websocket(websocket: Any) -> None:
                    if not limits.allow():
                        return
                    guard.deny(websocket.url, "GET", "websocket", "socket")
                    await websocket.close(code=1008, reason="Observe mode")

                await context.route_web_socket("**/*", refuse_websocket)
                await context.add_init_script(NO_SPECULATION)
                if not guarded:
                    await context.add_init_script(NOTE_UNSEEN)
            if tracing:
                await context.tracing.start(screenshots=True, snapshots=True, sources=False)
            page = await context.new_page()

            cdp: CDPSession | None = None
            if spec.engine == "chromium":
                cdp_sess = await context.new_cdp_session(page)
                cdp = cdp_sess
                if spec.vision_deficiency and spec.vision_deficiency != "none":
                    with contextlib.suppress(Exception):
                        await cdp_sess.send("Emulation.setEmulatedVisionDeficiency", {"type": spec.vision_deficiency})

            if spec.zoom_percent != 100:
                await page.add_init_script(f"""(() => {{
                    const zoom = () => {{ if (document.documentElement) document.documentElement.style.zoom = '{spec.zoom_percent}%'; }};
                    if (document.documentElement) zoom();
                    else document.addEventListener('DOMContentLoaded', zoom, {{once: true}});
                }})();""")

            learned = observed_secrets()

            async def learn(response: Any) -> None:
                with contextlib.suppress(BrowserError):
                    learned.from_headers(await response.request.all_headers(), await response.all_headers())

            context.on("response", learn)
            session = ManagedBrowserSession(
                spec=spec,
                context=context,
                page=page,
                cdp=cdp,
                temp_dir=temp_dir,
                har_path=har_path,
                resources=resources,
                _denied=denied,
                _limits=limits,
            )
            await session.attach_observers()
            yield session
        finally:
            for task in ending:
                task.cancel()
            if session is not None and not session._closed:
                session._closed = True
                if session.cdp:
                    cdp_session = session.cdp
                    await _finish(lambda: cdp_session.send("Page.stopScreencast"), 5)
                if tracing:
                    held = session.context
                    await _finish(lambda: held.tracing.stop(path=str(temp_dir / "trace.zip")))
            if context is not None and not await _finish(context.close):
                self._stuck = True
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
                self._open -= 1
                self._semaphore.release()

    async def _close_guarded(self, browser: Browser) -> None:
        if not await _finish(browser.close):
            self._stuck = True

    async def shutdown(self) -> None:
        for b in list(self._browsers.values()):
            await _finish(b.close)
        self._browsers.clear()
        if self._pw is not None:
            await _finish(self._pw.stop)
            self._pw = None
        # A closed pool holds locks of the loop that used it, so the next caller gets a new one.
        global _pool
        if _pool is self:
            _pool = None


_pool: BoundedBrowserPool | None = None


def get_browser_pool() -> BoundedBrowserPool:
    global _pool
    if _pool is None:
        _pool = BoundedBrowserPool()
    return _pool
