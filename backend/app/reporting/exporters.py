"""Exporters: Playwright .spec.ts, k6 .js, SARIF 2.1.0, JUnit XML, JSON, CSV, HTML & PDF reports."""

from __future__ import annotations

import csv
import html
import io
import json
import xml.etree.ElementTree as ET
from typing import Any

from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool


def generate_playwright_spec(entry_url: str, findings: list[dict[str, Any]]) -> str:
    """Emit standalone, human-readable Playwright TypeScript reproduction tests for verified findings."""
    test_blocks: list[str] = []
    for idx, f in enumerate(findings):
        repro = f.get("reproduction") or {}
        actions = repro.get("recorded_actions") or []
        target_url = (f.get("affected") or {}).get("url") or entry_url
        safe_title = str(f.get("title", f"Finding {idx + 1}")).replace("'", "\\'")
        lines = [
            f"test('{idx + 1}: {safe_title}', async ({{ page }}) => {{",
            "  const pageErrors: string[] = [];",
            "  page.on('pageerror', (err) => pageErrors.push(err.message));",
            f"  await page.goto('{target_url}');",
        ]
        for act in actions:
            atype = act.get("action_type")
            bun = act.get("locator_bundle") or {}
            css = str(bun.get("css") or "").replace("'", "\\'")
            if atype == "click" and css:
                lines.append(f"  await page.locator('{css}').first().click();")
            elif atype == "type" and css:
                val = str(act.get("input_value") or "").replace("'", "\\'")
                lines.append(f"  await page.locator('{css}').first().fill('{val}');")
            elif atype == "press_key":
                key = str(act.get("input_value") or "Tab").replace("'", "\\'")
                lines.append(f"  await page.keyboard.press('{key}');")
        lines.append("  expect(pageErrors, 'Expected zero uncaught page errors').toEqual([]);")
        lines.append("});")
        test_blocks.append("\n".join(lines))

    if not test_blocks:
        test_blocks.append(
            f"test('baseline entry loads cleanly', async ({{ page }}) => {{\n  const res = await page.goto('{entry_url}');\n  expect(res?.status()).toBeLessThan(400);\n}});"
        )

    return "import { test, expect } from '@playwright/test';\n\n" + "\n\n".join(test_blocks) + "\n"


def generate_sarif_report(run_id: str, entry_url: str, findings: list[dict[str, Any]]) -> dict[str, Any]:
    """Emit SARIF 2.1.0 compatible with GitHub Code Scanning / CI tools."""
    sev_to_level = {"critical": "error", "high": "error", "medium": "warning", "low": "note", "info": "note"}
    rules: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    seen_rules: set[str] = set()

    for f in findings:
        rule_id = f"{f['engine']}:{f['cluster_signature'][:8]}"
        if rule_id not in seen_rules:
            seen_rules.add(rule_id)
            rules.append(
                {
                    "id": rule_id,
                    "name": f["title"][:120],
                    "shortDescription": {"text": f["title"]},
                    "fullDescription": {"text": f["summary"]},
                    "properties": {"category": f["category"], "provenance": f["provenance"]},
                }
            )
        results.append(
            {
                "ruleId": rule_id,
                "level": sev_to_level.get(f["severity"], "warning"),
                "message": {"text": f"[{f['provenance'].upper()} | conf={f['confidence']}] {f['summary']}"},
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
    suite = ET.Element("testsuite", name=f"CrowdLens Run {run_id}", tests=str(max(1, len(findings))), failures=str(len(findings)))
    if not findings:
        ET.SubElement(suite, "testcase", classname="crowdlens.audit", name="no_defects_found")
    for f in findings:
        tc = ET.SubElement(suite, "testcase", classname=f"crowdlens.{f['engine']}", name=f["title"][:120])
        fail = ET.SubElement(tc, "failure", message=f["summary"][:240], type=f["severity"])
        fail.text = f"Provenance: {f['provenance']} | Confidence: {f['confidence']} | URL: {(f.get('affected') or {}).get('url', '')}"
    return ET.tostring(suite, encoding="unicode")


def generate_csv_export(findings: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "severity", "provenance", "confidence", "category", "engine", "title", "url", "regression_state", "summary"])
    for f in findings:
        writer.writerow(
            [
                f.get("id", ""),
                f["severity"],
                f["provenance"],
                f["confidence"],
                f["category"],
                f["engine"],
                f["title"],
                (f.get("affected") or {}).get("url", ""),
                f.get("regression_state", "new"),
                f["summary"],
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
    rows_html = []
    for f in findings:
        rows_html.append(
            f"""<tr>
              <td><span class="badge sev-{html.escape(f['severity'])}">{html.escape(f['severity'].upper())}</span></td>
              <td><span class="badge prov">{html.escape(f['provenance'])}</span></td>
              <td>{html.escape(f['category'])}</td>
              <td><strong>{html.escape(f['title'])}</strong><br><small>{html.escape(f['summary'])}</small></td>
              <td><code>{html.escape((f.get('affected') or {}).get('url', ''))}</code></td>
            </tr>"""
        )

    cov_html = "".join(
        f"<tr><td>{html.escape(c['engine'])}</td><td>{html.escape(c['status'])}</td><td>{html.escape(c['reason'])}</td></tr>"
        for c in coverage_map
    )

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
      <strong>Evidence Provenance Notice:</strong> Measured, Reproduced, and Observed findings come from deterministic instrumentation and browser replays.
      Synthetic Behavioral findings reflect AI persona interactions under enforced mechanical constraints and are NOT equivalent to real human user conversion data.
    </div>
    <h2>Executive Summary</h2>
    <p>{html.escape(str(app_brief.get('purpose', '')))}</p>
    <p>Verified task completions: {journey_analytics.get('completed_verified', 0)}/{journey_analytics.get('total_sessions', 0)} |
       Average path efficiency: {journey_analytics.get('avg_path_efficiency', 1.0)} |
       Findings identified: {len(findings)}</p>
    <h2>Engine Coverage & Applicability Map</h2>
    <table><thead><tr><th>Engine</th><th>Status</th><th>Detail</th></tr></thead><tbody>{cov_html}</tbody></table>
    <h2>Findings ({len(findings)})</h2>
    <table><thead><tr><th>Severity</th><th>Provenance</th><th>Category</th><th>Finding</th><th>URL</th></tr></thead><tbody>{''.join(rows_html) or '<tr><td colspan="5">No findings detected.</td></tr>'}</tbody></table>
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
