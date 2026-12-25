"""Offline acceptance of grounded persona perception, protected interaction and reservations."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from uuid import uuid4

import pytest
from backend.app.agent.runtime import activate_observed_control, walk_keyboard_focus
from backend.app.appintel.explorer import _deterministic_fallback_brief, discover_application
from backend.app.appintel.intelligence import observed_objectives
from backend.app.browser.network import ResourceJournal
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.llm.pricing import estimate_request
from backend.app.perception.serializer import capture_observation, render_inference_layout
from backend.app.personas.generator import production_persona_slots
from backend.app.security.policy_gate import PolicyContext, ProposedAction, evaluate_action
from PIL import Image


@pytest.mark.asyncio
async def test_model_perception_and_actual_interaction():
    spec = BrowserSessionSpec(str(uuid4()), "remediation", viewport={"width": 700, "height": 350},
                              record_har=False, record_video=False)
    async with get_browser_pool().open_session(spec) as session:
        page = session.page
        await page.set_content("""<main><h1>Atlas workshop</h1><p>Choose a station</p>
          <section><h2>Setup</h2><p>Read the setup instructions.</p></section>
          <form><input type=hidden></form><input type=password value=sensitive-fixture-only>
          <a id=chart href="#chart" onclick="event.preventDefault();this.dataset.ran='yes'"><img alt="Station chart"></a>
          <details><summary id=notes>Maintenance notes</summary><p>Inspection due</p></details>
          <span id=table-label>Sample readings</span>
          <button type=button role=tab id=table aria-labelledby="table-label table" aria-controls=values aria-selected=false
            onclick="this.setAttribute('aria-selected','true');values.hidden=false">Table</button>
          <div id=values hidden><p>Quarterly sample</p></div>""" +
          "".join("<button>Gauge %d</button>" % i for i in range(18)) +  # noqa: UP031
          """<div style="height:900px"></div><h2>Calibration appendix</h2><a id=last href="#last">Index</a></main>""")
        initial = await capture_observation(page, include_screenshot=False)
        assert initial.forms == [] and "Calibration appendix" not in initial.viewport_text
        assert all("sensitive-fixture" not in str(item) for item in (initial.elements, initial.ax_tree_lines, initial.viewport_text))
        controls = {el.css: el for el in initial.elements}
        assert controls["#chart"].name == "Station chart"
        assert controls["#table"].name == "Sample readings Table"
        assert "Setup" in initial.content_sections and "Setup" in initial.viewport_sections
        await activate_observed_control(page, controls["#chart"], page.url, page.url + "#chart")
        assert await page.locator("#chart").get_attribute("data-ran") == "yes"
        for selector in ("#notes", "#table"):
            assert controls[selector].panel_control
            await activate_observed_control(page, controls[selector], page.url)
        after = await capture_observation(page, include_screenshot=False)
        states = {el.css: el for el in after.elements}
        assert states["#notes"].expanded == "true" and states["#table"].selected == "true"
        assert after.inference_observation_id != initial.inference_observation_id
        assert "Quarterly sample" in after.viewport_text
        presses = await walk_keyboard_focus(page, "#last", page.url)
        bottom = await capture_observation(page, include_screenshot=False)
        assert bottom.inference_observation_id != after.inference_observation_id
        assert 10 <= presses <= 50 and bottom.scroll[0] > 0
        assert "Calibration appendix" in bottom.viewport_text and "Choose a station" not in bottom.viewport_text
        projection = render_inference_layout(bottom.elements, width=700, height=350, screenshot=await page.screenshot())
        assert Image.open(BytesIO(projection)).size[0] <= 480 and projection != await page.screenshot()
        print({"initial": initial.viewport_text, "after_panels": after.viewport_text,
               "after_tab_walk": bottom.viewport_text, "scroll": bottom.scroll, "physical_tabs": presses})

    await get_browser_pool().shutdown()


def test_network_authorization_and_receipt_ttl():
    policy = PolicyContext("observe", {"example.test"}, set(), False, False)
    assert not evaluate_action(ProposedAction("navigate", "https://example.test/delete"), policy).allowed
    assert not evaluate_action(ProposedAction("click", "https://example.test", "Buy now", "button",
                                             observed_panel_control=True), policy).allowed
    journal = ResourceJournal()
    for method, url in [("GET", "/a"), ("POST", "/b"), ("GET", "/a?token=private"), ("GET", "/c")]:
        journal.add("https://example.test" + url, "document", "response_ok", 200, method)
    assert journal.eligible_documents("https://example.test") == ["https://example.test/a", "https://example.test/c"]
    estimates = [estimate_request("claude-sonnet-5-5", "goal", "data", {}, None, 700, cache_ttl=ttl)
                 for ttl in ("none", "5m", "1h")]
    assert estimates[0].micros < estimates[1].micros < estimates[2].micros


def test_multi_hop_objectives_and_requested_population():
    states = [{"url": f"https://catalog.test/{name}", "state_signature": name, "headings": [name],
               "title": name, "understanding": {"page_type": "catalog"}, "forms": [], "element_count": 2} for name in ("hall", "shelf", "atlas")]
    edges = [{"from": "hall", "to": "shelf", "label": "Collection"}, {"from": "shelf", "to": "atlas", "label": "Atlas"}]
    goal = next(obj for obj in observed_objectives(states, edges) if obj.destination_state == "atlas")
    assert goal.source_state == "hall" and goal.destination_heading == "atlas"
    brief = _deterministic_fallback_brief(states, states[0]["url"])
    for count in (1, 2, 5, 10, 17, 20):
        assert [s["slot"] for s in production_persona_slots(brief, False, count)] == list(range(1, count + 1))

@pytest.mark.asyncio
async def test_catalogue_discovery_without_route_hints():
    names = "agates bellows chalk drills enamel flints gauges hinges inlays joints kilns lenses moulds nuts oils pegs quills reeds".split()
    class Catalog(BaseHTTPRequestHandler):
        def do_GET(self):
            leaf = self.path.rstrip("/").split("/")[-1]
            if self.path == "/":
                html = "<nav>" + "".join(f'<a href="/collection/{name}">{name}</a>' for name in names) + "</nav>"
                html += ('<main><h1>Field catalogue</h1><details><summary>Workshop inventory</summary>'
                         '<table><tr><th>Tool</th><th>Quantity</th></tr><tr><td>Files</td><td>3</td></tr></table>'
                         '</details><details open><summary>Already visible</summary><p>Unchanged information</p></details></main>')
            elif leaf in names:
                html = "<h1>" + leaf.title() + "</h1><p>Workshop supply notes</p>"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(("<title>Field catalogue</title>" + html).encode())

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 8765), Catalog)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        discovery = await discover_application(entry_url="http://127.0.0.1:8765/", run_id=str(uuid4()), org_id=str(uuid4()),
                                               intelligence_mode="observed", unified_intelligence=True, agent_count=3)
        visited = {state["url"].split("/")[-1] for state in discovery.app_model["states"]}
        assert visited == {"", *names}
        objectives = discovery.app_model["intelligence"]["objectives"]
        assert [(item["source_state"], item["destination_state"], item["panel_witness"]["value"])
                for item in objectives if item["panel_witness"]] == [
            (discovery.app_model["states"][0]["state_signature"], discovery.app_model["states"][0]["state_signature"],
             "summary|Workshop inventory|@visible-table"),
        ]
        print({"catalog_documents": len(visited), "discovery_entry_count": 1})
    finally:
        await get_browser_pool().shutdown()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

@pytest.mark.asyncio
async def test_observed_click_enforces_exact_document_and_redirect_scope():
    from backend.app.browser.capabilities import approved_reads, authorized_reads
    served = []

    class ReadOnlyPages(BaseHTTPRequestHandler):
        def do_GET(self):
            served.append(self.path)
            self.send_response(302 if self.path == "/redirect" else 200)
            self.send_header("Content-Type", "text/html")
            if self.path == "/redirect":
                self.send_header("Location", "/unexpected-page")
            self.end_headers()
            if self.path == "/":
                self.wfile.write(b"""<button type="button" aria-controls="panel" aria-expanded="false"
                  onclick="this.setAttribute('aria-expanded','true'); window.readAttempt = fetch('/secondary-data').catch(() => null)">
                  Expand</button><div id="panel"></div><a href="/readable">Read the guide</a>
                  <button id="menu" aria-haspopup="menu" onclick="document.querySelector('#choices').hidden=false">Menu</button>
                  <div id="choices" role="menu" hidden><button role="menuitem" id="item"
                    onclick="document.querySelector('dialog').showModal(); setTimeout(()=>fetch('/later').catch(()=>{}),80)">Options</button></div>
                  <dialog><button id="tab" role="tab" onclick="location.hash='preview'">Preview</button></dialog>
                  <form><button id="submit">Preview</button></form>""")
            else:
                self.wfile.write(b"<h1>Guide</h1>")

        def log_message(self, *_):
            pass

    origin = "http://127.0.0.1:8765"
    server = ThreadingHTTPServer(("127.0.0.1", 8765), ReadOnlyPages)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    pool = get_browser_pool()
    spec = BrowserSessionSpec(str(uuid4()), "read-only-scope", allowed_primary_hosts={"127.0.0.1:8765"},
                              record_har=False, record_video=False)
    for bad in ("//elsewhere", "/%2e", "/../a", "/other?write=1", "https://other.invalid/"):
        with pytest.raises(ValueError):
            approved_reads(origin, [bad])
    grants = approved_reads(origin, ["/readable", "/redirect"])
    try:
        with authorized_reads(grants):
            async with pool.open_session(spec) as initial:
                await initial.page.goto(origin + "/")
                await initial.page.evaluate("() => fetch('/unapproved').catch(() => null)")
                assert "/unapproved" not in served
                assert any(e.outcome == "policy_rejected" for e in initial.resources.since(0))
        async with pool.open_session(spec) as session:
            page = session.page
            await page.goto(origin + "/")
            observation = await capture_observation(page, include_screenshot=False)
            spec.action_documents = {origin + "/readable", origin + "/redirect"}
            await activate_observed_control(page, observation.elements[0], page.url)
            await page.evaluate("() => window.readAttempt")
            assert not any(path == "/secondary-data" for path in served)
            for selector in ("#menu", "#item", "#tab"):
                state = await capture_observation(page, include_screenshot=False)
                target = next(e for e in state.elements if e.css == selector)
                assert target.panel_control
                await page.locator(selector).focus()
                await activate_observed_control(page, target, state.url, keyboard=True)
            await page.wait_for_timeout(250)
            assert page.url.endswith("#preview") and "/later" not in served
            assert any(e.url.endswith("/later") and e.outcome == "policy_rejected"
                       for e in session.resources.since(0))
            await page.keyboard.press("Escape")
            assert not next(e for e in observation.elements if e.css == "#submit").panel_control
            await activate_observed_control(page, observation.elements[1], page.url, origin + "/readable")
            assert await page.get_by_role("heading", name="Guide").is_visible()
            from playwright.async_api import Error
            with pytest.raises(Error):
                await page.goto(origin + "/redirect")
            assert "/redirect" in served and "/unexpected-page" not in served
    finally:
        await pool.shutdown()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

@pytest.mark.asyncio
async def test_functional_replay_uses_the_triggering_step():
    from backend.app.browser.replay import RecordedStepAction
    from backend.app.evidence.pipeline import run_three_x_replay

    class ReferencePage(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"""<details><summary id="preview" onclick="throw new Error('Preview did not render')">
              Preview</summary><p>Panel content</p></details>""")

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 8765), ReferencePage)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:8765/"
    options = {"run_id": str(uuid4()), "entry_url": url, "allowed_primary_hosts": {"127.0.0.1:8765"},
               "symptom": {"error": "Preview did not render"}}
    try:
        assert await run_three_x_replay(steps=[RecordedStepAction(1, "inspect_text", url, {})], **options) == (0, 3)
        assert await run_three_x_replay(steps=[RecordedStepAction(1, "click", url, {"css": "#preview"},
                                                                  expected_url_after=url)], **options) == (3, 3)
    finally:
        await get_browser_pool().shutdown()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
