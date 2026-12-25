"""What reaches production is pinned, hashed and free of test code."""
import json
import re
import sys
import tomllib
from datetime import date
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from supply_chain import unaccepted  # noqa: E402

IMAGES = [*sorted(ROOT.glob("Dockerfile.*")), ROOT / "deploy" / "database" / "Dockerfile"]


def locked(name: str) -> dict[str, str]:
    text = (ROOT / "requirements" / f"{name}.lock").read_text(encoding="utf-8")
    entries = re.split(r"\n(?=[a-z0-9])", text)
    rows = [entry for entry in entries if "==" in entry.split("\n")[0]]
    assert rows and all("--hash=sha256:" in row for row in rows)
    return {match[1]: match[2] for row in rows if (match := re.match(r"([a-z0-9._-]+)(?:\[[^\]]*\])?==([^\s;\\]+)", row))}


def test_the_locks_satisfy_every_declared_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    runtime, dev = locked("runtime"), locked("dev")
    for text in project["dependencies"]:
        need = Requirement(text)
        assert need.specifier.contains(runtime[need.name.lower()]), text
    for text in project["optional-dependencies"]["dev"]:
        need = Requirement(text)
        assert need.specifier.contains(dev[need.name.lower()]), text
    assert not {name: version for name, version in runtime.items() if dev.get(name) != version}


@pytest.mark.parametrize("path", [*IMAGES, *sorted(ROOT.glob("docker-compose*.yml"))], ids=lambda path: path.name)
def test_every_image_is_named_by_digest(path):
    names = re.findall(r"^\s*(?:FROM|image:)\s+(\S+)", path.read_text(encoding="utf-8"), re.MULTILINE)
    assert names
    assert all(re.search(r":[\w.-]+@sha256:[0-9a-f]{64}$", name) for name in names), names


def test_every_ci_action_is_named_by_commit():
    for path in (ROOT / ".github" / "workflows").glob("*.yml"):
        uses = re.findall(r"uses:\s+(\S+)", path.read_text(encoding="utf-8"))
        assert uses and all(re.search(r"@[0-9a-f]{40}$", name) for name in uses), uses


def test_images_leave_out_tests_evaluations_and_the_practice_site():
    for path in IMAGES:
        copied = re.findall(r"^COPY (?!--from)(.+)$", path.read_text(encoding="utf-8"), re.MULTILINE)
        sources = {source.rstrip("/") for line in copied for source in line.split()[:-1]}
        assert not sources & {".", "backend", "backend/tests", "backend/evals", "backend/proving_ground"}, (path.name, sources)
        assert "npm install" not in path.read_text(encoding="utf-8")
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert {"backend/tests", "backend/evals", "backend/proving_ground", ".env"} <= set(ignored)


def test_an_accepted_vulnerability_names_its_reason_and_expires():
    accepted = json.loads((ROOT / "requirements" / "accepted-vulnerabilities.json").read_text(encoding="utf-8"))
    assert all(len(row["reason"]) > 40 and date.fromisoformat(row["expires"]) for row in accepted)
    # The exception for Pillow holds only while nothing uses the affected module.
    assert not [path for path in (ROOT / "backend" / "app").rglob("*.py") if "ImageMath" in path.read_text(encoding="utf-8")]
    known, row = [("pillow", {"CVE-1", "GHSA-1"})], {"package": "pillow", "id": "CVE-1", "expires": "2026-06-30"}
    assert unaccepted(known, [row], date(2026, 6, 30)) == []
    assert unaccepted(known, [row], date(2026, 7, 1)) == ["pillow: CVE-1, GHSA-1"]
    assert unaccepted([("other", {"CVE-1"})], [row], date(2026, 6, 1)) == ["other: CVE-1"]


def test_production_containers_hold_no_secret_in_their_environment():
    text = (ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
    from backend.app.config import Settings
    secret = {name.upper() for name, field in Settings.model_fields.items() if field.repr is False}
    environment = set(re.findall(r"^\s+([A-Z][A-Z0-9_]+):\s", text, re.MULTILINE))
    assert not environment & (secret | {"POSTGRES_PASSWORD"})
    # The API can reach neither the control role nor the model provider, and the worker holds no payment key.
    given = {name: set(re.findall(r"\w+", match)) for name, match in re.findall(r"^  ([\w-]+):\n(?:(?!^  \w).*\n)*?    secrets: \[([^\]]+)\]", text, re.MULTILINE)}
    assert {"api", "browser-worker", "maintenance", "postgres"} <= set(given)
    assert not given["api"] & {"database_admin_url", "anthropic_api_key", "migration_database_url", "backup_key"}
    assert not given["browser-worker"] & {"whop_api_key", "whop_webhook_secret", "session_secret", "google_client_secret", "database_billing_url"}
    declared = set(re.findall(r"^  (\w+): \{file:", text, re.MULTILINE))
    assert set().union(*given.values()) == declared


def test_the_secrets_helper_keeps_what_it_made_and_never_prints_a_value(tmp_path, capsys):
    from prepare_secrets import prepare, read_env
    source = tmp_path / "production.env"
    source.write_text("export VAULT_MASTER_KEY='kept-vault-key'\n# ANTHROPIC_API_KEY=commented\nSESSION_SECRET=replace_with_64_char\nDATABASE_URL=postgresql+asyncpg://dev:dev@127.0.0.1:5433/x\n")
    out = tmp_path / "secrets"
    first = prepare(read_env(source), out)
    held = {path.name: path.read_text() for path in out.iterdir()}
    assert held["vault_master_key"] == "kept-vault-key" and "anthropic_api_key" in first["MISSING"]
    assert len(held["session_secret"]) == 64 and "@postgres:5432/" in held["database_url"]
    assert held["postgres_app_password"] in held["database_url"] and held["postgres_control_password"] in held["database_admin_url"]
    prepare(read_env(source), out)
    assert held == {path.name: path.read_text() for path in out.iterdir()}
    assert out.stat().st_mode & 0o077 == 0 and not capsys.readouterr().out


def test_every_service_that_holds_connections_may_open_enough_files():
    services = yaml.safe_load((ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))["services"]
    assert all(services[name]["ulimits"]["nofile"]["soft"] >= 20_000 for name in ("caddy", "api", "browser-worker"))
