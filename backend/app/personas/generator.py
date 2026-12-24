"""Application-agnostic combinatorial Persona Generator & Coverage Map builder.

Supports 1..20 independent personas for full simulations AND dynamic 2-persona
Instant Audits—never relying on hardcoded industry/SaaS/e-commerce templates.
"""

from __future__ import annotations

import itertools
import math
import uuid
from collections import Counter
from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.app.agent.objectives import ObjectiveCondition, ObjectiveContract
from backend.app.appintel.explorer import AppBrief, DiscoveryResult, InferredWorkflow
from backend.app.appintel.intelligence import PERSONA_POPULATION_SIZE, ApplicationIntelligence, ObservedObjective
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

    # Combinatorial expansion up to N=20 using app-specific domain dimensions
    dim_combos = list(
        itertools.product(
            seg_ids,
            ["desktop_1440", "laptop_1280", "tablet_768", "mobile_390"],
            ["scan", "skim", "thorough"],
            ["standard", "zoom_200", "reflow_320", "reduced_motion"],
        )
    )
    stride = next(value for value in range(13, 13 + len(dim_combos)) if math.gcd(value, len(dim_combos)) == 1)
    combo_idx = 0
    while len(chosen) < count:
        seg, dev, rmode, vis = dim_combos[(combo_idx * stride) % len(dim_combos)]
        combo_idx += 1
        prof = round(0.2 + ((combo_idx * 17) % 75) / 100.0, 2)
        exp = round(0.15 + ((combo_idx * 23) % 80) / 100.0, 2)
        chosen.append(
            {
                "role_label": f"{seg.replace('_', ' ').title()} ({dev}, {rmode})",
                "segment_id": seg,
                "device": dev,
                "input_modality": "touch" if dev in {"mobile_390", "tablet_768"} else ("keyboard_only" if combo_idx % 5 == 0 else "pointer"),
                "reading_mode": rmode,
                "digital_proficiency": prof,
                "domain_expertise": exp,
                "patience": PatienceBudget(
                    max_modeled_seconds=120 + (combo_idx % 4) * 70,
                    max_failed_actions=2 + (combo_idx % 4),
                    max_backtracks=2 + (combo_idx % 3),
                ),
                "risk_aversion": round(0.2 + ((combo_idx * 19) % 75) / 100.0, 2),
                "price_sensitivity": round(0.2 + ((combo_idx * 29) % 75) / 100.0, 2),
                "vision": vis,
                "error_proneness": round(((combo_idx % 3) * 0.08), 2),
            }
        )

    # Assign app-specific domain dimensions round-robin across all selected vectors
    dims = brief.domain_dimensions
    for i, item in enumerate(chosen):
        item.setdefault("segment_id", seg_ids[i % len(seg_ids)])
        domain_attrs: dict[str, str] = {}
        for d_idx, dim in enumerate(dims):
            domain_attrs[dim.name] = dim.levels[(i + d_idx) % len(dim.levels)]
        item["domain_attributes"] = domain_attrs
    return chosen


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
        CoverageMapItem(engine="functional", status="scheduled" if _want("functional") else "inapplicable", reason="Active on all crawled & agent-visited states" if _want("functional") else "Excluded by run configuration"),
        CoverageMapItem(engine="usability", status="scheduled" if _want("usability") else "inapplicable", reason="Active across persona journeys & heuristic audit" if _want("usability") else "Excluded by run configuration"),
        CoverageMapItem(engine="accessibility", status="scheduled" if _want("accessibility") else "inapplicable", reason="axe-core on every unique state + keyboard walker + AX-tree probe" if _want("accessibility") else "Excluded by run configuration"),
        CoverageMapItem(engine="responsive", status="scheduled" if _want("responsive") else "inapplicable", reason="Mobile 390px, Tablet 768px & Desktop 1440px geometry checks" if _want("responsive") else "Excluded by run configuration"),
        CoverageMapItem(engine="cross_browser", status="scheduled" if _want("cross_browser") else "inapplicable", reason="Chromium, Firefox & WebKit execution differential" if _want("cross_browser") else "Excluded by run configuration"),
        CoverageMapItem(engine="performance", status="scheduled" if _want("performance") else "inapplicable", reason="Live Core Web Vitals + Lighthouse + optional CrUX field telemetry" if _want("performance") else "Excluded by run configuration"),
        CoverageMapItem(engine="security_hygiene", status="scheduled" if _want("security_hygiene") else "inapplicable", reason="Passive HTTP headers, cookies, mixed content, source maps & prompt-injection checks" if _want("security_hygiene") else "Excluded by run configuration"),
    ]

    # Payments engine applicability & safety guard
    if not _want("payments"):
        items.append(CoverageMapItem(engine="payments", status="inapplicable", reason="Excluded by run configuration"))
    elif not (fp.get("payment_providers") or fp.get("has_checkout_flow")):
        items.append(CoverageMapItem(engine="payments", status="inapplicable", reason="No payment provider or checkout workflow detected"))
    elif fp.get("live_payment_detected"):
        items.append(CoverageMapItem(engine="payments", status="blocked", reason="Live payment gateway detected (pk_live / production checkout); card entry hard-blocked"))
    elif mode != "sandbox":
        items.append(CoverageMapItem(engine="payments", status="unauthorized", reason=f"Payment checkout detected, but run mode is '{mode}' (requires Sandbox Attestation)"))
    elif not fp.get("payment_sandbox_verified"):
        items.append(CoverageMapItem(engine="payments", status="blocked", reason="Checkout detected without verified sandbox test key; running read-only pricing checks only"))
    else:
        items.append(CoverageMapItem(engine="payments", status="scheduled", reason="Verified sandbox payment environment detected; executing test card & price-consistency checks"))

    # Load engine applicability & authorization guard
    if not _want("load"):
        items.append(CoverageMapItem(engine="load", status="inapplicable", reason="Excluded by run configuration"))
    elif mode != "load" and not has_load_auth:
        items.append(CoverageMapItem(engine="load", status="unauthorized", reason="Requires Domain Verification, Sandbox Attestation & Signed Load Authorization"))
    elif not has_load_auth:
        items.append(CoverageMapItem(engine="load", status="unauthorized", reason="Missing active signed LoadAuthorization window"))
    else:
        items.append(CoverageMapItem(engine="load", status="scheduled", reason="Authorized HAR-to-k6 load & concurrent browser UX degradation probe"))

    return items


def _apply_observed_objective(persona: GeneratedPersona, objective: ObservedObjective, states: dict) -> None:
    source = states[objective.source_state]
    destination = states.get(objective.destination_state)
    profile = persona.behavioral_profile
    if profile.input_modality in {"keyboard_only", "ax_tree_probe"}:
        focus = "Use keyboard navigation and note whether focus and control names explain the available choices."
    elif profile.digital_proficiency < 0.55:
        focus = "Look for plain-language guidance before acting and note where a first-time visitor would hesitate."
    elif profile.device.has_touch:
        focus = "Check whether controls and feedback remain discoverable at your touch viewport."
    else:
        focus = "Look for the most direct advertised option, then consider an alternative if it stops making progress."

    if destination and objective.section_heading:
        goal = f"Find and review the {objective.section_heading} section. {focus}"
        rules = [{"type": "url_exact", "value": destination["url"]},
                 {"type": "viewport_heading", "value": objective.section_heading}]
        feasibility = "witnessed_section"
    elif destination and objective.panel_witness:
        goal = f"Find and review the additional information associated with {objective.label}. {focus}"
        rules = [{"type": "url_exact", "value": destination["url"]}, objective.panel_witness.model_dump()]
        feasibility = "witnessed_control"
    elif destination and objective.range_control_witness:
        goal = f"Find the {objective.label} control and inspect how it is presented without changing its value. {focus}"
        rules = [{"type": "url_exact", "value": destination["url"]}, objective.range_control_witness.model_dump()]
        feasibility = "witnessed_link"
    elif destination:
        goal = f"Find the {objective.label} section. {focus}"
        rules = [{"type": "url_exact", "value": destination["url"]},
                 {"type": "heading_exact", "value": objective.destination_heading or destination["headings"][0]}]
        feasibility = "witnessed_link"
    else:
        goals = {
            "canvas": "Identify the workspace and discover which tools the interface makes available.",
            "form": "Determine what the form is for and what the visitor needs before completing it.",
            "controls": "Identify the primary controls and determine what the interface says they do.",
            "reading": "Find the primary information and determine what a visitor can do next.",
        }
        goal = f"Explore {objective.label}. Inspect two distinct named sections and compare their information. {focus}"
        rules = []
        feasibility = "observed_surface"
    source_heading = objective.starts_with_heading
    contract = ObjectiveContract(
        id=objective.id, goal=goal, start_url=source["url"], kind="journey" if destination else "exploration",
        feasibility=feasibility,
        start_conditions=(ObjectiveCondition(type="heading_exact", value=source_heading),) if source_heading else (),
        completion=tuple(ObjectiveCondition.model_validate(rule) for rule in rules),
    )
    persona.mission = persona.mission.model_copy(update={
        "title": f"{objective.kind.title()} · {objective.label}", "goal_description": goal,
        "entry_url": source["url"], "target_workflow": objective.label, "postconditions": rules,
        "objective_id": objective.id, "objective_kind": objective.kind, "interaction": objective.interaction,
        "exploration_sections_required": 0 if destination else 2,
        "objective_contract": contract, "objective_context": contract.destination_context,
        "user_motivation": (f"Locate the observed {objective.label} destination." if destination else goals.get(objective.interaction, goals["reading"])),
        "journey_complexity": ("moderate" if profile.digital_proficiency < 0.55 or not profile.device.has_touch else "simple")
        if destination else "exploratory",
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


def _assign_master_population(personas, intelligence, states, policy, sealed):
    objectives = {objective.id: objective for objective in intelligence.objectives}
    assignments = {assignment.slot: assignment for assignment in intelligence.persona_assignments}
    issues = intelligence.assignment_issues or {}
    used = Counter()
    unresolved = []

    def apply(persona, objective, *, require_journey=False):
        if (objective is None or objective.source_state not in states
                or (objective.destination_state and objective.destination_state not in states)):
            return False
        if objective.kind == "exploration" and not sealed:
            state = states[objective.source_state]
            sections = {str(name).strip().casefold() for name in state.get("content_sections", []) if str(name).strip()}
            if len(sections) < 2 or objective.interaction in {"form", "canvas"}:
                return False
        trial = persona.model_copy()
        try:
            _apply_observed_objective(trial, objective, states)
            contract = trial.mission.objective_contract
            if require_journey and contract.kind != "journey":
                return False
            if policy is not None:
                contract.admit(policy, persona.behavioral_profile.input_modality, sealed=sealed,
                               require_journey=require_journey)
        except ValueError:
            return False
        persona.mission = trial.mission
        persona.expectations = trial.expectations
        used[objective.id] += 1
        return True

    for slot, persona in enumerate(personas, 1):
        assignment = assignments.get(slot)
        if assignment is None or not apply(persona, objectives.get(assignment.objective_id)):
            unresolved.append((persona, issues.get(slot, "objective_not_admitted" if assignment else "missing_slot")))
            continue
        persona.mission.assignment_status = "master"
        persona.mission.user_role = assignment.role
        persona.mission.user_motivation = assignment.motivation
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
    sealed_assignments: bool = False,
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
                background=(
                    f"Evaluating {brief.application_name} ({brief.domain_category}). "
                    f"Domain traits: {vec['domain_attributes']}. "
                    f"Proficiency={bp.digital_proficiency}, Reading={bp.reading_mode}, Modality={bp.input_modality}."
                ),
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
                                  assignment_policy, sealed_assignments)
    elif intelligence and intelligence.objectives:
        states_by_id = {state["state_signature"]: state for state in states}
        for index, persona in enumerate(personas):
            _apply_observed_objective(persona, intelligence.objectives[index % len(intelligence.objectives)], states_by_id)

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
