"""Bind the sealed APG stages to the existing tenant, queue and signed evidence."""

import hashlib
import hmac
import json
from pathlib import Path
from uuid import UUID

from sqlalchemy import select

from backend.app.agent.objectives import ObjectiveCondition, ObjectiveContract
from backend.app.config import get_settings
from backend.app.db.models import Environment, Run
from backend.app.evidence.store import EvidenceStore, sign_run_manifest, verify_run_manifest
from backend.app.security.apg_diagnostic import (
    APG_COMBINED_CAP_MICROS,
    APG_CONTINUATION_COMBINED,
    APG_CONTINUATION_FINANCE,
    APG_CONTINUATION_MAX_NEW,
    APG_CONTINUATION_PRIOR_PAID,
    APG_CONTINUATION_PRIOR_RUNS,
    APG_COVERAGE_APPROVAL,
    APG_FINANCIAL_APPROVAL,
    APG_HISTORICAL_MICROS,
    APG_HISTORICAL_SONNET_HOLD_MICROS,
    APG_LAYOUT_COMBINED,
    APG_LAYOUT_MAX_NEW,
    APG_LAYOUT_PRIOR_MICROS,
    APG_LAYOUT_SEAL,
    APG_NEW_CAP_MICROS,
    APG_ORIGIN,
    APG_PLAYGROUND_COMBINED,
    APG_PLAYGROUND_MAX_NEW,
    APG_PLAYGROUND_PERSONA_MICROS,
    APG_PLAYGROUND_SEAL,
    APG_STAGES,
    APG_SWITCH_COMBINED,
    APG_SWITCH_MAX_NEW,
    APG_SWITCH_PRIOR_MICROS,
    APG_SWITCH_SEAL,
    APG_WIKI_COMBINED,
    APG_WIKI_MAX_NEW,
    APG_WIKI_PRIOR_MICROS,
    APG_WIKI_SEAL,
)

_CASES = (
    ("B1", "tabs/examples/tabs-manual.html", "pointer", "Find the biography of Ida da Fonseca.",
     "tab|Ida da Fonseca|Ida", "complex"),
    ("B2", "disclosure/examples/disclosure-faq.html", "keyboard_only", "Find the parking policy for holidays.",
     "button|Is there free parking on holidays?|No exceptions are made for any holiday or recess", "simple"),
    ("B3", "accordion/examples/accordion.html", "pointer",
     "Identify the details needed for a shipping address without entering personal information.",
     "button|Shipping Address|City", "moderate"),
    ("B4", "disclosure/examples/disclosure-image-description.html", "keyboard_only",
     "Read the numerical data behind Minard's chart.", "button|Data Table for Minard's Chart|@visible-table", "moderate"),
)


def apg_objectives() -> tuple[ObjectiveContract, ...]:
    return tuple(
        ObjectiveContract(id=case, goal=goal, start_url=url, kind="journey", feasibility="independently_specified",
                          compatible_modalities=(modality,), complexity=complexity, completion=(
                              ObjectiveCondition(type="url_exact", value=url),
                              ObjectiveCondition(type="control_panel", value=panel),
                          ))
        for case, path, modality, goal, panel, complexity in _CASES
        for url in (f"{APG_ORIGIN}/patterns/{path}",)
    )


def read_signed_approval(path: Path, purpose: str) -> dict:
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 8192:
        raise ValueError("Required private APG approval is unavailable.")
    try:
        envelope = json.loads(path.read_bytes())
        approval = envelope["approval"]
        signature = envelope["signature"]
    except (KeyError, ValueError, TypeError, OSError) as exc:
        raise ValueError("Malformed private APG approval.") from exc
    if (not isinstance(approval, dict) or not isinstance(signature, str) or approval.get("purpose") != purpose
            or not hmac.compare_digest(sign_run_manifest(approval), signature)):
        raise ValueError("Invalid private APG approval.")
    return approval


def verify_apg_financial_approval(seal: str) -> None:
    approved = read_signed_approval(APG_FINANCIAL_APPROVAL, "apg_financial_approval")
    if (approved.get("seal_sha256") != seal or approved.get("combined_micros") != APG_COMBINED_CAP_MICROS
            or approved.get("new_micros") != APG_NEW_CAP_MICROS or approved.get("historical_micros") != APG_HISTORICAL_MICROS
            or approved.get("sonnet_hold_micros") != APG_HISTORICAL_SONNET_HOLD_MICROS
            or type(approved.get("confirmed_provider_credit_micros")) is not int
            or approved["confirmed_provider_credit_micros"] < APG_NEW_CAP_MICROS or approved.get("auto_reload") is not False):
        raise ValueError("The revised APG financial envelope has no matching signed approval.")


async def read_apg_stage(db, current: Run, stage: str, store: EvidenceStore) -> tuple[dict, str]:
    (entry, seats), = [item for item, name in APG_STAGES.items() if name == stage]
    prior = (await db.scalars(select(Run).join(Environment, Run.environment_id == Environment.id).where(
        Run.org_id == current.org_id, Run.project_id == current.project_id, Run.status == "completed",
        Run.agent_count == seats, Run.mode == "observe", Environment.base_url == entry,
        Environment.org_id == current.org_id, Environment.project_id == current.project_id,
    ).limit(2))).all()
    if len(prior) != 1:
        raise RuntimeError("The APG cohort requires one completed prior stage in the same tenant and project.")
    previous = prior[0]
    manifest = previous.manifest_json
    if (not previous.manifest_signature or manifest.get("run_id") != str(previous.id)
            or manifest.get("org_id") != str(previous.org_id)
            or not verify_run_manifest(manifest, previous.manifest_signature, store)[0]):
        raise RuntimeError("The prior APG stage failed signed evidence verification.")
    try:
        [ref] = [ref for ref in manifest["artifacts"] if ref["kind"] == "apg_stage_json"]
        if ref["storage_key"] != f"{current.org_id}/{previous.id}/{ref['sha256']}":
            raise ValueError("APG evidence is bound to the wrong run.")
        packet = json.loads(store.read_bytes(ref["storage_key"]))
        if packet["stage"] != stage or packet["run_id"] != str(previous.id):
            raise ValueError("APG evidence refers to the wrong stage.")
        return packet, ref["sha256"]
    except (KeyError, ValueError, TypeError) as exc:
        raise RuntimeError("The prior APG stage did not preserve the required evidence.") from exc


def continuation_finance() -> dict:
    seal = Path("/study-control/continuation.json")
    approved = read_signed_approval(APG_CONTINUATION_FINANCE, "apg_continuation_finance")
    settings = get_settings()
    if settings.validation_apg_playground_workload:
        prior = approved.get("prior_paid_micros")
        if approved.get("stage") != "M" or type(prior) is not int or prior <= APG_WIKI_PRIOR_MICROS:
            raise ValueError("The Playground seal requires settled history from the completed TiddlyWiki workload.")
        digest = APG_PLAYGROUND_SEAL
        ceiling = min(APG_PLAYGROUND_MAX_NEW, APG_PLAYGROUND_COMBINED - APG_HISTORICAL_MICROS - prior)
        combined = APG_HISTORICAL_MICROS + prior + ceiling
        if ceiling <= APG_PLAYGROUND_PERSONA_MICROS:
            raise ValueError("The remaining Playground allocation cannot fund the complete scheduled workload.")
    elif settings.validation_apg_wiki_workload:
        digest, combined, ceiling, prior = APG_WIKI_SEAL, APG_WIKI_COMBINED, APG_WIKI_MAX_NEW, APG_WIKI_PRIOR_MICROS
        if approved.get("stage") != "L":
            raise ValueError("The signed approval does not identify the real-app workload.")
    elif settings.validation_apg_layout_holdout:
        digest, combined, ceiling, prior = APG_LAYOUT_SEAL, APG_LAYOUT_COMBINED, APG_LAYOUT_MAX_NEW, APG_LAYOUT_PRIOR_MICROS
        if approved.get("stage") != "K":
            raise ValueError("The signed approval does not identify the geometry holdout.")
    elif settings.validation_apg_switch_holdout:
        digest, combined, ceiling, prior = APG_SWITCH_SEAL, APG_SWITCH_COMBINED, APG_SWITCH_MAX_NEW, APG_SWITCH_PRIOR_MICROS
        if approved.get("stage") != "J":
            raise ValueError("The signed approval does not identify the Switch holdout.")
    else:
        if not seal.is_file() or seal.is_symlink() or seal.stat().st_size > 16384:
            raise ValueError("The APG continuation seal is unavailable.")
        digest = hashlib.sha256(seal.read_bytes()).hexdigest()
        combined, ceiling, prior = APG_CONTINUATION_COMBINED, APG_CONTINUATION_MAX_NEW, APG_CONTINUATION_PRIOR_PAID
    if (approved.get("seal_sha256") != digest
            or approved.get("combined_micros") != combined
            or approved.get("new_micros") != ceiling
            or approved.get("prior_paid_micros") != prior
            or approved.get("historical_micros") != APG_HISTORICAL_MICROS
            or approved.get("sonnet_hold_micros") != APG_HISTORICAL_SONNET_HOLD_MICROS
            or type(approved.get("confirmed_provider_credit_micros")) is not int
            or approved["confirmed_provider_credit_micros"] < ceiling
            or approved.get("auto_reload") is not False):
        raise ValueError("The APG continuation financial envelope is invalid.")
    return approved


def continuation_execution(current: Run, store: EvidenceStore) -> tuple[dict, str]:
    transfer = read_signed_approval(Path("/study-control/continuation-journeys.json"), "apg_continuation_journeys")
    manifest = transfer.get("manifest", {})
    if (transfer.get("destination_org") != str(current.org_id)
            or transfer.get("case_ids") != ["B1", "B2", "B3", "B4"]
            or manifest.get("run_id") != APG_CONTINUATION_PRIOR_RUNS[1] or manifest.get("partial") is not True
            or len(manifest.get("artifacts", ())) != 4
            or not isinstance(transfer.get("source_signature"), str)
            or not verify_run_manifest(manifest, transfer["source_signature"], store)[0]):
        raise RuntimeError("The original independent journeys failed carry-forward verification.")
    try:
        source_org = str(UUID(manifest["org_id"]))
        identities = set()
        for item in manifest["artifacts"]:
            if (item["kind"] != "journey_checkpoint_json"
                    or item["storage_key"] != f"{source_org}/{manifest['run_id']}/{item['sha256']}"):
                raise ValueError("Checkpoint scope mismatch.")
            record = json.loads(store.read_bytes(item["storage_key"]))
            if record["status"] != "completed" or record["outcome_verified"] is not True:
                raise ValueError("Checkpoint did not complete.")
            identities.add(record["persona_id"])
        if len(identities) != 4:
            raise ValueError("The same journey appears more than once.")
    except (KeyError, ValueError, TypeError) as exc:
        raise RuntimeError("The original independent journey checkpoints are invalid.") from exc
    return {"assigned": transfer["case_ids"], "verified": transfer["case_ids"]}, transfer["source_signature"]


def require_apg_followup(master_digest: str, execution_digest: str, execution: dict) -> None:
    if (execution.get("assigned") != ["B1", "B2", "B3", "B4"]
            or execution.get("verified") != ["B1", "B2", "B3", "B4"]):
        raise RuntimeError("All four sealed independent journeys must verify before Stage C.")
    approved = read_signed_approval(APG_COVERAGE_APPROVAL, "apg_coverage_approval")
    if (approved.get("master_sha256") != master_digest or approved.get("execution_sha256") != execution_digest
            or approved.get("goal_denominator") != 6 or approved.get("matched_goal_count") not in {5, 6}):
        raise RuntimeError("Stage C requires independent coverage review bound to Stages A and B.")
