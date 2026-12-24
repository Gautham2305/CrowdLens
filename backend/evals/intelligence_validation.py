"""Frozen, read-only real application objectives for the intelligence pilot."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import unquote, urljoin

from backend.app.agent.journey import Journey
from backend.app.agent.runtime import bound_observe_actions
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.perception.serializer import capture_observation
from backend.app.security.policy_gate import PolicyContext

ARMS = ("A", "B", "C")
PERSONAS = 2
STEPS = 4
SECTION_GOAL = "Find the settings panel and identify where the wiki's basic configuration is displayed."


@dataclass(frozen=True)
class Objective:
    expected_fragment: str = "$:/ControlPanel"
    wrong_fragment: str = "$:/SiteTitle"
    selector: str = '[data-tiddler-title="$:/ControlPanel"]'


PANEL = Objective()


async def panel_visible(page):
    return (unquote(page.url.partition("#")[2]) == PANEL.expected_fragment
            and await page.locator(PANEL.selector).first.is_visible())


async def check_control_panel(entry: str) -> dict:
    """Replay the same permissions and navigation primitive exposed by the Observe catalog."""
    all_results = {}
    policy = PolicyContext(mode="observe", allowed_origins={"127.0.0.1:8765"}, test_inbox_domains=set(),
                           payment_sandbox_verified=False, live_payment_detected=False)
    for profile, size in {"mouse": (1280, 800), "touch": (768, 1024)}.items():
        async with get_browser_pool().open_session(BrowserSessionSpec(
            run_id="intelligence-eligibility", session_id=f"tiddlywiki-{profile}", allowed_primary_hosts={"127.0.0.1:8765"},
            viewport={"width": size[0], "height": size[1]}, has_touch=profile == "touch", read_only=True,
            is_mobile=profile == "touch", device_scale_factor=2.0 if profile == "touch" else 1.0,
            zoom_percent=200 if profile == "mouse" else 100,
            vision_deficiency="deuteranopia" if profile == "touch" else None,
            record_har=False, record_video=False,
        )) as browser:
            page = browser.page
            panel = page.locator(PANEL.selector).first
            await page.goto(entry, wait_until="domcontentloaded", timeout=15000)
            await page.locator(".tc-tiddler-frame").first.wait_for(timeout=5000)
            obs = await capture_observation(page, include_screenshot=False)
            catalog, _ = bound_observe_actions(obs, Journey(), policy, ["click"], include_inspection=True)
            offers = {unquote(urljoin(obs.url, item.href).partition("#")[2]): urljoin(obs.url, item.href)
                      for item in obs.elements if f"open_{item.index}" in catalog}
            initial = not await panel.is_visible()
            wrong, positive = False, False
            destination_url = None
            if initial and PANEL.expected_fragment in offers and PANEL.wrong_fragment in offers:
                await page.goto(offers[PANEL.wrong_fragment], wait_until="domcontentloaded", timeout=8000)
                await page.wait_for_timeout(300)
                wrong = not await panel.is_visible()
                await page.goto(offers[PANEL.expected_fragment], wait_until="domcontentloaded", timeout=8000)
                await panel.wait_for(timeout=6000)
                destination_url = page.url
                positive = await panel_visible(page)
            all_results[profile] = {"positive": positive, "baseline_negative": initial, "wrong_action_negative": wrong,
                                    "destination_url": destination_url, "selector": PANEL.selector, "offered": sorted(offers),
                                    "observed_controls": len(obs.elements), "observed_roles": sorted({item.role for item in obs.elements}),
                                    "visible_fragment_links": sorted({unquote(item.href.partition("#")[2])
                                                                     for item in obs.elements if item.href.startswith("#")})}
    return all_results
