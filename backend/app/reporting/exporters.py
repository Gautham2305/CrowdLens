"""Exporters: Playwright .spec.ts, k6 .js, SARIF 2.1.0, JUnit XML, JSON, CSV, HTML & PDF reports."""

from __future__ import annotations

import csv
import io
import json
import re
import xml.etree.ElementTree as ET
from typing import Any

from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.evidence.confirmation import evidence_status, finding_disposition, published_provenance
from backend.app.reporting.html_report import standalone_report
from backend.app.reporting.regression_spec import regression_spec


def _status(finding: dict[str, Any]) -> str:
    return evidence_status(finding["provenance"], finding["category"], finding.get("metrics") or {},
                           finding.get("evidence_refs"))


def _provenance(finding: dict[str, Any]) -> str:
    return published_provenance(finding["provenance"], finding["category"], finding.get("metrics") or {},
                                finding.get("evidence_refs"))


def _disposition(finding: dict[str, Any]) -> str:
    if finding.get("contract_version") == 2:
        return finding["disposition"]
    return finding_disposition(finding["provenance"], finding["category"], finding.get("metrics") or {},
                               finding.get("evidence_refs"))


def export_problem(run: dict[str, Any]) -> str | None:
    """Why an empty export of this run is not a clean result. A build that reads the file has to stop on it."""
    if run["status"] != "completed":
        return f"This run {'failed' if run['status'] == 'failed' else 'was stopped'} before it finished. Its list of defects is not complete."
    if not run["manifest_verified"]:
        return "The stored evidence of this run does not match its signature, so no finding counts as confirmed."
    return None


def generate_playwright_spec(findings: list[dict[str, Any]], problem: str | None = None) -> str:
    spec = regression_spec([row for row in findings if _disposition(row) == "confirmed_defect"])
    return spec + f'\ntest("The CrowdLens run is valid", () => {{ throw new Error({json.dumps(problem)}); }});\n' if problem else spec


def generate_sarif_report(run_id: str, entry_url: str, findings: list[dict[str, Any]], problem: str | None = None) -> dict[str, Any]:
    """Emit SARIF 2.1.0 compatible with GitHub Code Scanning / CI tools."""
    sev_to_level = {"critical": "error", "high": "error", "medium": "warning", "low": "note", "info": "note"}
    rules: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    seen_rules: set[str] = set()

    for f in findings:
        status = _status(f)
        cluster = f.get("cluster_signature") or f.get("cluster_id") or f["id"]
        rule_id = f"{f['engine']}:{cluster}"
        if rule_id not in seen_rules:
            seen_rules.add(rule_id)
            rules.append(
                {
                    "id": rule_id,
                    "name": f["title"][:120],
                    "shortDescription": {"text": f["title"]},
                    "fullDescription": {"text": f["summary"]},
                    "properties": {"category": f["category"], "provenance": _provenance(f)},
                }
            )
        results.append(
            {
                "ruleId": rule_id,
                "properties": {"disposition": _disposition(f), "affected": f.get("affected") or {}, "evidence_refs": f.get("evidence_refs") or []},
                "level": sev_to_level.get(f["severity"], "warning") if _disposition(f) == "confirmed_defect" else "note",
                "message": {"text": f"[{status} | conf={f['confidence']}] {f['summary']}"},
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": (f.get("affected") or {}).get("url") or entry_url}
                        }
                    }
                ],
            }
        )

    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {"driver": {"name": "CrowdLens", "version": "0.1.0", "rules": rules}},
                "invocations": [{"executionSuccessful": not problem, **({"toolExecutionNotifications": [
                    {"level": "error", "message": {"text": problem}}]} if problem else {})}],
                "results": results,
                "properties": {"run_id": run_id},
            }
        ],
    }


# XML 1.0 cannot hold these characters, not even escaped.
_NOT_XML = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def generate_junit_xml(run_id: str, findings: list[dict[str, Any]], problem: str | None = None) -> str:
    failures = sum(_disposition(f) == "confirmed_defect" for f in findings)
    suite = ET.Element("testsuite", name=f"CrowdLens Run {run_id}", tests=str(max(1, len(findings) + bool(problem))), errors=str(int(bool(problem))),
                       failures=str(failures), skipped=str(len(findings) - failures))
    if problem:
        ET.SubElement(ET.SubElement(suite, "testcase", classname="crowdlens.audit", name="run_is_valid"), "error", message=problem)
    elif not findings:
        ET.SubElement(suite, "testcase", classname="crowdlens.audit", name="no_findings_reported")
    for f in findings:
        tc = ET.SubElement(suite, "testcase", classname=f"crowdlens.{f['engine']}", name=f["title"][:120])
        status = _status(f)
        if _disposition(f) == "confirmed_defect":
            ET.SubElement(tc, "failure", message=f["summary"][:240], type=f["severity"])
        else:
            ET.SubElement(tc, "skipped", message=status)
    for node in suite.iter():
        node.attrib = {key: _NOT_XML.sub("\ufffd", value) for key, value in node.attrib.items()}
    return ET.tostring(suite, encoding="unicode")


def _csv_cell(value: Any) -> Any:
    if isinstance(value, str) and value.lstrip(" \t\r\n\v\f\ufeff").startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def generate_csv_export(findings: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "severity", "provenance", "confidence", "category", "engine", "title", "url", "regression_state", "summary", "evidence_status", "disposition", "affected", "evidence_refs"])
    for f in findings:
        writer.writerow(
            _csv_cell(value) for value in [
                f.get("id", ""),
                f["severity"],
                _provenance(f),
                f["confidence"],
                f["category"],
                f["engine"],
                f["title"],
                (f.get("affected") or {}).get("url", ""),
                f.get("regression_state", "new"),
                f["summary"],
                _status(f),
                _disposition(f), json.dumps(f.get("affected") or {}), json.dumps(f.get("evidence_refs") or []),
            ]
        )
    return buf.getvalue()


def generate_standalone_html_report(
    *,
    run_meta: dict[str, Any],
    app_brief: dict[str, Any],
    coverage_map: list[dict[str, Any]],
    findings: list[dict[str, Any]],
    journey_analytics: dict[str, Any],
    pictures: dict[str, bytes] | None = None,
    problem: str | None = None,
) -> str:
    return standalone_report(run_meta=run_meta, app_brief=app_brief, coverage_map=coverage_map, findings=findings,
                             journey_analytics=journey_analytics, disposition=_disposition, pictures=pictures, problem=problem)


async def render_pdf_report(html_content: str) -> bytes:
    """Render standalone HTML report to a crisp print-styled PDF using Playwright Chromium."""
    pool = get_browser_pool()
    spec = BrowserSessionSpec(
        run_id="pdf-render",
        session_id="pdf",
        record_har=False,
        record_video=False,
    )
    async with pool.open_session(spec) as sess:
        await sess.page.set_content(html_content, wait_until="load")
        pdf_bytes = await sess.page.pdf(
            format="A4",
            print_background=True,
            margin={"top": "18mm", "right": "14mm", "bottom": "18mm", "left": "14mm"},
        )
    return pdf_bytes


def diff_findings_against_baseline(
    current_clusters: list[dict[str, Any]],
    baseline_clusters: list[dict[str, Any]],
) -> dict[str, Any]:
    """Classify findings between runs into new, fixed, regressed, and persisted."""
    cur_sigs = {c["cluster_signature"]: c for c in current_clusters}
    base_sigs = {c["cluster_signature"]: c for c in baseline_clusters}

    new_items = [c for sig, c in cur_sigs.items() if sig not in base_sigs]
    persisted = [c for sig, c in cur_sigs.items() if sig in base_sigs]
    fixed = [c for sig, c in base_sigs.items() if sig not in cur_sigs]
    return {
        "new_count": len(new_items),
        "persisted_count": len(persisted),
        "fixed_count": len(fixed),
        "new_signatures": list(cur_sigs.keys() - base_sigs.keys()),
        "fixed_signatures": list(base_sigs.keys() - cur_sigs.keys()),
    }

