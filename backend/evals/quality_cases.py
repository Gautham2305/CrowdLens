"""Independent outcomes and test data for two authorized upstream releases."""

from contextlib import asynccontextmanager

from backend.app.agent.journey import Journey, element_identity, page_context
from backend.app.agent.observations import ObservedControl, unnamed_controls
from backend.app.agent.runtime import bound_observe_actions
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.perception.serializer import capture_observation
from backend.app.security.policy_gate import PolicyContext
from backend.evals.intelligence_validation import SECTION_GOAL, check_control_panel, panel_visible

CASES = ("tiddlywiki", "todomvc")
GOALS = {"tiddlywiki": SECTION_GOAL, "todomvc": "Find the finished rehearsal item in a view showing only completed tasks."}
DONE = "Rehearsal notes reviewed"
OPEN = "Rehearsal follow-up pending"
HOST = "127.0.0.1:8765"


async def completed_view(page):
    tasks = page.locator(".todo-list")
    return (page.url.endswith("#/completed") and await tasks.get_by_text(DONE, exact=True).is_visible()
            and not await tasks.get_by_text(OPEN, exact=True).is_visible())


CHECKS = {"tiddlywiki": panel_visible, "todomvc": completed_view}


def spec(identity, *, touch=False, storage_state=None):
    return BrowserSessionSpec(run_id="quality-controls", session_id=identity, allowed_primary_hosts={HOST},
                              viewport={"width": 768 if touch else 1280, "height": 1024 if touch else 800},
                              has_touch=touch, is_mobile=touch, device_scale_factor=2 if touch else 1,
                              zoom_percent=100 if touch else 200, vision_deficiency="deuteranopia" if touch else None,
                              read_only=True, record_har=False, record_video=False, storage_state=storage_state)


async def seed_todos(page):
    # This pinned upstream distribution uses an in-memory store. Seed each fresh document using its own UI.
    new = page.get_by_placeholder("What needs to be done?")
    for task in (DONE, OPEN):
        await new.fill(task)
        await new.press("Enter")
    await page.locator("li").filter(has_text=DONE).get_by_role("checkbox").click()
    await page.locator("li.completed").get_by_text(DONE, exact=True).wait_for(timeout=4000)


async def check_todos(entry):
    proofs = {}
    policy = PolicyContext(mode="observe", allowed_origins={HOST}, test_inbox_domains=set(),
                           payment_sandbox_verified=False, live_payment_detected=False)
    for touch in (False, True):
        name = "touch" if touch else "mouse"
        async with get_browser_pool().open_session(spec(f"todos-{name}", touch=touch)) as session:
            page = session.page
            await page.goto(entry, wait_until="domcontentloaded", timeout=15000)
            await seed_todos(page)
            await page.locator(".todo-list li").first.wait_for(timeout=4000)
            obs = await capture_observation(page, include_screenshot=False)
            choices, _ = bound_observe_actions(obs, Journey(), policy, ["click"], include_inspection=True)
            labels = {label for label, _ in choices.values()}
            assert {"Active", "Completed"} <= labels and not await completed_view(page)
            await page.goto(f"{entry}#/active", wait_until="domcontentloaded")
            await page.locator(".todo-list").get_by_text(OPEN, exact=True).wait_for(timeout=4000)
            wrong = not await completed_view(page)
            await page.goto(f"{entry}#/completed", wait_until="domcontentloaded")
            await page.locator(".todo-list").get_by_text(DONE, exact=True).wait_for(timeout=4000)
            proofs[name] = {"baseline_negative": True, "wrong_action_negative": wrong,
                            "positive": await completed_view(page), "destination_url": page.url}
    return proofs


async def baseline_replay(entry):
    """Independently reconstruct candidate identities from the three archived wiki route contexts."""
    observations = set()
    for touch in (False, True):
        async with get_browser_pool().open_session(spec(f"recorded-controls-{touch}", touch=touch)) as session:
            page = session.page
            for suffix in ("", "#%24%3A%2FControlPanel", "#%24%3A%2FSiteTitle"):
                await page.goto(entry + suffix, wait_until="domcontentloaded", timeout=8000)
                await page.locator(".tc-tiddler-frame").first.wait_for(timeout=4000)
                await page.wait_for_timeout(250)
                obs = await capture_observation(page, include_screenshot=False)
                context = page_context(page.url)
                observations.update(await unnamed_controls(page, [ObservedControl(element_identity(context, e.css, e.role), e.css, e.role)
                                                                   for e in obs.elements[:60] if e.css]))
    return sorted(observations)


@asynccontextmanager
async def seeded_session(opener, session_spec, entry):
    async with opener(session_spec) as session:
        page = session.page
        navigate = page.goto

        async def navigate_seeded(url, **options):
            approved_document = url == entry or url.startswith(entry + "#")
            if approved_document and (url == entry or not page.url.startswith(entry)):
                initial = await navigate(entry, **options)
                await seed_todos(page)
                if url == entry:
                    return initial
            return await navigate(url, **options)

        page.goto = navigate_seeded
        try:
            yield session
        finally:
            page.goto = navigate
