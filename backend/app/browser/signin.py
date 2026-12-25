"""Sign in with the test account that an owner stored, then lend that session to the read-only visits of one run.

The orchestrator does this without a model. The password goes from the vault into the owner's own form and nowhere
else. The session stays in the memory of the worker. This is the only form that a read-only run ever submits.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError
from playwright.async_api import Page

from backend.app.security.redactor import observed_secrets
from backend.app.stops import RunStopped

# Many sites issue a session that lasts minutes and renew it with a request that a read-only visit may not send.
RENEW_AFTER_SECONDS = 15 * 60
FORM_SECONDS = 15
_SECRET = re.compile(r"sess|sid\b|auth|token|jwt|secret|credential|refresh|csrf|xsrf|key", re.IGNORECASE)

# Finds the fields by what they are for. The nearest text field before the password is the user name.
_FIELDS = """() => {
  const shown = el => { const box = el.getBoundingClientRect(), style = getComputedStyle(el);
    return box.width > 1 && box.height > 1 && style.visibility !== 'hidden' && style.display !== 'none' && !el.disabled && !el.readOnly; };
  const all = [...document.querySelectorAll('input')].filter(shown);
  const about = el => [el.name, el.id, el.autocomplete, el.placeholder, el.getAttribute('aria-label'), ...[...(el.labels || [])].map(l => l.textContent)].join(' ').toLowerCase();
  const text = all.filter(el => ['text', 'email', 'tel'].includes(el.type));
  const secret = all.find(el => el.type === 'password' && el.autocomplete !== 'new-password') || all.find(el => el.type === 'password');
  const near = secret ? text.filter(el => el.compareDocumentPosition(secret) & Node.DOCUMENT_POSITION_FOLLOWING && (!secret.form || el.form === secret.form)) : text;
  const named = near.filter(el => /user|e-?mail|login|account|identifier|phone/.test(about(el)));
  const user = named.at(-1) || (secret ? near.at(-1) : undefined);
  document.querySelectorAll('[data-cl-signin]').forEach(el => el.removeAttribute('data-cl-signin'));
  user?.setAttribute('data-cl-signin', 'user');
  secret?.setAttribute('data-cl-signin', 'secret');
  const form = (secret || user)?.form;
  const buttons = [...(form || document).querySelectorAll('button, input[type=submit], [role=button]')].filter(el => shown(el) && !el.disabled);
  const label = el => (el.innerText || el.value || el.getAttribute('aria-label') || '').trim();
  const press = buttons.find(el => el.type === 'submit' && el.form === form && form) ||
    buttons.find(el => /^(log ?in|sign ?in|continue|next|submit|enter)\\b/i.test(label(el)));
  press?.setAttribute('data-cl-signin', 'press');
  return {user: !!user, secret: !!secret, press: !!press, passwords: all.filter(el => el.type === 'password').length};
}"""


def _values(node: Any, name: str = "") -> Iterator[tuple[str, str]]:
    """Every named text inside stored browser state, including JSON kept as text."""
    if isinstance(node, dict):
        if isinstance(node.get("name"), str) and "value" in node:
            yield from _values(node["value"], f"{name} {node['name']}")
        else:
            for key, value in node.items():
                yield from _values(value, f"{name} {key}")
    elif isinstance(node, list):
        for value in node:
            yield from _values(value, name)
    elif isinstance(node, str) and node:
        if node[0] in "{[":
            try:
                yield from _values(json.loads(node), name)
                return
            except ValueError:
                pass
        yield name, node


def remember_secrets(state: dict[str, Any]) -> None:
    """Add the session's own values to the run's registry, so no evidence, prompt or log can repeat them."""
    known = observed_secrets()
    for cookie in state["storage"].get("cookies", []):
        known.add(cookie["name"], cookie["value"])
    for name, value in _values([state["storage"].get("origins", []), state["session"]]):
        if (_SECRET.search(name) or value.startswith("eyJ")) and "://" not in value and not re.search(r"\s", value):
            known.add("token", value)


@dataclass
class StoredAccount:
    """One stored account during one run."""

    alias: str
    login_url: str
    entry_url: str
    username: str = field(repr=False)
    password: str = field(repr=False)
    run_id: str
    hosts: frozenset[str]
    signed_in: int = 0
    _state: dict[str, Any] | None = field(default=None, repr=False)
    _since: float = 0.0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def __post_init__(self) -> None:
        observed_secrets().add_exact(self.password)
        if not self.username.isalpha() and len(self.username) >= 6:
            observed_secrets().add_exact(self.username)

    async def state(self) -> dict[str, Any]:
        async with self._lock:
            if self._state is None or time.monotonic() - self._since > RENEW_AFTER_SECONDS:
                token = account.set(None)  # The sign-in visit itself starts without a session.
                try:
                    self._state = await self._sign_in()
                finally:
                    account.reset(token)
                self._since = time.monotonic()
                self.signed_in += 1
                remember_secrets(self._state)
            return self._state

    def _stop(self, why: str) -> RunStopped:
        return RunStopped(f"CrowdLens could not sign in with the test account “{self.alias}”. {why}")

    async def _sign_in(self) -> dict[str, Any]:
        from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool

        spec = BrowserSessionSpec(run_id=self.run_id, session_id=f"signin-{self.signed_in}", read_only=False, sign_in=self.login_url,
                                  allowed_primary_hosts=set(self.hosts), record_har=False, record_video=False)
        try:
            async with asyncio.timeout(120):
                async with get_browser_pool().open_session(spec) as session:
                    state = await self._fill(session.page, spec)
                return await self._check(state)
        except (BrowserError, TimeoutError) as error:
            raise self._stop("The sign-in page did not load or did not answer in time.") from error

    async def _fill(self, page: Page, spec: Any) -> dict[str, Any]:
        response = await page.goto(self.login_url, wait_until="domcontentloaded", timeout=30_000)
        if response is not None and response.status >= 400:
            raise self._stop(f"The sign-in page answered with HTTP {response.status}.")
        found = await self._fields(page, lambda row: row["user"] or row["secret"])
        if not found["user"] and not found["secret"]:
            raise self._stop("No sign-in form was found at the stored address.")
        before = await self._stored(page)
        if found["user"]:
            await page.fill("[data-cl-signin=user]", self.username)
        if not found["secret"]:
            # Some sites ask for the name first and for the password on the next screen.
            await self._send(page, spec, "user", self.username)
            found = await self._fields(page, lambda row: row["secret"])
            if not found["secret"]:
                raise self._stop("The site did not ask for a password after the user name. Links by email, "
                                 "single sign-on and one-time codes are not supported.")
        await page.fill("[data-cl-signin=secret]", self.password)
        await self._send(page, spec, "secret", self.password)
        left = await self._fields(page, lambda row: not row["passwords"])
        if left["passwords"]:
            raise self._stop("The site still asked for the password afterwards. Check the stored name and password.")
        after = await self._stored(page)
        if after == before:
            raise self._stop("The site did not start a session. A one-time code or a robot check may be required.")
        return after

    async def _check(self, state: dict[str, Any]) -> dict[str, Any]:
        """Open the entry page as any persona would, in a visit that reads only."""
        from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool

        spec = BrowserSessionSpec(run_id=self.run_id, session_id=f"signed-in-{self.signed_in}", storage_state=state["storage"],
                                  allowed_primary_hosts=set(self.hosts), record_har=False, record_video=False)
        async with get_browser_pool().open_session(spec) as session:
            if script := restore_session_storage(state):
                await session.context.add_init_script(script)
            page = session.page
            await page.goto(self.entry_url, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(500)
            if (await self._fields(page, lambda row: not row["passwords"], 5))["passwords"]:
                raise self._stop("The entry page still showed a sign-in form afterwards.")
            return await self._stored(page)

    @staticmethod
    async def _fields(page: Page, wanted: Any, seconds: float = FORM_SECONDS) -> dict[str, Any]:
        """Read the form until it has what is wanted. A page that is moving to the next one has no document to read."""
        row: dict[str, Any] = {"user": False, "secret": False, "press": False, "passwords": 1}
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                row = await page.evaluate(_FIELDS)
                if wanted(row):
                    # Twice, because a single-page application may empty the screen before it shows an error.
                    await page.wait_for_timeout(400)
                    row = await page.evaluate(_FIELDS)
                    if wanted(row):
                        break
            except BrowserError:
                pass
            await page.wait_for_timeout(200)
        return row

    @staticmethod
    async def _send(page: Page, spec: Any, name: str, typed: str) -> None:
        """Press Enter as a person would, and use the button only when that sent nothing."""
        address = page.url
        spec.typed, spec.submit_from = typed, address
        await page.press(f"[data-cl-signin={name}]", "Enter")
        for _ in range(15):
            await asyncio.sleep(0.1)
            if spec.typed is None or page.url != address:
                return
        button = page.locator("[data-cl-signin=press]")
        if await button.count() and await page.locator(f"[data-cl-signin={name}]").count():
            await button.click(timeout=5000)

    async def _stored(self, page: Page) -> dict[str, Any]:
        session = await page.evaluate("() => Object.fromEntries(Object.entries(sessionStorage))")
        return {"storage": await page.context.storage_state(indexed_db=True), "session": session,
                "host": (urlsplit(page.url).netloc or "").lower()}


def restore_session_storage(state: dict[str, Any]) -> str | None:
    """Playwright carries cookies, local storage and databases. Session storage needs a script on the same host."""
    if not state["session"]:
        return None
    rows, host = (json.dumps(value).replace("</", "<\\/") for value in (state["session"], state["host"]))
    return f"if (location.host === {host} && !sessionStorage.length) for (const [k, v] of Object.entries({rows})) sessionStorage.setItem(k, v);"


account: ContextVar[StoredAccount | None] = ContextVar("stored_account", default=None)


def forgets_account[**P, T](work: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
    """End the session with the work, whoever calls it next in the same task."""
    @wraps(work)
    async def inner(*args: P.args, **kwargs: P.kwargs) -> T:
        token = account.set(None)
        try:
            return await work(*args, **kwargs)
        finally:
            account.reset(token)
    return inner
