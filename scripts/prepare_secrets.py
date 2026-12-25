#!/usr/bin/env python3
"""Write one file per secret for docker-compose.prod.yml. It reads your env file, changes nothing in it and prints no value.

    python3 scripts/prepare_secrets.py --env-file production.env --out /srv/crowdlens-secrets

Database passwords and signing keys that the env file lacks are generated once and kept on later runs.
"""
from __future__ import annotations

import argparse
import os
import re
import secrets
import sys
from pathlib import Path

ROLES = {"admin": None, "app": "database_url", "control": "database_admin_url", "auth": "database_auth_url",
         "billing": "database_billing_url", "platform": "database_platform_url"}
GENERATED = ("session_secret", "vault_master_key", "manifest_signing_key", "metrics_token", "backup_key")
REQUIRED = ("anthropic_api_key", "google_client_secret", "whop_api_key", "whop_webhook_secret", "alert_receiver_url")
OPTIONAL = ("rotation_keys_json", "google_crux_api_key", "whop_client_secret", "alert_webhook_url", "s3_access_key_id", "s3_secret_access_key")


def read_env(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        match = re.fullmatch(r"\s*(?:export\s+)?([A-Za-z_]\w*)\s*=\s*(.*?)\s*", line)
        if match and not line.lstrip().startswith("#"):
            value = match[2]
            if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[match[1].lower()] = value
    return values


def placeholder(value: str) -> bool:
    return not value or value.startswith(("replace_with", "change_me")) or "change_me" in value or "crowdlens_dev" in value


def prepare(env: dict[str, str], folder: Path) -> dict[str, list[str]]:
    folder.mkdir(parents=True, exist_ok=True)
    # The folder keeps other accounts out. Each file is readable inside the one container that mounts it.
    folder.chmod(0o700)
    report: dict[str, list[str]] = {"taken from the env file": [], "generated": [], "kept": [], "empty (optional)": [], "MISSING": []}

    def write(name: str, value: str, how: str) -> None:
        target = folder / name
        target.unlink(missing_ok=True)
        target.write_text(value)
        target.chmod(0o444)
        report[how].append(name)

    def settle(name: str, generate: bool) -> str:
        given, target = env.get(name, ""), folder / name
        if not placeholder(given):
            write(name, given, "taken from the env file")
        elif target.exists() and target.stat().st_size:
            report["kept"].append(name)
        elif generate:
            write(name, secrets.token_hex(32), "generated")
        return target.read_text() if target.exists() else ""

    database = env.get("postgres_db") or "crowdlens"
    for role, setting in ROLES.items():
        password = settle(f"postgres_{role}_password", True)
        user = (env.get("postgres_admin_user") or "crowdlens_admin") if role == "admin" else f"crowdlens_{role}"
        if not re.fullmatch(r"[\w.~-]+", password):
            raise SystemExit(f"POSTGRES_{role.upper()}_PASSWORD may hold only letters, digits and . _ ~ -")
        # Addresses always point at the database in this compose file. A development address in the env file is not used.
        write(setting or "migration_database_url", f"postgresql+asyncpg://{user}:{password}@postgres:5432/{database}", "generated")
    for name in GENERATED:
        settle(name, True)
    for name in REQUIRED + OPTIONAL:
        settle(name, False)
        if not (folder / name).exists():
            write(name, "", "MISSING" if name in REQUIRED else "empty (optional)")
        elif name in REQUIRED and not (folder / name).stat().st_size:
            report["MISSING"].append(name)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    options = parser.parse_args()
    repository = Path(__file__).resolve().parents[1]
    if options.out.resolve().is_relative_to(repository):
        sys.exit("Choose a folder outside the repository.")
    os.umask(0o077)
    outcome = prepare(read_env(options.env_file), options.out)
    for heading, names in outcome.items():
        if names:
            print(f"{heading}: {', '.join(names)}")
    print("Keep a copy of backup_key and vault_master_key somewhere else. Without them no backup or saved credential can be read.")
    sys.exit(bool(outcome["MISSING"]))
