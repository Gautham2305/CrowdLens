"""Application-agnostic combinatorial Persona Generator & Coverage Map builder.

Supports 1..20 independent personas for full simulations AND dynamic 2-persona
Instant Audits—never relying on hardcoded industry/SaaS/e-commerce templates.
"""

from __future__ import annotations

import hashlib
import itertools
import math
import uuid
from collections import Counter
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.app.agent.objectives import Feasibility, ObjectiveCondition, ObjectiveContract
from backend.app.appintel.explorer import AppBrief, DiscoveryResult, InferredWorkflow
from backend.app.appintel.intelligence import ApplicationIntelligence, ObservedObjective
from backend.app.llm.gateway import LLMGateway
from backend.app.perception.serializer import wrap_untrusted_content
from backend.app.security.policy_gate import EnvironmentMode, PolicyContext


class DeviceProfile(BaseModel):
    name: Literal["desktop_1440", "laptop_1280", "tablet_768", "mobile_390"]
    width: int
    height: int
    has_touch: bool
    is_mobile: bool
    device_scale_factor: float = 1.0


DEVICE_CATALOG: dict[str, DeviceProfile] = {
    "desktop_1440": DeviceProfile(name="desktop_1440", width=1440, height=900, has_touch=False, is_mobile=False, device_scale_factor=1.0),
    "laptop_1280": DeviceProfile(name="laptop_1280", width=1280, height=800, has_touch=False, is_mobile=False, device_scale_factor=1.0),
    "tablet_768": DeviceProfile(name="tablet_768", width=768, height=1024, has_touch=True, is_mobile=True, device_scale_factor=2.0),
    "mobile_390": DeviceProfile(name="mobile_390", width=390, height=844, has_touch=True, is_mobile=True, device_scale_factor=2.0),
}


class PatienceBudget(BaseModel):
    max_modeled_seconds: int = Field(ge=60, le=600)
    max_failed_actions: int = Field(ge=2, le=8)
    max_backtracks: int = Field(ge=2, le=6)
    frustration_threshold: float = 1.0


class VisionProfile(BaseModel):
    mode: Literal["standard", "zoom_200", "reflow_320", "deuteranopia", "blurredVision", "reduced_motion"] = "standard"
    zoom_percent: int = 100
    reduced_motion: bool = False
    cdp_deficiency: str | None = None


class BehavioralProfile(BaseModel):
    digital_proficiency: float = Field(ge=0.1, le=1.0)
    domain_expertise: float = Field(ge=0.1, le=1.0)
    reading_mode: Literal["scan", "skim", "thorough"]
    patience: PatienceBudget
    risk_aversion: float = Field(ge=0.0, le=1.0)
    price_sensitivity: float = Field(ge=0.0, le=1.0)
    input_modality: Literal["pointer", "touch", "keyboard_only", "ax_tree_probe"]
    device: DeviceProfile
    vision: VisionProfile
    locale: str = "en-US"
    error_proneness: float = Field(ge=0.0, le=0.2)


class PersonaMission(BaseModel):
    title: str
    goal_description: str
    entry_url: str
    target_workflow: str
    postconditions: list[dict[str, str]]  # e.g. [{"type": "url_contains", "value": "/billing"}]
    max_steps: int = 18
    # Earlier outcomes of a multi-step workflow, each with its own observable evidence.
    milestones: list[list[dict[str, str]]] = Field(default_factory=list, max_length=2)
    stage_goals: list[str] = Field(default_factory=list, max_length=3)
    workflow_objective_ids: list[str] = Field(default_factory=list, max_length=3)
    user_motivation: str | None = None
    user_role: str | None = None
    journey_complexity: Literal["simple", "moderate", "complex", "exploratory"] | None = None
    product_familiarity: Literal["first_visit", "occasional", "familiar"] | None = None
    objective_id: str | None = None
    objective_kind: Literal["navigation", "exploration"] | None = None
    interaction: Literal["navigation", "form", "canvas", "controls", "reading"] | None = None
    objective_contract: ObjectiveContract | None = None
    objective_context: str | None = None
    exploration_sections_required: int = Field(default=0, ge=0, le=2)
    assignment_status: Literal["master", "repaired", "unrecoverable"] | None = None
    assignment_failure: str | None = None


class GeneratedPersona(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    segment_id: str
    background: str
    expectations: list[str]
    abandonment_triggers: list[str]
    behavioral_profile: BehavioralProfile
    domain_attributes: dict[str, str]
    mission: PersonaMission
    provenance: Literal["synthetic"] = "synthetic"


class CoverageMapItem(BaseModel):
    engine: str
    status: Literal["scheduled", "inapplicable", "unauthorized", "blocked"]
    reason: str


class PersonaBatchNarration(BaseModel):
    personas: list[dict[str, Any]]


def _vision_from_key(vkey: str) -> VisionProfile:
    if vkey == "zoom_200":
        return VisionProfile(mode="zoom_200", zoom_percent=200)
    if vkey == "reflow_320":
        return VisionProfile(mode="reflow_320", zoom_percent=400)
    if vkey == "deuteranopia":
        return VisionProfile(mode="deuteranopia", cdp_deficiency="deuteranopia")
    if vkey == "blurredVision":
        return VisionProfile(mode="blurredVision", cdp_deficiency="blurredVision")
    if vkey == "reduced_motion":
        return VisionProfile(mode="reduced_motion", reduced_motion=True)
    return VisionProfile(mode="standard")


TRAITS = ("input_modality", "device", "reading_mode", "vision")
# Combinations a real visitor can have. Coverage is measured against these eight and no others.
MODALITY_DEVICES = {
    "pointer": ("desktop_1440", "laptop_1280"), "touch": ("mobile_390", "tablet_768"),
    "keyboard_only": ("desktop_1440", "laptop_1280"), "ax_tree_probe": ("desktop_1440", "laptop_1280"),
}


def _trait_pairs(item: Mapping[Any, Any]) -> list[tuple]:
    return [((a, item[a]), (b, item[b])) for a, b in itertools.combinations(TRAITS, 2)]


def population_coverage(personas: list[GeneratedPersona]) -> dict[str, Any]:
    """Describe what this cohort can and cannot speak for. The report shows it beside the results."""
    valid = {(modality, device) for modality, devices in MODALITY_DEVICES.items() for device in devices}
    seats = Counter((p.behavioral_profile.input_modality, p.behavioral_profile.device.name) for p in personas)
    goals = Counter(tuple(p.mission.workflow_objective_ids) or (p.mission.objective_id or p.mission.title,) for p in personas
                    if p.mission.assignment_status != "unrecoverable")
    assigned = sum(goals.values())
    return {
        "modality_by_viewport": {f"{modality} × {device}": seats[modality, device] for modality, device in sorted(valid)},
        "uncovered": sorted(f"{modality} × {device}" for modality, device in valid if not seats[modality, device]),
        "distinct_goals": len(goals),
        "duplicate_goal_share": round((assigned - len(goals)) / assigned, 3) if assigned else None,
        "multi_step_workflows": sum(len(p.mission.milestones) > 0 for p in personas),
        "vision": dict(Counter(p.behavioral_profile.vision.mode for p in personas)),
        "reading": dict(Counter(p.behavioral_profile.reading_mode for p in personas)),
    }


def _background(profile: BehavioralProfile, application: str) -> str:
    """The profile in words. It says only what the profile sets, so a reader can trust it as a description of the simulation."""
    skill = profile.digital_proficiency
    comfort = "new to software like this" if skill < 0.4 else "comfortable with everyday software" if skill < 0.75 else "very experienced with software"
    reads = {"scan": "scans pages quickly", "skim": "skims for what matters", "thorough": "reads pages carefully"}[profile.reading_mode]
    moves = {"touch": "uses touch", "keyboard_only": "uses only the keyboard", "ax_tree_probe": "sees only what a screen reader is told",
             "pointer": "uses a mouse"}[profile.input_modality]
    cares = [words for words, on in (("is careful with anything that costs money or cannot be undone", profile.risk_aversion >= 0.7),
                                     ("gives up early", profile.patience.max_failed_actions <= 2)) if on]
    return f"Uses {application} for the first time. Is {comfort}, {reads} and {moves}." + (f" {' and '.join(cares).capitalize()}." if cares else "")


def _sample_parameter_vectors(
    brief: AppBrief, count: int, is_instant_audit: bool
) -> list[dict[str, Any]]:
    """Pairwise combinatorial parameter sampling ensuring diverse coverage across N in [1, 20]."""
    count = max(1, min(count, 20))
    segments = brief.audience_segments or []
    seg_ids = [s.id for s in segments] or ["general_user"]

    # Mandatory distinct behavioral archetypes to guarantee non-homogeneous coverage
    seed_profiles: list[dict[str, Any]] = [
        {
            "role_label": "Impatient Mobile Scanner",
            "device": "mobile_390",
            "input_modality": "touch",
            "reading_mode": "scan",
            "digital_proficiency": 0.45,
            "domain_expertise": 0.25,
            "patience": PatienceBudget(max_modeled_seconds=110, max_failed_actions=2, max_backtracks=2),
            "risk_aversion": 0.85,
            "price_sensitivity": 0.8,
            "vision": "standard",
            "error_proneness": 0.12,
        },
        {
            "role_label": "Keyboard-Only Desktop Navigator",
            "device": "desktop_1440",
            "input_modality": "keyboard_only",
            "reading_mode": "skim",
            "digital_proficiency": 0.75,
            "domain_expertise": 0.6,
            "patience": PatienceBudget(max_modeled_seconds=260, max_failed_actions=4, max_backtracks=4),
            "risk_aversion": 0.5,
            "price_sensitivity": 0.5,
            "vision": "standard",
            "error_proneness": 0.0,
        },
        {
            "role_label": "Accessibility-Tree-Only Perception Probe",
            "device": "desktop_1440",
            "input_modality": "ax_tree_probe",
            "reading_mode": "thorough",
            "digital_proficiency": 0.7,
            "domain_expertise": 0.5,
            "patience": PatienceBudget(max_modeled_seconds=300, max_failed_actions=4, max_backtracks=4),
            "risk_aversion": 0.6,
            "price_sensitivity": 0.4,
            "vision": "standard",
            "error_proneness": 0.0,
        },
        {
            "role_label": "Cautious Novice Thorough Reader",
            "device": "laptop_1280",
            "input_modality": "pointer",
            "reading_mode": "thorough",
            "digital_proficiency": 0.25,
            "domain_expertise": 0.15,
            "patience": PatienceBudget(max_modeled_seconds=220, max_failed_actions=3, max_backtracks=3),
            "risk_aversion": 0.9,
            "price_sensitivity": 0.9,
            "vision": "zoom_200",
            "error_proneness": 0.16,
        },
        {
            "role_label": "Color-Deficient Tablet User",
            "device": "tablet_768",
            "input_modality": "touch",
            "reading_mode": "skim",
            "digital_proficiency": 0.6,
            "domain_expertise": 0.5,
            "patience": PatienceBudget(max_modeled_seconds=210, max_failed_actions=3, max_backtracks=3),
            "risk_aversion": 0.5,
            "price_sensitivity": 0.5,
            "vision": "deuteranopia",
            "error_proneness": 0.10,
        },
        {
            "role_label": "Power User Edge-Case Prober",
            "device": "desktop_1440",
            "input_modality": "pointer",
            "reading_mode": "scan",
            "digital_proficiency": 0.95,
            "domain_expertise": 0.9,
            "patience": PatienceBudget(max_modeled_seconds=360, max_failed_actions=6, max_backtracks=5),
            "risk_aversion": 0.2,
            "price_sensitivity": 0.3,
            "vision": "standard",
            "error_proneness": 0.18,
        },
    ]

    if is_instant_audit and count == 2:
        # Instant Audit still adapts dynamically to AppBrief segments + domain dimensions
        chosen = [seed_profiles[0], seed_profiles[2]]
    else:
        chosen = list(seed_profiles[:count])

    # Then add whichever combination covers the most pairs that no earlier seat has covered.
    options = [dict(zip(TRAITS, values, strict=True)) for values in itertools.product(
        MODALITY_DEVICES, DEVICE_CATALOG, ["scan", "skim", "thorough"], ["standard", "zoom_200", "reflow_320", "reduced_motion", "deuteranopia"])]
    options = [item for item in options if item["device"] in MODALITY_DEVICES[item["input_modality"]]
               and (item["vision"] != "reflow_320" or (item["input_modality"], item["device"]) == ("pointer", "laptop_1280"))
               and (item["input_modality"] != "ax_tree_probe" or item["vision"] == "standard")]
    covered = Counter(pair for item in chosen for pair in _trait_pairs(item))
    seats = Counter((item["input_modality"], item["device"]) for item in chosen)
    while len(chosen) < count:
        position = len(chosen)

        def gain(item):
            fresh = sum(not covered[pair] for pair in _trait_pairs(item))
            # Every way of operating the product at every viewport comes before finer detail.
            return (not seats[item["input_modality"], item["device"]], fresh, -seats[item["input_modality"], item["device"]])

        best = max(options, key=gain)
        covered.update(_trait_pairs(best))
        seats[best["input_modality"], best["device"]] += 1
        segment = seg_ids[position % len(seg_ids)]
        chosen.append({
            **best, "segment_id": segment,
            "role_label": f"{segment.replace('_', ' ').title()} ({best['device']}, {best['reading_mode']})",
            "digital_proficiency": round(0.2 + ((position * 17) % 75) / 100.0, 2),
            "domain_expertise": round(0.15 + ((position * 23) % 80) / 100.0, 2),
            "patience": PatienceBudget(max_modeled_seconds=120 + (position % 4) * 70, max_failed_actions=2 + (position % 4),
                                       max_backtracks=2 + (position % 3)),
            "risk_aversion": round(0.2 + ((position * 19) % 75) / 100.0, 2),
            "price_sensitivity": round(0.2 + ((position * 29) % 75) / 100.0, 2),
            "error_proneness": round((position % 3) * 0.08, 2),
        })

    # Assign app-specific domain dimensions round-robin across all selected vectors
    dims = brief.domain_dimensions
    for i, item in enumerate(chosen):
        item.setdefault("segment_id", seg_ids[i % len(seg_ids)])
        domain_attrs: dict[str, str] = {}
        for d_idx, dim in enumerate(dims):
            domain_attrs[dim.name] = dim.levels[(i + d_idx) % len(dim.levels)]
        item["domain_attributes"] = domain_attrs
    return chosen


NOT_CHOSEN = "You did not choose this check."


def build_coverage_map(
    discovery: DiscoveryResult,
    mode: EnvironmentMode,
    has_load_auth: bool,
    requested_engines: list[str] | None = None,
) -> list[CoverageMapItem]:
    """Explicitly document applicability/status for all 9 engines—never silently omit."""
    fp = discovery.fingerprint
    req = set(requested_engines) if requested_engines else None

    def _want(name: str) -> bool:
        return req is None or name in req

    items: list[CoverageMapItem] = [
        CoverageMapItem(engine="functional", status="scheduled" if _want("functional") else "inapplicable", reason="Every page that was read or that a persona visited" if _want("functional") else NOT_CHOSEN),
        CoverageMapItem(engine="usability", status="scheduled" if _want("usability") else "inapplicable", reason="The journeys of the personas" if _want("usability") else NOT_CHOSEN),
        CoverageMapItem(engine="accessibility", status="scheduled" if _want("accessibility") else "inapplicable", reason="The axe-core rules on every page, keyboard use and names for screen readers" if _want("accessibility") else NOT_CHOSEN),
        CoverageMapItem(engine="responsive", status="scheduled" if _want("responsive") else "inapplicable", reason="Layout at 390, 768 and 1440 pixels wide" if _want("responsive") else NOT_CHOSEN),
        CoverageMapItem(engine="cross_browser", status="scheduled" if _want("cross_browser") else "inapplicable", reason="The same pages in Chromium, Firefox and WebKit" if _want("cross_browser") else NOT_CHOSEN),
        CoverageMapItem(engine="performance", status="scheduled" if _want("performance") else "inapplicable", reason="Loading and response times in our lab" if _want("performance") else NOT_CHOSEN),
        CoverageMapItem(engine="security_hygiene", status="scheduled" if _want("security_hygiene") else "inapplicable", reason="Headers, cookies, mixed content, public source maps and hidden instructions" if _want("security_hygiene") else NOT_CHOSEN),
    ]

    # Payments engine applicability & safety guard
    if not _want("payments"):
        items.append(CoverageMapItem(engine="payments", status="inapplicable", reason=NOT_CHOSEN))
    elif not (fp.get("payment_providers") or fp.get("has_checkout_flow")):
        items.append(CoverageMapItem(engine="payments", status="inapplicable", reason="No checkout was found."))
    elif fp.get("live_payment_detected"):
        items.append(CoverageMapItem(engine="payments", status="blocked", reason="The checkout takes real payments, so CrowdLens did not touch it."))
    elif mode != "sandbox":
        items.append(CoverageMapItem(engine="payments", status="unauthorized", reason="A checkout was found. It is tested only in an environment that you have marked as a sandbox."))
    elif not fp.get("payment_sandbox_verified"):
        items.append(CoverageMapItem(engine="payments", status="blocked", reason="The checkout is not proved to be in test mode, so only the prices were compared."))
    else:
        items.append(CoverageMapItem(engine="payments", status="scheduled", reason="Test cards and prices in the sandbox checkout"))

    # Load engine applicability & authorization guard
    if not _want("load"):
        items.append(CoverageMapItem(engine="load", status="inapplicable", reason=NOT_CHOSEN))
    elif mode != "load" and not has_load_auth:
        items.append(CoverageMapItem(engine="load", status="unauthorized", reason="Needs a proved domain, a sandbox and your permission for load."))
    elif not has_load_auth:
        items.append(CoverageMapItem(engine="load", status="unauthorized", reason="No permission for load is valid now."))
    else:
        items.append(CoverageMapItem(engine="load", status="scheduled", reason="Many visitors at once, within your permission"))

    return items


def _focus(profile: BehavioralProfile) -> str:
    if profile.input_modality in {"keyboard_only", "ax_tree_probe"}:
        return "Use keyboard navigation and note whether focus and control names explain the available choices."
    if profile.digital_proficiency < 0.55:
        return "Look for plain-language guidance before acting and note where a first-time visitor would hesitate."
    if profile.device.has_touch:
        return "Check whether controls and feedback remain discoverable at your touch viewport."
    return "Look for the most direct advertised option, then consider an alternative if it stops making progress."


def objective_stage(objective: ObservedObjective, states: dict) -> tuple[str, list[dict[str, Any]], Feasibility]:
    """State one outcome in a visitor's words, with the evidence that proves it and how discovery witnessed it."""
    destination = states[objective.destination_state]
    here = {"type": "url_exact", "value": destination["url"]}
    if objective.section_heading:
        return (f"Find and review the {objective.section_heading} section.",
                [here, {"type": "viewport_heading", "value": objective.section_heading}], "witnessed_section")
    if objective.operator:
        operator = objective.operator
        kind, _, shown = operator.reveals[0].partition("|")
        last = operator.steps[-1].name
        if operator.kind == "navigation":
            evidence = {"type": "heading_exact", "value": shown} if kind == "heading" else {"type": "visible_role_name", "value": operator.reveals[0]}
            return f"Reach the place that {last} leads to.", [{"type": "url_exact", "value": operator.destination_url}, evidence], "witnessed_link"
        thing = {"heading": f"the {shown} view", "text": "the information it reveals"}.get(kind, f"the {shown} {kind}")
        return (f"Use the interface to bring up {thing} through {last}.",
                [{"type": "url_exact", "value": operator.url}, {"type": "revealed", "value": operator.reveals[0]}], "witnessed_operator")
    if objective.panel_witness:
        return (f"Find and review the additional information associated with {objective.label}.",
                [here, objective.panel_witness.model_dump()], "witnessed_control")
    if objective.range_control_witness:
        return (f"Find the {objective.label} control and inspect how it is presented without changing its value.",
                [here, objective.range_control_witness.model_dump()], "witnessed_link")
    if objective.field_witness:
        name = objective.field_witness.value.partition("|")[2]
        return (f"Find the {objective.label} and work out what it needs. Inspect it only. Do not enter or submit anything.",
                [here, {"type": "viewport_role_name", "value": f"{objective.field_witness.value.partition('|')[0]}|{name}"}], "witnessed_link")
    return (f"Find the {objective.label} section.",
            [here, {"type": "heading_exact", "value": objective.destination_heading or destination["headings"][0]}], "witnessed_link")


def _apply_objectives(persona: GeneratedPersona, objectives: list[ObservedObjective], states: dict) -> None:
    objective = objectives[0]
    source = states[objective.source_state]
    profile, focus = persona.behavioral_profile, _focus(persona.behavioral_profile)
    goals: list[str] = []
    stages: list[list[dict[str, Any]]] = []
    feasibility: Feasibility = "observed_surface"
    if states.get(objective.destination_state):
        for item in objectives:
            goal, rules, feasibility = objective_stage(item, states)
            goals.append(goal)
            stages.append(rules)
        steps = goals if len(goals) == 1 else [f"{index}. {goal}" for index, goal in enumerate(goals, 1)]
        goal = f"{' '.join(steps)} {focus}"
        motivation = f"Locate the observed {objective.label} destination."
    else:
        reading = {
            "canvas": "Identify the workspace and discover which tools the interface makes available.",
            "form": "Determine what the form is for and what the visitor needs before completing it.",
            "controls": "Identify the primary controls and determine what the interface says they do.",
        }.get(objective.interaction, "Find the primary information and determine what a visitor can do next.")
        goal = f"Explore {objective.label}. Inspect two distinct named sections and compare their information. {focus}"
        stages, feasibility, motivation = [[]], "observed_surface", reading
    source_heading = objective.starts_with_heading

    def conditions(rules):
        return tuple(ObjectiveCondition.model_validate(rule) for rule in rules)

    identity = objective.id if len(objectives) == 1 else "workflow-" + hashlib.sha256(
        ":".join(item.id for item in objectives).encode()).hexdigest()[:12]
    contract = ObjectiveContract(
        id=identity, goal=goal, start_url=source["url"], kind="journey" if stages[-1] else "exploration", feasibility=feasibility,
        start_conditions=(ObjectiveCondition(type="heading_exact", value=source_heading),) if source_heading else (),
        completion=conditions(stages[-1]), milestones=tuple(conditions(rules) for rules in stages[:-1]),
    )
    complexity = "exploratory" if not stages[-1] else ("complex" if len(stages) > 2 else "moderate") if len(stages) > 1 else (
        "moderate" if profile.digital_proficiency < 0.55 or not profile.device.has_touch else "simple")
    persona.mission = persona.mission.model_copy(update={
        "title": f"{objective.kind.title()} · {' → '.join(item.label for item in objectives)}"[:300], "goal_description": goal,
        "entry_url": source["url"], "target_workflow": objectives[-1].label, "postconditions": stages[-1],
        "milestones": stages[:-1], "stage_goals": goals, "workflow_objective_ids": [item.id for item in objectives],
        "objective_id": identity, "objective_kind": objective.kind, "interaction": objectives[-1].interaction,
        "exploration_sections_required": 0 if stages[-1] else 2,
        "objective_contract": contract, "objective_context": contract.destination_context,
        "user_motivation": motivation, "journey_complexity": complexity,
        "max_steps": min(30, persona.mission.max_steps + (persona.mission.max_steps // 3) * (len(stages) - 1)),
        "product_familiarity": ("first_visit" if profile.domain_expertise < 0.4 else "occasional"
                                if profile.domain_expertise < 0.7 else "familiar"),
    })
    persona.expectations = ["Clear next steps and observable feedback", focus]


def _observed_navigation_target(discovery: DiscoveryResult, workflow: InferredWorkflow) -> dict[str, str] | None:
    """Resolve a plain navigation task against a unique transition witnessed in discovery."""
    label = workflow.name.removeprefix("Navigate ")
    if label == workflow.name:
        return None
    states = {state["state_signature"]: state for state in discovery.app_model.get("states", [])}
    destinations = {edge["to"] for edge in discovery.app_model.get("edges", [])
                    if edge["from"] == workflow.entry_signature and edge["to"] != edge["from"] and edge["label"] == label
                    and edge["to"] in states}
    if len(destinations) != 1:
        return None
    target = states[destinations.pop()]
    heading = next((value for value in target.get("headings", []) if value.strip()), "")
    if not heading or target["url"] == states.get(workflow.entry_signature, {}).get("url"):
        return None
    return {"url": target["url"], "heading": heading}


def production_persona_slots(brief: AppBrief, is_instant_audit: bool, agent_count: int = 20) -> list[dict]:
    return [
        {"slot": index, "modality": "pointer" if vector["vision"] == "reflow_320" else vector["input_modality"], "device": "laptop_1280" if vector["vision"] == "reflow_320" else vector["device"],
         "vision": vector["vision"], "reading": vector["reading_mode"],
         "proficiency": vector["digital_proficiency"], "expertise": vector["domain_expertise"]}
        for index, vector in enumerate(_sample_parameter_vectors(brief, agent_count, is_instant_audit), 1)
    ]


MAX_DUPLICATE_GOALS = 0.2


def _assign_master_population(personas, intelligence, states, policy):
    objectives = {objective.id: objective for objective in intelligence.objectives}
    assignments = {assignment.slot: assignment for assignment in intelligence.persona_assignments}
    issues = intelligence.assignment_issues or {}
    used = Counter()
    unresolved = []

    def apply(persona, objective, *further, require_journey=False):
        chain = [objective, *further]
        if any(item is None or item.source_state not in states or (item.destination_state and item.destination_state not in states)
               for item in chain) or (further and any(item.kind != "navigation" for item in chain)):
            return False
        if objective.kind == "exploration":
            state = states[objective.source_state]
            sections = {str(name).strip().casefold() for name in state.get("content_sections", []) if str(name).strip()}
            if len(sections) < 2 or objective.interaction in {"form", "canvas"}:
                return False
        trial = persona.model_copy()
        try:
            _apply_objectives(trial, chain, states)
            contract = trial.mission.objective_contract
            if require_journey and contract.kind != "journey":
                return False
            if policy is not None:
                contract.admit(policy, persona.behavioral_profile.input_modality,
                               require_journey=require_journey)
        except ValueError:
            return False
        persona.mission = trial.mission
        persona.expectations = trial.expectations
        used.update(item.id for item in chain)
        return True

    for slot, persona in enumerate(personas, 1):
        assignment = assignments.get(slot)
        further = [objectives.get(value) for value in assignment.then] if assignment else []
        if assignment is None or not (apply(persona, objectives.get(assignment.objective_id), *further)
                                      or further and apply(persona, objectives.get(assignment.objective_id))):
            unresolved.append((persona, issues.get(slot, "objective_not_admitted" if assignment else "missing_slot")))
            continue
        persona.mission.assignment_status = "master"
        persona.mission.user_role = assignment.role
        persona.mission.user_motivation = assignment.motivation
        if len(persona.mission.workflow_objective_ids) < 3:
            persona.mission.journey_complexity = assignment.complexity

    witnessed = [objective for objective in objectives.values() if objective.kind == "navigation"]
    for persona, reason in unresolved:
        # One bounded pass through observed journeys, favoring coverage not supplied by valid slots.
        for objective in sorted(witnessed, key=lambda candidate: used[candidate.id]):
            if apply(persona, objective, require_journey=True):
                persona.mission.assignment_status = "repaired"
                persona.mission.assignment_failure = reason
                break
        else:
            persona.mission = persona.mission.model_copy(update={
                "title": "Objective unavailable", "goal_description": "No witnessed compatible journey was admitted.",
                "target_workflow": "unavailable", "postconditions": [], "assignment_status": "unrecoverable",
                "assignment_failure": reason,
            })

    # Several seats on one goal say less than the same seats on different goals. Keep the first objective that the
    # master chose and continue it with whatever the cohort has covered least.
    allowed = max(0, math.ceil(len(personas) * MAX_DUPLICATE_GOALS) - 1)
    seen: set[tuple[str, ...]] = set()
    for persona in personas:
        goal = tuple(persona.mission.workflow_objective_ids)
        if not goal or goal not in seen:
            seen.add(goal)
            continue
        if allowed:
            allowed -= 1
            continue
        first = objectives[goal[0]]
        kept = persona.mission.model_copy()
        fresh = sorted((item for item in witnessed if item.id not in goal), key=lambda item: used[item.id])
        chosen = [objectives[value] for value in goal]
        room = 3 - len(chosen)
        for addition in itertools.chain(*(itertools.combinations(fresh[:8], size) for size in range(1, room + 1))):
            # A section of the entry page is read before leaving it.
            chain = [item for item in addition if item.section_heading and not first.section_heading]
            chain += chosen + [item for item in addition if item not in chain]
            if tuple(item.id for item in chain) in seen or first.kind != "navigation":
                continue
            if apply(persona, *chain, require_journey=True):
                persona.mission = persona.mission.model_copy(update={
                    "assignment_status": kept.assignment_status, "assignment_failure": kept.assignment_failure,
                    "user_role": kept.user_role, "user_motivation": kept.user_motivation or persona.mission.user_motivation})
                used.subtract(goal)
                seen.add(tuple(persona.mission.workflow_objective_ids))
                break


async def generate_persona_population(
    *,
    discovery: DiscoveryResult,
    agent_count: int = 20,
    is_instant_audit: bool = False,
    llm_gateway: LLMGateway | None = None,
    run_id: str | None = None,
    org_id: str | None = None,
    use_master_assignments: bool = False,
    specified_objectives: tuple[ObjectiveContract, ...] | None = None,
    assign_independent_modalities: bool = False,
    assignment_policy: PolicyContext | None = None,
) -> list[GeneratedPersona]:
    """Generate 1..20 application-specific, mechanically-enforceable personas."""
    brief = discovery.app_brief
    vectors = _sample_parameter_vectors(brief, agent_count, is_instant_audit)
    workflows: list[InferredWorkflow] = brief.workflows or []
    states = discovery.app_model.get("states", [])

    intelligence_data = discovery.app_model.get("intelligence")
    intelligence = ApplicationIntelligence.model_validate(intelligence_data) if intelligence_data else None

    # Build grounded narrative descriptions
    personas: list[GeneratedPersona] = []
    for idx, vec in enumerate(vectors):
        dev_profile = DEVICE_CATALOG[vec["device"]]
        vis_profile = _vision_from_key(vec["vision"])
        # Handle 320px reflow viewport override mechanically
        if vis_profile.mode == "reflow_320":
            dev_profile = DeviceProfile(
                name="laptop_1280",
                width=1280,
                height=1024,
                has_touch=False,
                is_mobile=False,
                device_scale_factor=1.0,
            )

        wf = workflows[idx % len(workflows)] if workflows else None
        wf_entry_url = discovery.entry_url
        if wf:
            for st in states:
                if st["state_signature"] == wf.entry_signature:
                    wf_entry_url = st["url"]
                    break

        bp = BehavioralProfile(
            digital_proficiency=vec["digital_proficiency"],
            domain_expertise=vec["domain_expertise"],
            reading_mode=vec["reading_mode"],
            patience=vec["patience"],
            risk_aversion=vec["risk_aversion"],
            price_sensitivity=vec["price_sensitivity"],
            input_modality="pointer" if vis_profile.mode == "reflow_320" else vec["input_modality"],
            device=dev_profile,
            vision=vis_profile,
            error_proneness=vec["error_proneness"],
        )
        postconditions: list[dict[str, str]] = [
            {"type": "no_console_errors", "value": "true"},
            {"type": "http_status_ok", "value": "true"},
        ]
        destination = _observed_navigation_target(discovery, wf) if wf else None
        if destination:
            postconditions.extend([
                {"type": "url_exact", "value": destination["url"]},
                {"type": "heading_exact", "value": destination["heading"]},
            ])
        elif wf:
            # Derive workflow-specific observable postcondition from entry URL path / expected completion
            sig_token = wf.expected_completion_signal.strip()
            for st in states:
                if st["state_signature"] == wf.entry_signature:
                    path_seg = st["url"].rstrip("/").rsplit("/", 1)[-1].split("?")[0]
                    if path_seg and len(path_seg) >= 3:
                        postconditions.append({"type": "url_contains", "value": path_seg})
                    break
            if sig_token and len(sig_token) >= 5 and "error" not in sig_token.lower():
                postconditions.append({"type": "text_contains", "value": sig_token[:96]})

        mission = PersonaMission(
            title=wf.name if wf else f"Explore {brief.application_name}",
            goal_description=(
                f"As a {vec['role_label']} in segment '{vec['segment_id']}', accomplish: "
                f"{wf.name if wf else brief.purpose}."
            ),
            entry_url=wf_entry_url if destination or idx % 3 == 0 else discovery.entry_url,
            target_workflow=wf.name if wf else "primary_exploration",
            postconditions=postconditions,
            max_steps=8 if is_instant_audit else 18,
        )
        personas.append(
            GeneratedPersona(
                name=f"P{idx + 1:02d} — {vec['role_label']}",
                segment_id=vec["segment_id"],
                background=_background(bp, brief.application_name),
                expectations=[
                    wf.expected_completion_signal if wf else "Clear navigation and labels",
                    "Immediate feedback after interactions",
                ],
                abandonment_triggers=[
                    "Dead clicks or unresponsive controls",
                    "Unexpected billing/card demand before understanding value" if bp.risk_aversion > 0.7 else "Repeated unhandled errors",
                ],
                behavioral_profile=bp,
                domain_attributes=vec["domain_attributes"],
                mission=mission,
            )
        )

    if specified_objectives is not None:
        if assign_independent_modalities and len(specified_objectives) == len(personas):
            for persona, contract in zip(personas, specified_objectives, strict=True):
                modality, = contract.compatible_modalities
                persona.behavioral_profile = persona.behavioral_profile.model_copy(update={
                    "input_modality": modality, "device": DEVICE_CATALOG["desktop_1440"],
                    "vision": VisionProfile(),
                })
        if len(specified_objectives) != len(personas) or any(
            contract.kind != "journey" or contract.feasibility != "independently_specified" or
            persona.behavioral_profile.input_modality not in contract.compatible_modalities
            for contract, persona in zip(specified_objectives, personas, strict=False)
        ):
            raise ValueError("The execution cohort requires one compatible independent journey per persona.")
        for persona, contract in zip(personas, specified_objectives, strict=True):
            persona.mission = persona.mission.model_copy(update={
                "title": "Independently specified journey", "goal_description": contract.goal, "entry_url": contract.start_url,
                "target_workflow": "independent_journey", "postconditions": [rule.model_dump() for rule in contract.completion],
                "objective_id": contract.id, "objective_context": contract.destination_context,
                "objective_contract": contract, "objective_kind": "navigation", "interaction": "navigation",
                "journey_complexity": contract.complexity,
            })
            persona.expectations = ["Clear controls and observable progress."]
    elif intelligence and use_master_assignments:
        _assign_master_population(personas, intelligence, {state["state_signature"]: state for state in states},
                                  assignment_policy)
    elif intelligence and intelligence.objectives:
        states_by_id = {state["state_signature"]: state for state in states}
        for index, persona in enumerate(personas):
            _apply_objectives(persona, [intelligence.objectives[index % len(intelligence.objectives)]], states_by_id)

    # The optional legacy narrative enrichment has its own provider call.
    if specified_objectives is None and intelligence is None and llm_gateway and llm_gateway.is_live_configured and not is_instant_audit:
        compact_specs = [
            {
                "id": p.id,
                "segment_id": p.segment_id,
                "domain_attributes": p.domain_attributes,
                "modality": p.behavioral_profile.input_modality,
                "reading_mode": p.behavioral_profile.reading_mode,
                "proficiency": p.behavioral_profile.digital_proficiency,
                "risk_aversion": p.behavioral_profile.risk_aversion,
                "target_workflow": p.mission.target_workflow,
            }
            for p in personas
        ]
        batch, _ = await llm_gateway.generate_structured(
            tier="smart",
            bucket="personas",
            system_prompt=(
                "Write concise, realistic, non-stereotyped user names, backgrounds, expectations, and abandonment triggers "
                "for each sampled persona parameter vector for THIS specific application. "
                "Keep backgrounds strictly consistent with digital_proficiency and domain_expertise."
            ),
            user_text=wrap_untrusted_content(
                f"AppBrief: {brief.model_dump_json()}\nPersonaVectors: {compact_specs}"
            ),
            schema_model=PersonaBatchNarration,
            org_id=org_id,
            run_id=run_id,
            max_tokens=2200,
        )
        by_id = {str(item.get("id")): item for item in batch.personas if isinstance(item, dict)}
        for p in personas:
            enriched = by_id.get(p.id)
            if enriched:
                if enriched.get("name"):
                    p.name = str(enriched["name"])[:100]
                if enriched.get("background"):
                    p.background = str(enriched["background"])[:500]
                if isinstance(enriched.get("expectations"), list) and enriched["expectations"]:
                    p.expectations = [str(x)[:200] for x in enriched["expectations"][:4]]
                if isinstance(enriched.get("abandonment_triggers"), list) and enriched["abandonment_triggers"]:
                    p.abandonment_triggers = [str(x)[:200] for x in enriched["abandonment_triggers"][:4]]

    return personas
