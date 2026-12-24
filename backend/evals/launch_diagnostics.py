"""Deterministic checks for historical objectives on disposable upstream releases."""

from __future__ import annotations

from playwright.async_api import Error as BrowserError

from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool

_TILES = """() => [...document.querySelectorAll('.tile-container .tile')]
    .map(tile => [tile.className.match(/tile-position-\\d+-\\d+/)?.[0], tile.textContent.trim()])
    .sort().map(JSON.stringify).join('|')"""


async def observe_original_objective(application: str, url: str) -> dict:
    """The scripted browser supplies controls; this evidence never scores autonomous agent success."""
    result: dict = {"scripted": True, "positive": False, "negative": False, "detail": ""}
    step = "initial control"
    async with get_browser_pool().open_session(BrowserSessionSpec(
        run_id="launch-diagnostic", session_id=f"original-{application}",
        allowed_primary_hosts={"127.0.0.1:8765"}, read_only=True, record_har=False, record_video=False,
    )) as browser:
        page = browser.page
        await page.goto(url, wait_until="domcontentloaded", timeout=20_000)
        try:
            if application == "todomvc":
                field = page.get_by_placeholder("What needs to be done?")
                item = page.locator(".todo-list li").get_by_text("Review launch notes", exact=True)
                result["negative"] = not await item.is_visible()
                await field.fill("Review launch notes", timeout=4000)
                result["not_verified_on_fill_alone"] = not await item.is_visible()
                await field.press("Enter", timeout=4000)
                await item.wait_for(timeout=4000)
                result["positive"] = await item.is_visible()
                result["detail"] = "Disposable task requires form submission and a rendered list row."
            elif application == "game2048":
                await page.locator(".tile-container .tile").first.wait_for(timeout=5000)
                before = await page.evaluate(_TILES)
                result["negative"] = bool(before and before == await page.evaluate(_TILES))
                for key in ("ArrowLeft", "ArrowUp", "ArrowRight", "ArrowDown"):
                    await page.keyboard.press(key)
                    await page.wait_for_timeout(150)
                    after = await page.evaluate(_TILES)
                    if after and before != after:
                        result.update(positive=True, key=key, before=before, after=after)
                        break
                result["detail"] = "Matched visible board tile values and positions before and after local keyboard input."
            elif application == "tiddlywiki":
                link = page.locator('a[href="#%24%3A%2FControlPanel"], a[href="#$:/ControlPanel"]').first
                panel = page.locator('[data-tiddler-title="$:/ControlPanel"]').first
                result["negative"] = not await panel.is_visible()
                await link.click(timeout=4000)
                await panel.wait_for(timeout=4000)
                result["positive"] = await panel.is_visible()
                result["detail"] = "The label can pre-exist. The rendered Control Panel is the independent oracle."
            elif application == "jspaint":
                menubar = page.get_by_role("menubar")
                menu = menubar.get_by_role("menuitem", name="Help", exact=True)
                dialog = page.locator(".about-paint .window-title").get_by_text("About Paint", exact=True)
                result["negative"] = not await dialog.is_visible()
                step = "identify rendered top-level menus"
                await menubar.first.wait_for(timeout=6000)
                result["rendered_menu_labels"] = await menubar.get_by_role("menuitem").all_text_contents()
                if not await menu.count():
                    menu = menubar.locator(".help-menu-button")
                step = "open Help menu"
                await menu.click(timeout=5000)
                step = "activate About Paint menu item"
                await page.get_by_role("menuitem", name="About Paint", exact=True).click(timeout=5000)
                step = "verify About Paint dialog"
                await dialog.wait_for(timeout=5000)
                result["positive"] = await dialog.is_visible()
                result["detail"] = "Observed the independently identified About dialog after a scripted local menu interaction."
            elif application == "cyberchef":
                phrase = "limited or no Internet connectivity"
                input_text = page.get_by_text(phrase, exact=False).first
                result["negative"] = not await input_text.is_visible()
                await page.get_by_text("Download CyberChef", exact=False).first.click(timeout=10_000)
                await input_text.wait_for(timeout=5000)
                result["positive"] = await input_text.is_visible()
                result["detail"] = "The full browser text can contain helpful dialog content excluded by a short text summary."
        except BrowserError as exc:
            result["detail"] = f"Scripted check inconclusive during {step} ({type(exc).__name__})."
            if application == "jspaint":
                result["browser_errors"] = browser.page_errors[:3]
    return result
