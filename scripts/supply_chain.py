"""Fail when a locked dependency has a known vulnerability that nobody accepted.

    python scripts/supply_chain.py            audit the Python locks and both npm locks
    python scripts/supply_chain.py --drill    prove that the gate fails on a dependency with a known vulnerability
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ACCEPTED = ROOT / "requirements" / "accepted-vulnerabilities.json"
NODE = ("apps/web", "packages/node-engines")
# One old release with a published advisory. It is never installed.
DRILL = "urllib3==1.26.4 --hash=sha256:2f4da4594db7e1e110a944bb1b551fdf4e6c136ad42e4234131391e21eb5b0df\n"


def python_findings(lock: Path) -> list[tuple[str, set[str]]]:
    run = subprocess.run(["uvx", "--quiet", "pip-audit==2.10.1", "--disable-pip", "--require-hashes", "--format", "json", "-r", str(lock)],
                         capture_output=True, text=True, timeout=300, check=False)
    try:
        report = json.loads(run.stdout)
    except ValueError:
        sys.exit(f"pip-audit gave no report for {lock}:\n{run.stderr[-2000:]}")
    # A package that the service could not check must not look clean.
    skipped = [row["name"] for row in report["dependencies"] if row.get("skip_reason")]
    if skipped:
        sys.exit(f"Not audited: {', '.join(skipped)}")
    return [(row["name"], {item["id"], *item.get("aliases", [])}) for row in report["dependencies"] for item in row.get("vulns", [])]


def node_findings(folder: str) -> list[tuple[str, set[str]]]:
    run = subprocess.run(["npm", "audit", "--json"], cwd=ROOT / folder, capture_output=True, text=True, timeout=300, check=False)
    try:
        report = json.loads(run.stdout)["vulnerabilities"]
    except (ValueError, KeyError):
        sys.exit(f"npm audit gave no report for {folder}:\n{(run.stderr or run.stdout)[-2000:]}")
    return [(name, {via["url"].rsplit("/", 1)[-1]}) for name, row in report.items() for via in row["via"] if isinstance(via, dict)]


def unaccepted(findings: list[tuple[str, set[str]]], accepted: list[dict[str, str]], today: date) -> list[str]:
    valid = {(row["package"], row["id"]) for row in accepted if date.fromisoformat(row["expires"]) >= today}
    return sorted({f"{name}: {', '.join(sorted(ids))}" for name, ids in findings if not any((name, item) in valid for item in ids)})


def main() -> None:
    accepted = json.loads(ACCEPTED.read_text(encoding="utf-8"))
    if "--drill" in sys.argv:
        with tempfile.TemporaryDirectory() as folder:
            lock = Path(folder) / "drill.lock"
            lock.write_text(DRILL, encoding="utf-8")
            blocked = unaccepted(python_findings(lock), accepted, date.today())
        print("Blocked as intended:", *blocked, sep="\n  ")
        sys.exit(0 if blocked else "The gate let a vulnerable dependency pass.")
    findings = [item for lock in ("runtime", "dev") for item in python_findings(ROOT / "requirements" / f"{lock}.lock")]
    findings += [item for folder in NODE for item in node_findings(folder)]
    if blocked := unaccepted(findings, accepted, date.today()):
        sys.exit("Known vulnerabilities without an accepted exception:\n  " + "\n  ".join(blocked))
    print(f"No unaccepted vulnerability. Accepted exceptions: {len(accepted)}.")


if __name__ == "__main__":
    main()
