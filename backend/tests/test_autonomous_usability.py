"""Ground-truth and guard checks for the closed-domain benchmark."""

from __future__ import annotations

import pytest
from backend.app.llm.gateway import LLMCallResult
from backend.app.llm.pricing import RequestEstimate
from backend.evals.autonomous_usability import (
    Decision,
    ExperimentStop,
    Ledger,
    execute,
    open_fixture,
    public_observation,
    verify_finish,
)
from backend.evals.usability_fixtures import SCENARIOS


def test_one_experiment_and_per_step_reservations(tmp_path):
    path = tmp_path / "experiment.sqlite3"
    ledger = Ledger(path, "synthetic fixture fingerprint")
    with pytest.raises(FileExistsError):
        Ledger(path, "synthetic fixture fingerprint")
    with pytest.raises(ExperimentStop):
        ledger.reserve("trial", 1, RequestEstimate(6856, 384, 250_001))
    attempt = ledger.reserve("trial", 1, RequestEstimate(6856, 384, 1650))
    with pytest.raises(ExperimentStop, match="unresolved billing"):
        ledger.reserve("trial", 2, RequestEstimate(6856, 384, 1650))
    ledger.settle(attempt, LLMCallResult(
        text="", parsed=None, model="claude-haiku-5-5", provider="anthropic",
        input_tokens=980, output_tokens=68, cache_write_tokens=0, cache_read_tokens=0,
        cost_usd=0.000132, latency_ms=12,
    ))
    assert ledger.totals()["cost_micros"] == 132
    assert ledger.totals()["settled"] == 1
    with pytest.raises(ExperimentStop, match="aggregate cap"):
        ledger.reserve("trial", 2, RequestEstimate(6856, 384, 249_999))


@pytest.mark.asyncio
async def test_fixture_oracles_and_action_boundaries():
    harbor, clean = SCENARIOS
    async with open_fixture(harbor) as browser:
        assert not await verify_finish(browser, harbor, "18:40 at Gate C")
        await browser.page.goto(harbor.origin + harbor.obstacle)
        observation = await browser.observe()
        assert all("href" not in item and "id" not in item for item in public_observation(observation)["controls"])
        empty = browser.page.get_by_role("button", name="", exact=True)
        assert await empty.and_(browser.page.locator('[data-control="unlabeled-feedback"]')).count() == 1
        retry = next(item for item in observation["controls"] if item["id"] == "retry-reader")
        method, tabs = await execute(browser, Decision(action="activate", control=retry["number"]), "keyboard", retry)
        assert method == "keyboard" and tabs > 0
        assert browser.path == harbor.obstacle
        assert (await browser.observe())["text"] == observation["text"]
        mirror = next(item for item in observation["controls"] if item["id"] == "mirror")
        assert (await execute(browser, Decision(action="shortcut", control=mirror["number"]), "novice", mirror))[0] == (
            "invalid_modality_or_shortcut"
        )
        assert browser.path == harbor.obstacle
        await execute(browser, Decision(action="shortcut", control=mirror["number"]), "power", mirror)
        assert browser.path == "/collection"
    async with open_fixture(clean) as browser:
        for path in clean.screens:
            await browser.page.goto(clean.origin + path)
            assert all(item["name"] for item in (await browser.observe())["controls"])
        await browser.page.goto(clean.origin + "/dropoff")
        assert await verify_finish(browser, clean, "Cedar Desk closes at 3:25 pm")
        assert not await verify_finish(browser, clean, "Cedar Desk closes at 4:00 pm")
