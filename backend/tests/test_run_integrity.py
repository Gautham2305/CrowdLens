"""Whole runs: what every export says when the evidence is intact, damaged or unwritable, and what a hostile page can do to others."""
import asyncio
import functools
import io
import json
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from uuid import UUID, uuid4

import psutil
import pytest
from backend.app import main
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.db.models import Artifact, DomainVerification, DurableJob, Environment, Organization
from backend.app.db.session import get_admin_session
from backend.app.evidence import store as evidence
from backend.app.llm.gateway import CassetteAdapter, LLMGateway
from backend.app.orchestrator import runner
from backend.app.orchestrator.queue import DurableJobQueue
from backend.app.reporting.exporters import generate_junit_xml
from backend.app.stops import INTERNAL
from backend.tests.test_read_guard import ORIGIN, site  # noqa: F401
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from playwright.async_api import Error as BrowserError
from sqlalchemy import select, text

HOME = """<title>Parcels</title><h1>Parcels</h1><nav><a href=/saas>Home</a> <a href=/times>Opening times</a></nav>
<p>Collect a parcel at the front desk.</p><img src=/desk.png width=80 height=80><a href=/lost>Lost parcels</a>"""


def model(system_prompt, user_text, image_png, **_):
    data = json.loads(user_text[user_text.index("{"):user_text.rindex("}") + 1])
    if "objectives" in data:
        goal = data["objectives"][0]
        return {"category": "parcels", "purpose": "Collect parcels", "audience": [], "risks": [], "unknowns": [], "claims": [],
                "source_states": [goal["source_state"]], "ranked_objective_ids": [goal["id"]], "persona_assignments": [
                    {"slot": 1, "objective_id": goal["id"], "complexity": "simple", "role": "Visitor", "motivation": "Collect a parcel"}]}
    actions = data.get("actions", {})
    return {"choice": next((key for key, name in actions.items() if name == "Opening times"), "finish" if "finish" in actions else "stop"), "rationale": "I look for the times."}


async def work(client, org, env, headers, tmp_path, monkeypatch):
    """Admit a run through the API and let a real worker finish it."""
    async with get_admin_session() as db:
        environment = await db.get(Environment, env)
        environment.is_verified, environment.observe_scope = True, {"prefixes": ["/"]}
        db.add(DomainVerification(org_id=org, environment_id=env, status="verified", verified_at=datetime.now(UTC),
                                  target_host=environment.origin_host, method="dns_txt", token=uuid4().hex))
    monkeypatch.setattr(type(runner.get_settings()), "unified_intelligence", property(lambda _: True))
    monkeypatch.setattr(main, "execute_full_run", functools.partial(
        runner.execute_full_run, llm_gateway_override=LLMGateway(adapter=CassetteAdapter(tmp_path / "c", handler=model)), do_cross_browser=False, do_lighthouse=False))
    reply = await client.post("/api/runs", headers=headers, json={"environment_id": str(env), "agent_count": 1})
    assert reply.status_code == 200, reply.text
    run = reply.json()["id"]
    assert (await client.get(f"/api/runs/{run}/export/junit", headers=headers)).status_code == 409
    queue = DurableJobQueue(worker_id="integrity")
    queue.register_handler("execute_run", main._handle_execute_run)
    queue.start_background()
    try:
        async with asyncio.timeout(200):
            while (row := (await client.get(f"/api/runs/{run}", headers=headers)).json())["status"] in {"queued", "running"}:  # noqa: ASYNC110
                await asyncio.sleep(0.3)
    finally:
        await queue.stop_background()
        await get_browser_pool().shutdown()
    return run, row


@pytest.mark.asyncio
@pytest.mark.integration
async def test_every_export_agrees_with_the_signed_evidence_and_none_looks_clean_without_it(site, workspaces, tmp_path, monkeypatch):  # noqa: F811
    client, [(org, _, env, headers), _] = workspaces
    site.pages.update({"/saas": HOME, "/times": "<title>Times</title><h1>Opening times</h1><p>From nine to five.</p><a href=/saas>Home</a>"})
    run, row = await work(client, org, env, headers, tmp_path, monkeypatch)
    assert row["status"] == "completed" and row["manifest_verified"], row["manifest_status"]
    async def files():
        got = {}
        for name in ("json", "csv", "sarif", "junit", "playwright", "html", "k6"):
            reply = await client.get(f"/api/runs/{run}/export/{name}", headers=headers)
            assert reply.status_code == 200, (name, reply.text[:200])
            got[name] = reply.text
        return got

    def claims(got):
        """How many confirmed defects each file states."""
        return {"json": sum(item["disposition"] == "confirmed_defect" for item in json.loads(got["json"])["findings"]),
                "csv": got["csv"].count(",confirmed_defect,"),
                "sarif": sum(item["properties"]["disposition"] == "confirmed_defect" for item in json.loads(got["sarif"])["runs"][0]["results"]),
                "junit": int(ET.parse(io.StringIO(got["junit"])).getroot().get("failures")),  # noqa: S314
                "html": int(got["html"].split("<dt>Confirmed defects</dt><dd>")[1].split("<")[0]),
                "playwright": got["playwright"].count("\ntest(")+ got["playwright"].count("// No test for: ")}

    before = await files()
    assert set(claims(before).values()) == {claims(before)["json"]} and claims(before)["json"] >= 2, claims(before)
    assert json.loads(before["sarif"])["runs"][0]["invocations"][0]["executionSuccessful"] and "<error" not in before["junit"]

    async with get_admin_session() as db:
        artifact = await db.scalar(select(Artifact).where(Artifact.run_id == UUID(run), Artifact.kind == "evidence_json").limit(1))
    path = evidence.evidence_store()._artifact_path(artifact.storage_key)
    path.write_bytes(path.read_bytes() + b" ")
    after = await files()
    counts = claims(after)
    assert counts.pop("playwright") == 1 and "does not match its signature" in after["playwright"]  # One test, and it always fails.
    assert set(counts.values()) == {0}, counts
    assert not json.loads(after["sarif"])["runs"][0]["invocations"][0]["executionSuccessful"]
    assert "<error" in after["junit"] and "does not match" in after["html"]


def test_junit_stays_valid_xml_whatever_a_page_contains():
    finding = {"engine": "functional", "title": "Bad \x00\x1b title \ud800 & <b>", "summary": "x\x08y", "severity": "low", "provenance": "measured",
               "category": "functional", "contract_version": 2, "disposition": "confirmed_defect"}
    root = ET.fromstring(generate_junit_xml("r", [finding]))  # noqa: S314
    assert root[0].get("name").startswith("Bad ") and root[0][0].get("message").startswith("x")


@pytest.mark.asyncio
@pytest.mark.integration
async def test_storage_that_fails_during_a_run_leaves_no_reference_without_bytes(site, workspaces, tmp_path, monkeypatch):  # noqa: F811
    client, [(org, _, env, headers), _] = workspaces
    site.pages.update({"/saas": HOME, "/times": "<title>Times</title><h1>Opening times</h1><a href=/saas>Home</a>"})
    real, written = evidence.EvidenceStore.put_bytes, []

    def put(self, **row):
        if len(written) >= 2:
            raise OSError("synthetic storage outage")
        written.append(real(self, **row))
        return written[-1]

    monkeypatch.setattr(evidence.EvidenceStore, "put_bytes", put)
    run, row = await work(client, org, env, headers, tmp_path, monkeypatch)
    assert len(written) == 2, "the outage has to begin during the run"
    assert row["status"] == "failed" and row["credits_settled"] == 0 and row["summary"]["stopped_reason"] == INTERNAL
    store = evidence.evidence_store()
    async with get_admin_session() as db:
        workspace = await db.get(Organization, org)
        assert (workspace.credit_balance, workspace.reserved_credits) == (3, 0)
        rows = (await db.scalars(select(Artifact).where(Artifact.run_id == UUID(run)))).all()
        assert all(store.verify_bytes(item.storage_key, item.sha256) for item in rows)
        assert (await db.get(DurableJob, UUID(run))).status == "failed"
        assert not await db.scalar(text("SELECT count(*) FROM public.findings WHERE run_id = :run"), {"run": run})


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "pages"), [
    ("redirects", {}),
    ("frames", {"/": "<iframe src='/?a'></iframe><iframe src='/?b'></iframe>" * 3}),
    ("sockets", {"/": "<script>setInterval(()=>{for(let i=0;i<200;i++)try{new WebSocket('ws://127.0.0.1:8765/s'+i)}catch(e){}},1)</script>"}),
    ("requests", {"/": "<script>let n=0;setInterval(()=>{for(let i=0;i<200;i++)fetch('/f'+n++).catch(()=>{})},1)</script>"}),
    ("service worker", {"/": "<script>ServiceWorkerContainer.prototype.register.call(navigator.serviceWorker,'/w.js').then(()=>document.title='installed').catch(()=>{})</script>",
                        "/w.js": "self.oninstall=()=>fetch('/from-the-worker',{method:'POST'})"}),
    ("console", {"/": "<script>setInterval(()=>{for(let i=0;i<300;i++)console.error('x'.repeat(999))},1)</script>"}),
])
async def test_a_page_that_attacks_the_browser_is_left_in_time_and_the_neighbour_works(site, name, pages, monkeypatch):  # noqa: F811
    # As in production, each visit has its own driver and browser processes.
    monkeypatch.setattr(runner.get_settings(), "isolate_target_processes", True)
    site.pages.update({"/calm": "<h1>Calm</h1>", **pages})
    pool = get_browser_pool()

    def spec():
        return BrowserSessionSpec(run_id=uuid4().hex, session_id=uuid4().hex, allowed_primary_hosts={"127.0.0.1:8765"}, record_har=False, record_video=False)

    async def attack():
        async with asyncio.timeout(20), pool.open_session(spec()) as session:
            await session.page.goto(ORIGIN + ("/loop" if name == "redirects" else "/"), timeout=5000)
            await session.page.wait_for_timeout(4000)
            return await session.page.title()

    async def neighbour():
        async with pool.open_session(spec()) as session:
            for _ in range(4):
                await session.page.goto(ORIGIN + "/calm", timeout=8000)
                assert await session.page.inner_text("h1") == "Calm"
                await asyncio.sleep(0.8)

    started = time.monotonic()
    try:
        hostile, calm = await asyncio.gather(attack(), neighbour(), return_exceptions=True)
        assert calm is None, calm
        assert time.monotonic() - started < 40 and not [row for row in site.served if row.startswith("POST")]
        if name in {"sockets", "requests", "console"}:
            assert isinstance(hostile, BrowserError), hostile
        await neighbour()
    finally:
        await pool.shutdown()


@pytest.mark.asyncio
async def test_an_isolated_browser_that_takes_the_memory_is_ended_with_all_its_processes(site, monkeypatch):  # noqa: F811
    from backend.app.browser.resources import MIB, SessionLimits
    monkeypatch.setattr(runner.get_settings(), "isolate_target_processes", True)
    monkeypatch.setattr(SessionLimits, "MEMORY", 900 * MIB)
    site.pages["/"] = "<script>const a=[];setInterval(()=>a.push(new Uint8Array(4<<20).fill(1)),20)</script>"
    pool = get_browser_pool()
    spec = BrowserSessionSpec(run_id=uuid4().hex, session_id=uuid4().hex, allowed_primary_hosts={"127.0.0.1:8765"}, record_har=False, record_video=False)
    try:
        started = time.monotonic()
        with pytest.raises(BrowserError):
            async with asyncio.timeout(40), pool.open_session(spec) as session:
                await session.page.goto(ORIGIN + "/")
                for _ in range(100):
                    await session.page.wait_for_timeout(200)
        assert time.monotonic() - started < 30 and session._limits.reached == "memory"
        assert not [process for process in psutil.Process().children(recursive=True) if "chrom" in process.name()]
    finally:
        await pool.shutdown()
