"""Turn each confirmed defect into a Playwright test that fails while the defect exists and passes once it is fixed."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

from backend.app.evidence.verifier import VIEWPORTS, claim_kind

_PREAMBLE = """// Generated from confirmed findings. Each test fails while its defect exists and passes once it is fixed.
// Run it with: npm install --save-dev @playwright/test axe-core && npx playwright test
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test, expect, type Page } from '@playwright/test';

async function axeViolations(page: Page, rule: string, selector: string | null) {
  await page.evaluate(readFileSync(createRequire(__filename).resolve('axe-core/axe.min.js'), 'utf8'));
  return page.evaluate(async ([id, scope]) => {
    const result = await (window as any).axe.run(scope && document.querySelector(scope) ? scope : document, { runOnly: [id] });
    return result.violations.map((row: any) => row.nodes.map((node: any) => node.html));
  }, [rule, selector] as const);
}
"""


def _js(value: Any) -> str:
    # A page controls these strings. JSON quoting keeps them inside a literal, and the line separators end a line in older parsers.
    return json.dumps(value).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _reach(detail: dict[str, Any]) -> list[str]:
    lines = [f"await page.getByRole({_js(step['role'])} as any, {{ name: {_js(step['name'])}, exact: true }}).first().click();"
             for step in (detail.get("recipe") or {}).get("steps", [])]
    if detail.get("disclosure"):
        lines.append(f"await page.locator({_js(detail['disclosure'])}).click();")
    return lines


def _checks(kind: str, detail: dict[str, Any]) -> tuple[list[str], list[str]] | None:
    """The lines before the page opens, and the lines that assert the defect is gone."""
    target = f"page.locator({_js(detail.get('selector'))})"
    if kind == "accessible_name":
        return [], [f"await expect({target}).toHaveAccessibleName(/\\S/);"]
    if kind == "symbol_only_name":
        return [], [f"await expect({target}).toHaveAccessibleName(/[\\p{{L}}\\p{{N}}]/u);"]
    if kind == "placeholder_only_label":
        return [], [f"expect(await {target}.evaluate((el: any) => el.labels.length > 0 || el.hasAttribute('aria-label') || el.hasAttribute('aria-labelledby'))).toBe(true);"]
    if kind in {"contrast", "target_size", "document_title", "page_language", "zoom_disabled"}:
        scope = _js(detail.get("selector")) if kind in {"contrast", "target_size"} else "null"
        return [], [f"expect(await axeViolations(page, {_js(detail['rule_id'])}, {scope})).toEqual([]);"]
    if kind == "horizontal_overflow":
        box = f"document.querySelector({_js(detail['container'])})!" if detail.get("container") else "document.documentElement"
        return [], [f"expect(await page.evaluate(() => {box}.scrollWidth - {box}.clientWidth)).toBeLessThanOrEqual(1);"]
    if kind == "control_occluded":
        return [], [f"const target = {target};", "await target.scrollIntoViewIfNeeded();",
                    "expect(await target.evaluate(el => {", "  const box = el.getBoundingClientRect();",
                    "  const hits = [[.5, .5], [.15, .5], [.85, .5]].map(([x, y]) => document.elementFromPoint(box.left + box.width * x, box.top + box.height * y));",
                    "  return hits.every(hit => hit !== null && (el.contains(hit) || hit.contains(el)));", "})).toBe(true);"]
    if kind == "failed_request":
        path = urlsplit(str(detail.get("url") or detail.get("image_src") or "")).path
        return (["const failed: string[] = [];",
                 f"page.on('response', row => {{ if (new URL(row.url()).pathname === {_js(path)} && row.status() >= 400) failed.push(`${{row.status()}} ${{row.url()}}`); }});"],
                ["await page.waitForLoadState('networkidle');", "expect(failed).toEqual([]);"])
    if kind == "uncaught_exception":
        return ["const errors: string[] = [];", "page.on('pageerror', error => errors.push(error.message));"], [
            "await page.waitForTimeout(500);", "expect(errors).toEqual([]);"]
    if kind == "missing_fragment_target":
        name = json.dumps(str(detail.get("target")))
        return [], [f"await expect(page.locator({_js(f'[id={name}], a[name={name}]')})).not.toHaveCount(0);"]
    if kind == "unresponsive_control":
        return ([], [f"const target = {target};", "const before = [page.url(), await page.locator('html').innerHTML()];", "let requests = 0;",
                     "page.on('request', () => { requests += 1; });", "await target.click();", "await page.waitForTimeout(800);",
                     "const after = [page.url(), await page.locator('html').innerHTML()];",
                     "expect(requests > 0 || before[0] !== after[0] || before[1] !== after[1]).toBe(true);"])
    if kind == "stuck_busy":
        return [], [f"await expect({target}).toBeHidden({{ timeout: 10_000 }});"]
    if kind == "keyboard_focus_trap":
        return [], [f"await {target}.focus();", "const reached = new Set<string>();", "for (let press = 0; press < 8; press += 1) {",
                    "  await page.keyboard.press('Tab');", "  reached.add(await page.evaluate(() => {",
                    "    const el = document.activeElement!; return el === document.body ? 'left the page' : `${[...document.querySelectorAll('*')].indexOf(el)}`; }));",
                    "}", "expect(reached.size).toBeGreaterThan(3);"]
    if kind == "keyboard_focus_dropped":
        return [], [f"await {target}.focus();", "await page.waitForTimeout(250);", f"await expect({target}).toBeFocused();"]
    if kind == "price_conflict":
        rows = [[row["url"], f"{row['amount']:g}"] for row in detail.get("prices") or []]
        wanted = [f"const pages = {_js(rows)};", "const stated = [];", "for (const [url, amount] of pages) {", "  await page.goto(url);",
                  "  stated.push((await page.locator('body').innerText()).includes(amount) ? amount : 'changed');", "}"]
        return [], [*wanted, "expect(new Set(stated.filter(value => value !== 'changed')).size).toBeLessThanOrEqual(1);"]
    if kind == "cookie_flags":
        # Chromium reports an absent SameSite as Lax, so a browser test for that flag alone could never fail.
        flags = [text for name, text in (("Secure", "secure: true"), ("HttpOnly", "httpOnly: true")) if name in (detail.get("missing") or [])]
        if not flags:
            return None
        return [], [f"const cookie = (await page.context().cookies()).find(row => row.name === {_js(detail.get('cookie_name'))});",
                    f"if (cookie) expect(cookie).toMatchObject({{ {', '.join(flags)} }});"]
    if kind == "secret_in_address":
        return [], [f"await expect(page.locator({_js('a[href*=' + json.dumps(str(detail.get('param')) + '=') + ']')})).toHaveCount(0);"]
    if kind == "public_source_map":
        return [], [f"expect((await page.request.get({_js(detail.get('map_url'))})).ok()).toBe(false);"]
    return None


def defect_test(number: int, finding: dict[str, Any]) -> str | None:
    detail = finding.get("metrics") or {}
    url = (finding.get("affected") or {}).get("url")
    kind = claim_kind(finding.get("category") or "", detail)
    checks = _checks(kind, detail) if kind and url else None
    if checks is None:
        return None
    before, after = checks
    width, height, _ = VIEWPORTS.get(str(detail.get("viewport")), VIEWPORTS["desktop_1440"])
    lines = [f"await page.setViewportSize({{ width: {width}, height: {height} }});", *before, f"await page.goto({_js(url)});", *_reach(detail), *after]
    return f"test({_js(f'{number}: {finding.get("title") or kind}')}, async ({{ page }}) => {{\n  " + "\n  ".join(lines) + "\n});"


def regression_spec(findings: list[dict[str, Any]]) -> str:
    """Findings that no fixed assertion can express are named in a comment, so that nobody mistakes silence for a pass."""
    tests, left_out = [], []
    for number, finding in enumerate(findings, start=1):
        text = defect_test(number, finding)
        if text:
            tests.append(text)
        else:
            left_out.append("// No test for: " + " ".join(str(finding.get("title") or "untitled").split())[:160].replace("*/", ""))
    if not tests:
        left_out.append("// This run confirmed no defect that a browser test can check.")
    return "\n".join([_PREAMBLE, *tests, *left_out]) + "\n"
