"""Compare the same pages and states in Chromium, Firefox and WebKit.

Only what a visitor would notice counts: a control that is missing, collapsed or far from where the other browsers put it, or an
error that some browsers raise and others do not. Small differences in fonts and spacing are normal and stay out of the report.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError

from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.browser.resources import BrowserCapacityError
from backend.app.detectors.states import LAYOUT, blocked_inputs, located, open_state, state_key

ENGINES = ("chromium", "firefox", "webkit")
MAX_STATES = 10
# Text widths differ by a few percent between engines. A shift has to be larger than that and large on the page.
MOVED, RESIZED = 0.08, 0.35

GEOMETRY_JS = """() => {
  const seen = {}, width = document.documentElement.clientWidth;
  const rows = [...document.querySelectorAll('h1,h2,h3,button,a[href],input:not([type=hidden]),select,textarea,summary,[role=button],[role=tab]')].slice(0, 300).map(el => {
    const box = el.getBoundingClientRect(), tag = el.localName, kind = el.getAttribute('role') || tag;
    const name = (el.getAttribute('aria-label') || el.innerText || el.getAttribute('placeholder') || el.getAttribute('name') || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
    const key = kind + '|' + name, order = seen[key] = (seen[key] || 0) + 1;
    return {key: key + '|' + order, name, kind, shown: box.width > 0 && box.height > 0 && getComputedStyle(el).visibility === 'visible',
      left: box.left / width, width: box.width / width, height: box.height};
  }).filter(row => row.name);
  return {rows, worker_refused: Boolean(window.__clWorkerRefused), scrolls_sideways: document.documentElement.scrollWidth > width + 2};
}"""


def names(engines: list[str]) -> str:
    return " and ".join({"webkit": "WebKit (Safari)"}.get(engine, engine.title()) for engine in engines)


def error_class(text: str) -> str:
    """Browsers word the same error differently. Keep its class and the identifiers that it names."""
    first = str(text).strip().splitlines()[0] if str(text).strip() else ""
    if unknown := re.search(r"(?<![\w$])([\w$]+) is not defined|[Cc]an't find variable: ([\w$]+)", first):
        return f"ReferenceError|{unknown[1] or unknown[2]}"
    kind = re.match(r"(?:Uncaught )?(?:\(in promise\) )?(\w*Error)\b", first)
    names = re.findall(r"(?<![\w$])[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+|(?<=['\"`])[^'\"`]{1,60}(?=['\"`])", first)
    leaf = names[0].split(".")[-1] if names else re.sub(r"\W+", " ", first)[:80]
    return f"{kind[1] if kind else 'Error'}|{leaf}"


def compare_errors(by_engine: dict[str, dict[str, str]]) -> list[tuple[list[str], str, str]]:
    """Errors that some engines raise and others do not. What Chromium shares with another engine is an ordinary functional error."""
    found = []
    for identity in dict.fromkeys(identity for errors in by_engine.values() for identity in errors):
        having = [engine for engine, errors in by_engine.items() if identity in errors]
        without = [engine for engine in by_engine if engine not in having]
        if not without or ("chromium" in having and len(having) > 1):
            continue
        kind, own = identity.split("|")[0] + "|", by_engine[having[0]]
        # An engine that raised another error of this class may have worded the same one differently. That proves nothing.
        if any(other.startswith(kind) and other not in own for engine in without for other in by_engine[engine]):
            continue
        found.append((having, identity, own[identity]))
    return found


def compare_geometry(by_engine: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Report an engine that stands apart from the others, and a control that Chromium alone shows."""
    differences: list[dict[str, Any]] = []
    tables = {engine: {row["key"]: row for row in data["rows"]} for engine, data in by_engine.items()}
    for key in dict.fromkeys(key for table in tables.values() for key in table):
        for engine, table in tables.items():
            peers = [other[key] for name, other in tables.items() if name != engine and key in other]
            if not peers or len(peers) < len(tables) - 1 or not all(peer["shown"] for peer in peers):
                continue
            # The other engines have to agree with each other before one can be the exception.
            if any(abs(peer["left"] - peers[0]["left"]) > MOVED or abs(peer["width"] - peers[0]["width"]) > MOVED for peer in peers[1:]):
                continue
            row, peer = table.get(key), peers[0]
            if row is None or not row["shown"]:
                problem = "missing"
            elif abs(row["left"] - peer["left"]) > MOVED:
                problem = "moved"
            elif abs(row["width"] - peer["width"]) > max(MOVED, RESIZED * peer["width"]) or row["height"] > 2 * peer["height"] + 24:
                problem = "resized"
            else:
                continue
            differences.append({"engine": engine, "problem": problem, "element": peer["name"], "role": peer["kind"], "observed": row, "elsewhere": peer})
    main, rest = tables.get("chromium", {}), {name: table for name, table in tables.items() if name != "chromium"}
    if len(rest) > 1:
        for key, row in main.items():
            shown = [key in table and table[key]["shown"] for table in rest.values()]
            # A control of the same kind that Chromium does not know may be this one under another name.
            renamed = any(other["kind"] == row["kind"] and name not in main for table in rest.values() for name, other in table.items())
            if row["shown"] and not any(shown) and not renamed:
                differences.append({"engine": next(iter(rest)), "engines": list(rest), "problem": "missing", "element": row["name"], "role": row["kind"],
                                    "observed": None, "elsewhere": row})
    # With two engines nobody can say which one is right, so each pair is reported once.
    if len(tables) == 2:
        differences = [row for row in differences if row["engine"] != "chromium"]
    return differences


async def run_cross_browser_engine(
    *, run_id: str, entry_url: str, discovered_states: list[dict[str, Any]],
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Visit each state in each available engine, then compare like with like."""
    pool, host = get_browser_pool(), urlsplit(entry_url).netloc.lower()
    states = list({state_key(state): state for state in discovered_states}.values())[:MAX_STATES]
    results: dict[str, dict[str, Any]] = {}
    unavailable: list[str] = []

    async def visit(engine: str) -> None:
        data: dict[str, Any] = {"states": {}, "failed_routes": [], "limited_routes": []}
        spec = BrowserSessionSpec(run_id=run_id, session_id=f"det_xbr_{engine}_{run_id[:6]}", engine=engine, allowed_primary_hosts={host}, record_har=False, record_video=False)
        try:
            async with pool.open_session(spec) as session:
                for state in states:
                    errors, resources = len(session.page_errors), session.resources.position
                    try:
                        if await open_state(session, state, limit_ms=15_000):
                            data["failed_routes"].append(state["url"])
                            continue
                        blocked = blocked_inputs(session, resources)
                        if any(kind in LAYOUT for kind in blocked):
                            data["limited_routes"].append(state["url"])
                            continue
                        geometry = await session.page.evaluate(GEOMETRY_JS)
                        if geometry["worker_refused"]:
                            data["limited_routes"].append(state["url"])
                            continue
                        data["states"][state_key(state)] = {
                            **geometry, "shot": await session.page.screenshot(type="png"),
                            "errors": {error_class(text): text for text in session.page_errors[errors:]}}
                    except BrowserError:
                        data["failed_routes"].append(state["url"])
        except (BrowserError, BrowserCapacityError):
            unavailable.append(engine)
            return
        if not data["states"]:
            unavailable.append(engine)
        results[engine] = data

    async with pool.heavy_task_slot():
        await asyncio.gather(*(visit(engine) for engine in ENGINES))

    findings: list[CandidateFinding] = []
    compared = 0

    def report(engine: str, state: dict[str, Any], title: str, summary: str, detail: dict[str, Any], shot: bytes | None) -> None:
        findings.append(CandidateFinding(
            category="cross_browser", engine="cross_browser", title=title, summary=summary, provenance="measured", severity_hint="medium", confidence=0.8,
            url=state["url"], step_index=None, persona_id=f"detector:cross_browser:{engine}", persona_name=f"Cross-Browser ({engine.title()})",
            device_name="desktop_1440", modality="pointer", screenshot_png=shot, evidence_detail={"engine": engine, **detail, **located(state)}))

    for state in states:
        key = state_key(state)
        seen = {engine: data["states"][key] for engine, data in results.items() if key in data["states"]}
        if len(seen) < 2:
            continue
        compared += 1
        for having, identity, text in compare_errors({engine: data["errors"] for engine, data in seen.items()}):
            peers, where = [name for name in seen if name not in having], names(having)
            report(having[0], state, f"Only {where} {'raises' if len(having) == 1 else 'raise'} an error", f"{where} raised \"{text[:200]}\". {names(peers)} did not.",
                   {"root_cause": "engine_specific_error", "error": text[:300], "error_class": identity, "engines": having, "compared_engines": peers}, seen[having[0]]["shot"])
        for row in compare_geometry(seen)[:5]:
            how = {"missing": "is not shown", "moved": "is in a different place", "resized": "has a very different size"}[row["problem"]]
            odd = row.get("engines", [row["engine"]])
            peers = [name for name in seen if name not in odd]
            report(row["engine"], state, f"\"{row['element']}\" {how} in {names(odd)}", f"The {row['role']} \"{row['element']}\" {how} in {names(odd)} compared with {names(peers)}.",
                   {"root_cause": "engine_specific_layout", **{name: row[name] for name in ("problem", "element", "role", "observed", "elsewhere")},
                    "engines": odd, "compared_engines": peers}, seen[row["engine"]]["shot"])
    return findings, {
        "engines": list(ENGINES), "verified_engines": [name for name in ENGINES if name in results and results[name]["states"]],
        "unavailable_engines": sorted(unavailable), "states_compared": compared,
        "results": {name: {"states": len(data["states"]), "failed_routes": data["failed_routes"], "limited_routes": data["limited_routes"],
                           "errors": sum(len(state["errors"]) for state in data["states"].values())} for name, data in results.items()},
    }
