"""Signing in with a stored test account: what the site receives, what every visit gets, and where the secrets never go."""
import asyncio
import json
import logging
import secrets
import threading
from datetime import UTC, datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs
from uuid import uuid4

import pytest
from backend.app import main
from backend.app.appintel.explorer import entry_problem
from backend.app.browser import signin
from backend.app.browser.capabilities import authorized_reads, read_scope
from backend.app.browser.guard import carries
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.db.models import CredentialSet, DomainVerification, Environment, Organization, Run
from backend.app.db.session import get_admin_session
from backend.app.evidence.store import evidence_store
from backend.app.llm.gateway import CassetteAdapter, LLMGateway
from backend.app.orchestrator import runner
from backend.app.orchestrator.queue import DurableJobQueue
from backend.app.security.redactor import redact_observed_secrets, redact_text
from backend.app.security.vault import encrypt_secret
from backend.app.stops import INTERNAL, RunStopped
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401
from backend.tests.test_service_boundaries import sign_in_as
from sqlalchemy import text

ORIGIN, NAME, PASSWORD = "http://127.0.0.1:8765", "qa.member@brightharbour.io", "Harbour-Canary-7719"
ONE_STEP = '<h1>Welcome back</h1><form method=post action=/login><label>Search<input name=q></label><label>Email<input name=email type=email></label><label>Password<input name=password type=password></label><button>Log in</button></form>'
APP = """<title>Studio</title><h1>Dashboard</h1><nav><a href=/>Home</a> <a href=/invoices>Invoices</a> <a href=/logout>Log out</a></nav><p>Three open invoices for your studio.</p>
<form method=post action=/invoices/new><button>Create invoice</button></form><script>fetch('/api/refresh',{method:'POST'}).catch(()=>{})</script>"""


@pytest.fixture
def members():
    """A site that shows its product only to a browser with a session it issued."""
    class State:
        served: list[tuple[str, str, bool]] = []
        asked: list[str] = []
        sessions: set[str] = set()
        login = ONE_STEP
        accept = True
        moved: dict[str, str] = {}
        pages = {"/": APP, "/invoices": "<title>Invoices</title><h1>Invoices</h1><p>Invoice 41 is overdue.</p><a href=/>Home</a>"}

    state = State()
    state.served, state.asked, state.sessions, state.pages = [], [], set(), dict(State.pages)

    class Handler(BaseHTTPRequestHandler):
        def answer(self, status, body="", **headers):
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.send_header("Content-Type", "text/javascript" if self.path.endswith(".js") else "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def handle_any(self):
            cookie = SimpleCookie(self.headers.get("cookie", "")).get("member_session")
            known = bool(cookie and cookie.value in state.sessions)
            form = {key: value[0] for key, value in parse_qs(self.rfile.read(int(self.headers.get("content-length") or 0)).decode()).items()}
            path = self.path.split("?")[0]
            state.served.append((self.command, path, known))
            state.asked.append(self.path)
            if path in {"/login", "/login/password"} and self.command == "GET":
                self.answer(200, state.login if path == "/login" else ONE_STEP.replace("name=email type=email", "name=hidden type=hidden"))
            elif path == "/login" and self.command == "POST":
                if state.accept and form.get("password") == PASSWORD and form.get("email", NAME) == NAME:
                    token = secrets.token_urlsafe(24)
                    state.sessions.add(token)
                    self.answer(303, Location="/", Set_Cookie=f"member_session={token}; HttpOnly; Path=/")
                else:
                    # A careless site repeats what was typed.
                    self.answer(200, f"<p>Wrong password: {form.get('password')} for {form.get('email')}</p>" + state.login)
            elif path in state.moved:
                self.answer(302, Location=state.moved[path])
            elif path == "/logout":
                state.sessions.clear()
                self.answer(303, Location="/login")
            elif not known:
                self.answer(303, Location="/login")
            else:
                self.answer(200 if path in state.pages else 404, state.pages.get(path, ""))
        do_GET = do_POST = do_PUT = do_DELETE = handle_any

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 8765), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield state
    server.shutdown()
    server.server_close()


def stored(password=PASSWORD, login="/login"):
    return signin.StoredAccount(alias="QA member", login_url=ORIGIN + login, entry_url=ORIGIN + "/", username=NAME, password=password,
                                run_id=uuid4().hex, hosts=frozenset({"127.0.0.1:8765"}))


def visit(**more):
    return BrowserSessionSpec(run_id=uuid4().hex, session_id=uuid4().hex, allowed_primary_hosts={"127.0.0.1:8765"}, record_har=False, record_video=False, **more)


@pytest.mark.asyncio
async def test_one_form_is_sent_and_every_visit_is_signed_in_but_still_read_only(members, monkeypatch):
    try:
        with redact_observed_secrets(), authorized_reads(read_scope(ORIGIN + "/", (), {"prefixes": ["/"]})):
            held = stored()
            signin.account.set(held)
            for _ in range(2):
                async with get_browser_pool().open_session(visit()) as session:
                    await session.page.goto(ORIGIN + "/")
                    assert await session.page.inner_text("h1") == "Dashboard"
                    # The visit cannot press on: a form, a script and a sign-out link all stay without effect.
                    await session.page.click("button")
                    await session.page.wait_for_timeout(200)
                    await session.page.goto(ORIGIN + "/")
                    await session.page.click("text=Log out", timeout=3000)
                    await session.page.wait_for_timeout(200)
            sent = [row[:2] for row in members.served if row[0] == "POST"]
            assert sent == [("POST", "/login")] and held.signed_in == 1
            assert not [row for row in members.served if row[1] == "/logout"]
            token = next(iter(members.sessions))
            assert token not in redact_text(f"seen {token} and {PASSWORD}") and PASSWORD not in redact_text(f"seen {PASSWORD}")
            assert PASSWORD not in repr(held) and NAME not in repr(held)
            # An old session is replaced before the next visit, because a site may end it at any time.
            monkeypatch.setattr(signin, "RENEW_AFTER_SECONDS", 0)
            async with get_browser_pool().open_session(visit()) as session:
                await session.page.goto(ORIGIN + "/invoices")
                assert await session.page.inner_text("h1") == "Invoices"
            assert held.signed_in == 2
    finally:
        signin.account.set(None)
        await get_browser_pool().shutdown()


@pytest.mark.asyncio
async def test_other_ways_to_ask_and_to_remember(members):
    two_steps = '<form action=/login/password><label>Email<input name=user type=email></label><button>Next</button></form>'
    page_app = """<div id=app></div><script>
      const draw = html => app.innerHTML = html;
      draw('<input type=email placeholder=Email><input type=password placeholder=Password><div role=button tabindex=0 id=go>Sign in</div>');
      go.onclick = async () => {
        const body = new URLSearchParams({password: document.querySelector('[type=password]').value});
        await fetch('/login', {method: 'POST', body, redirect: 'manual'});
        localStorage.setItem('profile', JSON.stringify({accessToken: 'opaque-token-5512-aa', theme: 'dark-theme-classic'}));
        sessionStorage.setItem('tab', 'kept-for-this-tab');
        draw('<h1>Signed in</h1>');
      };</script>"""
    try:
        for login in (two_steps, page_app):
            members.login = login
            members.served.clear()
            with redact_observed_secrets() as known:
                held = stored()
                state = await held.state()
                assert any(cookie["name"] == "member_session" for cookie in state["storage"]["cookies"]), login
                assert [row[:2] for row in members.served if row[0] == "POST"] == [("POST", "/login")]
                if login is page_app:
                    assert "opaque-token-5512-aa" in known.values and "dark-theme-classic" not in known.values
                    signin.account.set(held)
                    async with get_browser_pool().open_session(visit()) as session:
                        await session.page.goto(ORIGIN + "/")
                        assert await session.page.evaluate("[localStorage.profile.length > 9, sessionStorage.tab]") == [True, "kept-for-this-tab"]
    finally:
        signin.account.set(None)
        await get_browser_pool().shutdown()


@pytest.mark.asyncio
async def test_the_pages_after_a_sign_in_cannot_use_the_new_session_to_change_anything(members):
    members.pages |= {"/": """<title>Studio</title><h1>Dashboard</h1><img src=/logout><img src=/hop><script>
        fetch('/invoices/41/delete'); fetch('/invoices/new', {method: 'POST'}); fetch('/admin/export');
        fetch('/login?action=delete'); fetch('/profile?code=1&action=delete'); new SharedWorker('/worker.js');</script><iframe src=/logout></iframe>""",
        "/worker.js": "fetch('/from-worker', {method: 'POST'}); fetch('/invoices/42/delete');", "/invoices": "<h1>Invoices</h1>"}
    # A page that a guard sees as harmless, and that sends the browser on to a change.
    members.moved = {"/hop": "/logout"}
    try:
        with redact_observed_secrets(), authorized_reads(read_scope(ORIGIN + "/", (), {"prefixes": ["/"], "exclusions": ["/admin"]})):
            state = await stored().state()
        assert any(cookie["name"] == "member_session" for cookie in state["storage"]["cookies"])
        paths = [row[1] for row in members.served]
        assert "/hop" in paths and "/worker.js" in paths, "the page has to try"
        assert not {"/logout", "/invoices/41/delete", "/invoices/42/delete", "/admin/export"} & set(paths)
        assert not [path for path in members.asked if "action=delete" in path]
        assert [row[:2] for row in members.served if row[0] == "POST"] == [("POST", "/login")]
    finally:
        await get_browser_pool().shutdown()


@pytest.mark.asyncio
async def test_a_sign_in_page_cannot_send_its_own_requests_beside_the_form(members):
    members.login = ONE_STEP + """<script>document.forms[0].onsubmit = async event => {
        event.preventDefault();
        const typed = new URLSearchParams(new FormData(event.target)), send = (path, method, body) => fetch(path, {method, body}).catch(() => 0);
        await Promise.all([send('/invoices/new', 'POST'), send('/invoices/41', 'DELETE'), send('/invoices/41', 'PUT', typed)]);
        await send('/login', 'POST', typed);
        await Promise.all([send('/invoices/new', 'POST'), send('/invoices/new', 'POST', typed), send('/invoices/41', 'DELETE')]);
        location.href = '/';
    };</script>"""
    try:
        with redact_observed_secrets():
            state = await stored().state()
        assert any(cookie["name"] == "member_session" for cookie in state["storage"]["cookies"])
        assert [row[:2] for row in members.served if row[0] != "GET"] == [("POST", "/login")]
    finally:
        await get_browser_pool().shutdown()


@pytest.mark.parametrize(("body", "found"), [
    (b"email=a%40b.io&password=p%C3%A4ss+%22w%22%7E%261", True), ('{"password":"p\u00e4ss \\"w\\"~&1"}'.encode(), True),
    (b'{"password":"p\\u00e4ss \\"w\\"~&1"}', True), ('--b\r\n\r\np\u00e4ss "w"~&1\r\n--b--'.encode(), True),
    (b"email=a%40b.io", False), (b"", False), (None, False)])
def test_the_form_is_known_by_what_was_typed(body, found):
    assert carries(body, 'p\u00e4ss "w"~&1') is found


@pytest.mark.asyncio
async def test_a_failed_sign_in_says_what_to_check_and_never_what_was_typed(members, monkeypatch):
    monkeypatch.setattr(signin, "FORM_SECONDS", 2)
    code = '<form method=post action=/login><input name=email type=email><input name=password type=password><button>Go</button></form>'
    cases = [("wrong-password-1", ONE_STEP, "/login", "still asked for the password"), (PASSWORD, "<h1>Nothing here</h1>", "/login", "No sign-in form"),
             (PASSWORD, '<form action=/login><input name=user type=email><button>Next</button></form>', "/login", "single sign-on"),
             ("wrong-password-1", code, "/login", "Check the stored name")]
    try:
        for password, login, path, words in cases:
            members.login = login
            with redact_observed_secrets(), pytest.raises(RunStopped) as stop:
                await stored(password, path).state()
            assert words in str(stop.value) and "QA member" in str(stop.value)
            assert password not in str(stop.value) and NAME not in str(stop.value)
    finally:
        await get_browser_pool().shutdown()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_signed_in_run_leaves_no_secret_behind(members, workspaces, tmp_path, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(type(runner.get_settings()), "unified_intelligence", property(lambda _: True))
    caplog.set_level(logging.DEBUG)
    members.pages["/saas"] = APP + f"<p>Signed in with {NAME}</p>"
    _, [(org, project, env, _), _] = workspaces
    prompts = []

    def model(system_prompt, user_text, image_png, **_):
        prompts.append(system_prompt + user_text)
        data = json.loads(user_text[user_text.index("{"):user_text.rindex("}") + 1])
        if "objectives" in data:
            goal = data["objectives"][0]
            return {"category": "studio", "purpose": "Manage invoices", "audience": [], "risks": [], "unknowns": [], "claims": [],
                    "source_states": [goal["source_state"]], "ranked_objective_ids": [goal["id"]], "persona_assignments": [
                        {"slot": 1, "objective_id": goal["id"], "complexity": "simple", "role": "Member", "motivation": "Check invoices"}]}
        actions = data.get("actions", {})
        return {"choice": next((key for key, name in actions.items() if name == "Invoices"), "finish" if "finish" in actions else "stop"), "rationale": "I look for invoices."}

    async with get_admin_session() as db:
        environment = await db.get(Environment, env)
        environment.is_verified, environment.observe_scope = True, {"prefixes": ["/"]}
        db.add(DomainVerification(org_id=org, environment_id=env, status="verified", verified_at=datetime.now(UTC),
                                  target_host=environment.origin_host, method="dns_txt", token=uuid4().hex))
        db.add(CredentialSet(org_id=org, environment_id=env, alias="QA member", login_url=ORIGIN + "/login", auth_context_hash="a" * 64,
                             username_ciphertext=encrypt_secret(org, NAME), password_ciphertext=encrypt_secret(org, PASSWORD)))
        run = Run(org_id=org, project_id=project, environment_id=env, status="running", agent_count=1, credits_reserved=0)
        db.add(run)
        (await db.get(Organization, org)).credit_balance = 5
        await db.flush()
        run_id = run.id
    try:
        with redact_observed_secrets(), authorized_reads(read_scope(ORIGIN + "/saas", (), {"prefixes": ["/"]})):
            await runner.execute_full_run(run_id, org_id=org, llm_gateway_override=LLMGateway(adapter=CassetteAdapter(tmp_path / "c", handler=model)),
                                          do_cross_browser=False, do_lighthouse=False)
            assert signin.account.get() is None
    finally:
        await get_browser_pool().shutdown()
    assert [row for row in members.served if row[0] == "POST"] and {row[1] for row in members.served if row[0] == "POST"} == {"/login"}
    assert any("Invoices" in prompt for prompt in prompts), "personas have to see the product, not the sign-in page"
    async with get_admin_session() as db:
        done = await db.get(Run, run_id)
        assert done.status == "completed" and done.summary_json["signed_in_as"] == "QA member"
        tables = (await db.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))).all()
        rows = {table: " ".join((await db.scalars(text(f"SELECT row_to_json(t)::text FROM public.{table} t"))).all()) for table in tables}  # noqa: S608
        keys = (await db.scalars(text("SELECT storage_key FROM public.artifacts WHERE run_id = :run"), {"run": run_id})).all()
    assert rows["agent_steps"] and keys
    places = {"prompts": " ".join(prompts), "logs": caplog.text, **rows}
    for key in keys:
        places[key[-8:]] = evidence_store().read_bytes(key).decode("utf-8", "ignore")
    secret = {PASSWORD, NAME, *members.sessions}
    assert not {(place, value[:6]) for place, content in places.items() for value in secret if value in content}


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_run_that_cannot_sign_in_costs_nothing_and_tells_the_customer_why(members, workspaces, monkeypatch):  # noqa: F811
    monkeypatch.setattr(signin, "FORM_SECONDS", 1)
    client, [(org, _, env, headers), _] = workspaces
    async with get_admin_session() as db:
        environment = await db.get(Environment, env)
        environment.is_verified = True
        db.add(DomainVerification(org_id=org, environment_id=env, status="verified", verified_at=datetime.now(UTC),
                                  target_host=environment.origin_host, method="dns_txt", token=uuid4().hex))
    path = f"/api/environments/{env}/credentials"
    account = {"alias": "QA member", "username": NAME, "password": "wrong-password-1", "login_url": ORIGIN + "/login"}
    owner = await sign_in_as(org, "owner")
    for elsewhere in ("https://login.example.com/", "http://127.0.0.1:9999/login", "https://127.0.0.1:8765/login", "javascript:alert(1)"):
        assert (await client.post(path, headers=owner, json={**account, "login_url": elsewhere})).status_code == 422, elsewhere
    assert (await client.post(path, headers=owner, json=account)).status_code == 200

    async def work():
        run = await client.post("/api/runs", headers=headers, json={"environment_id": str(env), "agent_count": 2})
        assert run.status_code == 200, run.text
        queue = DurableJobQueue(worker_id="sign-in")
        queue.register_handler("execute_run", main._handle_execute_run)
        queue.start_background()
        try:
            async with asyncio.timeout(90):
                while (row := (await client.get(f"/api/runs/{run.json()['id']}", headers=headers)).json())["status"] in {"queued", "running"}:  # noqa: ASYNC110
                    await asyncio.sleep(0.3)
        finally:
            await queue.stop_background()
        return row

    try:
        failed = await work()
        assert failed["status"] == "failed" and failed["credits_settled"] == 0
        assert "QA member" in failed["summary"]["stopped_reason"] and "wrong-password-1" not in json.dumps(failed)
        assert not [row for row in members.served if row[1] == "/saas"], "no persona may start"
        stored_id = (await client.get(path, headers=headers)).json()[0]["id"]
        assert (await client.delete(f"{path}/{stored_id}", headers=owner)).status_code == 200
        members.login = ""

        async def stop(*_, **__):
            raise RuntimeError(f"private detail {PASSWORD}")

        monkeypatch.setattr(main, "execute_full_run", stop)
        broken = await work()
        assert broken["status"] == "failed" and broken["summary"]["stopped_reason"] == INTERNAL
    finally:
        await get_browser_pool().shutdown()
    async with get_admin_session() as db:
        assert (await db.get(Organization, org)).credit_balance == 3


@pytest.mark.parametrize(("reason", "words"), [("Navigation returned HTTP 503", "answered with HTTP 503"), ("Bot protection detected (cloudflare)", "robot check"),
                                               ("Navigation error: Page.goto: net::ERR at http://x/?token=1", "did not open"), ("", "did not open")])
def test_an_entry_page_that_cannot_be_read_is_explained(reason, words):
    assert words in entry_problem(reason) and "token" not in entry_problem(reason)
