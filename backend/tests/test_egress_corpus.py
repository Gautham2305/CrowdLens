"""Every way to name a private address, sent through the real proxy and by a real page."""
import base64

import pytest
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.security import ssrf
from backend.app.security.egress_proxy import EgressProxyServer, EgressScopePolicy
from backend.tests.test_hostile_targets import Target, through
from backend.tests.test_read_guard import ORIGIN, site  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.security]

ADDRESSES = [
    "127.0.0.1", "127.1", "2130706433", "0x7f000001", "0177.0.0.1", "0.0.0.0", "10.0.0.5", "172.16.4.12", "192.168.1.10", "100.64.0.1",  # noqa: S104
    "169.254.169.254", "0xa9fea9fe", "2852039166", "198.18.0.1", "224.0.0.1", "240.0.0.1", "255.255.255.255",
    "[::1]", "[::]", "[fe80::1]", "[fc00::1]", "[fd00:ec2::254]", "[ff02::1]", "[::ffff:127.0.0.1]", "[::ffff:a9fe:a9fe]",
    "[64:ff9b::7f00:1]", "[64:ff9b:1::a9fe:a9fe]", "[2002:7f00:1::]", "[2001:0:7f00:1::]", "localhost",
]


async def ask(proxy, run, method, target):
    import asyncio
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
    secret = base64.b64encode(f"{run}:{proxy.password_for(run)}".encode()).decode()
    writer.write(f"{method} {target} HTTP/1.1\r\nHost: x\r\nProxy-Authorization: Basic {secret}\r\n\r\n".encode())
    await writer.drain()
    status = (await reader.readline()).split()
    writer.close()
    return int(status[1]) if len(status) > 1 else 0


async def test_no_spelling_of_a_private_address_passes_even_when_the_scope_lists_it():
    proxy = EgressProxyServer()
    await proxy.start()
    policy = EgressScopePolicy("corpus", set(ADDRESSES) | {f"{host}:{port}" for host in ADDRESSES for port in (80, 443)}, max_requests_per_second=5000)
    proxy.register_run(policy)
    try:
        for host in ADDRESSES:
            assert await ask(proxy, "corpus", "GET", f"http://{host}/") == 403, host
            assert await ask(proxy, "corpus", "CONNECT", f"{host}:443") == 403, host
        assert len(policy.blocked_events) == 2 * len(ADDRESSES)
        for target in ("http://example.com:22/", "http://example.com:5432/", "http://example.com:0/", "ftp://example.com/", "file:///etc/passwd", "http://u:p@example.com/"):
            assert await ask(proxy, "corpus", "GET", target) == 403, target
    finally:
        await proxy.stop()


async def test_a_name_that_changes_its_address_reaches_only_the_address_that_was_checked(monkeypatch):
    answers = [["93.184.216.34"], ["127.0.0.1"], ["93.184.216.34", "10.0.0.1"]]
    opened = []

    def resolve(host, port, **_):
        return [(2, 1, 6, "", (address, port)) for address in answers.pop(0)]

    async def connect(host, port, **_):
        opened.append(host)
        raise OSError("no network in this test")

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", resolve)
    assert ssrf.validate_and_pin_url("http://rebind.test/").pinned_ip == "93.184.216.34"
    for _ in range(2):  # The second answer is private. The third mixes a public and a private address.
        with pytest.raises(ssrf.SSRFBlockedError):
            ssrf.validate_and_pin_url("http://rebind.test/")
    answers[:] = [["93.184.216.34"], ["127.0.0.1"]]
    from backend.app.security import egress_proxy
    proxy = EgressProxyServer()
    await proxy.start()
    proxy.register_run(EgressScopePolicy("rebind", {"rebind.test"}))
    real = egress_proxy.asyncio.open_connection
    try:
        import asyncio
        reader, writer = await real("127.0.0.1", proxy.port)
        monkeypatch.setattr(egress_proxy.asyncio, "open_connection", connect)
        secret = base64.b64encode(f"rebind:{proxy.password_for('rebind')}".encode()).decode()
        writer.write(f"GET http://rebind.test/ HTTP/1.1\r\nProxy-Authorization: Basic {secret}\r\n\r\n".encode())
        await writer.drain()
        await asyncio.wait_for(reader.read(), 10)
        writer.close()
    finally:
        monkeypatch.undo()
        await proxy.stop()
    assert opened == ["93.184.216.34"] and answers == [["127.0.0.1"]]


async def test_a_redirect_to_a_private_address_is_not_followed():
    async def bounce(_target, _head, writer):
        writer.write(b"HTTP/1.1 302 Found\r\nLocation: http://169.254.169.254/latest/meta-data/\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()

    async with Target(bounce) as target:
        proxy = EgressProxyServer()
        await proxy.start()
        policy = EgressScopePolicy("hop", {target.host})
        proxy.register_run(policy)
        await through(proxy, "hop", f"http://{target.host}/")
        assert await ask(proxy, "hop", "GET", "http://169.254.169.254/latest/meta-data/") == 403
        assert [row["reason"] for row in policy.blocked_events] == ["Off-scope egress blocked"]
        await proxy.stop()


async def test_a_page_cannot_open_local_files_browser_pages_or_save_a_download(site, tmp_path):  # noqa: F811
    site.pages["/"] = "<h1>Fine</h1><a id=d download=x.bin href='data:application/octet-stream,abc'>Save</a>"
    pool = get_browser_pool()
    spec = BrowserSessionSpec(run_id="local", session_id="local", allowed_primary_hosts={"127.0.0.1:8765"}, record_har=False, record_video=False)
    try:
        async with pool.open_session(spec) as session:
            await session.page.goto(ORIGIN + "/")
            saved = []
            session.page.on("download", lambda item: saved.append(item))
            for address in ("file:///etc/passwd", "chrome://version", "chrome://settings", "view-source:file:///etc/passwd", "http://127.0.0.1:9222/json/version"):
                await session.page.evaluate("url => { try { location.href = url } catch {} ; try { open(url) } catch {} }", address)
                await session.page.wait_for_timeout(150)
                bodies = [await page.evaluate("document.documentElement.innerText") for page in session.context.pages if page.url.startswith(ORIGIN)]
                assert not any("root:" in body or "webSocketDebuggerUrl" in body for body in bodies)
                assert not any(page.url.startswith(("file:", "chrome://version", "chrome://settings")) for page in session.context.pages), address
            await session.page.click("#d")
            await session.page.wait_for_timeout(300)
            for item in saved:
                assert await item.failure()
    finally:
        await pool.shutdown()
