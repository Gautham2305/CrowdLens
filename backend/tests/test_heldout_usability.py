import pytest
from backend.app.agent.journey import element_identity, page_context
from backend.evals.autonomous_usability import Decision, execute, open_fixture, verify_finish
from backend.evals.heldout_usability import HELDOUT
from backend.evals.usability_validation import Finding, Scorer


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", HELDOUT, ids=lambda case: case.name)
async def test_heldout_truth_and_completion_oracles(scenario):
    async with open_fixture(scenario, layout=scenario.name.split("-")[0]) as browser:
        assert not await verify_finish(browser, scenario, " ".join(part[0] for part in scenario.answer_parts))
        scorer = Scorer(scenario)
        assert bool(scenario.truth) == scenario.name.endswith("-defects")
        for (kind, path, control_id), annotation in scenario.truth.items():
            await browser.page.goto(scenario.origin + path)
            before = await browser.observe()
            control = next(c for c in before["controls"] if c["id"] == control_id)
            context = page_context(browser.page.url)
            ref = element_identity(context, control_id, control["role"])
            scorer.controls[ref] = (path, control_id, control["name"])
            assert scorer.adjudicate(Finding(kind=kind, reference=ref, detail="unsupported"))["defect"] is None
            if kind == "accessibility":
                locator = browser.page.locator(f'[data-control="{control_id}"]')
                assert await locator.and_(browser.page.get_by_role("button", name="", exact=True)).count() == 1
                scorer.journey.watch("unnamed_control", context=context, element=ref, step=1,
                                     label="(unnamed control)", role=control["role"])
                detail = "The button has no accessible name."
            else:
                await execute(browser, Decision(action="activate", control=control["number"]), "novice", control)
                after = await browser.observe()
                if kind == "functionality":
                    assert browser.path == path and after["text"] == before["text"]
                    assert [item["id"] for item in after["controls"]] == [item["id"] for item in before["controls"]]
                    scorer.journey.watch("ineffective_activation", context=context, element=ref, step=1,
                                         label=control["name"], role=control["role"])
                    detail = "The activation produced no visible response."
                else:
                    assert browser.path != path
                    scorer.navigation.setdefault(ref, []).append((1, after["heading"]))
                    detail = "It led to " + after["heading"]
            assert scorer.adjudicate(Finding(kind=kind, reference=ref, detail=detail))["defect"] == annotation
        answers = [path for path, screen in scenario.screens.items() if screen.proof]
        assert len(answers) == 1
        await browser.page.goto(scenario.origin + answers[0])
        assert await verify_finish(browser, scenario, " ".join(part[0] for part in scenario.answer_parts))
        assert not await verify_finish(browser, scenario, "unrelated content")
