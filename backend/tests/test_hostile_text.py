"""Text and files that a target chooses must not cost the worker more than their size."""
import ast
import re
import signal
import time
import zlib
from pathlib import Path

import httpx
import pytest
from backend.app.security.http_client import pinned_http_client, read_limited
from backend.app.security.redactor import redact_text
from backend.app.telemetry import clean
from backend.tests.test_hostile_targets import Target

APP = Path(__file__).resolve().parents[1] / "app"
WORDS = ("a", "1", " ", "\t", "\n", "<", "=", ".", "-", "@", "/", '"', "_", "a@", "a.", "a-", "a ", "a=", "a_", "1-", "1 ", "1,", "(1", "$1 ", "+1 ",
         "aA1", "<a ", "<meta ", "<meta", "<script", 'href="', "http://", "://", "key=", "Bearer ", "url(", "?a=", "&a", "%")


def patterns():
    """Every pattern written in the application. A part of a pattern that is computed becomes one letter."""
    for path in sorted(APP.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "re" and node.args):
                continue
            first = node.args[0]
            parts = first.values if isinstance(first, ast.JoinedStr) else [first]
            if all(isinstance(part, ast.Constant | ast.FormattedValue) for part in parts):
                text = "".join(str(part.value) if isinstance(part, ast.Constant) else "x" for part in parts)
                flags = re.IGNORECASE if "re.IGNORECASE" in ast.unparse(node) else 0
                yield f"{path.relative_to(APP)}:{node.lineno}", node.func.attr, text, flags


def test_no_pattern_takes_quadratic_time_on_text_that_a_page_chose():
    class TooSlow(Exception):
        pass

    def stop(*_):
        raise TooSlow

    found, slow = list(patterns()), []
    assert len(found) > 60
    before = signal.signal(signal.SIGALRM, stop)
    try:
        for place, method, text, flags in found:
            compiled = re.compile(text, flags)
            literals = re.findall(r"[A-Za-z_<>=/:.@$-]{2,}", re.sub(r"\\.", "", text))[:8]
            for word in (*WORDS, *literals):
                hostile = (word * (30_000 // len(word) + 1))[:30_000] + "\0"
                signal.setitimer(signal.ITIMER_REAL, 1.5)
                try:
                    getattr(compiled, method)(hostile) if method in {"match", "fullmatch"} else compiled.sub("", hostile)
                except TooSlow:
                    slow.append((place, word))
                    break
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
    finally:
        signal.signal(signal.SIGALRM, before)
    assert slow == []


def test_a_megabyte_word_is_redacted_at_once_and_redaction_still_works():
    word = "a" * 1_000_000
    began = time.perf_counter()
    assert redact_text(f"{word} jane.doe@corp.io") == f"{word} [EMAIL]"
    assert clean(f"{word} jane.doe@corp.io") == f"{word} [EMAIL]"
    assert time.perf_counter() - began < 2
    assert "hunter2" not in clean("postgresql://owner:hunter2@db/x") and "jane" not in redact_text("mail:<jane+x@corp.io>, jane@corp.io")


def gzipped(size):
    packer = zlib.compressobj(9, zlib.DEFLATED, 31)
    return b"".join(packer.compress(b"a" * 1_048_576) for _ in range(size)) + packer.flush()


@pytest.mark.asyncio
async def test_a_small_file_that_unpacks_to_a_gigabyte_is_read_only_to_the_limit():
    bomb = gzipped(1024)
    assert len(bomb) < 2_000_000

    async def answer(_target, head, writer):
        kind, body = ("br", b"x") if "/br" in head else ("gzip", b"not gzip") if "/bad" in head else ("gzip", bomb)
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Encoding: {kind}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        await writer.drain()

    async with Target(answer) as target, pinned_http_client(f"http://{target.host}/", request_timeout=8) as client:
        began = time.perf_counter()
        response = await read_limited(client, f"http://{target.host}/", 100_000)
        assert response.text == "a" * 100_000 and "content-encoding" not in response.headers
        assert time.perf_counter() - began < 3
        for path in ("br", "bad"):
            with pytest.raises(httpx.DecodingError):
                await read_limited(client, f"http://{target.host}/{path}")
