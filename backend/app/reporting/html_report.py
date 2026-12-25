"""The report that a customer reads or prints. It leads with confirmed defects and says plainly what was not checked."""

from __future__ import annotations

import base64
from html import escape
from typing import Any

SECTIONS = (
    ("confirmed_defect", "Confirmed defects", "A second, independent check saw each of these in a fresh browser."),
    ("reproduced_candidate", "Repeated, needs your review", "The same check found these twice, but no independent check has confirmed them."),
    ("unconfirmed_candidate", "Possible problems", "One observation each. Look at the evidence before you spend time on a fix."),
    ("qualitative_observation", "What the simulated visitors ran into", "These describe simulated behavior. They do not measure real customers."),
    ("measurement", "Measurements", "Lab readings from our browser. Your visitors' devices and networks differ."),
    ("advisory", "Good practice", "Worth doing. None of these is a defect on its own."),
    ("testing_limitation", "What we could not judge", "Our own access limits got in the way, so these say nothing about your site."),
)

STYLE = """
body{font:15px/1.55 'Atkinson Hyperlegible Next',system-ui,-apple-system,'Segoe UI',sans-serif;color:#0e1f18;max-width:860px;margin:40px auto;padding:0 24px}
h1{font-size:28px;line-height:1.2;margin:0 0 6px}h2{font-size:20px;margin:40px 0 4px}h3{font-size:16px;margin:0 0 6px}h4{font-size:13px;margin:14px 0 2px;color:#4c6056}
p{margin:0 0 10px}small,.note{color:#4c6056}.note{margin-bottom:14px}ol{margin:0;padding-left:20px}
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:20px 0;padding:0}
.facts div{border:1px solid #ccd8d1;border-radius:6px;padding:10px 12px}.facts dt{font-size:12px;color:#4c6056}.facts dd{margin:0;font-size:20px;font-weight:600}
article{border:1px solid #ccd8d1;border-radius:6px;padding:16px 18px;margin:0 0 14px;break-inside:avoid}
article img{max-width:100%;border:1px solid #ccd8d1;margin-top:10px}code{font:12.5px/1.5 ui-monospace,Consolas,monospace;overflow-wrap:anywhere;background:#eff4f1;padding:1px 4px;border-radius:3px}
table{width:100%;border-collapse:collapse;font-size:13.5px}th,td{border-bottom:1px solid #ccd8d1;padding:7px 8px;text-align:left;vertical-align:top}
.tag{font-size:12px;font-weight:600;padding:1px 7px;border-radius:3px;background:#e3ebe6;margin-right:6px}
.critical,.high{background:#f7e4df;color:#8f260a}.medium{background:#f3ecdc;color:#6b4600}
"""


def _reason(finding: dict[str, Any]) -> str:
    parts = finding.get("severity_breakdown") or {}
    impact = {"blocks the task": "it can stop someone from finishing a task", "degrades the task": "it makes a task harder",
              "cosmetic or minor": "it rarely gets in anyone's way"}.get(
        str(parts.get("impact")), None)
    affected = finding.get("affected") or {}
    said = [impact] if impact else []
    if parts.get("on_assigned_journey"):
        said.append("it sits on a main journey")
    if (affected.get("route_count") or 0) > 1:
        said.append(f"it appears on {affected['route_count']} pages")
    return f"Rated {finding['severity']} because {', '.join(said[:-1]) + ' and ' + said[-1] if len(said) > 1 else said[0]}." if said else ""


def _places(affected: dict[str, Any]) -> str:
    rows = affected.get("occurrences") or []
    if len(rows) < 2:
        return ""
    items = "".join(f"<li><code>{escape(str(row.get('url')))}</code>{' at ' + escape(str(row['viewport'])) if row.get('viewport') else ''}"
                    f"{' after ' + escape(str(row['state'])) if row.get('state') else ''}</li>" for row in rows[:12])
    more = (affected.get("occurrence_count") or len(rows)) - min(len(rows), 12)
    return f"<h4>Where it appears</h4><ol>{items}</ol>{f'<small>and {more} more</small>' if more > 0 else ''}"


def _card(finding: dict[str, Any], pictures: dict[str, bytes]) -> str:
    fix, affected = finding.get("recommendation") or {}, finding.get("affected") or {}
    severity = str(finding.get("severity") or "unrated")
    steps = "".join(f"<li>{escape(str(step))}</li>" for step in (finding.get("reproduction") or {}).get("steps") or [] if isinstance(step, str))
    picture = next((pictures[ref["sha256"]] for ref in finding.get("evidence_refs") or [] if ref.get("sha256") in pictures), None)
    image = f'<img alt="The affected element, outlined in red" src="data:image/png;base64,{base64.b64encode(picture).decode()}">' if picture else ""
    parts = [f'<article><p><span class="tag {escape(severity)}">{escape(severity)}</span><small>{escape(str(finding["category"]).replace("_", " "))}</small></p>',
             f"<h3>{escape(finding['title'])}</h3><p>{escape(finding['summary'])}</p>", image]
    if fix.get("summary"):
        parts.append(f"<h4>How to fix it</h4><p>{escape(str(fix['summary']))}</p>")
    if fix.get("acceptance"):
        parts.append(f"<h4>Fixed when</h4><p>{escape(str(fix['acceptance']))}</p>")
    if steps:
        parts.append(f"<h4>See it yourself</h4><ol>{steps}</ol>")
    parts.append(_places(affected))
    if reason := _reason(finding):
        parts.append(f"<p><small>{escape(reason)}</small></p>")
    if fix.get("reference") and str(fix["reference"]).startswith("https://"):
        parts.append(f'<p><small>Reference: <a href="{escape(str(fix["reference"]))}">{escape(str(fix["reference"]))}</a></small></p>')
    return "".join(parts) + "</article>"


def _row(finding: dict[str, Any]) -> str:
    affected, fix = finding.get("affected") or {}, finding.get("recommendation") or {}
    limit = (finding.get("metrics") or {}).get("verification_limit")
    return (f"<tr><td><strong>{escape(finding['title'])}</strong><br>{escape(finding['summary'])}{f'<br><small>{escape(str(limit))}</small>' if limit else ''}</td>"
            f"<td><code>{escape(str(affected.get('url') or ''))}</code>{'<br><code>' + escape(str(affected['selector'])) + '</code>' if affected.get('selector') else ''}</td>"
            f"<td>{escape(str(fix.get('summary') or ''))}</td></tr>")


def report_limits(run: dict[str, Any]) -> list[str]:
    summary = run.get("summary") or {}
    stats, cohort, rows = summary.get("finding_verification") or {}, summary.get("cohort") or {}, []
    if missed := stats.get("verdict_budget_exhausted"):
        rows.append(f"{missed} possible defects were not independently checked, because this run reached its limit for checks.")
    if missing := (summary.get("cross_browser_meta") or {}).get("unavailable_engines"):
        rows.append(f"These browsers were not available: {', '.join(map(str, missing))}.")
    if name := summary.get("signed_in_as"):
        rows.append(f"Every visitor saw the site signed in as “{name}”. Lighthouse and load tests cannot sign in, so Lighthouse did not run.")
    if untested := cohort.get("untested_seats"):
        rows.append(f"{untested} of {cohort['seats']} simulated visitors did not run to a result. You are not charged for them.")
    if (summary.get("engine_execution") or {}).get("payments", {}).get("status") == "partial":
        rows.append("No purchase was attempted. Only the prices were compared.")
    return rows


def standalone_report(*, run_meta: dict[str, Any], app_brief: dict[str, Any], coverage_map: list[dict[str, Any]], findings: list[dict[str, Any]],
                      journey_analytics: dict[str, Any], disposition, pictures: dict[str, bytes] | None = None,
                      problem: str | None = None) -> str:
    groups: dict[str, list[dict[str, Any]]] = {key: [] for key, _, _ in SECTIONS}
    for finding in findings:
        groups[disposition(finding)].append(finding)
    order = ["critical", "high", "medium", "low", "info"]
    for rows in groups.values():
        rows.sort(key=lambda row: order.index(row["severity"]) if row["severity"] in order else len(order))
    body = []
    for key, title, note in SECTIONS:
        rows = groups[key]
        if not rows and key != "confirmed_defect":
            continue
        body.append(f'<h2>{title} ({len(rows)})</h2><p class="note">{note}</p>')
        if not rows:
            body.append("<p>This run confirmed no defects. Read the limits below before you take that as a clean result.</p>")
        elif key == "confirmed_defect":
            body.extend(_card(row, pictures or {}) for row in rows)
        else:
            body.append("<table><thead><tr><th>What we saw</th><th>Where</th><th>Suggestion</th></tr></thead><tbody>" + "".join(map(_row, rows)) + "</tbody></table>")
    execution = (run_meta.get("summary") or {}).get("engine_execution") or {}
    engines = "".join(f"<tr><td>{escape(str(row['engine']).replace('_', ' '))}</td><td>{escape(str(row['status']))}</td><td>{escape(str(row['reason']))}</td></tr>"
                      for row in ({**item, **execution.get(item["engine"], {})} for item in coverage_map))
    limits = report_limits(run_meta)
    total = journey_analytics.get("total_sessions", 0)
    name = escape(str(app_brief.get("application_name") or "Website"))
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{name}: CrowdLens report</title><style>{STYLE}</style></head><body>
<h1>{name}</h1><p class="note">{escape(str(app_brief.get("purpose") or ""))}</p>
{f"<p><strong>This report is not a clean result.</strong> {escape(problem)}</p>" if problem else ""}
<dl class="facts"><div><dt>Confirmed defects</dt><dd>{len(groups["confirmed_defect"])}</dd></div>
<div><dt>Need your review</dt><dd>{len(groups["reproduced_candidate"]) + len(groups["unconfirmed_candidate"])}</dd></div>
<div><dt>Journeys completed</dt><dd>{journey_analytics.get("completed_verified", 0)} of {total}</dd></div></dl>
{"".join(body)}
<h2>What was tested</h2><table><thead><tr><th>Check</th><th>Result</th><th>Detail</th></tr></thead><tbody>{engines}</tbody></table>
{"<h4>Limits of this run</h4><ol>" + "".join(f"<li>{escape(row)}</li>" for row in limits) + "</ol>" if limits else ""}
<p class="note"><small>Run {escape(str(run_meta.get("id")))}. Automated checks find some problems, not all of them, and this report is not an accessibility or security certification.</small></p>
</body></html>"""
