"""The independent checks for keyboards, prices, cookies, source maps and secrets, and the tests that a customer exports."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from backend.app.browser.capabilities import authorized_reads
from backend.app.browser.pool import get_browser_pool
from backend.app.detectors.payments import compare_prices
from backend.app.detectors.states import open_state
from backend.app.evidence.pipeline import _has_grounded_evidence
from backend.app.evidence.store import EvidenceStore
from backend.app.evidence.verifier import Claim, Verifier
from backend.app.reporting.exporters import generate_standalone_html_report
from backend.app.reporting.regression_spec import regression_spec
from backend.app.security.policy_gate import PolicyContext
from backend.tests.test_read_guard import ORIGIN, site, whole_site  # noqa: F401
from backend.tests.test_specialists import assembled
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
NAV = "".join(f"<a href=/x{n}>Link {n}</a> " for n in range(5))
HOLD = "onkeydown=\"if(event.key==='Tab'){event.preventDefault();this.querySelector('button').focus()}\""


def page(body, head=""):
    return f"<!doctype html><html lang=en><head><meta charset=utf-8><title>Yarn</title>{head}</head><body><main><h1>Yarn</h1>{body}</main></body></html>"


def claims(url, *rows):
    return [Claim(f"d{index}", url, kind, "engine", {"root_cause": kind, **detail}) for index, (kind, detail) in enumerate(rows)]


@pytest.mark.asyncio
async def test_each_new_oracle_confirms_the_defect_and_contradicts_the_fixed_page(site):  # noqa: F811
    site.pages.update({
        "/bad": page(f"{NAV}<div {HOLD}><button id=hold>One</button><button>Two</button></div><input id=lost aria-label=Lost onfocus=this.blur()>"
                     "<a href='/q?token=9f8a7b6c5d4e3f2a1b0c'>Share</a>"),
        "/good": page(f"{NAV}<div><button id=hold>One</button><button>Two</button></div><input id=lost aria-label=Lost><a href=/q>Share</a>"),
        "/modal": page(f"{NAV}<div role=dialog aria-modal=true {HOLD}><button id=hold>One</button><button>Close</button></div>"),
        "/one": page("<h2>Skein</h2><p>€1.299 per year</p>"), "/two": page("<h2>Skein</h2><p>€1,399.00 per year</p>"),
        "/a.map": json.dumps({"version": 3, "sources": ["src/a.ts"], "mappings": "AAAA"}), "/b.map": "<h1>Not here</h1>",
    })
    prices = [{"url": ORIGIN + "/one", "amount": 1299.0}, {"url": ORIGIN + "/two", "amount": 1399.0}]
    rows = [("keyboard_focus_trap", {"selector": "#hold"}), ("keyboard_focus_dropped", {"selector": "#lost"}), ("secret_in_address", {"param": "token"})]
    try:
        verify = Verifier("oracle", {"127.0.0.1:8765"}, open_state)
        bad = await verify.review(claims(ORIGIN + "/bad", *rows, ("public_source_map", {"map_url": ORIGIN + "/a.map"}),
                                         ("price_conflict", {"plan": "Skein", "prices": prices})))
        good = await Verifier("oracle", {"127.0.0.1:8765"}, open_state).review(claims(
            ORIGIN + "/good", *rows, ("public_source_map", {"map_url": ORIGIN + "/b.map"}),
            ("price_conflict", {"plan": "Skein", "prices": [prices[0], {**prices[1], "amount": 1300.0}]})))
        modal = await Verifier("oracle", {"127.0.0.1:8765"}, open_state).review(claims(ORIGIN + "/modal", rows[0]))
    finally:
        await get_browser_pool().shutdown()
    assert {row[0] for row in bad.values()} == {"independently_verified"}, bad
    assert [good[f"d{n}"][0] for n in range(5)] == ["contradicted"] * 4 + ["unconfirmed"], good
    # Holding focus inside a modal is correct behavior, so it is never confirmed as a defect.
    assert modal["d0"][0] == "unconfirmed"


def exported(path, title, **metrics):
    return {"title": title, "category": metrics.pop("category", "functional"), "affected": {"url": ORIGIN + path}, "metrics": metrics}


@pytest.mark.skipif(shutil.which("node") is None or not (ROOT / "apps/web/node_modules/@playwright/test").exists(), reason="needs the web packages")
def test_exported_tests_fail_on_the_defect_and_pass_once_it_is_fixed(site, tmp_path):  # noqa: F811
    broken = {
        "/": page(f"<button id=menu aria-expanded=false onclick=\"document.getElementById('box').hidden=false\">Menu</button><div id=box hidden><button id=icon></button></div>"
                  f"<button id=dead>Apply</button><button id=boom>Reset</button><p id=pale style='color:#bbb;background:#fff'>Pale words</p>{NAV}"
                  f"<div {HOLD}><button id=hold>One</button><button>Two</button></div><div style='width:900px'>Wide</div><a href='#gone'>Go</a>"
                  "<script>document.getElementById('boom').addEventListener('click',()=>{missing.call()});document.cookie='basket=1'</script>")}
    fixed = {"/": broken["/"].replace("<button id=icon>", "<button id=icon aria-label=Close>").replace("<button id=dead>", "<button id=dead onclick=\"this.textContent='Applied'\">")
             .replace("missing.call()", "").replace("document.cookie='basket=1'", "").replace("#bbb", "#333").replace(HOLD, "").replace("width:900px", "max-width:100%").replace("<div style='max", "<div id=gone style='max")}
    press = {"role": "button", "css": "#menu", "name": "Menu"}
    findings = [
        exported("/", "Icon button without a name", category="accessibility", rule_id="button-name", selector="#icon", recipe={"steps": [press]}),
        exported("/", "Apply does nothing", root_cause="unresponsive_control", selector="#dead"),
        exported("/", "Reset throws", root_cause="uncaught_exception", pageerror="missing is not defined", recipe={"steps": [{**press, "name": "Reset"}]}),
        exported("/", "Pale text", category="accessibility", rule_id="color-contrast", selector="#pale"),
        exported("/", "Focus trap", category="accessibility", root_cause="keyboard_focus_trap", selector="#hold"),
        exported("/", "Sideways scroll", category="responsive", root_cause="horizontal_overflow", viewport="mobile_390"),
        exported("/", "Open cookie", category="security_hygiene", root_cause="cookie_flags", cookie_name="basket", missing=["HttpOnly", "SameSite"]),
        exported("/", "Dead \"link\"'); process.exit(0); ('", root_cause="missing_fragment_target", target="gone"),
    ]
    for name in ("@playwright", "playwright", "playwright-core", "axe-core"):
        source = next(base / name for base in (ROOT / "apps/web/node_modules", ROOT / "packages/node-engines/node_modules") if (base / name).exists())
        (tmp_path / "node_modules").mkdir(exist_ok=True)
        (tmp_path / "node_modules" / name).symlink_to(source)
    (tmp_path / "defects.spec.ts").write_text(regression_spec(findings + [exported("/", "Slow page", category="performance", root_cause="layout_shift")]))
    chromium = os.environ.get("CROWDLENS_EXPORT_CHROMIUM") or "/opt/pw-browsers/chromium"
    launch = {"executablePath": chromium} if Path(chromium).exists() else {}
    (tmp_path / "playwright.config.ts").write_text(f"export default {{ testDir: '.', workers: 2, timeout: 20000, reporter: 'json', use: {{ launchOptions: {json.dumps(launch)} }} }};")

    def outcomes(pages):
        site.pages.update(pages)
        run = subprocess.run(["node", "node_modules/@playwright/test/cli.js", "test", "--trace", "off"], cwd=tmp_path, capture_output=True, text=True, timeout=100, check=False)
        report = json.loads(run.stdout)
        assert not report["errors"], report["errors"]
        return [spec["ok"] for spec in report["suites"][0]["specs"]]

    assert outcomes(broken) == [False] * len(findings)
    assert outcomes(fixed) == [True] * len(findings)
    assert "// No test for: Slow page" in (tmp_path / "defects.spec.ts").read_text()


@pytest.mark.asyncio
async def test_the_report_shows_the_element_the_fix_and_the_steps_for_a_confirmed_defect(site, tmp_path):  # noqa: F811
    site.pages["/"] = page("<button id=close style='width:40px;height:40px'><i></i></button><p>Words</p>")
    try:
        labels, _, _ = await assembled(["/"], tmp_path, pictures=True)
    finally:
        await get_browser_pool().shutdown()
    rows = [{"id": str(index), "title": finding.title, "summary": finding.summary, "category": finding.category, "engine": finding.engine,
             "metrics": finding.metrics, "affected": finding.affected, "recommendation": finding.recommendation, "reproduction": finding.reproduction, **label}
            for index, (finding, label, _) in enumerate(labels)]
    named = next(row for row in rows if row["metrics"].get("rule_id") == "button-name")
    crop = next(ref for ref in named["evidence_refs"] if ref["kind"] == "element_crop")
    picture = EvidenceStore(tmp_path).read_bytes(next(path for path in (str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*")) if crop["sha256"] in path))
    text = generate_standalone_html_report(
        run_meta={"id": "r", "agent_count": 1, "summary": {"cohort": {"seats": 20, "untested_seats": 3}}}, app_brief={"application_name": "<b>Yarn</b>"},
        coverage_map=[], findings=[*rows, {**named, "title": "Only a guess", "disposition": "unconfirmed_candidate", "severity": "medium"}],
        journey_analytics={"total_sessions": 20, "completed_verified": 2}, pictures={crop["sha256"]: picture})
    confirmed = text.split("Possible problems")[0]
    assert "<b>Yarn" not in text and "Only a guess" not in confirmed and "Confirmed defects (1)" in confirmed
    assert [part for part in ("data:image/png;base64,", "How to fix it", "Fixed when", "See it yourself", "Rated medium because") if part not in confirmed] == []
    assert "3 of 20 simulated visitors did not run" in text


@pytest.mark.asyncio
async def test_a_picture_hides_what_people_typed_or_published_and_exists_only_on_request(site, tmp_path):  # noqa: F811
    paint = "margin:0;font:20px sans-serif;width:320px;height:24px;background:#fff;color:#0000ff"
    site.pages["/"] = page(f"""<div style="position:absolute;left:20px;top:300px;width:330px">
        <button id=close style="width:40px;height:40px;background:#eee;border:0"><i></i></button>
        <p style="{paint}">Opening hours</p><p style="{paint}">mara.lindqvist@fjordpost.no</p>
        <p style="{paint}"><b>mara.lindqvist</b><b>@fjordpost.no</b></p><input value="Mara Lindqvist" style="{paint}">
        <iframe srcdoc="<body bgcolor=blue>" style="width:320px;height:24px;border:0"></iframe></div>""")
    try:
        plain, _, _ = await assembled(["/"], tmp_path / "off")
        labels, _, _ = await assembled(["/"], tmp_path / "on", pictures=True)
    finally:
        await get_browser_pool().shutdown()
    assert not [ref for finding, _, _ in plain for ref in finding.evidence_refs if ref["kind"] == "element_crop"]
    crop = next(ref for finding, _, _ in labels if finding.metrics.get("rule_id") == "button-name" for ref in finding.evidence_refs if ref["kind"] == "element_crop")
    with Image.open(next(path for path in (tmp_path / "on").rglob("*") if crop["sha256"] in path.name)) as picture:
        pixels = picture.convert("RGB")
        blue = [y for y in range(pixels.height) if any(pixels.getpixel((x, y))[2] > 150 and pixels.getpixel((x, y))[0] < 90 and pixels.getpixel((x, y))[1] < 90 for x in range(pixels.width))]
    # Only the harmless line keeps its blue letters.
    assert blue and max(blue) - min(blue) < 30, blue


def test_every_cause_that_a_detector_can_report_has_its_own_advice():
    from backend.app.evidence.guidance import recommendation

    causes = set()
    for path in (ROOT / "backend/app").rglob("*.py"):
        causes |= set(re.findall(r"""root_cause["']?\s*[:=]\s*["']([a-z_]+[a-z])["']""", path.read_text()))
    assert len(causes) >= 15
    general = {category: recommendation(category, {"root_cause": "nothing_known"}, [])["summary"]
               for category in ("functional", "accessibility", "responsive", "performance", "payments", "load", "cross_browser")}
    assert sorted(cause for cause in causes for category, text in general.items() if recommendation(category, {"root_cause": cause}, [])["summary"] == text) == []


def test_simulated_friction_survives_only_with_a_place_a_count_and_people():
    row = SimpleNamespace(browser_evidence=None, provenance="synthetic_behavioral", evidence_detail={"times": 3, "personas": ["A", "B"], "element": "Next"})
    assert _has_grounded_evidence(row)
    for missing in ("times", "personas", "element"):
        assert not _has_grounded_evidence(SimpleNamespace(**{**vars(row), "evidence_detail": {k: v for k, v in row.evidence_detail.items() if k != missing}}))


@pytest.mark.asyncio
async def test_symbol_names_and_placeholder_labels_are_found_and_words_are_not(site, tmp_path):  # noqa: F811
    size = "style='width:40px;height:40px'"
    site.pages["/"] = page(f"<button id=gear {size}>⚙</button><button id=add {size}>+</button><button id=named aria-label=Close {size}>×</button>"
                           f"<button id=words {size}>OK</button><input id=bare placeholder='Full name' style='height:30px'>"
                           "<label>Email <input placeholder=you@example.com style='height:30px'></label><input aria-label=City placeholder=Oslo style='height:30px'>")
    try:
        labels, _, _ = await assembled(["/"], tmp_path)
    finally:
        await get_browser_pool().shutdown()
    seen = {(finding.metrics.get("root_cause"), finding.metrics.get("selector")): label["disposition"] for finding, label, _ in labels if finding.metrics.get("root_cause")}
    assert {key: value for key, value in seen.items() if key[0] in {"symbol_only_name", "placeholder_only_label"}} == {
        ("symbol_only_name", "#gear"): "confirmed_defect", ("placeholder_only_label", "#bare"): "confirmed_defect"}


@pytest.mark.asyncio
async def test_a_link_that_promises_another_price_than_its_page_asks_is_a_conflict(site):  # noqa: F811
    total = "<h1>Pay</h1><p>Total due today: {0}</p><button>Pay {0}</button>"
    site.pages.update({
        "/": page("<a href=/bad>Join for $49/mo</a> <a href=/good>Basic $19/mo</a> <a href=/taxed>Plus $29</a> <a href=/year>Team $10/mo</a> <a href=/from>From $5</a>"),
        "/bad": page(total.format("$59")), "/good": page(total.format("$19.00")), "/taxed": page("<p>Item $29</p><p>Tax $4</p><p>Total due: $33</p>"),
        "/year": page("<p>Total due today: $120 per year</p>"), "/from": page(total.format("$8"))})
    try:
        found, meta = await compare_prices(run_id=str(uuid4()), hosts={"127.0.0.1:8765"}, urls=[ORIGIN + path for path in ("/", "/bad", "/good", "/taxed", "/year", "/from")])
        verdicts = await Verifier("price", {"127.0.0.1:8765"}, open_state).review([
            Claim("real", ORIGIN + "/bad", "price_conflict", "payments", found[0].evidence_detail),
            Claim("fixed", ORIGIN + "/bad", "price_conflict", "payments", {**found[0].evidence_detail, "prices": [
                {"url": ORIGIN + "/", "amount": 49.0}, {"url": ORIGIN + "/good", "amount": 59.0}]})])
    finally:
        await get_browser_pool().shutdown()
    assert [row.evidence_detail["link"] for row in found] == ["Join for $49/mo"] and not meta["pages_unread"]
    assert verdicts["real"][0] == "independently_verified" and verdicts["fixed"][0] == "unconfirmed"


@pytest.mark.asyncio
async def test_phone_overflow_dead_buttons_beside_fields_and_shared_covers_are_reported_once(site, tmp_path):  # noqa: F811
    site.pages["/"] = page(
        "<meta name=viewport content='width=device-width,initial-scale=1'><div style='width:700px'>Comparison table</div><label>Code <input id=code style='height:30px'></label>"
        "<button id=dead style='width:90px;height:40px'>Apply</button>")
    bar = "<div style='position:fixed;inset:0 0 auto 0;height:90px;background:#123;color:#fff'>News</div>"
    site.pages["/bar"] = page(f"{bar}<a id=one href=/ style='position:fixed;top:20px;left:10px;z-index:-1'>First link</a>"
                              "<a id=two href=/ style='position:fixed;top:20px;left:160px;z-index:-1'>Second link</a>")
    # The panel hangs out of its wrapper and covers a slot inside the wrapper and a link after it.
    site.pages["/panel"] = page("<div style='position:relative'><a id=slot href=/ style='display:inline-block;padding:14px 20px'>09:00</a><div style='position:absolute;"
                                "left:0;top:0;width:260px;height:110px;background:#123;color:#fff'>Opening hours</div></div><p><a id=after href=/>Permalink</a></p>"
                                "<div style='height:120px'></div><button id=boom onclick='missing.call()' style='height:40px'>Annual billing</button>")
    try:
        with authorized_reads(whole_site()):
            labels, _, _ = await assembled(["/", "/bar", "/panel"], tmp_path, engines=("responsive", "functional"),
                                           policy=PolicyContext("observe", {"127.0.0.1:8765"}, set(), False, False))
    finally:
        await get_browser_pool().shutdown()
    by_cause = {}
    for finding, label, _ in labels:
        by_cause.setdefault(finding.metrics.get("root_cause"), []).append((label["disposition"], len(finding.affected["occurrences"]), finding.affected["occurrences"]))
    assert set(by_cause) >= {"horizontal_overflow", "unresponsive_control", "control_occluded"}, by_cause
    assert [row[0] for row in by_cause["horizontal_overflow"]] == ["confirmed_defect"], by_cause
    assert [row[0] for row in by_cause["unresponsive_control"]] == ["confirmed_defect"], by_cause
    assert len(by_cause["control_occluded"]) == 2 and min(row[1] for row in by_cause["control_occluded"]) >= 2, by_cause
    assert [[row["selector"] for row in found[2]] for found in by_cause["uncaught_exception"]] == [["#boom"]], by_cause
