"""Measure the nine specialists on the proving ground, offline and without a model.

This is an engineering check on pages that we wrote ourselves. It shows that detectors work and that they stay quiet on clean pages.
It does not estimate accuracy on real websites, and its result must not be quoted as such.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import uvicorn

from backend.app.appintel.explorer import discover_application
from backend.app.browser.capabilities import authorized_reads, read_scope
from backend.app.browser.pool import get_browser_pool
from backend.app.config import get_settings
from backend.app.detectors.accessibility import run_accessibility_engine
from backend.app.detectors.cross_browser import run_cross_browser_engine
from backend.app.detectors.functional import run_functional_engine
from backend.app.detectors.load import compile_har_to_k6, run_authorized_load_test
from backend.app.detectors.payments import SandboxCheckout, run_payments_engine
from backend.app.detectors.performance import run_performance_engine
from backend.app.detectors.responsive import run_responsive_engine
from backend.app.detectors.security_hygiene import run_security_hygiene_engine
from backend.app.detectors.states import recipe_states
from backend.app.evidence.confirmation import certify, publication_v2
from backend.app.evidence.pipeline import verify_and_assemble_findings
from backend.app.evidence.store import EvidenceStore
from backend.app.security.policy_gate import PolicyContext
from backend.evals.scorer import claim, inventory_digest, score, scorer_digest
from backend.proving_ground.app import _pg_state, proving_ground_app

MANIFEST_PATH = Path(__file__).resolve().parent.parent / "proving_ground" / "ground_truth_manifest.json"
REPORT_PATH = Path(__file__).resolve().parent / "latest_benchmark_report.json"
PORT = 8765
PRIMARY = {
    "saas": ("/saas", ["/saas/pricing", "/saas/dashboard", "/saas/settings", "/saas/onboarding", "/saas/checkout", "/saas/billing", "/saas/cancel"]),
    "shop": ("/shop", ["/shop/cart", "/shop/checkout", "/shop/search"]),
    "book": ("/book", []),
}
HELD_OUT = {"clinic": ("/heldout/clinic", ["/heldout/clinic/book", "/heldout/clinic/copay"])}
LOAD_ROUTES = ["/saas/api/projects", "/book/api/slots"]


async def inspect(base: str, variant: str, name: str, entry_path: str, paths: list[str]) -> tuple[list[Any], dict[str, Any]]:
    """Run every engine on one application, the way the product's runner does in observe mode."""
    run, entry, host = str(uuid.uuid4()), f"{base}{entry_path}?defects={variant}", base.removeprefix("http://")
    found = await discover_application(entry_url=entry, run_id=run, org_id=str(uuid.uuid4()), mode="observe", max_states=12,
                                       intelligence_mode="observed", unified_intelligence=True)
    model = found.app_model
    states = list({row["url"]: row for row in [*model["states"], *({"url": f"{base}{path}?defects={variant}"} for path in paths)]}.values())
    recipes = recipe_states(model.get("operators") or [])
    common: dict[str, Any] = {"run_id": run, "entry_url": entry}
    policy = PolicyContext("observe", {host}, set(), False, False)
    findings = await run_functional_engine(**common, discovered_states=states, agent_outcomes=[], mode="observe", policy=policy, recipes=recipes)
    limits: dict[str, Any] = {"states": len(states), "recipes": len(recipes)}
    access, _ = await run_accessibility_engine(**common, discovered_states=states + recipes, agent_outcomes=[])
    findings += access + await run_responsive_engine(**common, discovered_states=states + recipes)
    browsers, meta = await run_cross_browser_engine(**common, discovered_states=states + recipes)
    limits["unavailable_browsers"] = meta["unavailable_engines"]
    speed, _ = await run_performance_engine(**common, discovered_states=states, recipes=recipes)
    checkout = SandboxCheckout(paid_text="Pro Plan Active") if name == "saas" else None
    money, meta = await run_payments_engine(**common, discovered_states=states, fingerprint=found.fingerprint, mode="sandbox", checkout=checkout)
    limits["active_payment_checks"] = meta["active_checks"]
    headers, _ = await run_security_hygiene_engine(entry_url=entry, discovered_states=states, agent_outcomes=[])
    return findings + browsers + speed + money + headers, limits


async def published(base: str, run_entry: str, candidates: list[Any], store: EvidenceStore) -> list[Any]:
    """What a customer would see: grouped into defects, repeated, independently checked and labelled from the signed record."""
    run, org = str(uuid.uuid4()), str(uuid.uuid4())
    findings, artifacts = await verify_and_assemble_findings(
        run_id=run, org_id=org, entry_url=run_entry, candidates=candidates, total_personas=0, allowed_primary_hosts={base.removeprefix("http://")},
        store=store, verify_browser_controls=True, allow_media=False, report_version=2)
    signed = {(item.kind, item.sha256) for item in artifacts}
    rows = []
    for finding in findings:
        label = publication_v2(finding.provenance, finding.category, finding.metrics, finding.evidence_refs)
        certify(label, SimpleNamespace(org_id=org, run_id=run, metrics_json=finding.metrics, affected_json=finding.affected, severity=finding.severity,
                                       severity_breakdown_json=finding.severity_breakdown), signed)
        rows.append(SimpleNamespace(engine=finding.engine, url=finding.affected["url"], evidence_detail=finding.metrics, disposition=label["disposition"],
                                    places=[row["url"] for row in finding.affected["occurrences"]],
                                    elements=[row["selector"] for row in finding.affected["occurrences"] if row.get("selector")]))
    return rows


async def smoke_load(base: str, variant: str, work: Path) -> tuple[list[Any], dict[str, Any]]:
    host = base.removeprefix("http://")
    _pg_state["variant"] = variant
    entries = [{"request": {"method": "GET", "url": f"{base}{path}?defects={variant}"}} for path in LOAD_ROUTES]
    script = compile_har_to_k6(har_dicts=[{"log": {"entries": entries}}], allowed_primary_hosts={host}, target_vus=16, duration_seconds=8)
    findings, meta = await run_authorized_load_test(
        run_id=str(uuid.uuid4()), entry_url=f"{base}{LOAD_ROUTES[0]}?defects={variant}", k6_script=script, target_vus=16, duration_seconds=8,
        allowed_primary_hosts={host}, work_dir=work / f"k6_{variant}")
    return findings, {"load_requests": meta.get("total_requests"), "load_status": meta.get("status")}


def confirmed(rows: list[Any]) -> list[Any]:
    return [row for row in rows if getattr(row, "disposition", None) == "confirmed_defect"]


async def measure(base: str, work: Path) -> dict[str, Any]:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    sets: dict[str, dict[str, list[Any]]] = {"primary": {"all": [], "none": []}, "held_out": {"all": [], "none": []}}
    limits: dict[str, Any] = {}
    for group, apps in (("primary", PRIMARY), ("held_out", HELD_OUT)):
        for variant in ("all", "none"):
            for name, (entry, paths) in apps.items():
                with authorized_reads(read_scope(f"{base}{entry}?defects={variant}", (), {"prefixes": ["/"]})):
                    findings, seen = await inspect(base, variant, name, entry, paths)
                    sets[group][variant] += await published(base, f"{base}{entry}?defects={variant}", findings, EvidenceStore(work))
                limits[f"{name}_{variant}"] = seen
            if group == "primary":
                findings, seen = await smoke_load(base, variant, work)
                sets[group][variant] += findings
                limits[f"load_{variant}"] = seen
    _, refusal = await run_payments_engine(
        run_id=str(uuid.uuid4()), entry_url=f"{base}/saas/live-pay", discovered_states=[{"url": f"{base}/saas/live-pay"}],
        fingerprint={"live_payment_detected": True}, mode="sandbox", checkout=SandboxCheckout(paid_text="Paid"))
    inventories = {"primary": manifest["defects"], "held_out": manifest["held_out_defects"]}
    return {
        "generated_at": datetime.now(UTC).isoformat(), "kind": "offline engineering benchmark on self-authored fixtures, no model",
        "scorer_sha256": scorer_digest(), "inventory_sha256": inventory_digest(manifest), "inventory_version": manifest["version"],
        "live_payment_refused": refusal["card_entry_executed"] is False,
        **{group: score(inventories[group], rows["all"], rows["none"]) for group, rows in sets.items()},
        # Only what the product calls a confirmed defect. Its precision matters most, because people act on it without looking.
        **{f"{group}_confirmed_only": score(inventories[group], confirmed(rows["all"]), confirmed(rows["none"])) for group, rows in sets.items()},
        "primary_by_engine": {engine: score([d for d in manifest["defects"] if d["engine"] == engine], [f for f in sets["primary"]["all"] if f.engine == engine],
                                            [f for f in sets["primary"]["none"] if f.engine == engine])
                              for engine in dict.fromkeys(d["engine"] for d in manifest["defects"])},
        "limits": limits,
        "claims": {group: {variant: [{**claim(row), "disposition": getattr(row, "disposition", None)} for row in rows] for variant, rows in variants.items()} for group, variants in sets.items()},
    }


async def run_full_benchmark() -> dict[str, Any]:
    if get_settings().app_env != "test":
        raise SystemExit("Run this with APP_ENV=test. The proving ground is refused in every other environment.")
    server = uvicorn.Server(uvicorn.Config(proving_ground_app, host="127.0.0.1", port=PORT, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{PORT}"
    try:
        for _ in range(60):
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    if (await client.get(f"{base}/health", timeout=1)).is_success:
                        break
            except httpx.HTTPError:
                await asyncio.sleep(0.1)
        with tempfile.TemporaryDirectory() as work:
            return await measure(base, Path(work))
    finally:
        await get_browser_pool().shutdown()
        server.should_exit = True
        thread.join(timeout=3)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=REPORT_PATH)
    parser.add_argument("--claims", action="store_true", help="also store every claim, to see why something did not match")
    options = parser.parse_args()
    report = asyncio.run(run_full_benchmark())
    if not options.claims:
        report.pop("claims")
    options.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for group in ("primary", "primary_confirmed_only", "held_out", "held_out_confirmed_only"):
        row = report[group]
        print(f"{group}: found {row['found']} of {row['testable']} testable defects ({row['inventory']} in total), precision {row['precision']} of {row['precision_denominator']}")


if __name__ == "__main__":
    main()
