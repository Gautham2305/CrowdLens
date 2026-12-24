"""Operators, multi-step workflows, cohort coverage and seat accounting on pages that production code knows nothing about."""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from backend.app.agent.journey import STALLED_LIMIT, UNPRODUCTIVE_LIMIT, Action, Journey
from backend.app.agent.runtime import run_persona_session
from backend.app.agent.termination import seat_summary
from backend.app.appintel.explorer import AppBrief, AppCitation, DiscoveryResult, DomainDimension, discover_application
from backend.app.appintel.intelligence import (
    ObservedObjective,
    PersonaAssignment,
    production_master_schema,
    validate_persona_assignments,
)
from backend.app.appintel.operators import Operator, OperatorStep
from backend.app.browser.capabilities import authorized_reads
from backend.app.browser.pool import get_browser_pool
from backend.app.personas.generator import (
    MODALITY_DEVICES,
    _assign_master_population,
    _sample_parameter_vectors,
    generate_persona_population,
    population_coverage,
)
from backend.tests.test_read_guard import ORIGIN, site, whole_site  # noqa: F401
from pydantic import ValidationError

WORKSHOP = """<title>Loom</title><h1>Loom workshop</h1>
<main><p id=banner></p>
<button id=inert>Sparkle</button>
<button id=burger aria-expanded=false onclick="tray.hidden=!tray.hidden;this.setAttribute('aria-expanded',!tray.hidden)">Toolbox</button>
<div id=tray hidden><button onclick="card.showModal()">Thread chart</button><button onclick="fetch('/wipe',{method:'POST'})">Reset loom</button></div>
<dialog id=card><h2>Thread weights</h2><p>Heavier thread needs a wider reed.</p><button onclick="card.close()">Close chart</button></dialog>
<button onclick="history.pushState({},'','/gallery');document.querySelector('main').innerHTML='<h2>Finished cloth</h2>'">See gallery</button>
<form action="/order" method=post><label>Colour <input name=colour></label><button>Place order</button></form></main>
<script>banner.textContent = 'Visitor note ' + Math.random().toString(36).replace(/[0-9]/g, 'x').slice(2) + ' of today'</script>"""


class GoalSeeker:
    """Stands in for the model. It presses what the current goal names, and nothing tells it the page's structure."""
    is_live_configured = True

    def __init__(self, plan):
        self.plan, self.seen = plan, []
        self.spend_tracker = SimpleNamespace(per_run_usd={})

    async def generate_structured(self, *, schema_model, schema_override=None, user_text="", **_):
        context = json.loads(user_text[user_text.index("{"):user_text.rindex("}") + 1])
        self.seen.append(context)
        choice = self.plan(context)
        return schema_model(choice=choice, rationale="simulated"), SimpleNamespace(
            model="stub", cost_usd=0, latency_ms=1, input_tokens=1, output_tokens=1, attempt_id=None)


def press(*labels):
    remaining = list(labels)

    def plan(context):
        for label in remaining:
            for key, name in context["actions"].items():
                if name == label and not key.startswith("tab_to"):
                    remaining.remove(label)
                    return key
        return "stop"
    return plan


async def run(persona, plan, ids):
    persona.behavioral_profile.input_modality = "pointer"
    seeker = GoalSeeker(plan)
    outcome = await run_persona_session(
        run_id=ids["run_id"], org_id=ids["org_id"], session_id=str(uuid4()), persona=persona, app_brief_summary="",
        mode="observe", allowed_primary_hosts={"127.0.0.1:8765"}, allowed_third_party_hosts=set(), llm_gateway=seeker,
        payment_sandbox_verified=False, live_payment_detected=False, grounded_intelligence=True, unified_intelligence=True)
    return outcome, seeker


@pytest.mark.asyncio
async def test_unseen_app_yields_operators_and_a_verified_workflow(site):  # noqa: F811
    site.pages["/"] = WORKSHOP
    site.pages["/gallery"] = "<h1>Loom workshop</h1><h2>Finished cloth</h2>"
    ids = dict(run_id=str(uuid4()), org_id=str(uuid4()))
    try:
        with authorized_reads(whole_site()):
            found = await discover_application(entry_url=ORIGIN + "/", **ids, intelligence_mode="observed", unified_intelligence=True, agent_count=1)
            operators = [Operator.model_validate(value) for value in found.app_model["operators"]]
            by_path = {tuple(step.name for step in operator.steps): operator for operator in operators}
            assert ("Toolbox",) in by_path and ("Toolbox", "Thread chart") in by_path, (by_path, found.app_model["operator_discovery"])
            chart = by_path["Toolbox", "Thread chart"]
            assert chart.reveals[0] == "heading|Thread weights"
            assert by_path[("See gallery",)].destination_url == ORIGIN + "/gallery"
            # The banner changes on every visit, and pressing the inert button shows nothing.
            assert not any("Visitor note" in reveal for operator in operators for reveal in operator.reveals)
            assert ("Sparkle",) not in by_path
            assert site.served.count("POST /order") == site.served.count("POST /wipe") == 0

            objectives = {value["id"]: ObservedObjective.model_validate(value) for value in found.app_model["intelligence"]["objectives"]}
            gallery = by_path[("See gallery",)]
            intelligence = SimpleNamespace(
                objectives=list(objectives.values()), assignment_issues={},
                persona_assignments=[PersonaAssignment(slot=1, objective_id=chart.id, then=[gallery.id], complexity="complex",
                                                       role="weaver", motivation="Choose thread, then see results")])
            states = {state["state_signature"]: state for state in found.app_model["states"]}

            async def attempt(*labels):
                persona, = await generate_persona_population(discovery=found, agent_count=1)
                _assign_master_population([persona], intelligence, states, None)
                assert len(persona.mission.milestones) == 1
                return await run(persona, press(*labels), ids)

            done, seeker = await attempt("Toolbox", "Thread chart", "Close chart", "See gallery")
            skipped, _ = await attempt("See gallery")
            partial, _ = await attempt("Toolbox", "Thread chart", "Close chart")
    finally:
        await get_browser_pool().shutdown()
    assert (done.status, done.outcome_verified, done.termination) == ("completed", True, "goal_verified"), done.outcome
    assert [stage["stage"] for stage in done.memory["milestones"]["reached"]] == [1, 2]
    assert [context["workflow"]["finished"] for context in seeker.seen] == [0, 0, 1, 1]
    # The final page alone is not the workflow, and neither is the first half.
    assert not skipped.outcome_verified and skipped.memory["milestones"]["reached"] == []
    assert not partial.outcome_verified and len(partial.memory["milestones"]["reached"]) == 1


def act(step, intent="activate", outcome="unchanged", effect="none", element="e", after="s", view=None):
    return Action(step, "page", "s", after, intent, element, element, outcome, effect, "page", None, view)


@pytest.mark.parametrize("pattern", [
    [dict(intent="scroll", outcome="changed", effect="viewport", view="v1"), dict(intent="scroll", outcome="changed", effect="viewport", view="v2")],
    [dict(intent="Tab", outcome="changed", effect="focus", view="f1"), dict()],
    [dict(intent="finish"), dict(intent="scroll", outcome="unchanged")],
])
def test_loops_end_whatever_mix_of_actions_they_use(pattern):
    journey = Journey()
    for step in range(1, 13):
        journey.record(act(step, **pattern[step % len(pattern)]))
        if journey.not_progressing:
            break
    assert journey.not_progressing and step <= STALLED_LIMIT * 2


def test_looking_around_is_allowed_until_it_leads_nowhere():
    journey = Journey()
    for step in range(1, UNPRODUCTIVE_LIMIT):
        journey.record(act(step, "scroll", "changed", "viewport", view=str(step)))
        assert not journey.not_progressing
    journey.record(act(20, "scroll", "changed", "viewport", view="last"))
    assert journey.not_progressing
    journey.record(act(21, outcome="changed", effect="content", after="new"))
    assert not journey.not_progressing


def test_every_seat_is_accounted_for():
    def seat(code, decisions):
        return SimpleNamespace(termination=code, memory={"model_routing": [{}] * decisions}, steps=[])
    summary = seat_summary([seat("goal_verified", 5), seat("allowance_exhausted", 0), seat("cancelled", 1)], 4)
    assert summary["terminations"] == {"allowance_exhausted": 1, "cancelled": 1, "goal_verified": 1}
    assert (summary["accounted"], summary["seats_without_decisions"], summary["tested_seats"], summary["untested_seats"]) == (3, 1, 1, 3)


CITED = [AppCitation(state_signature="home", quote="Loom")]
BRIEF = AppBrief(application_name="Loom", domain_category="craft", purpose="Weave", value_proposition="Cloth", purpose_citations=CITED,
                 features=[], workflows=[], audience_segments=[], business_model="unknown", domain_dimensions=[
                     DomainDimension(name=name, description=name, levels=["a", "b"]) for name in ("yarn", "width")])


@pytest.mark.parametrize("count", [10, 20])
def test_ten_seats_cover_every_way_of_operating_at_every_viewport(count):
    vectors = _sample_parameter_vectors(BRIEF, count, False)
    pairs = {(vector["input_modality"], vector["device"]) for vector in vectors}
    assert pairs == {(modality, device) for modality, devices in MODALITY_DEVICES.items() for device in devices}
    assert len(vectors) == count


def inventory(size):
    states = {"home": {"state_signature": "home", "url": ORIGIN + "/", "title": "Loom", "headings": ["Loom"], "forms": [], "element_count": 4}}
    objectives = [ObservedObjective(
        id=f"operator-{index}", label=f"Tool {index}", kind="navigation", source_state="home", destination_state="home", interaction="controls",
        operator=Operator(id=f"operator-{index}", source_state="home", url=ORIGIN + "/", reveals=[f"heading|Panel {index}"],
                          steps=[OperatorStep(role="button", name=f"Tool {index}", css=f"#t{index}")]),
    ) for index in range(size)]
    return states, objectives


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [3, 8])
async def test_seats_given_one_goal_are_spread_over_the_inventory(size):
    states, objectives = inventory(size)
    found = DiscoveryResult(entry_url=ORIGIN + "/", app_model={"states": list(states.values()), "edges": []}, fingerprint={}, app_brief=BRIEF)
    personas = await generate_persona_population(discovery=found, agent_count=10)
    # A lazy master sends everyone to the same place.
    _assign_master_population(personas, SimpleNamespace(objectives=objectives, assignment_issues={}, persona_assignments=[
        PersonaAssignment(slot=slot, objective_id="operator-0", complexity="simple", role="weaver", motivation=f"reason {slot}")
        for slot in range(1, 11)]), states, None)
    coverage = population_coverage(personas)
    assert coverage["uncovered"] == []
    if size == 8:
        assert coverage["duplicate_goal_share"] < 0.2, coverage
    # The master's choice stays first, and no seat is left with a goal that nothing can verify.
    assert all(persona.mission.workflow_objective_ids[0] == "operator-0" for persona in personas)
    assert all(persona.mission.postconditions and persona.mission.objective_contract.kind == "journey" for persona in personas)


def test_the_master_may_only_compose_from_what_was_observed():
    slots = [{"slot": 1}]
    schema = production_master_schema(slots, ["a", "b"], ["home"])
    assert schema["$defs"]["PersonaAssignment"]["properties"]["then"]["items"]["enum"] == ["a", "b"]
    entry = dict(objective_id="a", then=["b", "/admin", "a"][:2], complexity="simple", role="r", motivation="m")
    (assignment,), issues = validate_persona_assignments({"slot_1": entry}, slots, {"a", "b"}, ())
    assert assignment.then == ["b"] and not issues
    with pytest.raises(ValidationError):
        PersonaAssignment.model_validate(dict(entry, slot=1, then=["b", "b", "a"]))
