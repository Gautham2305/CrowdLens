"""Targets that send too much, hold connections open, or hand out credentials during a visit."""
import asyncio
import json
import time

import pytest
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.llm.gateway import CassetteAdapter, LLMGateway
from backend.app.perception.serializer import capture_observation
from backend.app.security.egress_proxy import EgressProxyServer, EgressScopePolicy
from backend.app.security.redactor import ObservedSecrets, redact_evidence, redact_observed_secrets
from pydantic import BaseModel

pytestmark = pytest.mark.asyncio


class Target:
    """A raw server, because the point is what happens outside well-formed HTTP."""

    def __init__(self, behave):
        self.behave, self.sent, self.open = behave, 0, 0

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 8765)
        self.host = "127.0.0.1:8765"
        return self

    async def __aexit__(self, *_):
        self.server.close()

    async def serve(self, reader, writer):
        self.open += 1
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            await self.behave(self, head.decode(), writer)
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            self.open -= 1
            writer.close()

    async def flood(self, _head, writer):
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n\r\n")
        while True:
            writer.write(b"x" * 65536)
            await writer.drain()
            self.sent += 65536


async def through(proxy, run, url):
    import base64
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
    secret = base64.b64encode(f"{run}:{proxy.password_for(run)}".encode()).decode()
    writer.write(f"GET {url} HTTP/1.1\r\nHost: x\r\nProxy-Authorization: Basic {secret}\r\n\r\n".encode())
    await writer.drain()
    size = 0
    try:
        while data := await reader.read(65536):
            size += len(data)
    except OSError:
        pass
    writer.close()
    return size


async def test_an_endless_body_stops_at_the_connection_and_session_budgets():
    noted = []
    async with Target(Target.flood) as target:
        proxy = EgressProxyServer()
        await proxy.start()
        policy = EgressScopePolicy("flood", {target.host}, download_budget=5_000_000, connection_budget=2_000_000, on_limit=noted.append)
        proxy.register_run(policy)
        url = f"http://{target.host}/"
        assert await through(proxy, "flood", url) <= 2_000_000 and noted == ["response_bytes"] and not policy.aborted
        await asyncio.gather(*(through(proxy, "flood", url) for _ in range(4)))
        assert policy.aborted and noted == ["response_bytes", "session_bytes"]
        assert await through(proxy, "flood", url) < 1000  # A refusal, not content.
        await asyncio.sleep(.1)
        assert target.open == 0
        await proxy.stop()


async def test_a_thousand_held_connections_leave_the_worker_responsive():
    async def drip(_target, _head, writer):
        writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
        while True:
            writer.write(b".")
            await writer.drain()
            await asyncio.sleep(.2)

    async with Target(drip) as target:
        proxy = EgressProxyServer()
        await proxy.start()
        policy = EgressScopePolicy("drip", {target.host}, max_requests_per_second=5000, connection_seconds=1.5)
        proxy.register_run(policy)
        calls = [asyncio.create_task(through(proxy, "drip", f"http://{target.host}/")) for _ in range(1000)]
        delays, peak, began = [], 0, time.perf_counter()
        while not all(call.done() for call in calls):
            started = time.perf_counter()
            await asyncio.sleep(.02)
            delays.append(time.perf_counter() - started)
            assert proxy._visits["drip"] <= 128
            # Later the site still holds visits that the proxy has already ended, because it notices only when it writes again.
            if time.perf_counter() - began < 1.2:
                peak = max(peak, target.open)
            assert len(delays) < 1000
        assert 0 < peak <= 128 and policy.limits == {"connection_count", "connection_time"}
        assert sorted(delays)[int(len(delays) * .95)] < .5
        await proxy.stop()


async def test_values_that_a_target_issues_never_reach_a_prompt_or_the_evidence():
    session, csrf, stored = "s3cr3t-Session%2FValue-81723", "csrf-9f8e7d6c5b4a", "eyJhbGciOiJub25lIn0.e30.zz"

    async def page(_target, head, writer):
        body = (f"<title>Hi</title><meta name=csrf-token content={csrf}><h1>Account {csrf}</h1><p>Debug: s3cr3t-Session/Value-81723</p>"
                f"<p>Theme preference: midnight-blue</p><p id=t></p><button>Copy {stored}</button><script>localStorage.setItem('auth_token','{stored}');"
                f"console.log('{stored}');t.textContent=document.cookie;setTimeout(()=>{{throw Error('bad {csrf}')}})</script>").encode()
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nSet-Cookie: sid={session}; Path=/\r\nSet-Cookie: theme=midnight-blue\r\n"
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        await writer.drain()

    class Reply(BaseModel):
        ok: bool

    prompts = []

    class Adapter(CassetteAdapter):
        def __init__(self):
            pass

        async def complete(self, **request):
            prompts.append(json.dumps({k: str(v) for k, v in request.items()}))
            raise RuntimeError("synthetic stop")

    async with Target(page) as target:
        pool = get_browser_pool()
        try:
            with redact_observed_secrets():
                spec = BrowserSessionSpec("secrets", "secrets", allowed_primary_hosts={target.host}, record_har=False, record_video=False)
                async with pool.open_session(spec) as visit:
                    for _ in range(2):
                        await visit.page.goto(f"http://{target.host}/")
                        await visit.settle()
                    seen = await capture_observation(visit.page)
                    evidence = json.dumps(redact_evidence({
                        "observation": seen.model_dump(mode="json", exclude={"screenshot_bytes", "som_screenshot_bytes"}) if hasattr(seen, "model_dump")
                        else {k: str(v) for k, v in vars(seen).items()},
                        "console": visit.console_events, "errors": visit.page_errors}))
                gateway = LLMGateway(adapter=Adapter())
                with pytest.raises(Exception):  # noqa: B017 - only the captured prompt matters
                    await gateway.generate_structured(tier="fast", bucket="inference", system_prompt="s", schema_model=Reply,
                                                      user_text=f"{seen.visible_text} {session} {csrf} {stored}")
        finally:
            await pool.shutdown()
    for value in (session, "s3cr3t-Session/Value-81723", csrf, stored):
        assert value not in evidence and value not in "".join(prompts)
    assert prompts and "midnight-blue" in evidence and "REDACTED" in evidence


async def test_ordinary_cookie_values_are_not_treated_as_secrets():
    learned = ObservedSecrets()
    learned.from_headers({"cookie": "lang=en-GB; _ga=GA1.2.1234567890.1234567890; cart=3"}, {"set-cookie": "sid=true\nview=grid"})
    assert not learned.values
