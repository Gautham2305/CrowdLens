"""Offline validation of observed objective admission, verification, and wire contracts."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx2
import pytest
from backend.app.agent.journey import Action, Journey, element_identity, page_context
from backend.app.agent.runtime import verify_journey_completion
from backend.app.appintel.explorer import DiscoveryResult, _deterministic_fallback_brief, discover_application
from backend.app.appintel.intelligence import (
    ApplicationInterpretation,
    ProductionInterpretation,
    ProductionMasterResponse,
    build_intelligence,
    observed_objectives,
    production_master_schema,
)
from backend.app.browser.network import ResourceJournal
from backend.app.llm.gateway import AnthropicAdapter
from backend.app.llm.routing import FAST_MODEL, REASONING_MODEL, choose_persona_model
from backend.app.llm.structured import StructuredOutputError, validate_output
from backend.app.personas.generator import generate_persona_population


@pytest.fixture
def observations():
    start = {"state_signature": "start", "url": "https://sample.test/", "title": "Design workspace", "headings": ["Workspace"],
             "forms": [], "element_count": 7, "understanding": {"page_type": "view"}, "signals": {"canvas": True}}
    end = {**start, "state_signature": "guide", "url": "https://sample.test/guide", "title": "Reference",
           "headings": ["Reference"], "signals": {}}
    return [start, end], [{"from": "start", "to": "guide", "label": "Read the guide"}]


@pytest.mark.asyncio
async def test_population_has_observed_goals_and_does_not_invent_oracles(observations):
    states, edges = observations
    intelligence = await build_intelligence("observed", states, edges, False, None, run_id="run", org_id="org",
                                           extra_secrets=(), budget_cap=0)
    entry = states[0]["url"]
    discovery = DiscoveryResult(entry_url=entry, app_brief=_deterministic_fallback_brief(states, entry), fingerprint={},
                                app_model={"states": states, "edges": edges, "intelligence": intelligence.model_dump()})
    personas = await generate_persona_population(discovery=discovery, agent_count=20)
    assert len({persona.id for persona in personas}) == 20
    assert len({persona.behavioral_profile.model_dump_json() for persona in personas}) == 20
    assert len({persona.mission.objective_id for persona in personas}) == 3
    assert {persona.behavioral_profile.input_modality for persona in personas} >= {"keyboard_only", "ax_tree_probe", "touch", "pointer"}
    assert intelligence.coverage == "multi_state" and intelligence.visual_reasoning_needed
    navigation = [persona.mission for persona in personas if persona.mission.objective_kind == "navigation"]
    assert all(mission.entry_url == entry and states[1]["url"] not in mission.goal_description for mission in navigation)
    assert all(not persona.mission.postconditions for persona in personas if persona.mission.objective_kind == "exploration")


@pytest.mark.asyncio
async def test_discovery_keeps_fragment_views_and_excludes_failed_documents(monkeypatch):
    entry = "https://sample.test/"
    failure, fragment = f"{entry}unavailable", f"{entry}#workspace"

    class Page:
        async def goto(self, url, **_):
            self.url = url
            return None if url == fragment else SimpleNamespace(status=404 if url == failure else 200)

        async def wait_for_load_state(self, *_args, **_kwargs):
            pass

        async def content(self):
            return ""

        async def title(self):
            return {entry: "Entry", fragment: "Workspace"}[self.url]

        async def evaluate(self, _):
            return {}

    @asynccontextmanager
    async def open_session(_):
        yield SimpleNamespace(page=Page(), resources=ResourceJournal())

    async def capture(page, **_):
        links = [SimpleNamespace(role="link", name=name, href=url, type="", is_sensitive=False)
                 for name, url in (("Demo", failure), ("Open workspace", fragment))] if page.url == entry else []
        title = await page.title()
        return SimpleNamespace(url=page.url, title=title, headings=[title], visible_text=title,
                               elements=links, forms=[], state_signature=title, payment_signals={},
                               prompt_injection_findings=[], ax_tree_lines=[], ax_source="test")

    monkeypatch.setattr("backend.app.appintel.explorer.get_browser_pool", lambda: SimpleNamespace(open_session=open_session))
    monkeypatch.setattr("backend.app.appintel.explorer.capture_observation", capture)
    result = await discover_application(entry_url=entry, run_id="run", org_id="org", intelligence_mode="observed")
    assert result.blocked_routes == [{"url": failure, "reason": "Navigation returned HTTP 404"}]
    assert {state["title"] for state in result.app_model["states"]} == {"Entry", "Workspace"}
    assert {obj["label"] for obj in result.app_model["intelligence"]["objectives"]} == {"Entry", "Workspace", "Open workspace"}


@pytest.mark.asyncio
async def test_adviser_cannot_admit_unknown_objective_or_state(observations):
    states, edges = observations
    destination = next(item for item in observed_objectives(states, edges) if item.kind == "navigation")

    class Adviser:
        is_live_configured = True

        async def generate_structured(self, **kwargs):
            assert kwargs["model_override"] == "claude-opus-5-5"
            assert kwargs["max_tokens"] == 1600 and kwargs["max_run_budget_override"] == 0.12
            assert "image_png" not in kwargs
            assert f'"witnessed_alternatives": ["{destination.id}"]' in kwargs["user_text"]
            advice = ApplicationInterpretation(category="editor", purpose="drawing", audience=[], risks=[], unknowns=[],
                                               source_states=["start"], ranked_objective_ids=["invented"])
            return advice, SimpleNamespace(latency_ms=1, cost_usd=0)

    intelligence = await build_intelligence("opus", states, edges, False, Adviser(), run_id="run", org_id="org",
                                           extra_secrets=(), budget_cap=0.12)
    assert intelligence.advisory_status == "rejected"
    assert intelligence.interpretation is None and len(intelligence.objectives) == 3


@pytest.mark.asyncio
async def test_master_can_assign_witnessed_panel_without_receiving_verifier_excerpt(observations):
    states, edges = observations
    states[0]["panel_witness"] = "summary|Inventory|The marked tool drawer has three files"
    objective = next(item for item in observed_objectives(states, edges) if item.panel_witness)

    class Master:
        is_live_configured = True

        async def generate_structured(self, **options):
            assert '"reveals": "additional content"' in options["user_text"]
            assert "The marked tool drawer" not in options["user_text"]
            plan = {"slot": 1, "objective_id": objective.id, "complexity": "simple",
                    "role": "Workshop user", "motivation": "Check the inventory"}
            return ProductionInterpretation(category="Guide", purpose="Reference", audience=[], risks=[], unknowns=[],
                                            source_states=["start"], ranked_objective_ids=[objective.id], claims=[],
                                            persona_assignments=[plan]), SimpleNamespace(latency_ms=1, cost_usd=0)

    intelligence = await build_intelligence("opus", states, edges, False, Master(), run_id="run", org_id="org",
                                           extra_secrets=(), budget_cap=1, persona_slots=[{"slot": 1}])
    entry = states[0]["url"]
    discovery = DiscoveryResult(entry_url=entry, app_brief=_deterministic_fallback_brief(states, entry), fingerprint={},
                                app_model={"states": states, "edges": edges, "intelligence": intelligence.model_dump()})
    persona, = await generate_persona_population(discovery=discovery, agent_count=1, use_master_assignments=True)
    contract = persona.mission.objective_contract
    assert contract.feasibility == "witnessed_control" and contract.destination == entry
    assert contract.completion[1] == objective.panel_witness
    assert "The marked tool drawer" not in contract.goal


@pytest.mark.parametrize("fault", ["duplicate_slot", "unknown_objective"])
async def test_opus_production_assignments_reject_unadmitted_slots_and_objectives(observations, fault):
    states, edges = observations
    objective = observed_objectives(states, edges)[0].id

    class Master:
        is_live_configured = True

        async def generate_structured(self, **options):
            assert options["schema_model"] is ProductionMasterResponse
            assert options["model_override"] == "claude-opus-5-5"
            plans = [{"slot": slot, "objective_id": objective, "complexity": "simple", "role": "Reader",
                      "motivation": "Read today’s guide"} for slot in range(1, 21)]
            if fault == "duplicate_slot":
                plans[-1]["slot"] = 1
            else:
                plans[-1]["objective_id"] = "outside_catalog"
            return ProductionInterpretation(category="Guide", purpose="Reference", audience=[], risks=[], unknowns=[],
                                            source_states=["start"], ranked_objective_ids=[objective], claims=[],
                                            persona_assignments=plans), SimpleNamespace(latency_ms=1, cost_usd=0)

    result = await build_intelligence("opus", states, edges, False, Master(), run_id="run", org_id="org", extra_secrets=(),
                                       budget_cap=1, persona_slots=[{"slot": slot} for slot in range(1, 21)])
    assert result.advisory_status == "rejected"
    expected_issues = {1: "duplicate_slot", 20: "missing_slot"} if fault == "duplicate_slot" else {20: "unobserved_objective"}
    assert result.assignment_issues == expected_issues
    assert len(result.persona_assignments) == 20 - len(expected_issues) and len(result.objectives) == 3
    from backend.app.security.policy_gate import PolicyContext

    entry = states[0]["url"]
    discovery = DiscoveryResult(entry_url=entry, app_brief=_deterministic_fallback_brief(states, entry), fingerprint={},
                                app_model={"states": states, "edges": edges, "intelligence": result.model_dump()})
    personas = await generate_persona_population(discovery=discovery, agent_count=20, use_master_assignments=True,
                                                assignment_policy=PolicyContext("observe", {"sample.test"}, set(), False, False))
    assert all(p.mission.objective_id == objective for p in personas)
    assert [p.mission.assignment_failure for p in personas if p.mission.assignment_status == "repaired"] == list(expected_issues.values())
    assert sum(p.mission.user_role == "Reader" for p in personas) == 20 - len(expected_issues)
    denied = await generate_persona_population(discovery=discovery, agent_count=20, use_master_assignments=True,
                                               assignment_policy=PolicyContext("observe", {"other.test"}, set(), False, False))
    assert all(p.mission.assignment_status == "unrecoverable" and p.mission.objective_contract is None for p in denied)


async def test_corrupt_advisory_metadata_does_not_erase_valid_slots(observations):
    states, edges = observations
    objective = observed_objectives(states, edges)[0].id
    response = ProductionMasterResponse({"category": None, "persona_assignments": {
        "slot_1": {"objective_id": objective, "complexity": "complex", "role": "Reader", "motivation": "Review the guide"},
        "slot_2": {"slot": 1}, "slot_3": {"objective_id": "outside"},
    }})

    class Master:
        is_live_configured = True

        async def generate_structured(self, **_):
            return response, SimpleNamespace(latency_ms=1, cost_usd=0)

    result = await build_intelligence("opus", states, edges, False, Master(), run_id="run", org_id="org", extra_secrets=(),
                                      budget_cap=1, persona_slots=[{"slot": slot} for slot in range(1, 5)])
    assert result.advisory_failure == {"code": "invalid_advisory_metadata"}
    assert [(item.slot, item.objective_id) for item in result.persona_assignments] == [(1, objective)]
    assert result.assignment_issues == {2: "invalid_assignment", 3: "invalid_assignment", 4: "missing_slot"}


async def test_opus_records_only_sanitized_schema_rejection(observations):
    states, edges = observations

    class Master:
        is_live_configured = True

        async def generate_structured(self, **options):
            validate_output(ProductionInterpretation, {"persona_assignments": {"slot_1": {
                "private browser text": "disposable data", "objective_id": "invalid"}}})

    result = await build_intelligence("opus", states, edges, False, Master(), run_id="run", org_id="org",
                                      extra_secrets=(), budget_cap=1, persona_slots=[{"slot": 1}])
    assert result.advisory_status == "rejected" and not result.persona_assignments
    assert result.advisory_failure["code"] == "structured_response_invalid"
    assert result.advisory_failure["issues"]
    assert "disposable data" not in result.model_dump_json() and "private browser text" not in result.model_dump_json()


def test_preexisting_completion_text_and_empty_action_history_are_rejected():
    goal = [{"type": "text_contains", "value": "Control Panel"}]
    entry = SimpleNamespace(visible_text="Home")
    reached = SimpleNamespace(visible_text="Control Panel")
    browser = SimpleNamespace(page_errors=[], response_events=[])
    journey = Journey()
    assert not verify_journey_completion(goal, entry, reached, browser, journey)[0]
    journey.record(Action(1, "scope", "before", "after", "activate", "item", "Open", "changed"))
    assert not verify_journey_completion(goal, reached, reached, browser, journey)[0]
    assert verify_journey_completion(goal, entry, reached, browser, journey)[0]


def test_same_document_fragment_completion_requires_exact_browser_witness():
    url = "https://sample.test/workspace"
    destination = url + "#inventory"
    goals = [{"type": "url_exact", "value": destination}, {"type": "heading_exact", "value": "Inventory"}]
    before = SimpleNamespace(url=url, headings=["Workspace"])
    after = SimpleNamespace(url=url, headings=["Workspace", "Inventory"])
    browser = SimpleNamespace(page_errors=[], response_events=[])
    context = page_context(url)
    journey = Journey()
    journey.record(Action(1, context, "entry", "other", "activate", "link", "Other", "changed",
                          effect="content", result_context=context, fragment_destination_context=page_context(url + "#other")))
    assert not verify_journey_completion(goals, before, after, browser, journey, require_attested_effect=True)[0]
    journey.record(Action(2, context, "other", "done", "activate", "link", "Inventory", "changed",
                          effect="content", result_context=context, fragment_destination_context=page_context(destination)))
    assert verify_journey_completion(goals, before, after, browser, journey, require_attested_effect=True)[0]
    assert not verify_journey_completion(goals, after, after, browser, journey, require_attested_effect=True)[0]
    assert not verify_journey_completion(goals, before, before, browser, journey, require_attested_effect=True)[0]
    other_document = SimpleNamespace(url=url + "?unrelated=1", headings=after.headings)
    assert not verify_journey_completion(goals, before, other_document, browser, journey, require_attested_effect=True)[0]


def test_cross_page_panel_requires_activation_of_the_exact_control():
    destination = "https://sample.test/inventory"
    goals = [{"type": "url_exact", "value": destination},
             {"type": "control_panel", "value": "summary|Inventory|@visible-table"}]
    initial = SimpleNamespace(url="https://sample.test/")
    control = SimpleNamespace(role="summary", name="Inventory", css="#inventory", panel_control=True,
                              panel_visible=True, panel_has_table=True)
    reached = SimpleNamespace(url=destination, elements=[control])
    browser = SimpleNamespace(page_errors=[], response_events=[])
    context = page_context(destination)
    journey = Journey()
    journey.record(Action(1, page_context(initial.url), "home", "inventory", "activate", "link", "Inventory",
                          "changed", effect="navigation", result_context=context))
    journey.record(Action(2, context, "inventory", "wrong-panel", "activate", "elsewhere", "Other",
                          "changed", effect="content", result_context=context))
    assert not verify_journey_completion(goals, initial, reached, browser, journey, require_attested_effect=True)[0]
    journey.record(Action(3, context, "wrong-panel", "right-panel", "activate",
                          element_identity(context, control.css, control.role), control.name, "changed",
                          effect="content", result_context=context))
    assert verify_journey_completion(goals, initial, reached, browser, journey, require_attested_effect=True)[0]


def test_section_objective_requires_new_viewport_evidence(observations):
    states, edges = observations
    start = states[0]
    start["headings"].append("Working with layers")
    start["content_sections"] = ["Working with layers", "Imagined heading"]
    section, = [item for item in observed_objectives(states, edges) if item.section_heading]
    assert section.label == "Working with layers" and section.destination_state == start["state_signature"]
    goals = [{"type": "url_exact", "value": start["url"]},
             {"type": "viewport_heading", "value": section.section_heading}]
    entry = SimpleNamespace(url=start["url"], viewport_sections=["Workspace"])
    reached = SimpleNamespace(url=start["url"], viewport_sections=[section.label])
    browser = SimpleNamespace(page_errors=[], response_events=[])
    history = Journey()
    assert not verify_journey_completion(goals, entry, reached, browser, history)[0]
    context = page_context(start["url"])
    history.record(Action(1, context, "before", "after", "scroll", "", "", "changed", "viewport", context))
    assert not verify_journey_completion(goals, entry, reached, browser, history)[0]
    assert not verify_journey_completion(goals, reached, reached, browser, history)[0]
    history.record(Action(2, context, "after", "after", "inspect_text", "", "Another section", "observed", "observation", context))
    assert not verify_journey_completion(goals, entry, reached, browser, history)[0]
    history.record(Action(3, context, "after", "after", "inspect_text", "", section.label, "observed", "observation", context))
    assert verify_journey_completion(goals, entry, reached, browser, history)[0]
    assert verify_journey_completion(goals, reached, reached, browser, history)[0]


@pytest.mark.asyncio
async def test_named_range_control_objective_requires_a_new_destination_and_viewport_evidence(observations):
    states, edges = observations
    origin, destination = (state["url"] for state in states)
    states[1]["named_range_controls"] = [
        ("slider", "Gain"), ("slider", "Gain"), ("spinbutton", "Output level"),
    ]
    intelligence = await build_intelligence("observed", states, edges, False, None, run_id="run", org_id="org",
                                           extra_secrets=(), budget_cap=0)
    objective, = [item for item in intelligence.objectives if item.range_control_witness]
    assert objective.range_control_witness.value == "spinbutton|Output level"
    discovery = DiscoveryResult(entry_url=origin, app_brief=_deterministic_fallback_brief(states, origin), fingerprint={},
                                app_model={"states": states, "edges": edges, "intelligence": intelligence.model_dump()})
    personas = await generate_persona_population(discovery=discovery, agent_count=6)
    contract = next(persona.mission.objective_contract for persona in personas if persona.mission.objective_id == objective.id)
    assert contract.kind == "journey" and contract.destination == destination and contract.start_url == origin
    assert contract.completion[1] == objective.range_control_witness
    history = Journey()
    initial = SimpleNamespace(url=origin)
    control = SimpleNamespace(role="spinbutton", name="Output level", in_viewport=False)
    reached = SimpleNamespace(url=destination, elements=[control])
    browser = SimpleNamespace(page_errors=[], response_events=[])
    context = page_context(destination)
    goals = [item.model_dump() for item in contract.completion]
    history.record(Action(1, page_context(origin), "home", "guide", "activate", "link", "Guide", "changed",
                          effect="navigation", result_context=context))
    assert not verify_journey_completion(goals, initial, reached, browser, history, require_attested_effect=True)[0]
    control.in_viewport = True
    assert verify_journey_completion(goals, initial, reached, browser, history, require_attested_effect=True)[0]
    reached.elements.append(control)
    assert not verify_journey_completion(goals, initial, reached, browser, history, require_attested_effect=True)[0]


def test_route_uses_measured_no_progress_and_two_escalation_slots():
    blocked = Action(1, "scope", "before", "before", "activate", "item", "Unavailable", "blocked")
    ineffective = Action(1, "scope", "before", "before", "activate", "item", "Try", "unchanged")

    def route(actions, calls=0, previous=None):
        return choose_persona_model(interaction="controls", step=3, state="before", actions=actions,
                                    stronger_calls=calls, last_model=previous)

    assert route([blocked, blocked]).model == FAST_MODEL
    assert route([ineffective, ineffective]).model == REASONING_MODEL
    assert route([ineffective, ineffective], 1, REASONING_MODEL).reason == "deescalated"
    assert route([ineffective, ineffective], 2).model == FAST_MODEL


@pytest.mark.asyncio
async def test_opus_structured_wire_uses_always_on_thinking(monkeypatch):
    messages = []
    model = "claude-opus-5-5"
    advice = {"category": "editor", "purpose": "drawing", "audience": [], "risks": [], "unknowns": [],
              "source_states": ["start"], "ranked_objective_ids": ["design"] * 15, "claims": [],
              "persona_assignments": {f"slot_{slot}": {"objective_id": "design", "complexity": "complex",
                  "role": "Volunteer designer working across different projects", "motivation": "Review sharing controls"}
                  for slot in range(1, 21)}}

    def respond(request):
        messages.append(json.loads(request.content))
        return httpx2.Response(200, json={"id": "msg_offline", "type": "message", "role": "assistant", "model": model,
                                        "content": [{"type": "text", "text": json.dumps(advice)}],
                                        "stop_reason": "end_turn", "usage": {"input_tokens": 42, "output_tokens": 12}})

    monkeypatch.setattr("backend.app.llm.gateway.anthropic.DefaultAsyncHttpxClient",
                        lambda **opts: httpx2.AsyncClient(transport=httpx2.MockTransport(respond), **opts))
    adapter = AnthropicAdapter("synthetic-offline", cache_system_prompt=False)
    try:
        receipt = await adapter.complete(model=model, system_prompt="Rank observed goals", user_text="Observed UI only",
                                         image_png=None, response_schema=production_master_schema(
                                             [{"slot": slot} for slot in range(1, 21)], ["design"], ["start"]), max_tokens=4096)
    finally:
        await adapter.close()
    request, = messages
    assert "thinking" not in request and "tool_choice" not in request and "temperature" not in request
    assert "effort" not in request["output_config"] and request["output_config"]["format"]["type"] == "json_schema"
    schema = request["output_config"]["format"]["schema"]
    assignments = schema["properties"]["persona_assignments"]
    assert assignments["required"] == [f"slot_{slot}" for slot in range(1, 21)] and not assignments["additionalProperties"]
    assert schema["$defs"]["PersonaAssignment"]["properties"]["objective_id"]["enum"] == ["design"]
    assert receipt.parsed == advice and receipt.model == model
    validated = validate_output(ProductionInterpretation, receipt.parsed)
    assert len(validated.persona_assignments) == 20 and validated.ranked_objective_ids == ["design"]
    assert all(item.complexity == "complex" and len(item.role) == 44 for item in validated.persona_assignments)
    invalid = {**advice, "persona_assignments": {"slot_1": {**advice["persona_assignments"]["slot_1"], "slot": 20}}}
    with pytest.raises(StructuredOutputError):
        validate_output(ProductionInterpretation, invalid)
