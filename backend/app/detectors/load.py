"""Run a short, authorized smoke load against addresses that the run already read.

It answers whether the site stays healthy under a small number of simultaneous visitors. It is not a capacity test.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.network import route_template, usable_document
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.config import get_settings
from backend.app.security.egress_proxy import (
    EgressProxyServer,
    EgressScopePolicy,
    get_global_egress_proxy,
    isolated_egress_proxy,
)
from backend.app.security.process_sandbox import PROXY_PORT, isolated_command, target_process_isolation_required
from backend.app.security.ssrf import validate_and_pin_url

STATIC_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".woff", ".woff2", ".css", ".ico")


def compile_har_to_k6(
    *,
    har_dicts: list[dict[str, Any]],
    allowed_primary_hosts: set[str],
    target_vus: int = 20,
    duration_seconds: int = 20,
    think_time_sec: float = 0.5,
) -> str:
    """Compile bounded, same-origin GET requests from agent-recorded HAR traffic."""
    if not 1 <= target_vus <= 500 or not 1 <= duration_seconds <= 600 or not 0.1 <= think_time_sec <= 30:
        raise ValueError("Workload limits are invalid.")
    endpoints: dict[str, None] = {}

    for har in har_dicts:
        for entry in har.get("log", {}).get("entries", []):
            req = entry.get("request", {})
            method = str(req.get("method", "GET")).upper()
            url = str(req.get("url", ""))
            if method != "GET":
                continue
            try:
                parsed = urlsplit(url)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                    continue
                host_port = f"{parsed.hostname}:{parsed.port}" if parsed.port else parsed.hostname
            except ValueError:
                continue
            if host_port.lower() not in allowed_primary_hosts:
                continue
            if parsed.path.lower().endswith(STATIC_EXTS):
                continue
            endpoint = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
            endpoints.setdefault(endpoint, None)

    req_lines = [
        f"  {{ const r = http.get({json.dumps(url)}, {{ ...params, tags: {{ name: {json.dumps(route_template(urlsplit(url).path))} }} }}); check(r, {{ 'status < 500': (res) => res.status < 500 }}); }}"
        for url in list(endpoints)[:12]
    ]

    if not req_lines:
        raise ValueError("No eligible first-party endpoints found in recorded HARs to compile k6 script.")

    return f"""import http from 'k6/http';
import {{ check, sleep }} from 'k6';

export const options = {{
  scenarios: {{ recorded: {{ executor: 'constant-vus', vus: {target_vus}, duration: '{duration_seconds}s', gracefulStop: '0s' }} }},
  maxRedirects: 0,
  thresholds: {{
    http_req_failed: ['rate<0.10'],
  }},
}};

export default function () {{
  const params = {{ redirects: 0, timeout: '3s', headers: {{ 'X-CrowdLens-Load-Test': 'authorized' }} }};
{chr(10).join(req_lines)}
  sleep({think_time_sec});
}}
"""


async def run_authorized_load_test(
    *,
    run_id: str,
    entry_url: str,
    k6_script: str,
    target_vus: int,
    duration_seconds: int,
    allowed_primary_hosts: set[str],
    work_dir: Path,
    abort_event: asyncio.Event | None = None,
    window_end: datetime | None = None,
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Run the server-generated profile with bounded duration and child environment."""
    if abort_event and abort_event.is_set():
        return [], {"status": "aborted", "aborted_reason": "Cancelled before launch."}
    if window_end is not None and (window_end - datetime.now(UTC)).total_seconds() < duration_seconds:
        return [], {"status": "blocked", "aborted_reason": "Authorization window is too short."}
    await asyncio.wait_for(asyncio.to_thread(validate_and_pin_url, entry_url), 6)
    settings = get_settings()
    located = shutil.which(settings.k6_binary_path)
    if located is None:
        raise FileNotFoundError("The configured k6 binary is unavailable.")
    k6_bin = Path(located)

    policy = EgressScopePolicy(
        run_id=run_id, primary_hosts=set(allowed_primary_hosts), max_requests_per_second=max(250, target_vus * 25),
        download_budget=8 * 2**30, connection_budget=2**30,
    )
    async with contextlib.AsyncExitStack() as stack:
        if target_process_isolation_required():
            proxy, proxy_socket = await stack.enter_async_context(isolated_egress_proxy(policy))
        else:
            proxy = await get_global_egress_proxy()
            proxy.register_run(policy)
            proxy_socket = None
        return await _execute_profile(
            run_id=run_id, entry_url=entry_url, k6_script=k6_script, k6_bin=k6_bin,
            target_vus=target_vus, duration_seconds=duration_seconds, allowed_primary_hosts=allowed_primary_hosts,
            work_dir=work_dir, abort_event=abort_event, window_end=window_end, proxy=proxy, proxy_socket=proxy_socket,
        )


async def _execute_profile(
    *, run_id: str, entry_url: str, k6_script: str, k6_bin: Path, target_vus: int,
    duration_seconds: int, allowed_primary_hosts: set[str], work_dir: Path, abort_event: asyncio.Event | None,
    window_end: datetime | None, proxy: EgressProxyServer, proxy_socket: Path | None,
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    work_dir.mkdir(parents=True, exist_ok=True)
    script_path = work_dir / "load_test.js"
    summary_path = work_dir / "k6_summary.json"
    script_path.write_text(k6_script, encoding="utf-8")

    proxy_url = f"http://127.0.0.1:{PROXY_PORT}" if proxy_socket else proxy.get_proxy_url(run_id)
    proxy_env = {"HTTP_PROXY": proxy_url, "HTTPS_PROXY": proxy_url, "NO_PROXY": "", "K6_NO_USAGE_REPORT": "true"}
    env = {key: value for key, value in os.environ.items() if key.upper() == "SYSTEMROOT"}
    env.update(
        **proxy_env,
        TMPDIR=str(work_dir.resolve()), TEMP=str(work_dir.resolve()), TMP=str(work_dir.resolve()),
    )
    if proxy_socket:
        sandbox_bin = Path("/sandbox/k6")
        sandbox_script = Path("/sandbox/profile.js")
        command = isolated_command(
            (str(sandbox_bin), "run", "--summary-export", "/tmp/load-summary.json", str(sandbox_script)),  # noqa: S108
            proxy_socket=proxy_socket, mounts=((k6_bin, sandbox_bin), (script_path, sandbox_script)),
            environment=proxy_env, load_summary=True,
        )
    else:
        summary_path.unlink(missing_ok=True)
        command = (str(k6_bin.resolve()), "run", "--summary-export", str(summary_path), str(script_path))
    if window_end is not None and (window_end - datetime.now(UTC)).total_seconds() < duration_seconds:
        return [], {"status": "blocked", "aborted_reason": "Authorization window is too short."}
    proc = await asyncio.create_subprocess_exec(
        *command,
        env=env,
        stdout=asyncio.subprocess.PIPE if proxy_socket else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )

    ux_probe_latencies: list[int] = []
    aborted_reason: str | None = None

    async def _ux_probe() -> None:
        pool = get_browser_pool()
        spec = BrowserSessionSpec(
            run_id=run_id,
            session_id=f"det_load_ux_{run_id[:6]}",
            allowed_primary_hosts=set(allowed_primary_hosts),
            record_har=False,
            record_video=False,
        )
        async with pool.open_session(spec) as sess:
            for _ in range(3):
                if proc.returncode is not None or (abort_event and abort_event.is_set()):
                    break
                t0 = asyncio.get_event_loop().time()
                with contextlib.suppress(Exception):
                    response = await sess.page.goto(entry_url, wait_until="domcontentloaded", timeout=10000)
                    if usable_document(response, sess.page.url, entry_url):
                        ux_probe_latencies.append(int((asyncio.get_event_loop().time() - t0) * 1000))
                await asyncio.sleep(max(1.0, duration_seconds / 4.0))

    async def _kill_watcher() -> None:
        nonlocal aborted_reason
        while proc.returncode is None:
            if (abort_event and abort_event.is_set()) or (window_end and datetime.now(UTC) >= window_end):
                aborted_reason = "Cancelled or authorization expired."
                proxy.abort_run(run_id)
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                # The proxy already refuses its requests. A tool that lingers is killed.
                await asyncio.sleep(1)
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                break
            await asyncio.sleep(0.25)

    probe_task = asyncio.create_task(_ux_probe())
    watch_task = asyncio.create_task(_kill_watcher())
    summary_bytes: bytes | None = None
    try:
        summary_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=float(duration_seconds + 10))
    except TimeoutError:
        aborted_reason = "Load worker exceeded its execution deadline."
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        watch_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watch_task
        probe_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(probe_task, return_exceptions=True)

    summary_data: dict[str, Any] = {}
    if summary_bytes:
        with contextlib.suppress(ValueError):
            summary_data = json.loads(summary_bytes)
    elif not proxy_socket and summary_path.exists():
        with contextlib.suppress(Exception):
            summary_data = json.loads(summary_path.read_text(encoding="utf-8"))

    metrics = summary_data.get("metrics", {})
    req_dur = metrics.get("http_req_duration", {})
    req_failed = metrics.get("http_req_failed", {})
    fail_rate = float(req_failed.get("value", 0.0))
    p95_ms = float(req_dur.get("p(95)", 0.0))
    total_reqs = int(metrics.get("http_reqs", {}).get("count", 0))

    findings: list[CandidateFinding] = []
    # A stopped test fails its own requests. That says nothing about the site.
    if not aborted_reason and (fail_rate > 0.05 or p95_ms > 1000.0):
        findings.append(
            CandidateFinding(
                category="load",
                engine="load",
                title=f"The site slows down or fails with {target_vus} simultaneous visitors",
                summary=(
                    f"In a {duration_seconds}-second smoke load with {total_reqs} requests, 95% finished within {p95_ms:.0f} ms and "
                    f"{fail_rate*100:.1f}% failed. This does not measure the capacity of the site."
                ),
                provenance="measured",
                severity_hint="critical" if fail_rate > 0.1 else "high",
                confidence=0.98,
                url=entry_url,
                step_index=None,
                persona_id="detector:load:k6",
                persona_name="Authorized k6 Load Engine",
                device_name="protocol+browser",
                modality="protocol",
                evidence_detail={
                    "root_cause": "degrades_under_smoke_load", "profile": "smoke_load",
                    "target_vus": target_vus,
                    "total_reqs": total_reqs,
                    "p95_ms": round(p95_ms, 2),
                    "fail_rate": round(fail_rate, 4),
                    "ux_probe_latencies_ms": ux_probe_latencies,
                    "aborted_reason": aborted_reason,
                },
            )
        )

    return findings, {
        "status": "aborted" if aborted_reason else ("completed" if proc.returncode == 0 and total_reqs else "failed"),
        "aborted_reason": aborted_reason,
        "profile": "smoke_load",
        "target_vus": target_vus,
        "total_requests": total_reqs,
        "p95_ms": round(p95_ms, 2),
        "fail_rate": round(fail_rate, 4),
        "ux_probe_latencies_ms": ux_probe_latencies,
        "script_k6": k6_script,
    }
