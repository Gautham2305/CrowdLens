"""Freeze and score a three-arm hierarchy pilot through the funded app worker."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import statistics
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

from backend.app.agent.journey import fingerprint
from backend.app.llm.gateway import AnthropicAdapter
from backend.app.llm.pricing import MICROS_PER_DOLLAR, rates_for
from backend.evals.controlled_anthropic import _read_anthropic_key
from backend.evals.hierarchy_bridge import (
    CAP,
    HAIKU,
    INPUT,
    OUTPUT,
    REQUEST_LIMIT,
    SONNET,
    PilotLedger,
    RelayError,
    run_worker,
)
from backend.evals.hierarchy_cases import ARMS, CASES, PERSONAS, STEPS, fixture_html
from backend.evals.reliability import monitor

PROJECT = Path(__file__).resolve().parents[2]
AUDIT = PROJECT / "audit/remediation"
FILES = (
    "backend/evals/HIERARCHY_RUBRIC.md", "backend/evals/hierarchy_cases.py", "backend/evals/hierarchy_study.py",
    "backend/evals/hierarchy_bridge.py", "backend/tests/test_hierarchy_product.py", "backend/app/orchestrator/coordination.py",
    "backend/app/orchestrator/runner.py", "backend/app/orchestrator/admission.py", "backend/app/orchestrator/queue.py",
    "backend/app/detectors/links.py", "backend/app/agent/runtime.py", "backend/app/main.py", "backend/app/api/runs_routes.py",
    "backend/app/llm/gateway.py", "backend/app/llm/pricing.py", "backend/app/llm/spending.py",
    "backend/app/evidence/pipeline.py", "audit/remediation/inside.sh", "audit/remediation/run-isolated.sh",
    "audit/remediation/run-hierarchy.sh", "audit/remediation/measure-hierarchy.ps1",
)


def budget_bounds(cases=CASES):
    units = {HAIKU: len(cases) * len(ARMS) * len(PERSONAS) * STEPS, SONNET: len(cases)}
    upper = {}
    for model, count in units.items():
        price = rates_for(model, INPUT[model])
        reserved = int(INPUT[model] * max(price.input, price.write_5m, price.write_1h, price.read) + OUTPUT * price.output)
        upper[model] = {"requests": count, "input_limit": INPUT[model], "output_limit": OUTPUT,
                        "maximum_reservation_micros": reserved, "maximum_aggregate_micros": reserved * count,
                        "input_rate_per_million": str(price.input), "output_rate_per_million": str(price.output)}
    if sum(bucket["maximum_aggregate_micros"] for bucket in upper.values()) > CAP:
        raise RelayError("The paired cohort cannot fit worst-case reservations within the ceiling.")
    return upper


def validate_rendered_truth(cases):
    class Anchors(HTMLParser):
        def __init__(self):
            super().__init__()
            self.targets = set()
            self.links = []

        def handle_starttag(self, tag, attrs):
            values = dict(attrs)
            if values.get("id"):
                self.targets.add(values["id"])
            if tag == "a":
                if values.get("name"):
                    self.targets.add(values["name"])
                href = values.get("href") or ""
                if href.startswith("#") and len(href) > 1:
                    self.links.append((values.get("id"), unquote(href[1:])))

    for case in cases:
        missing = set()
        for path, page in case.pages.items():
            parser = Anchors()
            parser.feed(fixture_html(case, page).decode())
            missing.update((path, control, target) for control, target in parser.links if target not in parser.targets)
        if missing != set(case.defects):
            raise RelayError(f"Rendered fragment destinations differ from the frozen truth for {case.id}.")


def manifest():
    validate_rendered_truth(CASES)
    return {"checksums": {file: hashlib.sha256((PROJECT / file).read_bytes()).hexdigest() for file in FILES},
            "cases": [case.id for case in CASES], "arms": list(ARMS), "personas": list(PERSONAS),
            "cap_micros": CAP, "bounds": budget_bounds(), "request_limit": REQUEST_LIMIT}


def continuation_manifest(initial):
    current = manifest()
    unchanged = ("backend/evals/HIERARCHY_RUBRIC.md", "backend/evals/hierarchy_cases.py")
    if any(current["checksums"][file] != initial["checksums"][file] for file in unchanged):
        raise RelayError("The fixtures or scoring rubric differ from the original freeze.")
    if any(current[field] != initial[field] for field in ("cases", "arms", "personas", "cap_micros", "bounds", "request_limit")):
        raise RelayError("The original cohort and authorization have changed.")
    return {**current, "initial_identity": fingerprint(initial), "prior_site": CASES[0].id,
            "remaining_sites": [case.id for case in CASES[1:]], "remaining_bounds": budget_bounds(CASES[1:])}


def supported_finding(report, case, finding):
    detail = finding["detail"]
    url = finding["affected"].get("url")
    path = next((page for page in case.pages if url == case.url(page)), None)
    actual = (path, detail.get("control"), detail.get("target"))
    expected = actual in case.defects
    if not expected or finding["provenance"] != "reproduced" or detail.get("root_cause") != "missing_fragment_target":
        return None
    if not finding["evidence_refs"] or len(detail.get("observation_refs", [])) != 2:
        return None
    refs = [report["coordination"]["evidence"].get(key) for key in detail["observation_refs"]]
    if any(ref is None or ref["state_id"] != fingerprint(url) for ref in refs):
        return None
    if {ref["detail"].get("sample") for ref in refs} != {1, 2} or refs[0]["task_id"] != refs[1]["task_id"]:
        return None
    if not all(any(row.get("control") == actual[1] and row.get("target") == actual[2] and row.get("present") is False
                   for row in ref["detail"].get("controls", [])) for ref in refs):
        return None
    return actual


def evaluate(raw, receipts, cases=CASES):
    rows = {(record["case"], record["arm"]): record for record in raw}
    summary = {}
    for arm in ARMS:
        cells = []
        trials = {f"{case.id}/{arm}" for case in cases}
        payments = [receipt for receipt in receipts if receipt["trial"] in trials]
        latency = sorted(receipt["latency_ms"] for receipt in payments if receipt["latency_ms"] is not None)
        for case in cases:
            report = rows.get((case.id, arm))
            found: set[tuple] = set()
            unsupported: set[tuple] = set()
            if report:
                for finding in report["findings"]:
                    truth = supported_finding(report, case, finding)
                    if truth:
                        found.add(truth)
                    else:
                        unsupported.add((finding["title"], str(finding["affected"]), str(finding["detail"])))
            coverage = report.get("coordination", {}) if report else {}
            tasks = coverage.get("tasks", [])
            cells.append({"case": case.id, "clean": not case.defects, "expected": len(case.defects), "found": sorted(found),
                          "missed": sorted(set(case.defects) - found), "unsupported": len(unsupported),
                          "verified": sum(journey["verified"] for journey in report.get("journeys", [])) if report else 0,
                          "scheduled": len(PERSONAS), "recorded": bool(report), "run_status": report["run_status"] if report else "unrun",
                          "schema_failures": sum(journey["planner_issue"] is not None for journey in report.get("journeys", [])) if report else 0,
                          "policy_denials": sum(not action["policy"]["allowed"] for journey in report.get("journeys", [])
                                                for action in journey["actions"]) if report else 0,
                          "finding_verification": report.get("finding_verification", {}) if report else {},
                          "first_wave_states": len(coverage.get("first_wave", {}).get("navigation", [])),
                          "eligible": len(coverage.get("eligible", [])), "dispatched": len(tasks),
                          "complete": sum(task["check"] == "links" and task["status"] == "completed" and bool(task["evidence"])
                                          for task in tasks), "available_scopes": len(case.pages),
                          "advice_fallback": coverage.get("fallback"), "elapsed_ms": report["elapsed_ms"] if report else None})
        summary[arm] = {"cells": cells, "journeys_verified": sum(cell["verified"] for cell in cells),
                        "journeys_scheduled": len(cases) * len(PERSONAS), "confirmed": sum(len(cell["found"]) for cell in cells),
                        "expected": sum(cell["expected"] for cell in cells), "unsupported": sum(cell["unsupported"] for cell in cells),
                        "clean_unsupported": sum(cell["unsupported"] for cell in cells if cell["clean"]),
                        "checks_completed": sum(cell["complete"] for cell in cells), "checks_available": sum(cell["available_scopes"] for cell in cells),
                        "settled": len(latency), "requests": len(payments), "input_tokens": sum(row["input_tokens"] or 0 for row in payments),
                        "output_tokens": sum(row["output_tokens"] or 0 for row in payments),
                        "reserved_or_settled_usd": sum(row["reserved"] if row["actual"] is None else row["actual"] for row in payments) / MICROS_PER_DOLLAR,
                        "provider_p50_ms": statistics.median(latency) if latency else None,
                        "provider_p95_ms": latency[(95 * len(latency) + 99) // 100 - 1] if latency else None}
    return summary


async def experiment(mode):
    adapter = ledger = None
    worker_mode = {"offline-fixed": "offline", "continuation": "remaining"}.get(mode, mode)
    initial_records = []
    if mode in {"live", "continuation"}:
        offline_path = AUDIT / ("hierarchy-offline-fixed.json" if mode == "continuation" else "hierarchy-offline.json")
        if not offline_path.is_file():
            raise RelayError("The offline product proof is missing.")
        preflight = json.loads(offline_path.read_text(encoding="utf-8"))
        if preflight.get("worker_exit") != 0 or preflight.get("halted") or len(preflight.get("records", [])) != 3:
            raise RelayError("The offline funded-worker trial failed.")
        frozen = json.loads((AUDIT / "hierarchy-frozen.json").read_text(encoding="utf-8"))
        path = Path.home() / ".local/state/crowdlens/hierarchy-v1.sqlite3"
        if mode == "continuation":
            sealed = json.loads((AUDIT / "hierarchy-continuation-frozen.json").read_text(encoding="utf-8"))
            if sealed != continuation_manifest(frozen):
                raise RelayError("The continuation differs from its frozen manifest.")
            prior = json.loads((AUDIT / "hierarchy-live.json").read_text(encoding="utf-8"))
            if prior["worker_exit"] == 0 or prior["halted"]:
                raise RelayError("The earlier run did not stop on the known application integration failure.")
            initial_records = prior["records"]
            ledger = PilotLedger.continue_untouched(
                path, fingerprint(frozen), fingerprint(sealed), excluded=frozenset({sealed["prior_site"]}),
                remaining=frozenset(sealed["remaining_sites"]),
                worst_cost=sum(bucket["maximum_aggregate_micros"] for bucket in sealed["remaining_bounds"].values()),
                worst_count=sum(bucket["requests"] for bucket in sealed["remaining_bounds"].values()),
            )
        else:
            if frozen != manifest():
                raise RelayError("The implementation or rubric differs from the frozen manifest.")
            ledger = PilotLedger(path, fingerprint(frozen))
        adapter = AnthropicAdapter(_read_anthropic_key(PROJECT / ".env"), cache_system_prompt=False, timeout=24, strict_tool=True)
    peaks = {}
    sample = asyncio.create_task(monitor(peaks))
    start = time.monotonic()
    try:
        raw = await run_worker(PROJECT, AUDIT / f"hierarchy-{mode}-worker.txt", adapter, ledger, mode=worker_mode)
    finally:
        sample.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sample
        if adapter:
            await adapter.close()
    receipts = ledger.receipts() if ledger else []
    raw.update(elapsed_ms=round((time.monotonic() - start) * 1000), peak_bytes=peaks, receipts=receipts)
    if mode == "continuation":
        raw["paired_scores"] = evaluate(raw["records"], receipts, CASES[1:])
        raw["scheduled_scores"] = evaluate(initial_records + raw["records"], receipts)
    elif mode == "live":
        raw["scores"] = evaluate(raw["records"], receipts)
    return raw


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("freeze", "freeze-continuation", "offline", "offline-fixed", "live", "continuation"))
    parser.add_argument("--authorize-live", action="store_true")
    args = parser.parse_args()
    if args.authorize_live != (args.mode in {"live", "continuation"}):
        parser.error("Explicit authorization is required only for live mode.")
    if args.mode == "freeze":
        print(json.dumps(manifest(), indent=2))
        return 0
    if args.mode == "freeze-continuation":
        frozen = json.loads((AUDIT / "hierarchy-frozen.json").read_text(encoding="utf-8"))
        print(json.dumps(continuation_manifest(frozen), indent=2))
        return 0
    try:
        report = asyncio.run(experiment(args.mode))
    except (OSError, RelayError, TimeoutError, KeyboardInterrupt) as error:
        print(json.dumps({"mode": args.mode, "error": str(error) if isinstance(error, RelayError) else type(error).__name__}))
        return 1
    print(json.dumps(report, indent=2))
    return int(report["worker_exit"] != 0 or report["halted"])


if __name__ == "__main__":
    raise SystemExit(cli())
