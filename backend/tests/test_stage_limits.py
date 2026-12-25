"""A page or a browser that never answers must not hold a run."""

import asyncio
import time
from uuid import uuid4

import psutil
import pytest
from backend.app.browser import pool as pool_module
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.tests.test_read_guard import ORIGIN, site  # noqa: F401


def spec(name):
    return BrowserSessionSpec(run_id=str(uuid4()), session_id=name, allowed_primary_hosts={"127.0.0.1:8765"}, record_har=False, record_video=False)


@pytest.mark.asyncio
async def test_a_page_that_never_yields_is_left_and_the_next_page_works(site):  # noqa: F811
    site.pages.update({"/": "<h1>Fine</h1>", "/stuck": "<h1>Stuck</h1><script>setTimeout(() => { for (;;) {} }, 50)</script>"})
    pool, began = get_browser_pool(), time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(6), pool.open_session(spec("stuck")) as session:
                await session.page.goto(ORIGIN + "/stuck")
                await asyncio.sleep(0.3)
                await session.page.evaluate("document.title")
        assert time.monotonic() - began < 6 + 3 * pool_module.CLOSE_SECONDS
        async with asyncio.timeout(30), pool.open_session(spec("next")) as session:
            await session.page.goto(ORIGIN + "/")
            assert await session.page.inner_text("h1") == "Fine"
    finally:
        await pool.shutdown()


@pytest.mark.asyncio
async def test_a_close_that_hangs_retires_the_driver(site, monkeypatch):  # noqa: F811
    site.pages["/"] = "<h1>Fine</h1>"
    monkeypatch.setattr(pool_module, "CLOSE_SECONDS", 1)
    pool = get_browser_pool()
    try:
        async with pool.open_session(spec("first")) as session:
            driver = pool._pw

            async def hangs():
                await asyncio.Event().wait()

            session.context.close = hangs
        assert pool._stuck
        async with asyncio.timeout(30), pool.open_session(spec("second")) as session:
            await session.page.goto(ORIGIN + "/")
            assert pool._pw is not driver and not pool._stuck
    finally:
        await pool.shutdown()


@pytest.mark.asyncio
async def test_a_driver_that_dies_does_not_fail_the_sessions_after_it(site):  # noqa: F811
    site.pages["/"] = "<h1>Fine</h1>"
    pool = get_browser_pool()
    try:
        async with pool.open_session(spec("first")) as session:
            await session.page.goto(ORIGIN + "/")
            driver, before = pool._pw, set(psutil.Process().children())
            for child in before:
                if "run-driver" in child.cmdline():
                    child.kill()
            with pytest.raises(Exception, match="closed"):
                await session.page.goto(ORIGIN + "/")
        for name in ("second", "third"):
            async with asyncio.timeout(30), pool.open_session(spec(name)) as session:
                await session.page.goto(ORIGIN + "/")
                assert await session.page.inner_text("h1") == "Fine"
        assert pool._pw is not driver
    finally:
        await pool.shutdown()
