"""Bounded Playwright Browser Pool, CDP screencasting, artifact capture, and memory safety."""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil
from playwright.async_api import Browser, BrowserContext, CDPSession, Page, Playwright, async_playwright

from backend.app.config import get_settings
from backend.app.security.egress_proxy import EgressScopePolicy, get_global_egress_proxy
from backend.app.security.ssrf import SSRFBlockedError, validate_and_pin_url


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
    allowed_primary_hosts: set[str] = field(default_factory=set)
    allowed_third_party_hosts: set[str] = field(default_factory=set)
    record_har: bool = True
    record_video: bool = True
    enable_screencast: bool = False
    screencast_callback: Callable[[bytes], Coroutine[Any, Any, None]] | None = None
    storage_state: dict[str, Any] | None = None
    extra_secrets: tuple[str, ...] = ()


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
    _closed: bool = False

    async def attach_observers(self) -> None:
        self.page.on(
            "console",
            lambda msg: self.console_events.append(
                {"type": msg.type, "text": msg.text, "location": str(msg.location)}
            ),
        )
        self.page.on("pageerror", lambda exc: self.page_errors.append(str(exc)))
        self.page.on(
            "requestfailed",
            lambda req: self.network_failures.append(
                {
                    "url": req.url,
                    "method": req.method,
                    "resource_type": req.resource_type,
                    "failure": req.failure or "failed",
                }
            ),
        )
        self.page.on(
            "response",
            lambda res: self.response_events.append(
                {
                    "url": res.url,
                    "status": res.status,
                    "content_type": res.headers.get("content-type", ""),
                }
            )
            if res.status >= 400 or res.url.endswith(".map")
            else None,
        )


class BoundedBrowserPool:
    """Concurrency-bounded Playwright pool safe for 16 GB Windows laptops and lean VPS hosts."""

    def __init__(self, max_concurrent: int | None = None) -> None:
        settings = get_settings()
        self._max_concurrent = max_concurrent or settings.max_concurrent_browsers
        self._recycle_after = settings.browser_recycle_after_sessions
        self._semaphore = asyncio.Semaphore(self._max_concurrent)
        self._heavy_task_lock = asyncio.Lock()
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
        if self._pw is None:
            self._pw = await async_playwright().start()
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
                launcher = getattr(pw, engine)
                args = []
                if engine == "chromium":
                    # OS sandbox remains ENABLED (never --no-sandbox); reduce /dev/shm pressure
                    args = ["--disable-dev-shm-usage", "--disable-background-timer-throttling"]
                browser = await launcher.launch(headless=True, args=args)
                self._browsers[engine] = browser
                self._session_counts[engine] = 0

            self._session_counts[engine] = self._session_counts.get(engine, 0) + 1
            self._active_sessions[engine] = self._active_sessions.get(engine, 0) + 1
            return browser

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
        temp_dir = Path(tempfile.mkdtemp(prefix=f"cl_sess_{spec.session_id[:8]}_"))
        try:
            await self.check_memory_headroom()
            proxy = await get_global_egress_proxy()
            proxy.register_run(
                EgressScopePolicy(
                    run_id=spec.run_id,
                    primary_hosts=set(spec.allowed_primary_hosts),
                    third_party_allowlist=set(spec.allowed_third_party_hosts),
                )
            )
            browser = await self._get_browser(spec.engine)
            browser_acquired = True
            har_path = temp_dir / "session.har" if spec.record_har else None
            video_dir = str(temp_dir / "video") if spec.record_video else None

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
                "proxy": {"server": f"http://127.0.0.1:{proxy.port}", "username": spec.run_id, "password": "crowdlens"},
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

            # Secondary route guard for non-HTTP schemes & strict origin checks inside Playwright too
            async def _route_guard(route: Any) -> None:
                req = route.request
                url_lower = req.url.lower()
                if url_lower.startswith(("data:image/", "blob:", "about:blank")):
                    await route.continue_()
                    return
                if not url_lower.startswith(("http://", "https://", "ws://", "wss://")):
                    await route.abort("blockedbyclient")
                    return
                try:
                    validate_and_pin_url(req.url)
                    await route.continue_()
                except SSRFBlockedError:
                    await route.abort("blockedbyclient")

            await context.route("**/*", _route_guard)
            await context.tracing.start(screenshots=True, snapshots=True, sources=False)
            page = await context.new_page()

            cdp: CDPSession | None = None
            if spec.engine == "chromium":
                cdp_sess = await context.new_cdp_session(page)
                cdp = cdp_sess
                if spec.vision_deficiency and spec.vision_deficiency != "none":
                    with contextlib.suppress(Exception):
                        await cdp_sess.send("Emulation.setEmulatedVisionDeficiency", {"type": spec.vision_deficiency})
                if spec.enable_screencast and spec.screencast_callback:
                    cb = spec.screencast_callback

                    async def _on_frame(params: dict[str, Any]) -> None:
                        import base64

                        with contextlib.suppress(Exception):
                            await cdp_sess.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
                            await cb(base64.b64decode(params["data"]))

                    cdp_sess.on("Page.screencastFrame", lambda p: asyncio.create_task(_on_frame(p)))
                    await cdp_sess.send("Page.startScreencast", {"format": "jpeg", "quality": 55, "everyNthFrame": 2})

            if spec.zoom_percent != 100:
                await page.add_init_script(f"document.documentElement.style.zoom = '{spec.zoom_percent}%';")

            session = ManagedBrowserSession(
                spec=spec,
                context=context,
                page=page,
                cdp=cdp,
                temp_dir=temp_dir,
                har_path=har_path,
            )
            await session.attach_observers()
            yield session
        finally:
            if session is not None and not session._closed:
                session._closed = True
                if session.cdp:
                    with contextlib.suppress(Exception):
                        await session.cdp.send("Page.stopScreencast")
                with contextlib.suppress(Exception):
                    await session.context.tracing.stop(path=str(temp_dir / "trace.zip"))
                with contextlib.suppress(Exception):
                    await session.context.close()
                if session.har_path and session.har_path.exists():
                    with contextlib.suppress(Exception):
                        import json

                        from backend.app.security.redactor import redact_har_dict

                        har_obj = json.loads(session.har_path.read_text(encoding="utf-8"))
                        scrubbed = redact_har_dict(har_obj, extra_secrets=spec.extra_secrets)
                        session.har_path.write_text(json.dumps(scrubbed), encoding="utf-8")
            if browser_acquired:
                await self._release_browser_session(spec.engine)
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
