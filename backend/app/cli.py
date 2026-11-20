"""CrowdLens CLI for developer and CI workflows (`crowdlens run ...`)."""

from __future__ import annotations

import json
import sys
import time

import httpx
import typer

app = typer.Typer(help="CrowdLens autonomous testing & CI quality-gate CLI")

SEVERITY_ORDER = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}


@app.command()
def run(
    api_url: str = typer.Option("http://127.0.0.1:8000", envvar="CROWDLENS_API_URL"),
    token: str = typer.Option(..., envvar="CROWDLENS_TOKEN"),
    environment_id: str = typer.Option(..., help="Target Environment UUID"),
    agent_count: int = typer.Option(10, min=1, max=20),
    wait: bool = typer.Option(True),
    fail_on: str = typer.Option("high", help="Exit non-zero on severity >= info|low|medium|high|critical"),
) -> None:
    """Trigger a CrowdLens run, wait for completion, and enforce CI quality gates."""
    headers = {"Authorization": f"Bearer {token}"}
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
        while True:
            detail = client.get(f"{api_url.rstrip('/')}/api/runs/{run_id}", headers=headers)
            detail.raise_for_status()
            data = detail.json()
            if data["status"] in {"completed", "failed", "cancelled"}:
                typer.echo(json.dumps(data.get("summary", {}), indent=2))
                thresh = SEVERITY_ORDER.get(fail_on.lower(), 3)
                violating = [f for f in data.get("findings", []) if SEVERITY_ORDER.get(f["severity"], 0) >= thresh]
                if violating:
                    typer.echo(f"FAILED CI GATE: {len(violating)} finding(s) >= {fail_on}", err=True)
                    raise typer.Exit(code=2)
                raise typer.Exit(code=0)
            time.sleep(3)


if __name__ == "__main__":
    sys.exit(app())
