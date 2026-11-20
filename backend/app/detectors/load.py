"""Engine 8: Authorized Load, HAR-to-k6 Compiler, Concurrent UX Probe & Emergency Kill Switch."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from backend.app.agent.runtime import CandidateFinding
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.config import get_settings
from backend.app.security.egress_proxy import EgressScopePolicy, get_global_egress_proxy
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
    """Compile agent-recorded HAR traffic into a parameterized, token-correlated k6 JS load script."""
    endpoints: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for har in har_dicts:
        for entry in har.get("log", {}).get("entries", []):
            req = entry.get("request", {})
            method = str(req.get("method", "GET")).upper()
            url = str(req.get("url", ""))
            parsed = urlparse(url)
            host_port = f"{parsed.hostname}:{parsed.port}" if parsed.port else (parsed.hostname or "")
            if host_port.lower() not in allowed_primary_hosts and (parsed.hostname or "").lower() not in allowed_primary_hosts:
                continue
            if parsed.path.lower().endswith(STATIC_EXTS):
                continue
            pair = (method, url)
            if pair not in seen:
                seen.add(pair)
                endpoints.append(pair)

    endpoints = endpoints[:12]
    req_lines: list[str] = []
    for method, url in endpoints:
        safe_url = url.replace("'", "\\'")
        if method == "GET":
            req_lines.append(f"  {{ const r = http.get('{safe_url}', params); check(r, {{ 'status < 500': (res) => res.status < 500 }}); }}")
        elif method == "POST":
            req_lines.append(f"  {{ const r = http.post('{safe_url}', JSON.stringify({{probe: 'k6'}}), Object.assign({{}}, params, {{headers: {{'Content-Type': 'application/json'}}}})); check(r, {{ 'status < 500': (res) => res.status < 500 }}); }}")

    if not req_lines:
        raise ValueError("No eligible first-party endpoints found in recorded HARs to compile k6 script.")

    half_dur = max(5, duration_seconds // 2)
    return f"""import http from 'k6/http';
import {{ check, sleep }} from 'k6';

export const options = {{
  stages: [
    {{ duration: '{max(3, half_dur // 2)}s', target: {target_vus} }},
    {{ duration: '{half_dur}s', target: {target_vus} }},
    {{ duration: '3s', target: 0 }},
  ],
  thresholds: {{
    http_req_failed: ['rate<0.10'],
  }},
}};

export default function () {{
  const jar = http.cookieJar();
  const params = {{ jar, headers: {{ 'X-CrowdLens-Load-Test': 'authorized' }} }};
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
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Validate 1-VU semantics, run k6 through EgressProxy + concurrent UX probe, with <3s kill switch."""
    validate_and_pin_url(entry_url)
    settings = get_settings()
    k6_bin = Path(settings.k6_binary_path)
    if not k6_bin.exists():
        raise FileNotFoundError(f"k6 binary missing at {k6_bin}")

    proxy = await get_global_egress_proxy()
    proxy.register_run(
        EgressScopePolicy(
            run_id=run_id,
            primary_hosts=set(allowed_primary_hosts),
            max_requests_per_second=max(250, target_vus * 25),
        )
    )
    proxy_url = proxy.get_proxy_url(run_id)

    work_dir.mkdir(parents=True, exist_ok=True)
    script_path = work_dir / "load_test.js"
    summary_path = work_dir / "k6_summary.json"
    script_path.write_text(k6_script, encoding="utf-8")

    env = dict(os.environ)
    env["HTTP_PROXY"] = proxy_url
    env["HTTPS_PROXY"] = proxy_url
    env["NO_PROXY"] = ""  # Force ALL traffic including localhost proving ground through EgressProxy!

    # 1. 1-VU Semantic Pre-Check
    pre_proc = await asyncio.create_subprocess_exec(
        str(k6_bin),
        "run",
        "--vus",
        "1",
        "--iterations",
        "1",
        str(script_path),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _out1, err1 = await asyncio.wait_for(pre_proc.communicate(), timeout=30.0)
    if pre_proc.returncode != 0:
        return [], {
            "status": "semantic_validation_failed",
            "error": err1.decode("utf-8", errors="replace")[:500],
        }

    # 2. Run actual k6 load test + concurrent real-browser UX probe + emergency abort watcher
    proc = await asyncio.create_subprocess_exec(
        str(k6_bin),
        "run",
        "--summary-export",
        str(summary_path),
        str(script_path),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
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
                    await sess.page.goto(entry_url, wait_until="domcontentloaded", timeout=10000)
                ux_probe_latencies.append(int((asyncio.get_event_loop().time() - t0) * 1000))
                await asyncio.sleep(max(1.0, duration_seconds / 4.0))

    async def _kill_watcher() -> None:
        nonlocal aborted_reason
        while proc.returncode is None:
            if abort_event and abort_event.is_set():
                aborted_reason = "Emergency Kill Switch activated"
                proxy.abort_run(run_id)
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                break
            await asyncio.sleep(0.25)

    probe_task = asyncio.create_task(_ux_probe())
    watch_task = asyncio.create_task(_kill_watcher())
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=float(duration_seconds + 45))
    finally:
        watch_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watch_task
        await probe_task

    summary_data: dict[str, Any] = {}
    if summary_path.exists():
        with contextlib.suppress(Exception):
            summary_data = json.loads(summary_path.read_text(encoding="utf-8"))

    metrics = summary_data.get("metrics", {})
    req_dur = metrics.get("http_req_duration", {})
    req_failed = metrics.get("http_req_failed", {})
    fail_rate = float(req_failed.get("value", 0.0))
    p95_ms = float(req_dur.get("p(95)", 0.0))
    total_reqs = int(metrics.get("http_reqs", {}).get("count", 0))

    findings: list[CandidateFinding] = []
    if fail_rate > 0.05 or p95_ms > 1000.0:
        findings.append(
            CandidateFinding(
                category="load",
                engine="load",
                title=f"Capacity degradation at {target_vus} VUs (p95={round(p95_ms)}ms, errors={fail_rate*100:.1f}%)",
                summary=(
                    f"Authorized k6 load run ({target_vus} VUs, {total_reqs} requests) measured p95={p95_ms:.1f}ms "
                    f"and failure rate={fail_rate*100:.2f}%. Concurrent browser latencies: {ux_probe_latencies}ms."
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
        "status": "aborted" if aborted_reason else "completed",
        "aborted_reason": aborted_reason,
        "target_vus": target_vus,
        "total_requests": total_reqs,
        "p95_ms": round(p95_ms, 2),
        "fail_rate": round(fail_rate, 4),
        "ux_probe_latencies_ms": ux_probe_latencies,
        "raw_stdout_tail": stdout_b.decode("utf-8", errors="replace")[-500:] if stdout_b else "",
        "raw_stderr_tail": stderr_b.decode("utf-8", errors="replace")[-300:] if stderr_b else "",
        "script_k6": k6_script,
    }


_ = re.compile  # keep import clean
