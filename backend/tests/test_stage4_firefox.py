import os
from uuid import uuid4

import pytest
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.security.egress_proxy import EgressProxyServer
from backend.tests.test_engines_and_pipeline import proving_ground_server  # noqa: F401
from playwright.async_api import async_playwright


@pytest.mark.asyncio
async def test_firefox_uses_an_authenticated_scope(monkeypatch, proving_ground_server):
    async with async_playwright() as playwright:
        installed = os.path.exists(playwright.firefox.executable_path)
    if not installed and not os.environ.get("CROWDLENS_REQUIRE_ALL_BROWSERS"):
        pytest.skip("Firefox binary is not installed on this machine")
    seen = []
    original = EgressProxyServer._extract_run_id

    def classify(self, headers):
        result = original(self, headers)
        seen.append(("proxy-authorization" in headers, result is not None))
        return result

    monkeypatch.setattr(EgressProxyServer, "_extract_run_id", classify)
    pool = get_browser_pool()
    spec = BrowserSessionSpec(run_id=str(uuid4()), session_id=uuid4().hex, engine="firefox",
                              allowed_primary_hosts={"127.0.0.1:8765"}, record_har=False, record_video=False)
    try:
        async with pool.open_session(spec) as browser:
            response = await browser.page.goto(proving_ground_server + "/saas/dashboard?defects=all", timeout=15000)
            assert not any(e.status == 407 for e in browser.resources.since(0))
            assert not any(e["status"] == 407 for e in browser.response_events)
            assert browser.page_errors
            assert response and response.status == 200
            assert any(authorized and resolved for authorized, resolved in seen)
            assert all(authorized or not resolved for authorized, resolved in seen)
    finally:
        await pool.shutdown()
