"""Automated secret & hygiene scanner for CrowdLens working tree and git commit history."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

FORBIDDEN_FILENAMES = {".env", ".env.local", ".env.production", "id_rsa", "id_ed25519"}
FORBIDDEN_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".sqlite", ".db")
SKIP_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".pdf", ".zip", ".exe", ".dll")

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Anthropic API key", re.compile(r"sk-ant-api[0-9a-zA-Z_-]{20,}")),
    ("OpenAI API key", re.compile(r"sk-proj-[0-9a-zA-Z_-]{20,}")),
    ("Stripe live key", re.compile(r"(sk|rk)_live_[0-9a-zA-Z]{20,}")),
    ("AWS Access Key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("GitHub PAT", re.compile(r"gh[pousr]_[A-Za-z0-9_]{30,}")),
    ("Google OAuth Client Secret", re.compile(r"GOCSPX-[A-Za-z0-9_-]{20,}")),
    ("Private Key Block", re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("Whop live webhook secret", re.compile(r"ws_[A-Za-z0-9]{32,}")),
]


def scan_files(repo_root: Path) -> list[str]:
    issues: list[str] = []
    # Check tracked + untracked non-ignored files
    res = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=repo_root,
        text=True,
        capture_output=True,
        check=True,
    )
    files = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    for rel in files:
        p = repo_root / rel
        if p.name in FORBIDDEN_FILENAMES or p.name.endswith(FORBIDDEN_SUFFIXES):
            issues.append(f"Forbidden file in repository scope: {rel}")
            continue
        if p.suffix.lower() in SKIP_EXTS or not p.is_file():
            continue
        try:
            content = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for label, pat in PATTERNS:
            for m in pat.finditer(content):
                # Allow synthetic test fixtures clearly marked test/example
                snippet = m.group(0)
                if "test" in rel.lower() and ("ws_test_" in snippet or "example" in snippet):
                    continue
                issues.append(f"Potential {label} in {rel}")
    return issues


def scan_git_history(repo_root: Path) -> list[str]:
    issues: list[str] = []
    head = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=repo_root, capture_output=True)
    if head.returncode != 0:
        return issues
    log = subprocess.run(
        ["git", "log", "--all", "-p"],
        cwd=repo_root,
        text=True,
        encoding="utf-8",
        errors="ignore",
        capture_output=True,
        check=True,
    )
    for label, pat in PATTERNS:
        if pat.search(log.stdout):
            issues.append(f"Potential {label} detected in git commit history")
    return issues


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    file_issues = scan_files(root)
    hist_issues = scan_git_history(root)
    all_issues = file_issues + hist_issues
    if all_issues:
        for item in all_issues:
            print(f"FAIL: {item}")
        sys.exit(1)
    print("OK: Zero secrets or forbidden files detected in working tree or git history.")


if __name__ == "__main__":
    main()
