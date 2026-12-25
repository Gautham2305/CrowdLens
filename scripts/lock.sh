#!/usr/bin/env bash
# Resolve the Python locks again. Pass --upgrade to take new versions. Commit both files.
set -euo pipefail
cd "$(dirname "$0")/.."
common=(--universal --python-version 3.13 --generate-hashes --custom-compile-command "scripts/lock.sh" --quiet "$@")
uv pip compile pyproject.toml "${common[@]}" -o requirements/runtime.lock
uv pip compile pyproject.toml --extra dev -c requirements/runtime.lock "${common[@]}" -o requirements/dev.lock
