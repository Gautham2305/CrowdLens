"""Personal data on a page never reaches a model prompt or stored evidence, and a workspace can refuse model processing."""
import io
import json
import uuid

import pytest
from backend.app.appintel.intelligence import PRODUCTION_MASTER_PROMPT
from backend.app.auth.service import get_tenant_db_for_auth
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.config import get_settings
from backend.app.db.models import Organization, Run
from backend.app.db.session import get_admin_session, get_db_dependency
from backend.app.evidence.store import evidence_store
from backend.app.llm.gateway import CassetteAdapter, LLMGateway
from backend.app.llm.spending import BudgetExceededError
from backend.app.main import app
from backend.app.orchestrator import runner
from backend.app.perception.serializer import capture_observation
from backend.app.security.redactor import observed_secrets, redact_observed_secrets, redact_text
from backend.tests.test_money_controls import attempt, funded_run
from backend.tests.test_read_guard import ORIGIN, site  # noqa: F401
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from fastapi.routing import APIRoute
from PIL import Image
from sqlalchemy import select, text

PERSON = ("Marisol", "Quintanilla", "marisol.q@brightharbour.io", "(415) 555-0137", "+44 20 7946 0958", "17 Lantern Row", "219-09-9999")
ACCOUNT = """<title>Account of Marisol Quintanilla</title><nav><a href="/">Home</a> <a href="/plans">Plans</a></nav>
<main><h1>Welcome back, Marisol</h1><h2>Contact details</h2>
<p>We write to marisol.q@brightharbour.io and call (415) 555-0137 or +44 20 7946 0958.</p><p>Tax number 219-09-9999</p>
<button type=button>Remove marisol.q@brightharbour.io</button><button type=button></button><a href="tel:+14155550137">Call Marisol Quintanilla</a>
<form><label>Full name <input name=full_name value="Marisol Quintanilla"></label>
<label>Street <input autocomplete=street-address value="17 Lantern Row"></label><label>Note <textarea>Ask for Marisol</textarea></label></form></main>"""
PLANS = """<title>Plans</title><nav><a href="/">Home</a></nav><main><h1>Plans</h1><h2>Studio plan</h2>
<p>Costs $1,200 a year. Order 2026-12-25, reference 20261225101500, build 10.4.12.</p></main>"""


@pytest.mark.parametrize("raw, shown", [
    ("Write to ana.diaz+x@mail.brightharbour.co.uk today", "Write to [EMAIL] today"),
    ("Call 415-555-0137.", "Call [PHONE]."), ("Call +1 (415) 555-0137", "Call [PHONE]"), ("tel:+14155550137", "tel:[PHONE]"),
    ("Ring 020 7946 0958 or 98765 43210", "Ring [PHONE] or [PHONE]"), ("+91 98765 43210", "[PHONE]"), ("SSN 219-09-9999", "SSN [ID_NUMBER]"),
])
def test_contact_details_are_recognised(raw, shown):
    assert redact_text(raw) == shown


@pytest.mark.parametrize("ordinary", [
    "Costs $1,200.00 a year, or 12 x 100", "2026-12-25T10:15:00+00:00", "Version 10.4.12.1", "logo@2x.png", "@scope/pkg@4.1.2",
    "3b241101-e2bb-4255-8caf-4136c566a962", "a" * 20 + "0123456789" * 4, "Room 1200, floors 3-14", "x=120 y=340 width=1024",
    "person@example.com", "visitor@shop.test", "https://shop.test/orders/20261225101500", "192.168.100.200", "1766646455.1234567",
])
def test_ordinary_text_is_left_alone(ordinary):
    assert redact_text(ordinary) == ordinary


@pytest.mark.asyncio
async def test_a_page_with_personal_data_yields_only_placeholders(site):  # noqa: F811
    site.pages["/"] = ACCOUNT
    try:
        with redact_observed_secrets():
            async with get_browser_pool().open_session(BrowserSessionSpec("privacy", "page", allowed_primary_hosts={"127.0.0.1:8765"})) as session:
                await session.page.goto(ORIGIN + "/")
                seen = await capture_observation(session.page)
                everything = repr(seen.model_dump(exclude={"raw_screenshot_png", "som_screenshot_png"}) if hasattr(seen, "model_dump") else vars(seen))
                assert not [value for value in PERSON if value in everything], everything[:3000]
                assert "Welcome back, [PERSONAL]" in seen.headings and "Remove [EMAIL]" in {el.name for el in seen.elements}
                box = await session.page.locator("[name=full_name]").bounding_box()
                picture = Image.open(io.BytesIO(seen.raw_screenshot_png)).convert("RGB")
                assert picture.getpixel((round(box["x"] + box["width"]) - 6, round(box["y"] + box["height"]) - 6)) == (12, 14, 18)

                # What a persona typed is sample data that the platform supplied, so it does not blank the words around it.
                observed_secrets().typed.add("Plans Tester")
                await session.page.locator("[name=full_name]").fill("Plans Tester")
                assert "Plans" in {el.name for el in (await capture_observation(session.page, include_screenshot=False)).elements}
    finally:
        await get_browser_pool().shutdown()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_whole_run_sends_and_stores_no_personal_data(site, workspaces, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(type(get_settings()), "unified_intelligence", property(lambda _: True))
    account = ACCOUNT.replace('href="/"', 'href="/saas"')
    site.pages.update({"/saas": account, "/plans": PLANS.replace('href="/"', 'href="/saas"')})
    _, [(org, project, env, _), _] = workspaces
    prompts = []

    def model(system_prompt, user_text, image_png, **_):
        prompts.append(system_prompt + user_text)
        data = json.loads(user_text[user_text.index("{"):user_text.rindex("}") + 1])
        if system_prompt == PRODUCTION_MASTER_PROMPT:
            goal = data["objectives"][0]
            return {"category": "studio", "purpose": "Serve Marisol Quintanilla", "audience": [], "risks": [], "unknowns": [], "claims": [],
                    "source_states": [goal["source_state"]], "ranked_objective_ids": [goal["id"]], "persona_assignments": [
                        {"slot": 1, "objective_id": goal["id"], "complexity": "simple", "role": "Member", "motivation": "Write to marisol.q@brightharbour.io"}]}
        actions = data.get("actions", {})
        return {"choice": next((key for key, name in actions.items() if name == "Plans"), "finish" if "finish" in actions else "stop"),
                "rationale": "I would ask marisol.q@brightharbour.io about this."}

    async with get_admin_session() as db:
        run = Run(org_id=org, project_id=project, environment_id=env, status="running", agent_count=1, credits_reserved=0)
        db.add(run)
        (await db.get(Organization, org)).credit_balance = 5
        await db.flush()
        run_id = run.id
    try:
        with redact_observed_secrets():
            await runner.execute_full_run(run_id, org_id=org, llm_gateway_override=LLMGateway(adapter=CassetteAdapter(tmp_path / "c", handler=model)),
                                          do_cross_browser=False, do_lighthouse=False)
    finally:
        await get_browser_pool().shutdown()
    assert prompts and any("Plans" in prompt for prompt in prompts)
    async with get_admin_session() as db:
        tables = (await db.scalars(text("""SELECT table_name FROM information_schema.columns WHERE table_schema = 'public' AND column_name = 'run_id'
            AND table_name IN (SELECT tablename FROM pg_tables WHERE schemaname = 'public')"""))).all()
        rows = {table: " ".join((await db.scalars(text(f"SELECT row_to_json(t)::text FROM public.{table} t WHERE run_id = :run"),  # noqa: S608
                                                  {"run": run_id})).all()) for table in tables}
        rows["runs"] = await db.scalar(text("SELECT row_to_json(t)::text FROM public.runs t WHERE id = :run"), {"run": run_id})
        keys = (await db.execute(text("SELECT kind, storage_key FROM public.artifacts WHERE run_id = :run"), {"run": run_id})).all()
        assert (await db.get(Run, run_id)).status == "completed"
    assert rows["findings"] and rows["agent_steps"] and keys
    places = {"prompt": " ".join(prompts), **rows}
    for kind, key in keys:
        if kind not in {"trace", "video"}:  # Raw captures exist only outside production, and nothing serves them there.
            places[f"artifact:{kind}:{key[-8:]}"] = evidence_store().read_bytes(key).decode("utf-8", "ignore")
    leaks = {(place, value) for place, content in places.items() for value in PERSON if value in content}
    assert not leaks


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_workspace_can_refuse_model_processing(workspaces):  # noqa: F811
    client, [(org, project, env, headers), (other, other_project, other_env, _)] = workspaces
    run_id, untouched = await funded_run(org, project, env), await funded_run(other, other_project, other_env)
    await attempt(org, run_id)
    changed = await client.patch("/api/settings/organization", headers=headers, json={"model_processing": False})
    assert changed.status_code == 200 and changed.json() == {"retention_days": 90, "model_processing": False, "evidence_pictures": False}
    with pytest.raises(BudgetExceededError, match="does not allow model processing"):
        await attempt(org, run_id)
    await attempt(other, untouched)
    refused = await client.post("/api/runs", headers=headers, json={"environment_id": str(env), "agent_count": 1})
    assert refused.status_code == 409 and "Model processing is off" in refused.json()["detail"]
    assert (await client.patch("/api/settings/organization", headers=headers, json={"model_processing": True, "retention_days": 30})).json() == {
        "retention_days": 30, "model_processing": True, "evidence_pictures": False}
    async with get_admin_session() as db:
        assert await db.scalar(select(Organization.model_processing).where(Organization.id == org))
    assert uuid.UUID(str(await attempt(org, run_id)))


def test_every_change_is_saved_before_the_answer_leaves():
    """A session that commits after the response would report success for a change that the database then refused."""
    def sessions(dependant):
        for item in dependant.dependencies:
            if item.call in {get_tenant_db_for_auth, get_db_dependency}:
                yield item.scope
            yield from sessions(item)
    routes = [route for entry in app.routes for route in getattr(getattr(entry, "original_router", None), "routes", [entry])]
    scopes = [(route.path, scope) for route in routes if isinstance(route, APIRoute) for scope in sessions(route.dependant)]
    assert len(scopes) > 40 and {scope for _, scope in scopes} == {"function"}
