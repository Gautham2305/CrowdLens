"""CrowdLens CLI for developer and CI workflows (`crowdlens run ...`)."""

from __future__ import annotations

import json
import sys
import time
import uuid

import httpx
import typer

app = typer.Typer(help="CrowdLens autonomous testing & CI quality-gate CLI", pretty_exceptions_show_locals=False)

SEVERITY_ORDER = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}


@app.command()
def run(
    api_url: str = typer.Option("http://127.0.0.1:8000", envvar="CROWDLENS_API_URL"),
    token: str = typer.Option(..., envvar="CROWDLENS_TOKEN"),
    environment_id: str = typer.Option(..., help="Target Environment UUID"),
    agent_count: int = typer.Option(10, min=1, max=20),
    wait: bool = typer.Option(True),
    wait_timeout: int = typer.Option(900, min=1, help="Maximum seconds to wait for a terminal run."),
    fail_on: str = typer.Option("high", help="Exit non-zero on severity >= info|low|medium|high|critical"),
    idempotency_key: str | None = typer.Option(None, help="Reuse this request key across launch retries."),
) -> None:
    """Trigger a CrowdLens run, wait for completion, and enforce CI quality gates."""
    thresh = SEVERITY_ORDER.get(fail_on.lower())
    if thresh is None:
        raise typer.BadParameter("Use info, low, medium, high, or critical for --fail-on.")
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": idempotency_key or str(uuid.uuid4())}
    with httpx.Client(timeout=30.0) as client:
        resp = client.post(
            f"{api_url.rstrip('/')}/api/runs",
            headers=headers,
            json={"environment_id": environment_id, "agent_count": agent_count},
        )
        resp.raise_for_status()
        run_id = resp.json()["id"]
        typer.echo(f"Started CrowdLens run {run_id}")
        if not wait:
            return
        deadline = time.monotonic() + wait_timeout
        while (remaining := deadline - time.monotonic()) > 0:
            detail = client.get(f"{api_url.rstrip('/')}/api/runs/{run_id}", headers=headers, timeout=min(30.0, remaining))
            detail.raise_for_status()
            data = detail.json()
            if data["status"] in {"completed", "failed", "cancelled"}:
                typer.echo(json.dumps(data.get("summary", {}), indent=2))
                if data["status"] != "completed":
                    typer.echo(f"CrowdLens run {data['status']}.", err=True)
                    raise typer.Exit(code=1)
                violating = [f for f in data.get("findings", []) if SEVERITY_ORDER.get(f["severity"], 0) >= thresh]
                if violating:
                    typer.echo(f"FAILED CI GATE: {len(violating)} finding(s) >= {fail_on}", err=True)
                    raise typer.Exit(code=2)
                raise typer.Exit(code=0)
            time.sleep(max(0, min(3, deadline - time.monotonic())))
        typer.echo("Timed out waiting for CrowdLens run completion.", err=True)
        raise typer.Exit(code=1)


if __name__ == "__main__":
    sys.exit(app())
