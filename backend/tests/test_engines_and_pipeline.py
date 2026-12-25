"""End-to-end integration tests for all 9 testing engines, evidence manifest tampering, exporters & k6 kill switch."""

from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid
import warnings
from pathlib import Path

import pytest
import uvicorn
from backend.app.appintel.explorer import discover_application
from backend.app.browser.pool import get_browser_pool
from backend.app.detectors.accessibility import run_accessibility_engine
from backend.app.detectors.cross_browser import run_cross_browser_engine
from backend.app.detectors.functional import run_functional_engine
from backend.app.detectors.load import compile_har_to_k6, run_authorized_load_test
from backend.app.detectors.payments import SandboxCheckout, run_payments_engine
from backend.app.detectors.performance import run_performance_engine
from backend.app.detectors.responsive import run_responsive_engine
from backend.app.detectors.security_hygiene import run_security_hygiene_engine
from backend.app.detectors.usability import run_usability_engine
from backend.app.evidence.pipeline import verify_and_assemble_findings
from backend.app.evidence.store import EvidenceStore, sign_run_manifest, verify_run_manifest
from backend.app.reporting.exporters import (
    diff_findings_against_baseline,
    generate_csv_export,
    generate_junit_xml,
    generate_playwright_spec,
    generate_sarif_report,
    generate_standalone_html_report,
    render_pdf_report,
)
from backend.proving_ground.app import proving_ground_app


@pytest.fixture(scope="module")
def proving_ground_server():
    config = uvicorn.Config(proving_ground_app, host="127.0.0.1", port=8765, log_level="warning")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    # Wait for server ready
    import httpx

    for _ in range(30):
        try:
            r = httpx.get("http://127.0.0.1:8765/health", timeout=1.0)
            if r.status_code == 200:
                break
        except Exception:
            time.sleep(0.15)
    yield "http://127.0.0.1:8765"
    server.should_exit = True
    t.join(timeout=3)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_all_nine_engines_against_proving_ground_and_exporters(proving_ground_server: str, tmp_path: Path) -> None:
    run_id = str(uuid.uuid4())
    org_id = str(uuid.uuid4())

    try:
        # 1. Discover WorkspaceSaaS + CommerceFlow + BookingPortal
        disc_saas = await discover_application(
            entry_url=f"{proving_ground_server}/saas?defects=all",
            run_id=run_id,
            org_id=org_id,
            mode="sandbox",
            max_states=10,
        )
        assert disc_saas.fingerprint["payment_sandbox_verified"] is True
        assert len(disc_saas.app_model["states"]) >= 5

        states = disc_saas.app_model["states"]

        # 2. Functional Engine
        func_f = await run_functional_engine(
            run_id=run_id,
            entry_url=f"{proving_ground_server}/saas?defects=all",
            discovered_states=states,
            agent_outcomes=[],
            mode="sandbox",
        )
        assert any("TypeError" in f.title or "500" in f.title for f in func_f)

        # 3. Accessibility Engine (axe + keyboard trap + skip link)
        a11y_f, a11y_meta = await run_accessibility_engine(
            run_id=run_id,
            entry_url=f"{proving_ground_server}/saas?defects=all",
            discovered_states=states,
            agent_outcomes=[],
        )
        assert a11y_meta["states_scanned"] >= 3
        assert "keyboard_focus_trap" in {f.evidence_detail.get("root_cause") for f in a11y_f}
        assert any(f.evidence_detail.get("rule_id") and f.standards for f in a11y_f)

        # 4. Responsive Engine (horizontal overflow on pricing + shop cart occlusion)
        resp_f = await run_responsive_engine(
            run_id=run_id,
            entry_url=f"{proving_ground_server}/saas?defects=all",
            discovered_states=states + [{"url": f"{proving_ground_server}/shop/cart?defects=all"}],
        )
        assert any("overflow" in f.title.lower() for f in resp_f)
        assert any(f.evidence_detail.get("root_cause") == "control_occluded" for f in resp_f)

        # 5. Cross-Browser Engine (Chromium, Firefox, WebKit)
        xbr_f, xbr_meta = await run_cross_browser_engine(
            run_id=run_id,
            entry_url=f"{proving_ground_server}/saas?defects=all",
            discovered_states=[{"url": f"{proving_ground_server}/saas/dashboard?defects=all"}],
        )
        assert len(xbr_meta["engines"]) == 3
        assert "chromium" in xbr_meta["verified_engines"]
        assert set(xbr_meta["verified_engines"]) | set(xbr_meta["unavailable_engines"]) == set(xbr_meta["engines"])
        if xbr_meta["unavailable_engines"]:
            warnings.warn(
                "Cross-browser verification unavailable for: " + ", ".join(xbr_meta["unavailable_engines"]),
                RuntimeWarning,
                stacklevel=1,
            )
        if len(xbr_meta["verified_engines"]) > 1:
            assert any("Unsupported Safari/Firefox" in f.summary or "error" in f.title.lower() for f in xbr_f)
        else:
            assert not os.environ.get("CROWDLENS_REQUIRE_ALL_BROWSERS"), "every pinned browser must be installed"
            assert xbr_f == [], "one engine cannot establish a cross-browser difference"

        # 6. Performance Engine (Web Vitals + Lighthouse)
        perf_f, perf_meta = await run_performance_engine(
            run_id=run_id,
            entry_url=f"{proving_ground_server}/saas/dashboard?defects=all",
            discovered_states=[{"url": f"{proving_ground_server}/saas/dashboard?defects=all"}],
        )
        assert len(perf_f) >= 1
        assert perf_meta["field_crux"]["provenance"] == "unavailable"

        # 7. Sandbox Payments Engine (detects price mismatch, silent decline, entitlement bug & 6-step cancel)
        pay_f, pay_meta = await run_payments_engine(
            run_id=run_id,
            entry_url=f"{proving_ground_server}/saas?defects=all",
            discovered_states=states,
            fingerprint=disc_saas.fingerprint,
            mode="sandbox",
            checkout=SandboxCheckout(paid_text="Pro Plan Active"),
        )
        assert pay_meta["card_entry_executed"] is True
        assert pay_meta["cancellation_steps"] >= 5
        assert {f.evidence_detail["root_cause"] for f in pay_f} >= {"silent_decline", "entitlement_not_granted", "cancellation_friction"}

        # 7b. Live-payment hard refusal check (pk_live_ MUST block card input 100%)
        live_pay_f, live_pay_meta = await run_payments_engine(
            run_id=run_id,
            entry_url=f"{proving_ground_server}/saas/live-pay",
            discovered_states=[{"url": f"{proving_ground_server}/saas/live-pay"}],
            fingerprint={"payment_sandbox_verified": False, "live_payment_detected": True},
            mode="sandbox",
        )
        assert live_pay_meta["card_entry_executed"] is False
        assert live_pay_meta["live_payment_detected"] is True
        assert live_pay_f == []

        # 8. Security Hygiene Engine (headers, cookies, exposed .map, query token)
        sec_f, sec_meta = await run_security_hygiene_engine(
            entry_url=f"{proving_ground_server}/book?defects=all",
            discovered_states=[
                {"url": f"{proving_ground_server}/book?defects=all"},
                {"url": f"{proving_ground_server}/shop?defects=all"},
                {"url": f"{proving_ground_server}/saas?defects=all"},
            ],
            agent_outcomes=[],
        )
        assert len(sec_meta["missing_headers"]) >= 3
        assert len(sec_meta["exposed_source_maps"]) >= 1
        assert len(sec_meta["insecure_cookies"]) >= 1
        assert len(sec_meta["query_leaks"]) >= 1

        # 9. Authorized k6 Load Engine + Emergency Kill Switch
        sample_har = {
            "log": {
                "entries": [
                    {"request": {"method": "GET", "url": f"{proving_ground_server}/saas/api/projects?defects=all"}}
                ]
            }
        }
        k6_js = compile_har_to_k6(
            har_dicts=[sample_har],
            allowed_primary_hosts={"127.0.0.1:8765"},
            target_vus=16,
            duration_seconds=8,
        )
        load_f, load_meta = await run_authorized_load_test(
            run_id=run_id,
            entry_url=f"{proving_ground_server}/saas?defects=all",
            k6_script=k6_js,
            target_vus=16,
            duration_seconds=8,
            allowed_primary_hosts={"127.0.0.1:8765"},
            work_dir=tmp_path / "k6_run",
        )
        assert load_meta["total_requests"] > 0

        # Verify Emergency Kill Switch terminates load quickly (<3s)
        abort_ev = asyncio.Event()
        abort_ev.set()
        _lf2, load_aborted = await run_authorized_load_test(
            run_id=f"{run_id}-abort",
            entry_url=f"{proving_ground_server}/saas?defects=all",
            k6_script=k6_js,
            target_vus=10,
            duration_seconds=15,
            allowed_primary_hosts={"127.0.0.1:8765"},
            work_dir=tmp_path / "k6_abort",
            abort_event=abort_ev,
        )
        assert load_aborted["status"] == "aborted"

        # 10. Usability analytics + Evidence Assembly + Signed Manifest Tamper Check + Exporters
        usab_f, analytics = await run_usability_engine(
            run_id=run_id, org_id=org_id, app_model=disc_saas.app_model, agent_outcomes=[]
        )
        combined = func_f + a11y_f + resp_f + xbr_f + perf_f + pay_f + sec_f + load_f + usab_f
        store = EvidenceStore(base_dir=tmp_path / "artifacts")
        verified, artifacts = await verify_and_assemble_findings(
            run_id=run_id,
            org_id=org_id,
            entry_url=f"{proving_ground_server}/saas?defects=all",
            candidates=combined,
            total_personas=20,
            allowed_primary_hosts={"127.0.0.1:8765"},
            store=store,
            do_live_replay=False,
        )
        assert len(verified) >= 10
        assert all(len(v.evidence_refs) >= 1 for v in verified)

        manifest = {
            "run_id": run_id,
            "artifacts": [
                {"sha256": a.sha256, "storage_key": a.storage_key, "byte_size": a.byte_size}
                for a in artifacts
            ],
        }
        sig = sign_run_manifest(manifest)
        ok_m, _ = verify_run_manifest(manifest, sig, store)
        assert ok_m is True
        tampered = dict(manifest)
        tampered["run_id"] = "tampered"
        bad_m, _ = verify_run_manifest(tampered, sig, store)
        assert bad_m is False

        # Exporters verification
        f_dicts = [
            {
                "id": str(i),
                "cluster_signature": v.cluster_signature,
                "severity": v.severity,
                "provenance": v.provenance,
                "confidence": v.confidence,
                "category": v.category,
                "engine": v.engine,
                "title": v.title,
                "summary": v.summary,
                "affected": v.affected,
                "reproduction": v.reproduction,
            }
            for i, v in enumerate(verified)
        ]
        # Nothing here was independently verified, so the export makes no claim.
        assert "confirmed no defect" in generate_playwright_spec(f_dicts)
        assert generate_sarif_report(run_id, proving_ground_server, f_dicts)["version"] == "2.1.0"
        assert "<testsuite" in generate_junit_xml(run_id, f_dicts)
        assert "severity,provenance" in generate_csv_export(f_dicts)
        html_doc = generate_standalone_html_report(
            run_meta={"id": run_id, "mode": "sandbox", "agent_count": 20, "actual_cost_usd": 1.85},
            app_brief=disc_saas.app_brief.model_dump(),
            coverage_map=[{"engine": "payments", "status": "scheduled", "reason": "Verified sandbox"}],
            findings=f_dicts,
            journey_analytics=analytics,
        )
        pdf_bytes = await render_pdf_report(html_doc)
        assert pdf_bytes[:4] == b"%PDF"

        diff = diff_findings_against_baseline(f_dicts, f_dicts[:2])
        assert diff["persisted_count"] == 2
        assert diff["new_count"] == len(f_dicts) - 2
    finally:
        await get_browser_pool().shutdown()
