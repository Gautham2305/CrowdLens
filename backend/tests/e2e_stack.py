"""The product as separate processes on loopback, for the browser tests: API, worker, a target site and scripted model answers.

scripts/e2e.sh starts it. It refuses to run outside a test database, and it holds no provider key.
"""
import asyncio
import contextlib
import json
import os
import signal
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from backend.app.config import get_settings
from backend.app.db.models import Membership, User
from backend.app.db.session import get_admin_session
from backend.tests.worker_drill import drill
from sqlalchemy import select, update

ROOT = Path(__file__).resolve().parents[2]
TARGET, CONTROL = 8765, 8766
SHELL = "<!doctype html><html lang='en'><head><title>{title}</title><meta name='viewport' content='width=device-width'></head><body>{body}</body></html>"
SITE = {
    "/saas": SHELL.format(title="Parcel desk", body="""<main><h1>Parcel desk</h1><nav><a href='/guide'>Collection guide</a>
        <a href='/prices'>Prices</a></nav><img src='/logo.png' width='80' height='40'>
        <button onclick="window.parcelStatus()">Check a parcel</button></main>"""),
    "/guide": SHELL.format(title="Collection guide", body="<main><h1>Collection guide</h1><p>Parcel collection opens at 08:35.</p></main>"),
}


class Target(BaseHTTPRequestHandler):
    """The customer's site. PUT stands for the customer who uploads the ownership file."""
    protocol_version = "HTTP/1.1"
    pages = dict(SITE)

    def reply(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        body = self.pages.get(self.path.split("?")[0])
        kind = "text/plain" if self.path.endswith(".txt") else "text/html; charset=utf-8"
        self.reply(200 if body else 404, (body or "<h1>Not found</h1>").encode(), kind)

    def do_PUT(self) -> None:
        self.pages[self.path] = self.rfile.read(int(self.headers["content-length"])).decode()
        self.reply(204, b"", "text/plain")

    def log_message(self, *_: object) -> None:
        pass


async def set_role(email: str, role: str) -> None:
    async with get_admin_session() as db:
        await db.execute(update(Membership).where(Membership.user_id.in_(select(User.id).where(User.email == email))).values(role=role))


class Control(Target):
    """What the interface cannot do in this release: change the role of a member."""
    loop: asyncio.AbstractEventLoop

    def do_PUT(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        asyncio.run_coroutine_threadsafe(set_role(body["email"], body["role"]), self.loop).result(10)
        self.reply(204, b"", "text/plain")


async def main() -> None:
    settings = get_settings()
    if settings.app_env != "test" or settings.anthropic_api_key:
        raise SystemExit("This stack runs only against a test database and without a provider key.")
    Control.loop = asyncio.get_running_loop()
    for port, handler in ((TARGET, Target), (CONTROL, Control)):
        threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", port), handler).serve_forever, daemon=True).start()
    commands = (["-m", "uvicorn", "backend.app.main:app", "--host", "127.0.0.1", "--port", "8000", "--log-level", "warning"],
                ["-m", "backend.tests.e2e_stack", "worker"])
    children = [await asyncio.create_subprocess_exec(sys.executable, *command, cwd=ROOT, env=os.environ) for command in commands]
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        Control.loop.add_signal_handler(sig, stop.set)
    ends = [asyncio.create_task(child.wait()) for child in children]
    await asyncio.wait([asyncio.create_task(stop.wait()), *ends], return_when=asyncio.FIRST_COMPLETED)
    for child in children:
        with contextlib.suppress(ProcessLookupError):
            child.terminate()
    await asyncio.wait(ends, timeout=20)
    if not stop.is_set():
        raise SystemExit("The API or the worker ended early.")


if __name__ == "__main__":
    asyncio.run(drill(Path(tempfile.mkdtemp()) / "decisions", 0, customers=True) if sys.argv[1:] == ["worker"] else main())
