"""Agent intelligence, citation validation, pairwise personas, mechanical enforcement & KLM tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from backend.app.agent.runtime import compute_klm_step_ms, inject_seeded_typo, verify_postconditions
from backend.app.appintel.explorer import (
    AppBrief,
    AppCitation,
    AudienceSegment,
    DiscoveryResult,
    DomainDimension,
    InferredWorkflow,
    _deterministic_fallback_brief,
    validate_and_filter_brief_citations,
)
from backend.app.personas.generator import build_coverage_map, generate_persona_population


def test_app_brief_citation_validator_rejects_fabricated_citations() -> None:
    brief = AppBrief(
        application_name="ClinicCare",
        purpose="Schedule clinic visits",
        value_proposition="Fast bookings",
        domain_category="healthcare",
        purpose_citations=[
            AppCitation(state_signature="sig_home", quote="ClinicCare Patient Portal"),
            AppCitation(state_signature="sig_fake", quote="Imagined claim"),
        ],
        features=["Booking"],
        workflows=[
            InferredWorkflow(
                name="Book Visit",
                entry_signature="sig_home",
                steps_summary=["Click book"],
                expected_completion_signal="Confirmation",
                citations=[AppCitation(state_signature="sig_home", quote="Book Appointment")],
            ),
            InferredWorkflow(
                name="Hallucinated Workflow",
                entry_signature="sig_fake",
                steps_summary=["Ghost step"],
                expected_completion_signal="None",
                citations=[AppCitation(state_signature="sig_fake", quote="Never existed")],
            ),
        ],
        audience_segments=[
            AudienceSegment(
                id="patient",
                name="Patient",
                description="Books visits",
                weight=1.0,
                citations=[AppCitation(state_signature="sig_home", quote="ClinicCare Patient Portal")],
            )
        ],
        domain_dimensions=[
            DomainDimension(name="visit_urgency", description="Urgency", levels=["routine", "urgent"]),
            DomainDimension(name="insurance_familiarity", description="Knowledge", levels=["low", "high"]),
        ],
        business_model="clinic_copay",
    )
    cleaned, rejected = validate_and_filter_brief_citations(
        brief, {"sig_home": "ClinicCare Patient Portal Book Appointment Pay Copay"}
    )
    assert rejected >= 2
    assert len(cleaned.workflows) == 1
    assert cleaned.workflows[0].name == "Book Visit"


@pytest.mark.asyncio
async def test_dynamic_persona_generation_adapts_including_instant_audit() -> None:
    brief = AppBrief(
        application_name="ClinicCare",
        purpose="Clinic scheduling",
        value_proposition="Book doctors",
        domain_category="healthcare",
        purpose_citations=[AppCitation(state_signature="s1", quote="ClinicCare")],
        features=["Booking"],
        workflows=[
            InferredWorkflow(
                name="Book Appointment",
                entry_signature="s1",
                steps_summary=["Select date"],
                expected_completion_signal="Confirmed",
                citations=[AppCitation(state_signature="s1", quote="Book")],
            )
        ],
        audience_segments=[
            AudienceSegment(id="new_patient", name="New Patient", description="First visit", weight=0.6, citations=[AppCitation(state_signature="s1", quote="Book")]),
            AudienceSegment(id="returning_patient", name="Returning Patient", description="Followup", weight=0.4, citations=[AppCitation(state_signature="s1", quote="Book")]),
        ],
        domain_dimensions=[
            DomainDimension(name="care_urgency", description="Urgency", levels=["routine", "acute"]),
            DomainDimension(name="medical_literacy", description="Literacy", levels=["low", "high"]),
        ],
        business_model="fee_for_service",
    )
    disc = DiscoveryResult(
        entry_url="https://clinic.example.com",
        app_model={"states": [{"state_signature": "s1", "url": "https://clinic.example.com"}], "edges": []},
        fingerprint={"payment_providers": ["stripe"], "payment_sandbox_verified": False, "live_payment_detected": True},
        app_brief=brief,
    )

    # Full 20-agent population
    pop20 = await generate_persona_population(discovery=disc, agent_count=20, is_instant_audit=False)
    assert len(pop20) == 20
    modalities = {p.behavioral_profile.input_modality for p in pop20}
    assert {"pointer", "touch", "keyboard_only", "ax_tree_probe"}.issubset(modalities)
    assert all("care_urgency" in p.domain_attributes for p in pop20)

    # Instant Audit (2 personas) STILL adapts dynamically to domain_dimensions
    pop2 = await generate_persona_population(discovery=disc, agent_count=2, is_instant_audit=True)
    assert len(pop2) == 2
    assert all("care_urgency" in p.domain_attributes for p in pop2)

    # Coverage Map accounts for all 9 engines and flags blocked live payment
    cmap = build_coverage_map(disc, mode="sandbox", has_load_auth=False)
    assert len(cmap) == 9
    by_engine = {item.engine: item for item in cmap}
    assert by_engine["payments"].status == "blocked"
    assert by_engine["load"].status == "unauthorized"


def test_klm_modeled_time_and_seeded_typo() -> None:
    fast_scan = compute_klm_step_ms("click", 120, "scan", 0.9)
    slow_thorough = compute_klm_step_ms("click", 120, "thorough", 0.2)
    assert slow_thorough > fast_scan

    typo_val, changed = inject_seeded_typo("alex@inbox.crowdlens.local", "seed-1", 0.18)
    assert isinstance(changed, bool)
    assert isinstance(typo_val, str)


@pytest.mark.asyncio
async def test_navigation_mission_requires_the_observed_destination_and_heading():
    origin = "https://synthetic.test"
    states = [
        {"state_signature": "entry", "url": f"{origin}/", "title": "Sample hub", "headings": ["Sample hub"],
         "link_labels": ["Manual"], "understanding": {"page_type": "view"}},
        {"state_signature": "destination", "url": f"{origin}/manual", "title": "Machine manual",
         "headings": ["Machine manual"], "understanding": {"page_type": "view"}},
    ]
    discovery = DiscoveryResult(entry_url=f"{origin}/", app_brief=_deterministic_fallback_brief(states, f"{origin}/"),
                                app_model={"states": states, "edges": [{"from": "entry", "to": "destination", "label": "Manual"}]},
                                fingerprint={})
    persona, = await generate_persona_population(discovery=discovery, agent_count=1)
    assert persona.mission.entry_url == f"{origin}/"
    assert "Machine manual" not in persona.mission.goal_description
    session = SimpleNamespace(page_errors=[], response_events=[])
    rules = persona.mission.postconditions
    entry = SimpleNamespace(url=f"{origin}/", headings=["Machine manual"], visible_text="Machine manual")
    wrong_heading = SimpleNamespace(url=f"{origin}/manual", headings=["Service unavailable"], visible_text="Machine manual")
    reached = SimpleNamespace(url=f"{origin}/manual", headings=["Machine manual"], visible_text="Machine manual")
    assert not verify_postconditions(rules, entry, session, require_task_evidence=True)[0]
    assert not verify_postconditions(rules, wrong_heading, session, require_task_evidence=True)[0]
    assert verify_postconditions(rules, reached, session, require_task_evidence=True)[0]


def test_proving_ground_manifest_completeness() -> None:
    manifest = json.loads(Path("backend/proving_ground/ground_truth_manifest.json").read_text(encoding="utf-8"))
    engines = {d["engine"] for d in manifest["defects"]}
    assert engines == {
        "functional",
        "usability",
        "accessibility",
        "responsive",
        "cross_browser",
        "performance",
        "payments",
        "load",
        "security_hygiene",
    }
    assert len(manifest["held_out_defects"]) >= 10
