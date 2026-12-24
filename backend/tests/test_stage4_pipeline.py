"""An isolated site through axe, a fresh replay, independent native AX, and signed publication."""
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.app.api.runs_routes import _finding_labels, _signed_evidence_digests
from backend.app.browser.pool import get_browser_pool
from backend.app.detectors.accessibility import run_accessibility_engine
from backend.app.evidence.pipeline import verify_and_assemble_findings
from backend.app.evidence.store import EvidenceStore, sign_run_manifest, verify_run_manifest


@pytest.mark.asyncio
async def test_v2_static_control_pipeline(tmp_path):
    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b'<!doctype html><html lang="en"><head><title>Controls</title></head>'
                             b'<body><main><h1>Controls</h1><button id="empty"></button>'
                             b'<button id="named" aria-label="Cancel"></button></main></body></html>')

        def log_message(self, *_):
            pass

    org, run = str(uuid4()), str(uuid4())
    url = "http://127.0.0.1:8765/controls"
    store = EvidenceStore(tmp_path)
    stats = {}
    with ThreadingHTTPServer(("127.0.0.1", 8765), Page) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            rows, _ = await run_accessibility_engine(run_id=run, entry_url=url, discovered_states=[
                {"url": url, "state_signature": "controls"}], agent_outcomes=[])
            claims = [row for row in rows if row.evidence_detail.get("rule_id") == "button-name"]
            assert [c.evidence_detail["target_path"] for c in claims] == [["#empty"]]
            findings, artifacts = await verify_and_assemble_findings(
                org_id=org, run_id=run, entry_url=url, store=store, total_personas=1, candidates=claims,
                allowed_primary_hosts={"127.0.0.1:8765"}, verify_browser_controls=True,
                allow_media=False, report_version=2, stats=stats)
        finally:
            await get_browser_pool().shutdown()
            server.shutdown()
            worker.join(timeout=2)
    assert stats.get("native_independently_verified") == 1, stats
    manifest = {"org_id": org, "run_id": run, "artifacts": [asdict(a) for a in artifacts]}
    valid, _ = verify_run_manifest(manifest, sign_run_manifest(manifest), store)
    assert valid
    finding, = findings
    row = SimpleNamespace(org_id=org, run_id=run, category=finding.category, engine=finding.engine,
                          provenance=finding.provenance, affected_json=finding.affected, metrics_json=finding.metrics,
                          evidence_refs_json=finding.evidence_refs)
    signed = _signed_evidence_digests(SimpleNamespace(manifest_json=manifest), valid)
    assert _finding_labels(row, signed)["disposition"] == "confirmed_defect"
    assert _finding_labels(row, set())["disposition"] != "confirmed_defect"
