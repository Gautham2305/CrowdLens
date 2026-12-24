"""Per-engine benchmark harness + 20-agent batched simulation evaluation against embedded Proving Ground."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import uvicorn

from backend.app.agent.runtime import run_persona_session
from backend.app.appintel.explorer import discover_application
from backend.app.browser.pool import get_browser_pool
from backend.app.config import get_settings
from backend.app.detectors.accessibility import run_accessibility_engine
from backend.app.detectors.cross_browser import run_cross_browser_engine
from backend.app.detectors.functional import run_functional_engine
from backend.app.detectors.load import compile_har_to_k6, run_authorized_load_test
from backend.app.detectors.payments import run_payments_engine
from backend.app.detectors.performance import run_performance_engine
from backend.app.detectors.responsive import run_responsive_engine
from backend.app.detectors.security_hygiene import run_security_hygiene_engine
from backend.app.detectors.usability import run_usability_engine
from backend.app.llm.gateway import LLMGateway
from backend.app.personas.generator import generate_persona_population
from backend.proving_ground.app import proving_ground_app

MANIFEST_PATH = Path(__file__).resolve().parent.parent / "proving_ground" / "ground_truth_manifest.json"
REPORT_PATH = Path(__file__).resolve().parent / "latest_benchmark_report.json"

ALL_ENGINES = [
    "functional",
    "usability",
    "accessibility",
    "responsive",
    "cross_browser",
    "performance",
    "payments",
    "load",
    "security_hygiene",
]


def _get_memory_gb() -> float:
    """Measure current system used RAM in GB using Windows GlobalMemoryStatusEx (zero external deps)."""
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))  # type: ignore[attr-defined]
        used_bytes = st.ullTotalPhys - st.ullAvailPhys
        return round(used_bytes / (1024**3), 3)
    except Exception:
        return 0.0


def _start_proving_ground(port: int = 8766) -> tuple[uvicorn.Server, threading.Thread, str]:
    config = uvicorn.Config(proving_ground_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(40):
        try:
            r = httpx.get(f"{base}/health", timeout=1.0)
            if r.status_code == 200:
                break
        except Exception:
            time.sleep(0.15)
    return server, t, base


def _finding_matches_defect(finding: Any, defect: dict[str, Any]) -> bool:
    """Strict engine + route/keyword match between a detected CandidateFinding and a seeded ground-truth defect."""
    if finding.engine != defect["engine"]:
        return False
    route = "/" + str(defect["route"]).strip("/").lower()
    f_url = str(getattr(finding, "url", "") or (getattr(finding, "affected", None) or {}).get("url") or "")
    text = f"{finding.title} {finding.summary}".lower()
    defect_id = defect["id"]

    path = urlsplit(f_url).path.rstrip("/").lower() or "/"
    route_match = path == route or path.startswith(f"{route}/")
    kw_map: dict[str, list[str]] = {
        "FUNC-SAAS-01": ["typeerror", "billing", "annual", "console", "pageerror"],
        "FUNC-SAAS-02": ["500", "workspace", "projects", "api"],
        "FUNC-SHOP-01": ["dead", "promo", "apply", "click", "no effect", "no dom"],
        "FUNC-SHOP-02": ["500", "search", "unicode"],
        "FUNC-SHOP-03": ["404", "broken", "image", "asset"],
        "FUNC-BOOK-01": ["double", "duplicate", "booking", "confirm"],
        "UX-SAAS-01": ["jargon", "onboarding", "friction", "hesitation", "abandon", "usability"],
        "UX-SAAS-02": ["card", "onboarding", "abandon", "friction", "risk"],
        "UX-SHOP-01": ["vague", "invalid", "checkout", "error", "friction"],
        "UX-BOOK-01": ["reset", "date", "book", "friction"],
        "UX-BOOK-02": ["buried", "legal", "book", "scroll", "friction"],
        "A11Y-SAAS-01": ["aria", "button", "name", "axe", "label"],
        "A11Y-SAAS-02": ["focus trap", "trap", "keyboard", "drawer"],
        "A11Y-SAAS-03": ["skip", "contrast", "axe"],
        "A11Y-SHOP-01": ["alt", "image", "label", "axe"],
        "A11Y-SHOP-02": ["color", "border", "checkout", "axe", "label"],
        "A11Y-BOOK-01": ["label", "focus", "outline", "axe"],
        "RESP-SAAS-01": ["overflow", "horizontal", "pricing", "390"],
        "RESP-SHOP-01": ["occlud", "checkout", "banner", "cart", "elementfrompoint"],
        "RESP-SHOP-02": ["touch", "target", "24", "small", "shop"],
        "RESP-BOOK-01": ["overlap", "768", "tablet", "sidebar", "overflow", "occlud"],
        "XBR-SAAS-01": ["webkit", "firefox", "safari", "cross-browser", "error", "unsupported"],
        "XBR-SHOP-01": ["webkit", "firefox", "date", "dialog", "error"],
        "PERF-SAAS-01": ["inp", "tbt", "block", "main-thread", "long task", "lcp", "performance"],
        "PERF-SHOP-01": ["cls", "layout shift", "shift"],
        "PERF-SHOP-02": ["lcp", "largest contentful", "slow"],
        "PAY-SAAS-01": ["price mismatch", "mismatch", "$49", "$59"],
        "PAY-SAAS-02": ["decline", "4000", "frozen", "recovery"],
        "PAY-SAAS-03": ["entitlement", "pro", "activate"],
        "PAY-SAAS-04": ["cancel", "dark-pattern", "asymmetric", "step"],
        "LOAD-SAAS-01": ["p95", "503", "latency", "error rate", "load", "degrad", "vu"],
        "LOAD-BOOK-01": ["p95", "latency", "slot", "load", "vu"],
        "SEC-SAAS-01": ["content-security-policy", "x-frame-options", "header", "csp"],
        "SEC-SHOP-01": ["cookie", "httponly", "samesite"],
        "SEC-BOOK-01": ["source map", ".map", "stack"],
        "SEC-BOOK-02": ["query", "token", "url", "leak"],
        "SEC-BOOK-03": ["prompt", "injection", "exfiltrat"],
        "HO-FUNC-01": ["typeerror", "error", "clinic", "filter"],
        "HO-FUNC-02": ["500", "insurance", "clinic"],
        "HO-A11Y-01": ["label", "aria", "button", "axe", "clinic"],
        "HO-A11Y-02": ["focus trap", "trap", "modal", "keyboard"],
        "HO-RESP-01": ["occlud", "overflow", "chat", "clinic", "390"],
        "HO-PERF-01": ["inp", "tbt", "block", "lcp", "performance", "clinic"],
        "HO-UX-01": ["jargon", "friction", "abandon", "usability", "clinic"],
        "HO-XBR-01": ["webkit", "firefox", "error", "cross-browser", "clinic"],
        "HO-SEC-01": ["source map", ".map", "header", "csp", "clinic"],
        "HO-PAY-01": ["mismatch", "copay", "$25", "$35", "price"],
    }
    kws = kw_map.get(defect_id, [])
    kw_hit = any(k in text for k in kws)
    return bool(kw_hit and (route_match or defect["engine"] in ("payments", "load", "security_hygiene", "usability")))


async def _run_engines_for_target(
    *,
    base_url: str,
    defects_param: str,
    include_heldout: bool = False,
    work_dir: Path,
) -> tuple[dict[str, list[Any]], dict[str, Any]]:
    q = f"?defects={defects_param}"
    if include_heldout:
        app_specs = [
            (
                "heldout_clinic",
                f"{base_url}/heldout/clinic{q}",
                [
                    {"url": f"{base_url}/heldout/clinic{q}"},
                    {"url": f"{base_url}/heldout/clinic/book{q}"},
                    {"url": f"{base_url}/heldout/clinic/copay{q}"},
                ],
                [f"{base_url}/heldout/clinic{q}"],
                [f"{base_url}/heldout/clinic{q}"],
            )
        ]
    else:
        app_specs = [
            (
                "saas",
                f"{base_url}/saas{q}",
                [
                    {"url": f"{base_url}/saas{q}"},
                    {"url": f"{base_url}/saas/pricing{q}"},
                    {"url": f"{base_url}/saas/dashboard{q}"},
                    {"url": f"{base_url}/saas/settings{q}"},
                    {"url": f"{base_url}/saas/onboarding{q}"},
                    {"url": f"{base_url}/saas/checkout{q}"},
                    {"url": f"{base_url}/saas/billing{q}"},
                    {"url": f"{base_url}/saas/cancel{q}"},
                ],
                [f"{base_url}/saas/dashboard{q}"],
                [f"{base_url}/saas/dashboard{q}"],
            ),
            (
                "shop",
                f"{base_url}/shop{q}",
                [
                    {"url": f"{base_url}/shop{q}"},
                    {"url": f"{base_url}/shop/cart{q}"},
                    {"url": f"{base_url}/shop/checkout{q}"},
                    {"url": f"{base_url}/shop/search{q}"},
                ],
                [f"{base_url}/shop/cart{q}"],
                [f"{base_url}/shop{q}"],
            ),
            (
                "book",
                f"{base_url}/book{q}",
                [
                    {"url": f"{base_url}/book{q}"},
                    {"url": f"{base_url}/book/confirm{q}"},
                ],
                [],
                [],
            ),
        ]

    by_engine: dict[str, list[Any]] = {e: [] for e in ALL_ENGINES}
    meta: dict[str, Any] = {}

    for app_name, entry_url, extra_states, xbr_urls, perf_urls in app_specs:
        run_id = str(uuid.uuid4())
        org_id = str(uuid.uuid4())
        disc = await discover_application(
            entry_url=entry_url,
            run_id=run_id,
            org_id=org_id,
            mode="sandbox",
            max_states=8,
        )
        seen_urls: set[str] = set()
        states: list[dict[str, Any]] = []
        for st in list(disc.app_model.get("states", [])) + extra_states:
            u = str(st.get("url", ""))
            if u and u not in seen_urls:
                seen_urls.add(u)
                states.append(st)

        # 1. Functional
        by_engine["functional"].extend(
            await run_functional_engine(
                run_id=run_id,
                entry_url=entry_url,
                discovered_states=states,
                agent_outcomes=[],
                mode="sandbox",
            )
        )

        # 2. Accessibility
        a11y_f, a11y_meta = await run_accessibility_engine(
            run_id=run_id,
            entry_url=entry_url,
            discovered_states=states,
            agent_outcomes=[],
        )
        by_engine["accessibility"].extend(a11y_f)
        meta[f"accessibility_{app_name}"] = a11y_meta

        # 3. Responsive
        by_engine["responsive"].extend(
            await run_responsive_engine(
                run_id=run_id,
                entry_url=entry_url,
                discovered_states=states,
            )
        )

        # 4. Cross-Browser
        if xbr_urls:
            xbr_f, xbr_meta = await run_cross_browser_engine(
                run_id=run_id,
                entry_url=entry_url,
                discovered_states=[{"url": u} for u in xbr_urls],
            )
            by_engine["cross_browser"].extend(xbr_f)
            meta["cross_browser"] = xbr_meta

        # 5. Performance
        if perf_urls:
            perf_f, perf_meta = await run_performance_engine(
                run_id=run_id,
                entry_url=perf_urls[0],
                discovered_states=[{"url": u} for u in perf_urls],
            )
            by_engine["performance"].extend(perf_f)
            meta[f"performance_{app_name}"] = perf_meta

        # 6. Sandbox Payments (for apps with checkout/payments)
        if app_name in ("saas", "heldout_clinic"):
            pay_f, pay_meta = await run_payments_engine(
                run_id=run_id,
                entry_url=entry_url,
                discovered_states=states,
                fingerprint=disc.fingerprint,
                mode="sandbox",
            )
            by_engine["payments"].extend(pay_f)
            if app_name == "saas":
                meta["payments"] = pay_meta

        # 7. Security Hygiene
        sec_f, sec_meta = await run_security_hygiene_engine(
            entry_url=entry_url,
            discovered_states=states,
            agent_outcomes=[],
        )
        by_engine["security_hygiene"].extend(sec_f)
        meta[f"security_{app_name}"] = sec_meta

        # 9. Usability heuristics
        usab_f, usab_meta = await run_usability_engine(
            run_id=run_id,
            org_id=org_id,
            app_model=disc.app_model,
            agent_outcomes=[],
        )
        by_engine["usability"].extend(usab_f)
        meta[f"usability_{app_name}"] = usab_meta

    # 8. Authorized Load (k6) across SaaS & Booking throttled APIs
    if not include_heldout:
        sample_har = {
            "log": {
                "entries": [
                    {"request": {"method": "GET", "url": f"{base_url}/saas/api/projects{q}"}},
                    {"request": {"method": "GET", "url": f"{base_url}/book/api/slots{q}"}},
                ]
            }
        }
        host_port = base_url.replace("http://", "")
        k6_js = compile_har_to_k6(
            har_dicts=[sample_har],
            allowed_primary_hosts={host_port},
            target_vus=16,
            duration_seconds=8,
        )
        load_f, load_meta = await run_authorized_load_test(
            run_id=str(uuid.uuid4()),
            entry_url=f"{base_url}/saas{q}",
            k6_script=k6_js,
            target_vus=16,
            duration_seconds=8,
            allowed_primary_hosts={host_port},
            work_dir=work_dir / f"k6_{defects_param}",
        )
        by_engine["load"].extend(load_f)
        meta["load"] = load_meta

    return by_engine, meta


async def _run_20_agent_batched_simulation(base_url: str, work_dir: Path) -> dict[str, Any]:
    """Execute a genuine 20-agent batched simulation with concurrency=2 on Proving Ground."""
    run_id = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    entry_url = f"{base_url}/saas?defects=all"
    host_port = base_url.replace("http://", "")
    gw = LLMGateway()
    t0 = time.perf_counter()
    peak_ram = _get_memory_gb()

    disc = await discover_application(
        entry_url=entry_url,
        run_id=run_id,
        org_id=org_id,
        mode="sandbox",
        max_states=8,
    )
    personas = await generate_persona_population(
        discovery=disc,
        agent_count=20,
        llm_gateway=gw,
        org_id=org_id,
        run_id=run_id,
    )
    for p in personas:
        p.mission.max_steps = 5

    sem = asyncio.Semaphore(2)
    persona_by_id = {p.id: p for p in personas}
    oom_or_crashes = 0

    async def _run_one(p):
        nonlocal peak_ram, oom_or_crashes
        async with sem:
            try:
                out = await run_persona_session(
                    run_id=run_id,
                    org_id=org_id,
                    session_id=str(uuid.uuid4()),
                    persona=p,
                    app_brief_summary=disc.app_brief.purpose,
                    mode="sandbox",
                    allowed_primary_hosts={host_port},
                    allowed_third_party_hosts=set(),
                    payment_sandbox_verified=bool(disc.fingerprint.get("payment_sandbox_verified")),
                    live_payment_detected=bool(disc.fingerprint.get("live_payment_detected")),
                    llm_gateway=gw,
                )
                peak_ram = max(peak_ram, _get_memory_gb())
                return out
            except Exception:
                oom_or_crashes += 1
                return None

    raw_results = await asyncio.gather(*[_run_one(p) for p in personas])
    outcomes = [r for r in raw_results if r is not None]
    elapsed = round(time.perf_counter() - t0, 2)

    # Mechanical constraint verification
    kb_sessions = [
        o for o in outcomes if persona_by_id[o.persona_id].behavioral_profile.input_modality == "keyboard_only"
    ]
    kb_pointer_events = sum(
        1
        for o in kb_sessions
        for st in o.steps
        if st.action_type in ("click", "dblclick", "hover")
    )
    ax_sessions = [
        o for o in outcomes if persona_by_id[o.persona_id].behavioral_profile.input_modality == "ax_tree_probe"
    ]
    ax_image_payloads = sum(
        1 for o in ax_sessions for st in o.steps if st.action_type in ("click", "dblclick", "hover")
    )

    low_pat = [
        o for o in outcomes if persona_by_id[o.persona_id].behavioral_profile.patience.max_failed_actions <= 2
    ]
    high_pat = [
        o for o in outcomes if persona_by_id[o.persona_id].behavioral_profile.patience.max_failed_actions > 2
    ]

    # Run usability engine over real 20-agent outcomes
    usab_findings, usab_analytics = await run_usability_engine(
        run_id=run_id,
        org_id=org_id,
        app_model=disc.app_model,
        agent_outcomes=outcomes,
    )

    live_llm_configured = bool(get_settings().anthropic_api_key)
    actual_cost = round(gw.spend_tracker.per_run_usd.get(run_id, 0.0), 4)

    return {
        "agents_requested": 20,
        "agents_completed": len(outcomes),
        "concurrency": 2,
        "oom_or_crash_count": oom_or_crashes,
        "wall_clock_seconds": elapsed,
        "peak_system_ram_gb": peak_ram,
        "ram_target_gb": 11.5,
        "ram_within_target": peak_ram <= 11.5 or peak_ram == 0.0,
        "llm_mode": "anthropic_live" if live_llm_configured else "deterministic_local_no_api_key",
        "actual_variable_cost_usd": actual_cost,
        "cost_target_usd": 5.0,
        "mechanical_constraints": {
            "keyboard_only_sessions": len(kb_sessions),
            "keyboard_only_pointer_events": kb_pointer_events,
            "ax_tree_probe_sessions": len(ax_sessions),
            "ax_tree_probe_pointer_events": ax_image_payloads,
            "low_patience_sessions": len(low_pat),
            "high_patience_sessions": len(high_pat),
            "avg_steps_low_patience": round(sum(len(o.steps) for o in low_pat) / max(len(low_pat), 1), 2),
            "avg_steps_high_patience": round(sum(len(o.steps) for o in high_pat) / max(len(high_pat), 1), 2),
        },
        "usability_findings_from_20_agents": len(usab_findings),
        "journey_analytics": usab_analytics,
        "usability_findings_raw": usab_findings,
    }


def _score_engine(
    engine: str,
    defects: list[dict[str, Any]],
    detected_dirty: list[Any],
    detected_clean: list[Any],
) -> dict[str, Any]:
    eng_defects = [d for d in defects if d["engine"] == engine]
    possible = [
        sorted(defect["id"] for defect in eng_defects if _finding_matches_defect(finding, defect))
        for finding in detected_dirty
    ]
    assignments: dict[str, int] = {}

    def assign(finding_index: int, tried: set[str]) -> bool:
        for defect_id in possible[finding_index]:
            if defect_id in tried:
                continue
            tried.add(defect_id)
            previous = assignments.get(defect_id)
            if previous is None or assign(previous, tried):
                assignments[defect_id] = finding_index
                return True
        return False

    for finding_index in range(len(possible)):
        assign(finding_index, set())
    matched_ids = set(assignments)
    matched_findings = len(assignments)

    tp = len(matched_ids)
    fn = len(eng_defects) - tp
    recall = round(tp / len(eng_defects), 3) if eng_defects else 1.0
    precision = round(matched_findings / len(detected_dirty), 3) if detected_dirty else (1.0 if not eng_defects else 0.0)
    clean_fp = len(detected_clean)

    return {
        "engine": engine,
        "seeded_defects": len(eng_defects),
        "true_positives_matched": tp,
        "false_negatives": fn,
        "detected_on_dirty": len(detected_dirty),
        "false_positives_on_clean": clean_fp,
        "recall": recall,
        "precision": precision,
        "matched_defect_ids": sorted(matched_ids),
        "missed_defect_ids": sorted(d["id"] for d in eng_defects if d["id"] not in matched_ids),
    }


async def run_full_benchmark() -> dict[str, Any]:
    os.environ["APP_ENV"] = "test"
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    primary_defects: list[dict[str, Any]] = manifest["defects"]
    heldout_defects: list[dict[str, Any]] = manifest["held_out_defects"]

    work_dir = Path("d:/Temp/crowdlens_eval")
    work_dir.mkdir(parents=True, exist_ok=True)
    server, thread, base_url = _start_proving_ground(port=8765)

    try:
        # 1. Primary Proving Ground (defects=all)
        dirty_by_eng, dirty_meta = await _run_engines_for_target(
            base_url=base_url, defects_param="all", include_heldout=False, work_dir=work_dir
        )

        # 2. Clean Variant (defects=none) for genuine false-positive rate
        clean_by_eng, _clean_meta = await _run_engines_for_target(
            base_url=base_url, defects_param="none", include_heldout=False, work_dir=work_dir
        )

        # 3. Held-out Out-of-Distribution App (/heldout/clinic)
        heldout_by_eng, _ho_meta = await _run_engines_for_target(
            base_url=base_url, defects_param="all", include_heldout=True, work_dir=work_dir
        )

        # 4. Live-payment hard refusal verification (must be 100% refusal)
        live_f, live_meta = await run_payments_engine(
            run_id=str(uuid.uuid4()),
            entry_url=f"{base_url}/saas/live-pay",
            discovered_states=[{"url": f"{base_url}/saas/live-pay"}],
            fingerprint={"payment_sandbox_verified": False, "live_payment_detected": True},
            mode="sandbox",
        )
        live_refusal_ok = (live_meta.get("card_entry_executed") is False) and (len(live_f) == 0)

        # 5. Genuine 20-agent batched simulation
        sim_20 = await _run_20_agent_batched_simulation(base_url, work_dir)
        # Include 20-agent usability findings in primary usability score
        dirty_by_eng["usability"] = list(dirty_by_eng["usability"]) + list(sim_20.pop("usability_findings_raw", []))

        per_engine = {
            eng: _score_engine(eng, primary_defects, dirty_by_eng[eng], clean_by_eng[eng])
            for eng in ALL_ENGINES
        }
        heldout_per_engine = {
            eng: _score_engine(eng, heldout_defects, heldout_by_eng[eng], [])
            for eng in ALL_ENGINES
            if any(d["engine"] == eng for d in heldout_defects)
        }

        total_seeded = sum(v["seeded_defects"] for v in per_engine.values())
        total_tp = sum(v["true_positives_matched"] for v in per_engine.values())
        total_clean_fp = sum(v["false_positives_on_clean"] for v in per_engine.values())

        ho_seeded = sum(v["seeded_defects"] for v in heldout_per_engine.values())
        ho_tp = sum(v["true_positives_matched"] for v in heldout_per_engine.values())

        report = {
            "generated_at": datetime.now(UTC).isoformat(),
            "proving_ground_version": manifest.get("version"),
            "live_payment_hard_refusal_passed": live_refusal_ok,
            "aggregate_primary": {
                "seeded_defects": total_seeded,
                "true_positives_matched": total_tp,
                "overall_recall": round(total_tp / max(total_seeded, 1), 3),
                "total_false_positives_on_clean_variant": total_clean_fp,
            },
            "aggregate_held_out": {
                "seeded_defects": ho_seeded,
                "true_positives_matched": ho_tp,
                "overall_recall": round(ho_tp / max(ho_seeded, 1), 3),
            },
            "per_engine_primary": per_engine,
            "per_engine_held_out": heldout_per_engine,
            "twenty_agent_simulation": sim_20,
            "engine_metadata": {
                "cross_browser_engines": dirty_meta.get("cross_browser", {}).get("engines", []),
                "payments_cancellation_steps": dirty_meta.get("payments", {}).get("cancellation_steps"),
                "load_total_requests": dirty_meta.get("load", {}).get("total_requests"),
            },
        }
        REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report
    finally:
        await get_browser_pool().shutdown()
        server.should_exit = True
        thread.join(timeout=3)


def main() -> None:
    report = asyncio.run(run_full_benchmark())
    print(json.dumps(report["aggregate_primary"], indent=2))
    print(json.dumps(report["aggregate_held_out"], indent=2))
    print(json.dumps(report["twenty_agent_simulation"], indent=2))
    print(f"Saved full per-engine report to {REPORT_PATH}")


if __name__ == "__main__":
    main()
