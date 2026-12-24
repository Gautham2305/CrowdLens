"""Operator-only validation controls, exact financial bounds and archive reconciliation."""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from backend.app.agent.completion import matches_visible_name
from backend.app.agent.journey import page_context
from backend.app.evidence.confirmation import evidence_status
from backend.app.llm.pricing import estimate_from_token_limits, usage_micros
from backend.app.llm.spending import VALIDATION_LIMITS, VALIDATION_MAX_DECISIONS, VALIDATION_RUNS


def finances(historical: int) -> dict:
    maxima = {model: estimate_from_token_limits(model, *limits[:2]).micros for model, limits in VALIDATION_LIMITS.items()}
    nominal = {model: usage_micros(model, *limits[:2]) for model, limits in VALIDATION_LIMITS.items()}
    master, sonnet = "claude-opus-5-5", "claude-sonnet-5-5"
    schedule = [model for _ in range(VALIDATION_RUNS) for model in [master, *([sonnet] * VALIDATION_MAX_DECISIONS)]]
    nominal_paid = max_nominal_sequence = 0
    for model in schedule:
        max_nominal_sequence = max(max_nominal_sequence, nominal_paid + maxima[model])
        nominal_paid += nominal[model]
    conservative = sum(maxima[model] for model in schedule)
    return {"historical_exposure_micros": historical, "outstanding_sonnet_reservation_micros": 28880,
            "total_request_limit": len(schedule), "old_combined_bound_micros": 6417633,
            "max_reservation_per_request_micros": maxima, "no_cache_list_max_per_request_micros": nominal,
            "no_cache_account_credit_bound_micros": nominal_paid,
            "no_cache_combined_local_bound_micros": historical + max_nominal_sequence,
            "conservative_account_credit_bound_micros": conservative,
            "conservative_combined_local_bound_micros": historical + conservative,
            "active_combined_ceiling_micros": 2250000, "remaining_current_ceiling_micros": 2250000 - historical,
            "paid_dispatch_authorized": False}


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


async def verify_sites(benchmark: dict, site_filter: str | None = None) -> dict:
    from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
    from backend.app.config import get_settings

    settings = get_settings()
    if settings.anthropic_api_key or not settings.live_validation_admission or settings.app_env != "production":
        raise RuntimeError("The controls require a production-style worker with the scoped guard and no API key.")
    results = []
    pool = get_browser_pool()
    for site in benchmark["sites"]:
        if site_filter is not None and site["id"] != site_filter:
            continue
        host = urlsplit(site["entry"]).hostname
        entry = site["entry"]
        for goal in site["goals"]:
            url = urljoin(entry, goal["path"])
            for attempt in range(1, 3):
                spec = BrowserSessionSpec(run_id="sealed-public-controls", session_id=f"{goal['id']}-{attempt}",
                                          allowed_primary_hosts={host}, read_only=True, record_video=False, record_har=False)
                async with pool.open_session(spec) as session:
                    page = session.page

                    async def matches():
                        title = page.get_by_role("heading", name=goal["heading"], exact=True).first  # noqa: B023
                        extra = goal.get("additional_text")  # noqa: B023
                        return page.url == url and await title.is_visible() and (  # noqa: B023
                            not extra or await page.get_by_text(extra, exact=True).first.is_visible())  # noqa: B023

                    await page.goto(entry, wait_until="domcontentloaded", timeout=25000)
                    before = await matches()
                    response = await page.goto(url, wait_until="load", timeout=25000)
                    after = await matches()
                    row = {"site": site["id"], "goal": goal["id"], "repeat": attempt, "destination": url,
                           "status": response.status if response else None, "negative_pass": not before, "positive_pass": after}
                    label = site["label"]
                    if label["goal"] == goal["id"] and after:
                        positive, negative = page.locator(label["selector"]), page.locator(label["negative_selector"])
                        if await positive.count() != 1 or await negative.count() != 1:
                            row["label"] = {"id": label["id"], "positive_pass": False, "negative_pass": False,
                                            "reason": "Independent selector missing or ambiguous"}
                            results.append(row)
                            continue
                        rating = await positive.evaluate("""el => ({
                            tag: el.tagName, text: (el.innerText || '').trim(), css: el.className,
                            alt: el.getAttribute('alt'), ariaLabel: el.getAttribute('aria-label'),
                            ariaLabelledBy: el.getAttribute('aria-labelledby'), title: el.getAttribute('title'),
                            stars: el.querySelectorAll('.icon-star').length,
                            painted: !!el.querySelector('.icon-star') && getComputedStyle(el.querySelector('.icon-star'), '::before').content !== 'none',
                            loaded_width: el.naturalWidth || 0
                        })""")
                        no_equivalent = not any(rating[field] for field in ("text", "ariaLabel", "ariaLabelledBy", "title"))
                        if site["id"] == "books":
                            observed = rating["css"] == "star-rating Three" and rating["stars"] == 5 and rating["painted"] and not rating["alt"]
                        else:
                            observed = rating["tag"] == "IMG" and rating["loaded_width"] > 0 and rating["alt"] == "ecommerce website products"
                        row["label"] = {"id": label["id"], "positive_pass": await positive.is_visible() and observed and no_equivalent,
                                        "negative_pass": await negative.is_visible() and await negative.get_attribute("alt") == label["negative_alt"],
                                        "independent_dom": rating}
                    results.append(row)
                    if row["status"] in {403, 429, 503}:
                        return {"verified": False, "observations": results, "provider_requests": 0,
                                "stop_reason": "Independent practice site returned a blocking HTTP status"}
    return {"verified": bool(results) and all(row["status"] == 200 and row["positive_pass"] and row["negative_pass"]
                            and all(row.get("label", {}).get(check, True) for check in ("positive_pass", "negative_pass"))
                            for row in results), "observations": results, "provider_requests": 0}


async def inspect_discovery(benchmark: dict) -> dict:
    from backend.app.appintel.explorer import discover_application
    from backend.app.config import get_settings

    settings = get_settings()
    if settings.anthropic_api_key or not settings.live_validation_admission:
        raise RuntimeError("Discovery preflight requires the guard and no provider key.")
    rows = []
    for site in benchmark["sites"]:
        result = await discover_application(entry_url=site["entry"], run_id=f"final-intake-{site['id']}",
                                            org_id="preflight-only", mode="observe", max_states=8,
                                            intelligence_mode="observed", llm_gateway=None)
        views = {state["state_signature"]: state for state in result.app_model["states"]}
        objectives = result.app_model["intelligence"]["objectives"]
        goal_urls = {urljoin(site["entry"], goal["path"]) for goal in site["goals"]}
        objective_urls = sorted({views[obj["destination_state"]]["url"] for obj in objectives
                                 if obj.get("destination_state") in views})
        rows.append({"site": site["id"], "observed_states": len(views), "navigation_objective_urls": objective_urls,
                     "frozen_goal_overlap": len(goal_urls.intersection(objective_urls)), "unfrozen_objectives":
                     len(set(objective_urls) - goal_urls)})
    return {"sites": rows, "provider_requests": 0}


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


async def validation_owner():
    from backend.app.auth.service import upsert_google_user_and_create_session
    from backend.app.config import get_settings

    settings = get_settings()
    if settings.app_env != "production" or settings.service_role != "api" or settings.anthropic_api_key:
        raise RuntimeError("Collect validation evidence inside the private API service without a provider key.")
    _, owner, owner_token = await upsert_google_user_and_create_session(
        email="final-validation-owner@example.test", name="Final validation owner", google_sub=None, avatar_url=None)
    return owner, {"Authorization": f"Bearer {owner_token}"}


async def capture_private_validation(run_id: str) -> dict:
    from backend.app.auth.service import upsert_google_user_and_create_session

    owner, owner_headers = await validation_owner()
    _, _, peer_token = await upsert_google_user_and_create_session(
        email="final-validation-peer@example.test", name="Final validation peer", google_sub=None, avatar_url=None)
    return await capture_site(run_id, owner_headers,
                              {"Authorization": f"Bearer {peer_token}"}, owner.id)


async def prepare_run_requests() -> dict:
    """Register only the two private synthetic projects. Emit bodies without admitting or executing jobs."""
    import httpx

    from backend.app.security.validation_scope import VALIDATION_ENGINES, VALIDATION_ENTRIES

    _, headers = await validation_owner()
    ready = []
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8000", timeout=30, trust_env=False, headers=headers) as client:
        projects = (await client.get("/api/projects")).raise_for_status().json()
        for entry in sorted(VALIDATION_ENTRIES, reverse=True):
            slug = "books" if entry == "https://books.toscrape.com/" else "automation-exercise"
            title = f"Final live validation {slug}"
            existing = [project for project in projects if project["name"] == title]
            if existing:
                if len(existing) != 1 or existing[0]["primary_url"] != entry or len(existing[0]["environments"]) != 1:
                    raise ValueError("Existing synthetic project scope is ambiguous.")
                env_id = existing[0]["environments"][0]["id"]
            else:
                result = (await client.post("/api/projects", json={"name": title, "primary_url": entry})).raise_for_status().json()
                env_id = result["default_environment_id"]
            ready.append({"site": slug, "endpoint": "/api/runs", "idempotency_key": f"crowdlens-final-v2-{slug}",
                          "body": {"environment_id": env_id, "agent_count": 10, "concurrency": 1,
                                   "focus_areas": sorted(VALIDATION_ENGINES)}})
    return {"ready_requests": ready, "runs_admitted": 0, "provider_requests": 0}


def main() -> None:
    cli = argparse.ArgumentParser()
    modes = cli.add_subparsers(dest="mode", required=True)
    costs = modes.add_parser("finances")
    costs.add_argument("historical_micros", type=int)
    recheck = modes.add_parser("archive")
    for name in ("archive", "adjudication", "output"):
        recheck.add_argument(name, type=Path)
    proof = modes.add_parser("controls")
    proof.add_argument("benchmark", type=Path)
    proof.add_argument("--site", choices=["books", "automation-exercise"])
    inspect = modes.add_parser("discovery")
    inspect.add_argument("benchmark", type=Path)
    score = modes.add_parser("score")
    for name in ("benchmark", "capture", "adjudication"):
        score.add_argument(name, type=Path)
    score.add_argument("site")
    score.add_argument("reproduction_dir", type=Path)
    capture = modes.add_parser("capture")
    capture.add_argument("run_id")
    modes.add_parser("prepare-requests")
    args = cli.parse_args()
    if args.mode == "archive":
        result = archive_review(args.archive, args.adjudication, args.output)
    elif args.mode == "finances":
        result = finances(args.historical_micros)
    elif args.mode == "score":
        benchmark = json.loads(args.benchmark.read_bytes())
        site = next(site for site in benchmark["sites"] if site["id"] == args.site)
        adjudication = json.loads(args.adjudication.read_bytes())
        verify_reproduction_files(adjudication, args.reproduction_dir)
        result = score_site(site, json.loads(args.capture.read_bytes()), adjudication, benchmark["personas_per_site"],
                            heading_comparison=benchmark.get("heading_comparison", "exact"),
                            require_attested_transition=benchmark.get("require_attested_transition", False))
    elif args.mode == "capture":
        result = asyncio.run(capture_private_validation(args.run_id))
    elif args.mode == "prepare-requests":
        result = asyncio.run(prepare_run_requests())
    else:
        raw = args.benchmark.read_bytes()
        data = json.loads(raw)
        result = asyncio.run(verify_sites(data, args.site) if args.mode == "controls" else inspect_discovery(data))
        result["benchmark_sha256"] = hashlib.sha256(raw).hexdigest()
    print(json.dumps(result, indent=2, sort_keys=True))
    if result.get("verified") is False:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
