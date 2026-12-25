"""Specialists judged on pages that production code has never seen."""
import ast
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from backend.app.agent.runtime import CandidateFinding
from backend.app.api.runs_routes import _finding_labels, _signed_evidence_digests
from backend.app.browser.capabilities import authorized_reads
from backend.app.browser.pool import get_browser_pool
from backend.app.detectors.accessibility import run_accessibility_engine
from backend.app.detectors.functional import run_functional_engine
from backend.app.detectors.interactions import probe_interactions
from backend.app.detectors.performance import run_performance_engine
from backend.app.detectors.responsive import run_responsive_engine
from backend.app.detectors.states import open_state, recipe_states
from backend.app.evidence.confirmation import VERIFICATION_KEY
from backend.app.evidence.pipeline import verify_and_assemble_findings
from backend.app.evidence.store import EvidenceStore, sign_run_manifest, verify_run_manifest
from backend.app.evidence.verifier import Claim, Verifier
from backend.app.security.policy_gate import PolicyContext
from backend.tests.test_read_guard import ORIGIN, site, visit, whole_site  # noqa: F401

FAULTS = """<button class=x style="width:40px;height:40px"></button><div style="width:1900px;height:9px;background:#ccc">wide {0}</div>"""
STUDIO = f"""<title>Kiln studio</title><html lang=en><main><h1>Kiln studio</h1>
<button type=button onclick="d.showModal()">Glaze notes</button><dialog id=d><h2>Glaze recipe card</h2>{FAULTS.format('dialog')}</dialog>
<div role=tablist><button role=tab type=button aria-selected=true aria-controls=p1 onclick="t(0)">Firing</button>
<button role=tab type=button aria-selected=false aria-controls=p2 onclick="t(1)">Cooling</button></div>
<section id=p1><h2>Firing schedule</h2></section><section id=p2 hidden><h2>Cooling schedule</h2>{FAULTS.format('tab')}</section>
<button type=button onclick="w.hidden=false">Plan a firing</button><div id=w hidden><h2>Choose a shelf</h2>
<button type=button onclick="w.hidden=true;v.hidden=false">Shelf chosen</button></div>
<div id=v hidden><h2>Confirm the plan</h2>{FAULTS.format('wizard')}</div>
<script>function t(n){{p1.hidden=!!n;p2.hidden=!n;document.querySelectorAll('[role=tab]').forEach((b,i)=>b.setAttribute('aria-selected',i==n))}}</script></main>"""


def rules(findings):
    return {(row.evidence_detail.get("rule_id") or row.evidence_detail.get("root_cause"),
             (row.evidence_detail.get("recipe") or {}).get("reveals", [""])[0]) for row in findings}


@pytest.mark.asyncio
async def test_specialists_reach_states_that_have_no_address(site):  # noqa: F811
    site.pages["/"] = STUDIO
    try:
        discovery, _, _ = await visit([], whole_site())
        plain, recipes = [{"url": ORIGIN + "/"}], recipe_states(discovery.app_model["operators"])
        arguments = {"run_id": "states", "entry_url": ORIGIN + "/"}
        with authorized_reads(whole_site()):
            baseline = (await run_accessibility_engine(**arguments, discovered_states=plain, agent_outcomes=[]))[0]
            baseline += await run_responsive_engine(**arguments, discovered_states=plain)
            # Tabs that declare their panel were already opened. Nothing else without an address was.
            assert {row.evidence_detail.get("disclosure") for row in baseline if row.evidence_detail.get("rule_id") == "button-name"} == {
                "html > body:nth-of-type(1) > main:nth-of-type(1) > div:nth-of-type(1) > button:nth-of-type(2)"}
            assert "horizontal_overflow" not in {name for name, _ in rules(baseline)}
            found, meta = await run_accessibility_engine(**arguments, discovered_states=plain + recipes, agent_outcomes=[])
            found += await run_responsive_engine(**arguments, discovered_states=plain + recipes)
        for rule in ("button-name", "horizontal_overflow"):
            assert {(rule, "heading|" + name) for name in ("Glaze recipe card", "Cooling schedule", "Confirm the plan")} <= rules(found)
        assert all(row["status"] == "observed" for row in meta["interaction_states"])
        assert all(row.evidence_detail["culprit"]["width"] == 1900 for row in found if row.evidence_detail.get("root_cause") == "horizontal_overflow")
    finally:
        await get_browser_pool().shutdown()


@pytest.mark.asyncio
async def test_occlusion_and_small_screen_controls(site):  # noqa: F811
    filler = "<p style='height:1500px'>Long</p>"
    site.pages.update({
        "/": f"""<html lang=en><title>Shop</title><main><h1>Shop</h1><a href="/a">Read</a>{filler}</main>
            <button style="position:fixed;bottom:4px;left:10px;width:200px;height:40px">Buy the kiln</button>
            <div style="position:fixed;bottom:0;left:0;right:0;height:90px;background:#fff">We use cookies</div>""",
        "/clear": """<html lang=en><title>Fine</title><main><h1>Fine</h1><button style="width:200px;height:50px"><i style="display:block;width:100%;height:100%">Icon</i></button>
            <div style="position:relative"><button style="width:200px;height:50px">Under glass</button><div style="position:absolute;inset:0;pointer-events:none"></div></div>
            <style>.bar{opacity:0;position:absolute;inset:0;background:#fff;pointer-events:none}.card:hover .bar{opacity:1}</style>
            <div class=card style="position:relative"><button style="width:200px;height:50px">Card action</button><div class=bar>Tools</div></div></main>""",
        "/small": """<html lang=en><title>Small</title><meta name=viewport content="width=device-width"><style>.burger{display:none}@media(max-width:600px){.burger{display:block}}</style>
            <main><h1>Small</h1><button class=burger style="width:44px;height:44px"></button></main>"""})
    try:
        with authorized_reads(whole_site()):
            states = [{"url": ORIGIN + path} for path in ("/", "/clear", "/small")]
            limits: list = []
            rows = await run_responsive_engine(run_id="occ", entry_url=ORIGIN + "/", discovered_states=states, coverage_limits=limits)
            covered = [row for row in rows if row.evidence_detail.get("root_cause") == "control_occluded"]
            assert covered and {(row.url, row.evidence_detail["target"], row.evidence_detail["occluder_kind"]) for row in covered} == {
                (ORIGIN + "/", "Buy the kiln", "fixed")}
            axe, _ = await run_accessibility_engine(run_id="occ", entry_url=ORIGIN + "/", discovered_states=states, agent_outcomes=[])
            burger = [row for row in axe if row.evidence_detail.get("rule_id") == "button-name"]
            assert [(row.url, row.device_name) for row in burger] == [(ORIGIN + "/small", "mobile_390")]
    finally:
        await get_browser_pool().shutdown()


WORDS = """<!doctype html><html lang=en><title>{title}</title><meta name=viewport content="width=device-width"><header><button class=menu style="width:40px;height:40px"><i></i></button></header>
<main><h1>{title}</h1>{body}</main>"""


async def assembled(site_states, tmp_path, engines=("a11y",), **options):  # noqa: ANN003
    arguments = {"run_id": str(uuid4()), "entry_url": ORIGIN + "/", "discovered_states": [{"url": ORIGIN + path} for path in site_states]}
    rows = (await run_accessibility_engine(**arguments, agent_outcomes=[]))[0] if "a11y" in engines else []
    rows += await run_responsive_engine(**arguments) if "responsive" in engines else []
    rows += await run_functional_engine(**arguments, agent_outcomes=[], mode="observe", policy=options.get("policy")) if "functional" in engines else []
    stats, store, org = {}, EvidenceStore(tmp_path), str(uuid4())
    findings, artifacts = await verify_and_assemble_findings(
        run_id=arguments["run_id"], org_id=org, entry_url=ORIGIN + "/", candidates=rows + options.get("extra", []), total_personas=1,
        allowed_primary_hosts={"127.0.0.1:8765"}, store=store, verify_browser_controls=True, pictures=options.get("pictures", False), report_version=2, stats=stats)
    manifest = {"org_id": org, "run_id": arguments["run_id"], "artifacts": [asdict(item) for item in artifacts]}
    signed = _signed_evidence_digests(SimpleNamespace(manifest_json=manifest), verify_run_manifest(manifest, sign_run_manifest(manifest), store)[0])
    labels = []
    for finding in findings:
        row = SimpleNamespace(org_id=org, run_id=arguments["run_id"], category=finding.category, engine=finding.engine, provenance=finding.provenance,
                              affected_json=finding.affected, metrics_json=finding.metrics, evidence_refs_json=finding.evidence_refs,
                              severity=finding.severity, severity_breakdown_json=finding.severity_breakdown)
        labels.append((finding, _finding_labels(row, signed), row))
    return labels, stats, signed


@pytest.mark.asyncio
async def test_one_component_on_many_routes_is_one_defect(site, tmp_path):  # noqa: F811
    routes = ["/"] + [f"/page/{n}" for n in range(1, 10)]
    for path in routes:
        body = "<form><input class=search style='width:200px;height:30px'></form>" if path == "/page/3" else "<p>Text</p>"
        site.pages[path] = WORDS.format(title="Page" + path, body=body)
    try:
        labels, stats, signed = await assembled(routes, tmp_path)
        names = {finding.metrics["rule_id"]: (finding, label) for finding, label, _ in labels if not finding.metrics.get("advisory")}
        assert set(names) == {"button-name", "label"}, set(names)
        menu, label = names["button-name"]
        assert menu.affected["occurrence_count"] >= 10 and menu.affected["route_count"] == 10
        assert label["disposition"] == "confirmed_defect" and label["replay_status"] == "reproduced" and label["severity"] == "high"
        assert names["label"][1]["severity"] == "medium" and names["label"][1]["disposition"] == "confirmed_defect"
        assert stats["verification_attempted"] == stats["verification_eligible"] == 2
        assert all(finding.recommendation["acceptance"] and finding.reproduction["steps"] for finding, _, _ in labels)
        # The verdict holds only for the exact defect, element and address that the manifest signed.
        row = next(item for finding, _, item in labels if finding is menu)
        for key in ("url", "selector", "defect"):
            altered = SimpleNamespace(**{**vars(row), "affected_json": {**row.affected_json, key: "other"}})
            outcome = _finding_labels(altered, signed)
            assert outcome["disposition"] != "confirmed_defect" and outcome["severity"] == "medium"
        assert _finding_labels(row, set())["severity"] in {"low", "medium"}
    finally:
        await get_browser_pool().shutdown()


@pytest.mark.asyncio
async def test_the_oracle_overrules_a_detector_that_repeats_its_mistake(site, tmp_path):  # noqa: F811
    site.pages["/"] = WORDS.format(title="Tools", body="<button id=named style='width:60px;height:40px' aria-label='Save the glaze'><i></i></button>").replace(
        "class=menu", "class=menu aria-label=Menu")
    wrong = CandidateFinding("accessibility", "accessibility", "Unnamed control", "A heuristic saw no text.", "measured", "critical", 0.99, ORIGIN + "/", None,
                             "detector:heuristic", "Heuristic", "desktop_1440", "pointer",
                             evidence_detail={"rule_id": "button-name", "selector": "#named", "target_path": ["#named"],
                                              "independent_samples": [1, 2], "fresh_browser_replay": "same_rule_and_target", "replay_status": "reproduced",
                                              VERIFICATION_KEY: {"version": 1, "kind": "exact_axe_target_replay", "sha256": "0" * 64}})
    unknown = CandidateFinding("functional", "functional", "Something odd", "A model said so.", "observed", "critical", 0.99, ORIGIN + "/", None,
                               "detector:heuristic", "Heuristic", "desktop_1440", "pointer", evidence_detail={
                                   "root_cause": "odd", "independent_samples": [1, 2], VERIFICATION_KEY: {"version": 1, "kind": "functional_symptom_three_times", "sha256": "0" * 64}})
    try:
        labels, stats, _ = await assembled(["/"], tmp_path, engines=(), extra=[wrong, unknown])
        assert stats["verdict_contradicted"] == 1
        (finding, label, _), = labels
        assert finding.title == "Something odd" and label["disposition"] == "unconfirmed_candidate" and label["severity"] == "medium"
        assert label["replay_status"] == "not_replayable"
    finally:
        await get_browser_pool().shutdown()


@pytest.mark.asyncio
async def test_each_oracle_separates_a_fault_from_its_correct_twin(site):  # noqa: F811
    site.pages.update({"/": """<!doctype html><html lang=en><title>Pairs</title><style>*{box-sizing:border-box} button{width:80px;height:40px}</style><main><h1>Pairs</h1>
        <p id=pale style="color:#aaa;background:#fff">Pale words</p><p id=dark style="color:#222;background:#fff">Dark words</p>
        <button id=dead style="background:#ddd">Dead</button><button id=live style="background:#ddd" onclick="this.nextElementSibling.textContent='Done'">Live</button><span></span>
        <div style="height:60px;position:relative"><button id=tiny1 style="width:12px;height:12px;position:absolute;left:0">a</button><button id=tiny2 style="width:12px;height:12px;position:absolute;left:14px">b</button>
        <button id=lone style="width:20px;height:20px;position:absolute;left:300px">c</button></div>
        <a href="#nowhere">Gone</a><a href="#there">There</a><p style="height:1800px">Long</p><h2 id=there>There</h2>
        <script>fetch('/api/broken').catch(()=>{});setTimeout(()=>{undefinedThing.x},50)</script></main>""",
        "/plain": "<!doctype html><html><head></head><body><p>No title or language</p></body></html>"})
    claims = {name: Claim(name, ORIGIN + path, kind, "engine", detail) for name, path, kind, detail in (
        ("pale", "/", "contrast", {"selector": "#pale"}), ("dark", "/", "contrast", {"selector": "#dark"}),
        ("dead", "/", "unresponsive_control", {"selector": "#dead"}), ("live", "/", "unresponsive_control", {"selector": "#live"}),
        ("tiny", "/", "target_size", {"selector": "#tiny1"}), ("lone", "/", "target_size", {"selector": "#lone"}),
        ("gone", "/", "missing_fragment_target", {"target": "nowhere"}), ("there", "/", "missing_fragment_target", {"target": "there"}),
        ("missing", "/", "failed_request", {"url": ORIGIN + "/api/broken", "status": 404}),
        ("absent", "/", "failed_request", {"url": ORIGIN + "/api/never", "status": 404}),
        ("throws", "/", "uncaught_exception", {"pageerror": "undefinedThing is not defined"}),
        ("other", "/", "uncaught_exception", {"pageerror": "somethingElse is not defined"}),
        ("untitled", "/plain", "document_title", {}), ("titled", "/", "document_title", {}),
        ("no_language", "/plain", "page_language", {}), ("language", "/", "page_language", {}))}
    try:
        with authorized_reads(whole_site()):
            verdicts = await Verifier("oracles", {"127.0.0.1:8765"}, open_state).review(list(claims.values()))
        status = {name: verdicts[name][0] for name in claims}
        real = {"pale", "dead", "tiny", "gone", "missing", "throws", "untitled", "no_language"}
        assert {name for name, value in status.items() if value == "independently_verified"} == real, (verdicts["dead"], status)
        assert {status[name] for name in ("dark", "live", "lone", "there", "titled", "language")} == {"contradicted"}, verdicts
        assert {status[name] for name in ("absent", "other")} == {"unconfirmed"}
        spent = Verifier("oracles", {"127.0.0.1:8765"}, open_state, sessions=0)
        assert {value[0] for value in (await spent.review(list(claims.values()))).values()} == {"budget_exhausted"}
    finally:
        await get_browser_pool().shutdown()


def test_verification_is_separate_from_detection():
    root = Path(__file__).parents[1] / "app"
    imports = {name for node in ast.walk(ast.parse((root / "evidence/verifier.py").read_text())) if isinstance(node, ast.ImportFrom) for name in [node.module]}
    assert not any("detectors" in name or name.startswith("backend.app.agent") for name in imports)
    for path in (root / "detectors").glob("*.py"):
        source = path.read_text()
        assert not any(word in source for word in ("independent_samples", "fresh_browser_replay", "independent_browser_verification", "replay_status", "verdict")), path


CONTROLS = """<!doctype html><html lang=en><title>Workbench</title><style>button{{width:140px;height:40px;background:#ddd}}</style><main><h1>Workbench</h1>
<button type=button id=dead>Sharpen</button><button type=button onclick="undefinedTool.start()">Measure the board</button>
<button type=button onclick="fetch('/api/plan')">Load the plan</button>
<button type=button onclick="s.hidden=false">Weigh the stock</button><p id=s hidden aria-busy=true role=status>Weighing now</p>
<button type=button onclick="o.textContent='The bench is clear'">Clear the bench</button><p id=o></p>
<button type=button onclick="navigator.clipboard&&navigator.clipboard.writeText('x').catch(()=>{{}})">Copy the list</button>
<button type=button onclick="if(window.never)never()">Quiet handler</button>
<button type=button onclick="fetch('/api/save',{{method:'POST'}}).catch(()=>{{}})">Record the cut</button></main>"""


@pytest.mark.asyncio
async def test_each_control_is_judged_by_what_it_does(site, tmp_path):  # noqa: F811
    site.pages["/"] = CONTROLS.format()
    policy = PolicyContext("observe", {"127.0.0.1:8765"}, set(), False, False)
    try:
        with authorized_reads(whole_site()):
            findings, meta = await probe_interactions(run_id="press", hosts={"127.0.0.1:8765"}, states=[{"url": ORIGIN + "/"}], policy=policy)
            told = {(row.evidence_detail["trigger"]["name"], row.evidence_detail["root_cause"]) for row in findings}
            assert told == {("Sharpen", "unresponsive_control"), ("Measure the board", "uncaught_exception"), ("Load the plan", "failed_request"),
                            ("Weigh the stock", "stuck_busy"), ("Quiet handler", "unresponsive_control")}, (told, meta)
            assert [row["control"] for row in meta["limitations"]] == ["Record the cut"] and meta["controls_pressed"] == 8
            labels, stats, _ = await assembled([], tmp_path, engines=(), extra=findings)
        disposition = {finding.metrics["trigger"]["name"]: label["disposition"] for finding, label, _ in labels}
        # A handler that chose to do nothing may be right, so nothing independent can call it a defect.
        assert disposition.pop("Quiet handler") == "unconfirmed_candidate"
        assert set(disposition.values()) == {"confirmed_defect"} and len(disposition) == 4, (disposition, stats)
        assert all("Press the button named" in " ".join(finding.reproduction["steps"]) for finding, _, _ in labels
                   if finding.metrics["root_cause"] in {"uncaught_exception", "stuck_busy", "failed_request"})
        assert not any(row.startswith("POST") for row in site.served)
    finally:
        await get_browser_pool().shutdown()


@pytest.mark.asyncio
async def test_performance_is_attributed_to_the_route_and_press_that_cause_it(site):  # noqa: F811
    burn = "const burn=ms=>{const end=performance.now()+ms;while(performance.now()<end);};"
    site.pages["/"] = f"""<!doctype html><html lang=en><title>Atlas</title><main><h1 id=h>Atlas</h1><button type=button onclick="burn(400);o.innerHTML='<h2>Legend of symbols</h2>'">Legend</button>
        <div id=o></div></main><script>{burn}onhashchange=()=>{{if(location.hash=='#/slow')burn(700);h.textContent='Atlas '+location.hash}}</script>"""
    states = [{"url": ORIGIN + path} for path in ("/", "/#/quick", "/#/slow")]
    recipe = {"url": ORIGIN + "/", "recipe": {"id": "r", "reveals": ["heading|Legend of symbols"], "steps": [{"role": "button", "name": "Legend", "css": "button"}]}}
    try:
        with authorized_reads(whole_site()):
            findings, meta = await run_performance_engine(run_id="perf", entry_url=ORIGIN + "/", discovered_states=states, include_external_checks=False, recipes=[recipe])
        causes = {(row.url.removeprefix(ORIGIN), row.evidence_detail["root_cause"]) for row in findings}
        assert causes == {("/#/slow", "main_thread_blocked"), ("/", "slow_interaction")}, (causes, meta)
        rows = [(row["url"].removeprefix(ORIGIN), row["profile"], row.get("interaction")) for row in meta["lab_vitals"]]
        assert len(rows) == len(set(rows)) == 5 and all(row["samples"] == 3 for row in meta["lab_vitals"])
        assert next(row["inp"] for row in meta["lab_vitals"] if row.get("interaction")) >= 300
        assert next(row for row in meta["lab_vitals"] if row["url"].endswith("slow"))["lcp"] is None
    finally:
        await get_browser_pool().shutdown()


@pytest.mark.asyncio
async def test_a_banner_that_arrives_late_counts_and_a_restless_page_is_left_in_time(site):  # noqa: F811
    page = "<!doctype html><html lang=en><title>Atlas</title><main><h1>Atlas</h1><p>{0}</p></main><script>{1}</script>"
    text = "Maps of every coast. " * 200
    site.pages["/late"] = page.format(text, "setTimeout(()=>{const b=document.createElement('div');b.style.height='420px';document.body.prepend(b)},1100)")
    site.pages["/restless"] = page.format(text, "setInterval(()=>{document.title='Atlas '+Date.now()},50)")
    site.pages["/still"] = page.format(text, "")
    try:
        with authorized_reads(whole_site()):
            findings, meta = await run_performance_engine(run_id="late", entry_url=ORIGIN + "/still", include_external_checks=False,
                                                          discovered_states=[{"url": ORIGIN + path} for path in ("/still", "/late", "/restless")])
    finally:
        await get_browser_pool().shutdown()
    assert {(row.url.removeprefix(ORIGIN), row.evidence_detail["root_cause"]) for row in findings} == {("/late", "layout_shift")}, [(r["url"][-6:], r["profile"], r["cls"], r["lcp"]) for r in meta["lab_vitals"]]
    assert len(meta["lab_vitals"]) == 6 and not meta["limitations"]


@pytest.mark.asyncio
async def test_evidence_belongs_to_its_own_route_and_every_candidate_gets_a_replay_status(site, tmp_path):  # noqa: F811
    wide = "<div id={0} style='width:1900px;height:9px;background:#ccc'>wide</div>"
    site.pages.update({"/a": WORDS.format(title="A", body=wide.format("ledger")).replace("class=menu", "class=menu aria-label=Menu"),
                       "/b": WORDS.format(title="B", body=wide.format("chart")).replace("class=menu", "class=menu aria-label=Menu")})
    try:
        with authorized_reads(whole_site()):
            rows = await run_responsive_engine(run_id="r", entry_url=ORIGIN + "/a", discovered_states=[{"url": ORIGIN + path} for path in ("/a", "/b")])
        assert {row.evidence_detail["culprit"]["selector"] for row in rows if row.evidence_detail.get("root_cause") == "horizontal_overflow"} == {"#ledger", "#chart"}
        # One page is repaired before its claim is checked. The same fault elsewhere must not keep it alive.
        site.pages["/b"] = site.pages["/b"].replace("1900px", "90px")
        labels, _, _ = await assembled([], tmp_path, engines=(), extra=rows)
        overflow = {finding.metrics["culprit"]["selector"]: label for finding, label, _ in labels if finding.metrics.get("root_cause") == "horizontal_overflow"}
        assert overflow["#ledger"]["disposition"] == "confirmed_defect"
        assert overflow.get("#chart", {}).get("disposition") != "confirmed_defect"

        many = [CandidateFinding("accessibility", "accessibility", f"Unnamed control {n}", "No name.", "measured", "serious", 0.9, f"{ORIGIN}/p/{n % 50}", None,
                                 "detector:heuristic", "Heuristic", "desktop_1440", "pointer",
                                 evidence_detail={"rule_id": "button-name", "selector": f"#c{n}", "target_path": [f"#c{n}"], "root_cause": f"cause {n}"}) for n in range(100)]
        labels, stats, _ = await assembled([], tmp_path, engines=(), extra=many)
        assert stats["candidates"] == 100
        states = {"reproduced", "not_reproduced", "not_attempted", "not_replayable", "policy_limited"}
        assert labels and all(finding.metrics["replay_status"] in states and label["replay_status"] in states for finding, label, _ in labels)
        assert all(label["disposition"] != "confirmed_defect" and label["severity"] in {"low", "medium"} for _, label, _ in labels)
    finally:
        await get_browser_pool().shutdown()


@pytest.mark.asyncio
async def test_a_best_practice_is_advice_and_a_missing_name_is_a_defect(site, tmp_path):  # noqa: F811
    site.pages["/"] = "<!doctype html><html lang=en><title>Loose</title><main><h1>Loose</h1><button style='width:44px;height:44px'></button></main><p>Text outside every landmark</p></html>"
    try:
        labels, _, _ = await assembled(["/"], tmp_path)
    finally:
        await get_browser_pool().shutdown()
    told = {finding.metrics["rule_id"]: (label["disposition"], label["severity"], finding.metrics.get("conformance")) for finding, label, _ in labels}
    assert set(told) == {"region", "button-name"}, told
    assert told["region"][0] == "advisory" and told["region"][1] == "low" and told["button-name"][0] == "confirmed_defect"
