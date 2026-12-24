from datetime import UTC, datetime

import httpx
import pytest
from backend.app import cli
from backend.app.orchestrator.queue import parse_simple_cron_next
from typer.testing import CliRunner


def test_cron_respects_calendar_and_step_boundaries():
    now = datetime(2026, 12, 3, 12, 7, tzinfo=UTC)
    assert parse_simple_cron_next("*/15 * * * *", now) == datetime(2026, 12, 3, 12, 15, tzinfo=UTC)
    assert parse_simple_cron_next("@daily", now) == datetime(2026, 12, 4, tzinfo=UTC)
    assert parse_simple_cron_next("0 9 1 jan mon", now) == datetime(2027, 1, 1, 9, tzinfo=UTC)
    assert parse_simple_cron_next("0 9 * * mon", now) == datetime(2026, 12, 7, 9, tzinfo=UTC)
    with pytest.raises(ValueError):
        parse_simple_cron_next("*/0 * * * *", now)


@pytest.mark.parametrize("status,code", [("completed", 0), ("failed", 1), ("cancelled", 1), ("running", 1)])
def test_cli_exit_uses_terminal_state_and_wait_limit(monkeypatch, status, code):
    original_client = httpx.Client

    def respond(request):
        if request.method == "POST":
            return httpx.Response(200, json={"id": "synthetic-run"})
        return httpx.Response(200, json={"status": status, "findings": []})

    def client(**kwargs):
        return original_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(cli.httpx, "Client", client)
    result = CliRunner().invoke(cli.app, [
        "--token", "synthetic-cli-token", "--environment-id", "synthetic-environment", "--wait-timeout", "1",
    ])
    assert result.exit_code == code
    if status == "running":
        assert "Timed out" in result.output
