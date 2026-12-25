"""What reaches production is pinned, hashed and free of test code."""
import json
import re
import sys
import tomllib
from datetime import date
from pathlib import Path

import pytest
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from supply_chain import unaccepted  # noqa: E402

IMAGES = sorted(ROOT.glob("Dockerfile.*"))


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
