"""Exporters: Playwright .spec.ts, k6 .js, SARIF 2.1.0, JUnit XML, JSON, CSV, HTML & PDF reports."""

from __future__ import annotations

import csv
import html
import io
import json
import xml.etree.ElementTree as ET
from typing import Any

from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.evidence.confirmation import evidence_status, finding_disposition, published_provenance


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


def generate_playwright_spec(entry_url: str, findings: list[dict[str, Any]]) -> str:
    """Emit standalone, human-readable Playwright TypeScript reproduction tests for verified findings."""
    test_blocks: list[str] = []
    for idx, f in enumerate(findings):
        if f.get("contract_version") == 2:
            if f.get("independent_verification") == "independently_verified" and _disposition(f) == "confirmed_defect":
                affected = f["affected"]
                test_blocks.append(
                    f"test('Accessible button name {idx + 1}', async ({{ page }}) => {{\n"
                    f"  await page.goto({json.dumps(affected['url'])});\n"
                    f"  const target = page.locator({json.dumps('css=' + affected['selector'])});\n"
                    "  await expect(target).toHaveCount(1);\n  await expect(target).toBeVisible();\n"
                    "  await expect(target).toHaveRole('button');\n  await expect(target).toHaveAccessibleName(/\\S/);\n});"
                )
            continue
        repro = f.get("reproduction") or {}
        actions = repro.get("recorded_actions") or []
        if _status(f) != "browser_reproduced" or not actions:
            continue
        target_url = (f.get("affected") or {}).get("url") or entry_url
        safe_title = json.dumps(f"{idx + 1}: {f.get('title', 'Finding')}")
        lines = [
            f"test({safe_title}, async ({{ page }}) => {{",
            "  const pageErrors: string[] = [];",
            "  page.on('pageerror', (err) => pageErrors.push(err.message));",
            f"  await page.goto({json.dumps(target_url)});",
        ]
        for act in actions:
            atype = act.get("action_type")
            bun = act.get("locator_bundle") or {}
            css = bun.get("css")
            if atype == "click" and css:
                lines.append(f"  await page.locator({json.dumps(css)}).first().click();")
            elif atype == "type" and css:
                val = json.dumps(act.get("input_value") or "")
                lines.append(f"  await page.locator({json.dumps(css)}).first().fill({val});")
            elif atype == "press_key":
                key = json.dumps(act.get("input_value") or "Tab")
                lines.append(f"  await page.keyboard.press({key});")
        lines.append("  expect(pageErrors, 'Expected zero uncaught page errors').toEqual([]);")
        lines.append("});")
        test_blocks.append("\n".join(lines))

    if not test_blocks:
        test_blocks.append(
            f"test('baseline entry loads cleanly', async ({{ page }}) => {{\n  const res = await page.goto({json.dumps(entry_url)});\n  expect(res?.status()).toBeLessThan(400);\n}});"
        )

    return "import { test, expect } from '@playwright/test';\n\n" + "\n\n".join(test_blocks) + "\n"


def generate_sarif_report(run_id: str, entry_url: str, findings: list[dict[str, Any]]) -> dict[str, Any]:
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
                "results": results,
                "properties": {"run_id": run_id},
            }
        ],
    }


def generate_junit_xml(run_id: str, findings: list[dict[str, Any]]) -> str:
    failures = sum(_disposition(f) == "confirmed_defect" for f in findings)
    suite = ET.Element("testsuite", name=f"CrowdLens Run {run_id}", tests=str(max(1, len(findings))),
                       failures=str(failures), skipped=str(len(findings) - failures))
    if not findings:
        ET.SubElement(suite, "testcase", classname="crowdlens.audit", name="no_findings_reported")
    for f in findings:
        tc = ET.SubElement(suite, "testcase", classname=f"crowdlens.{f['engine']}", name=f["title"][:120])
        status = _status(f)
        if _disposition(f) == "confirmed_defect":
            ET.SubElement(tc, "failure", message=f["summary"][:240], type=f["severity"])
        else:
            ET.SubElement(tc, "skipped", message=status)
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
) -> str:
    rows_html = {key: [] for key in ("confirmed_defect", "reproduced_candidate", "advisory", "unconfirmed_candidate", "qualitative_observation", "measurement", "testing_limitation")}
    for f in findings:
        status = _disposition(f)
        rows_html[status].append(
            f"""<tr>
              <td><span class="badge sev-{html.escape(f['severity'])}">{html.escape(f['severity'].upper())}</span></td>
              <td><span class="badge prov">{html.escape(status.replace('_', ' '))}</span></td>
              <td>{html.escape(f['category'])}</td>
              <td><strong>{html.escape(f['title'])}</strong><br><small>{html.escape(f['summary'])}</small></td>
              <td><code>{html.escape(json.dumps(f.get('affected') or {}, ensure_ascii=False))}<br>{html.escape(json.dumps(f.get('evidence_refs') or []))}</code></td>
            </tr>"""
        )

    tables = "".join(f"<h2>{status.replace('_', ' ').title()} ({len(rows)})</h2><table>"
                     "<thead><tr><th>Severity</th><th>Disposition</th><th>Category</th><th>Finding</th>"
                     "<th>Affected element and evidence</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
                     for status, rows in rows_html.items() if rows or status == "confirmed_defect")
    terminal_engines = (run_meta.get("summary") or {}).get("engine_execution") or {}
    coverage_rows = [{**item, **terminal_engines.get(item["engine"], {})} for item in coverage_map]
    cov_html = "".join(f"<tr><td>{html.escape(c['engine'])}</td><td>{html.escape(c['status'])}</td>"
                       f"<td>{html.escape(c['reason'])}</td></tr>" for c in coverage_rows)

    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
    <title>CrowdLens Report — {html.escape(str(app_brief.get('application_name', run_meta.get('id'))))}</title>
    <style>
      body{{font-family:'Plus Jakarta Sans',system-ui,sans-serif;color:#111827;margin:32px;line-height:1.5;}}
      h1,h2{{margin:0 0 8px 0;}}
      .meta{{color:#4b5563;font-size:13px;margin-bottom:24px;}}
      table{{width:100%;border-collapse:collapse;margin:16px 0 28px 0;font-size:13px;}}
      th,td{{border:1px solid #d8dfe9;padding:8px 10px;text-align:left;vertical-align:top;}}
      th{{background:#eff2f6;font-weight:600;}}
      .badge{{display:inline-block;padding:2px 7px;border-radius:4px;font-size:11px;font-weight:600;font-family:monospace;}}
      .sev-critical{{background:#ffe4e6;color:#be123c;}} .sev-high{{background:#ffedd5;color:#c2410c;}}
      .sev-medium{{background:#fef3c7;color:#b45309;}} .sev-low{{background:#e0f2fe;color:#0369a1;}}
      .prov{{background:#eef2ff;color:#3730a3;}}
      .disclaimer{{background:#f8fafc;border-left:3px solid #6366f1;padding:10px 14px;font-size:12px;color:#374151;margin:16px 0;}}
    </style></head><body>
    <h1>CrowdLens Assessment Report: {html.escape(str(app_brief.get('application_name', 'Target Application')))}</h1>
    <div class="meta">Run ID: {html.escape(str(run_meta.get('id')))} | Mode: {html.escape(str(run_meta.get('mode')))} | Agents: {run_meta.get('agent_count')} | Cost: ${float(run_meta.get('actual_cost_usd', 0)):.4f}</div>
    <div class="disclaimer">
      <strong>Evidence provenance:</strong> Reproduced means a repeat check observed the same symptom. Measured findings show
      instrument output and observed findings record an event from one journey. Review both against the affected context.
      Synthetic behavioral observations summarize simulated persona interactions.
    </div>
    <h2>Executive Summary</h2>
    <p>{html.escape(str(app_brief.get('purpose', '')))}</p>
    <p>Verified task completions: {journey_analytics.get('completed_verified', 0)}/{journey_analytics.get('total_sessions', 0)} |
       Average path efficiency: {journey_analytics.get('avg_path_efficiency') if journey_analytics.get('avg_path_efficiency') is not None else 'Unavailable'} |
       Findings identified: {len(findings)}</p>
    <h2>Engine Coverage & Applicability Map</h2>
    <table><thead><tr><th>Engine</th><th>Status</th><th>Detail</th></tr></thead><tbody>{cov_html}</tbody></table>
    {tables}
    </body></html>"""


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


_ = json.dumps
