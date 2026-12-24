"""Independent application sources and evaluation objectives for the launch validation."""

from __future__ import annotations

import hashlib
import json
import mimetypes
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from threading import Thread
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

ORIGIN = "http://127.0.0.1:8765"
CYBERCHEF_SHA = "6b6518c620d43776c19bf5cea1fd4a505b018bc829f7e88f7f77be38d64598d9"
TERMINAL = {"completed", "failed", "blocked", "abandoned", "cancelled"}


@dataclass(frozen=True)
class Application:
    id: str
    category: str
    goal: str
    proof_text: str
    source_subdir: str = ""


APPLICATIONS = {
    app.id: app for app in (
        Application("cyberchef", "data transformation", "Open the Download CyberChef help dialog and find how to run the tool offline.",
                    "limited or no Internet connectivity"),
        Application("todomvc", "task management", "Add the task Review launch notes to this disposable local task list and confirm that it appears.",
                    "Review launch notes", "examples/javascript-es6/dist/"),
        Application("jspaint", "image editing", "Open the Help menu and find the About Paint information for the editor.",
                    "About Paint"),
        Application("tiddlywiki", "knowledge management", "Find and open the Control Panel for this wiki and identify its basic settings.",
                    "Control Panel"),
        Application("game2048", "browser game", "Play a move using an arrow key and observe the board after the move.",
                    ""),
    )
}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_sources(asset_dir, chef):
    source = json.loads((asset_dir / "sources.json").read_text(encoding="utf-8-sig"))
    if set(source) != set(APPLICATIONS) - {"cyberchef"} or digest(chef) != CYBERCHEF_SHA:
        raise ValueError("Unexpected upstream source inventory.")
    for key, item in source.items():
        wanted_file = f"{key}.html" if key == "tiddlywiki" else f"{key}.zip"
        if item["file"] != wanted_file or digest(asset_dir / wanted_file) != item["sha256"]:
            raise ValueError(f"The recorded upstream archive changed for {key}.")
    return source


@contextmanager
def serve_application(app: Application, asset_dir: Path, chef: Path):
    with ExitStack() as stack:
        archive = None
        if app.id == "tiddlywiki":
            start = "index.html"
            files = {start: asset_dir / "tiddlywiki.html"}
        else:
            archive = stack.enter_context(ZipFile(chef if app.id == "cyberchef" else asset_dir / f"{app.id}.zip"))
            names = [x for x in archive.namelist() if not x.endswith("/") and ".." not in PurePosixPath(x).parts]
            if app.id == "cyberchef":
                entry, = (name for name in names if PurePosixPath(name).name.startswith("CyberChef") and name.endswith(".html"))
                prefix = entry.removesuffix(PurePosixPath(entry).name)
                start = PurePosixPath(entry).name
            else:
                root, = {name.split("/")[0] for name in names}
                prefix = f"{root}/{app.source_subdir}"
                start = "index.html"
            files = {name.removeprefix(prefix): name for name in names if name.startswith(prefix)}
            if app.id == "todomvc":
                # The upstream example resolves this shared reference asset relative to the distribution.
                shared = f"{root}/learn.json"
                if shared in names:
                    files["learn.json"] = shared
        if start not in files:
            raise ValueError(f"The original application entry point is absent for {app.id}.")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self._serve(send_body=True)

            def do_HEAD(self):
                self._serve(send_body=False)

            def _serve(self, *, send_body):
                name = unquote(urlsplit(self.path).path).lstrip("/") or start
                selected = files.get(name)
                if selected is None:
                    self.send_error(404)
                    return
                length = archive.getinfo(selected).file_size if archive else selected.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(name)[0] or "application/octet-stream")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                if not send_body:
                    return
                with archive.open(selected) if archive else selected.open("rb") as data:
                    try:
                        while chunk := data.read(131_072):
                            self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return

        with ThreadingHTTPServer(("127.0.0.1", 8765), Handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"{ORIGIN}/{start}"
            finally:
                server.shutdown()
                thread.join(timeout=3)
