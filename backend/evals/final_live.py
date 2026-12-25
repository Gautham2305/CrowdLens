"""Operator-only scoring of a signed run against frozen goals and independent dispositions."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path
from urllib.parse import urljoin

from backend.app.agent.completion import matches_visible_name
from backend.app.agent.journey import page_context
from backend.app.evidence.confirmation import evidence_status


def archive_review(archive: Path, adjudication: Path, destination: Path) -> dict:
    payload = json.loads(archive.read_bytes())
    findings = {(cell["report"]["application"], finding["id"]): finding
                for cell in payload["cells"] for finding in cell["report"]["customer_report"]["findings"]}
    archived_count = sum(len(cell["report"]["customer_report"]["findings"]) for cell in payload["cells"])
    with adjudication.open(newline="", encoding="utf-8-sig") as source:
        reviews = list(csv.DictReader(source))
    keys = {(row["site"], row["finding_id"]) for row in reviews}
    if len(keys) != len(reviews) or keys != findings.keys() or len(keys) != archived_count:
        raise ValueError("Archived findings and independent review are not a one-to-one match.")
    result = []
    for row in reviews:
        item = findings[row["site"], row["finding_id"]]
        if item["title"] != row["title"] or item["evidence_status"] != row["original_evidence_status"]:
            raise ValueError("Archived label differs from the independently adjudicated source.")
        current = evidence_status(item["provenance"], item["category"], item.get("metrics") or {}, item.get("evidence_refs"))
        result.append({**row, "current_product_evidence_status": current})
    with destination.open("x", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=list(result[0]))
        writer.writeheader()
        writer.writerows(result)
    return {"matched_ids": len(result), "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "adjudication_sha256": hashlib.sha256(adjudication.read_bytes()).hexdigest(),
            "independent_dispositions": Counter(row["independent_disposition"] for row in result),
            "new_labels": Counter(row["current_product_evidence_status"] for row in result)}


def score_site(site: dict, capture: dict, adjudication: dict, seats: int, *, heading_comparison: str = "exact",
               require_attested_transition: bool = False) -> dict:
    """Score authenticated artifacts against the frozen goals and independent human dispositions."""
    report = capture["report"]
    if heading_comparison not in {"exact", "normalized_exact"}:
        raise ValueError("Unknown frozen heading comparison.")
    if adjudication.get("run_id") != report["id"]:
        raise ValueError("Independent adjudication must identify this exact run.")
    if report["manifest_verified"] is not True or report["manifest_scope"] != "complete" or not capture["peer_denied"]:
        raise ValueError("A complete signed report and peer isolation proof are required to score this site.")
    checkpoints = {row["persona_id"]: row for row in capture["signed_checkpoints"]}
    goals = {urljoin(site["entry"], goal["path"]): goal for goal in site["goals"]}
    by_id = {row["id"]: row for row in capture["provider_receipts"]}
    if len(by_id) != len(capture["provider_receipts"]):
        raise ValueError("The provider receipt list contains duplicate attempt IDs.")
    claimed_receipts = set()
    personas = []
    for persona in report["personas"]:
        checkpoint = checkpoints.get(persona["id"], {})
        memory = checkpoint.get("memory", {})
        proof = memory.get("completion_evidence") or {}
        mission = persona["mission"]
        assigned_url = next((rule["value"] for rule in mission["postconditions"] if rule["type"] == "url_exact"), None)
        goal = goals.get(assigned_url)
        actions = memory.get("action_history", [])
        if require_attested_transition:
            changed = bool(assigned_url and any(action["outcome"] == "changed" and action.get("effect") == "navigation"
                           and action.get("result_context") == page_context(assigned_url) for action in actions))
        else:
            changed = any(action["outcome"] == "changed" and action["intent"] not in {"wait_for", "inspect_text", "finish"}
                          for action in actions)
        headings = proof.get("result_headings", [])
        heading_matches = goal and (goal["heading"] in headings if heading_comparison == "exact"
                                    else matches_visible_name(goal["heading"], headings))
        passed = bool(goal and checkpoint.get("status") == "completed" and checkpoint.get("outcome_verified")
                      and assigned_url == proof.get("result_url")
                      and proof.get("entry_url") and proof["entry_url"] != assigned_url
                      and proof.get("result_state") and proof.get("entry_state") != proof["result_state"] and changed
                      and heading_matches)
        decisions = memory.get("model_routing", [])
        ids = {step["attempt_id"] for step in decisions if step.get("attempt_id")}
        if not ids <= by_id.keys() or ids & claimed_receipts or any(by_id[key]["bucket"] == "discovery" for key in ids):
            raise ValueError("Persona receipt attribution could not be reconciled uniquely.")
        claimed_receipts.update(ids)
        personas.append({"id": persona["id"], "goal": goal["id"] if goal else None, "terminal": checkpoint.get("status"),
                         "journey_pass": passed, "decisions": len(decisions),
                         "first_model": decisions[0]["model"] if decisions else None,
                         "recovery_escalations": sum(step["reason"] == "recovery" for step in decisions),
                         "provider_cost_micros": sum(by_id[key]["cost_micros"] for key in ids),
                         "input_tokens": sum(by_id[key]["input_tokens"] for key in ids),
                         "output_tokens": sum(by_id[key]["output_tokens"] for key in ids),
                         "provider_latency_ms": sum(by_id[key]["latency_ms"] for key in ids)})
    if len(personas) > seats or len(checkpoints) != len(capture["signed_checkpoints"]):
        raise ValueError("The scheduled persona identifiers are inconsistent.")

    findings = {finding["id"]: finding for finding in report["findings"]}
    reviews = adjudication["findings"]
    if len({review["finding_id"] for review in reviews}) != len(reviews) or {review["finding_id"] for review in reviews} != findings.keys():
        raise ValueError("Every reported row needs one independent disposition.")
    unique_claims = {}
    statuses = Counter()
    for review in reviews:
        disposition = review["disposition"]
        if disposition not in {"verified", "unsupported", "contradicted", "ambiguous", "tentative", "measurement"}:
            raise ValueError("Invalid independent review disposition.")
        statuses[disposition] += 1
        if disposition in {"tentative", "measurement"}:
            if findings[review["finding_id"]]["evidence_status"] == "browser_reproduced":
                raise ValueError("A confirmed customer claim belongs in the precision denominator.")
            continue
        identity = review["identity"]
        if not identity or (disposition == "verified" and not review.get("reproduction_sha256")):
            raise ValueError("Independent reproduction evidence or a stable claim identity is missing.")
        old = unique_claims.setdefault(identity, review)
        if (old["disposition"], old.get("label_id")) != (disposition, review.get("label_id")):
            raise ValueError("Duplicate stable claims have discordant adjudications.")
    positives = [row for row in unique_claims.values() if row["disposition"] == "verified"]
    labels = {row.get("label_id") for row in positives} - {None}
    if labels - {site["label"]["id"]}:
        raise ValueError("Retrospective labels cannot enter frozen recall.")
    unmatched = [row["id"] for row in by_id.values() if row["bucket"] != "discovery" and row["id"] not in claimed_receipts]
    elapsed = (report.get("summary") or {}).get("elapsed_wall_ms")
    terminal = {"completed", "abandoned", "blocked", "cancelled", "failed"}
    return {"site": site["id"], "scheduled": seats, "personas": personas,
            "terminal": sum(row["terminal"] in terminal for row in personas),
            "journey_numerator": sum(row["journey_pass"] for row in personas),
            "precision": [len(positives), len(unique_claims)], "recall": [len(labels), 1],
            "unsupported_negative_control_claims": sum(bool(row.get("negative_control")) and row["disposition"] != "verified"
                                                       for row in unique_claims.values()),
            "finding_dispositions": statuses, "unattributed_decision_receipts": unmatched,
            "cost_micros": sum(row["cost_micros"] for row in by_id.values()),
            "input_tokens": sum(row["input_tokens"] for row in by_id.values()),
            "output_tokens": sum(row["output_tokens"] for row in by_id.values()),
            "ambiguous_attempts": capture["ambiguous_attempts"], "model_requests": Counter(row["model"] for row in by_id.values()),
            "elapsed_wall_ms": elapsed}


def verify_reproduction_files(adjudication: dict, evidence_dir: Path) -> None:
    for review in adjudication["findings"]:
        if review["disposition"] != "verified":
            continue
        digest = review.get("reproduction_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("Independent reproduction must identify a SHA-256 evidence file.")
        path = evidence_dir / f"{digest}.json"
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != digest:
            raise ValueError("Independent reproduction file digest mismatch.")
        payload = json.loads(content)
        if payload.get("finding_id") != review["finding_id"] or payload.get("run_id") != adjudication["run_id"]:
            raise ValueError("Independent reproduction must bind the exact run and finding.")
        if not all(payload.get(field) for field in ("url", "affected", "symptom", "reviewed_utc", "observation")):
            raise ValueError("Independent reproduction requires an observed URL, target, symptom and recording time.")


async def capture_site(run_id: str, headers: dict, peer_headers: dict, owner_id) -> dict:
    """Collect safe operator evidence from the packaged API and its tenant-scoped ledgers."""
    import uuid

    import httpx
    from sqlalchemy import select

    from backend.app.db.models import LLMSpendAttempt, LLMSpendLedger, Run
    from backend.app.db.session import get_admin_session

    run_uuid = uuid.UUID(run_id)
    async with get_admin_session() as db:
        run = (await db.execute(select(Run).where(Run.id == run_uuid, Run.org_id == owner_id))).scalar_one()
        manifest = run.manifest_json or {}
        rows = (await db.execute(select(LLMSpendAttempt, LLMSpendLedger).outerjoin(
            LLMSpendLedger, LLMSpendLedger.id == LLMSpendAttempt.id).where(
                LLMSpendAttempt.run_id == run_uuid, LLMSpendAttempt.org_id == owner_id))).all()
        elapsed = int((run.completed_at - run.created_at).total_seconds() * 1000) if run.completed_at else None
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8000", timeout=45, trust_env=False) as client:
        path = f"/api/runs/{run_id}"
        report = (await client.get(path, headers=headers)).raise_for_status().json()
        if elapsed is not None:
            report["summary"] = {**(report.get("summary") or {}), "elapsed_wall_ms": elapsed}
        peer_denied = (await client.get(path, headers=peer_headers)).status_code == 404
        checkpoints = []
        for item in manifest.get("artifacts", []):
            if item["kind"] != "journey_checkpoint_json":
                continue
            artifact = f"{path}/artifacts/{item['sha256']}"
            proof = (await client.get(artifact, headers=headers)).raise_for_status().content
            if hashlib.sha256(proof).hexdigest() != item["sha256"]:
                raise ValueError("Journey checkpoint integrity check failed.")
            peer_denied &= (await client.get(artifact, headers=peer_headers)).status_code == 404
            checkpoints.append(json.loads(proof))
        html = (await client.get(f"{path}/export/html", headers=headers)).raise_for_status().text
    return {"report": report, "peer_denied": peer_denied, "signed_checkpoints": checkpoints,
            "html": html,
            "ambiguous_attempts": [{"id": str(attempt.id), "status": attempt.status,
                                    "reserved_micros": attempt.reserved_micros, "request_id": attempt.provider_request_id}
                                   for attempt, receipt in rows if receipt is None or attempt.status != "settled"],
            "provider_receipts": [{"id": str(attempt.id), "model": receipt.model, "bucket": receipt.bucket,
                                    "request_id": attempt.provider_request_id, "reserved_micros": attempt.reserved_micros,
                                    "admitted_utc": attempt.created_at.isoformat(), "settled_utc": receipt.created_at.isoformat(),
                                    "latency_ms": receipt.latency_ms, "output_tokens": receipt.output_tokens,
                                    "input_tokens": receipt.input_tokens + receipt.cache_write_tokens + receipt.cache_read_tokens,
                                    "cost_micros": int(Decimal(receipt.cost_usd) * 1000000)}
                                   for attempt, receipt in rows if receipt is not None]}


def main() -> None:
    cli = argparse.ArgumentParser()
    modes = cli.add_subparsers(dest="mode", required=True)
    recheck = modes.add_parser("archive")
    for name in ("archive", "adjudication", "output"):
        recheck.add_argument(name, type=Path)
    score = modes.add_parser("score")
    for name in ("benchmark", "capture", "adjudication"):
        score.add_argument(name, type=Path)
    score.add_argument("site")
    score.add_argument("reproduction_dir", type=Path)
    args = cli.parse_args()
    if args.mode == "archive":
        result = archive_review(args.archive, args.adjudication, args.output)
    else:
        benchmark = json.loads(args.benchmark.read_bytes())
        site = next(site for site in benchmark["sites"] if site["id"] == args.site)
        adjudication = json.loads(args.adjudication.read_bytes())
        verify_reproduction_files(adjudication, args.reproduction_dir)
        result = score_site(site, json.loads(args.capture.read_bytes()), adjudication, benchmark["personas_per_site"],
                            heading_comparison=benchmark.get("heading_comparison", "exact"),
                            require_attested_transition=benchmark.get("require_attested_transition", False))
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
