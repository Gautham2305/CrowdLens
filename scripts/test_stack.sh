#!/usr/bin/env bash
# Disposable, keyless test stack: PostgreSQL 16 with the production role split on 127.0.0.1:55439.
#
#   scripts/test_stack.sh up            create cluster, roles, migrate to head
#   scripts/test_stack.sh reset         drop and recreate the database
#   scripts/test_stack.sh env           print the environment the suite expects
#   scripts/test_stack.sh test [args]   run pytest inside that environment
#   scripts/test_stack.sh shards [N]    run the whole suite in N isolated network namespaces (root only);
#                                       each has its own PostgreSQL and loopback, and no route out
#   scripts/test_stack.sh browsers      alias an already installed Chromium to the revision Playwright pins
#   scripts/test_stack.sh down          stop the server and delete the cluster
#
# Nothing here reads .env. All credentials are fixed test values bound to loopback.
set -euo pipefail
# Tests hold a thousand connections at once, as the production services may. The usual limit is 1024.
[ "$(ulimit -n)" -ge 20000 ] || ulimit -n 20000 || true

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT=55439
DB=phase0_crowdlens
DATA="${CROWDLENS_TEST_PGDATA:-/tmp/crowdlens-test-pg}"
PGBIN="${PGBIN:-$(ls -d /usr/lib/postgresql/16/bin 2>/dev/null || dirname "$(command -v postgres)")}"
ALIASED=/opt/crowdlens-test-browsers
BROWSERS="$([ -d $ALIASED ] && echo $ALIASED || echo "${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}")"
PY="${PYTHON:-$ROOT/.venv/bin/python}"

# PostgreSQL refuses to run as root; use the packaged account when we are root.
as_pg() { if [ "$(id -u)" = 0 ]; then setpriv --reuid=postgres --regid=postgres --init-groups "$@"; else "$@"; fi; }
# Browsers and the target sandbox must run unprivileged, as they do in the worker image.
TEST_USER="${CROWDLENS_TEST_USER:-crowdtest}"
as_tester() {
  if [ "$(id -u)" = 0 ] && id "$TEST_USER" >/dev/null 2>&1; then
    HOME="$(getent passwd "$TEST_USER" | cut -d: -f6)" setpriv --reuid="$TEST_USER" --regid="$TEST_USER" --init-groups "$@"
  else "$@"; fi
}
psql_owner() { PGPASSWORD=owner_test psql -qXv ON_ERROR_STOP=1 -h 127.0.0.1 -p $PORT -U crowdlens_owner "$@"; }

export_env() {
  cat <<ENV
export APP_ENV=test
export DATABASE_URL=postgresql+asyncpg://crowdlens_app:app_test@127.0.0.1:$PORT/$DB
export DATABASE_ADMIN_URL=postgresql+asyncpg://crowdlens_control:control_test@127.0.0.1:$PORT/$DB
export DATABASE_AUTH_URL=postgresql+asyncpg://crowdlens_auth:auth_test@127.0.0.1:$PORT/$DB
export DATABASE_BILLING_URL=postgresql+asyncpg://crowdlens_billing:billing_test@127.0.0.1:$PORT/$DB
export DATABASE_PLATFORM_URL=postgresql+asyncpg://crowdlens_platform:platform_test@127.0.0.1:$PORT/$DB
export MIGRATION_DATABASE_URL=postgresql+asyncpg://crowdlens_owner:owner_test@127.0.0.1:$PORT/$DB
export SESSION_SECRET=test-session-secret-key-at-least-32-bytes
export VAULT_MASTER_KEY=test-master-encryption-key-at-least-32-bytes
export MANIFEST_SIGNING_KEY=test-manifest-signing-key-at-least-32-bytes
export ARTIFACTS_DIR=${TMPDIR:-/tmp}/crowdlens-test-artifacts-\$\$
export PYTHONDONTWRITEBYTECODE=1
export REQUEST_LIMITS=false
# One database serves many tests, so they share a month. A test about the limit sets its own.
export MAX_EXPERIMENT_BUDGET_USD=1000
export PLAYWRIGHT_BROWSERS_PATH=$BROWSERS
export ANTHROPIC_API_KEY= OPENAI_API_KEY= GEMINI_API_KEY=
export WHOP_API_KEY= WHOP_WEBHOOK_SECRET= GOOGLE_CLIENT_ID= GOOGLE_CLIENT_SECRET=
ENV
}

create_db() {
  psql_owner -d postgres -c "DROP DATABASE IF EXISTS $DB WITH (FORCE)" -c "CREATE DATABASE $DB"
  # The shipped role bootstrap is what the tests exercise.
  psql_owner -d "$DB" -Atc "SELECT 'DROP ROLE '||rolname||';' FROM pg_roles WHERE rolname LIKE 'crowdlens\_%' AND rolname <> 'crowdlens_owner'" \
    | psql_owner -d "$DB" >/dev/null
  POSTGRES_APP_PASSWORD=app_test POSTGRES_CONTROL_PASSWORD=control_test POSTGRES_AUTH_PASSWORD=auth_test \
    POSTGRES_BILLING_PASSWORD=billing_test POSTGRES_PLATFORM_PASSWORD=platform_test \
    psql_owner -d "$DB" -f "$ROOT/deploy/postgres-roles.sql"
  (cd "$ROOT" && eval "$(export_env)" && DATABASE_ADMIN_URL="$MIGRATION_DATABASE_URL" "$PY" -m alembic upgrade head)
}

start() { as_pg "$PGBIN/pg_ctl" -D "$DATA" -l "$DATA/server.log" -w -o "-p $PORT -c listen_addresses=127.0.0.1 -c unix_socket_directories=$DATA -c fsync=off -c max_connections=200" start >/dev/null; }

case "${1:-up}" in
  up)
    if [ ! -f "$DATA/PG_VERSION" ]; then
      mkdir -p "$DATA"; [ "$(id -u)" = 0 ] && chown postgres:postgres "$DATA"; chmod 700 "$DATA"
      pw="$(mktemp)"; echo owner_test > "$pw"; chmod 644 "$pw"
      as_pg "$PGBIN/initdb" -D "$DATA" -U crowdlens_owner --pwfile="$pw" --auth=scram-sha-256 -E UTF8 >/dev/null; rm -f "$pw"
    fi
    as_pg "$PGBIN/pg_ctl" -D "$DATA" status >/dev/null 2>&1 || start
    psql_owner -d "$DB" -c 'SELECT 1' >/dev/null 2>&1 || create_db
    echo "PostgreSQL ready on 127.0.0.1:$PORT/$DB" ;;
  reset) create_db ;;
  env) export_env ;;
  test) shift; cd "$ROOT"; eval "$(export_env)"; as_tester "$PY" -m pytest -p no:cacheprovider "$@" ;;
  run) shift; cd "$ROOT"; eval "$(export_env)"; as_tester "$PY" "$@" ;;
  shards)
    n="${2:-4}"; logs="${CROWDLENS_TEST_LOGS:-/tmp/crowdlens-test-logs}"; mkdir -p "$logs"; rm -f "$logs"/shard-*.log
    cd "$ROOT"
    # Tests that hold real time (twenty browser personas, all engines, a 40 s lease) lead one shard each.
    t=backend/tests
    slow=("$t/test_run_admission_integration.py::test_unified_worker_runs_twenty_scheduled_personas_offline[False]"
          "$t/test_run_admission_integration.py::test_unified_worker_runs_twenty_scheduled_personas_offline[True]"
          "$t/test_engines_and_pipeline.py::test_all_nine_engines_against_proving_ground_and_exporters"
          "$t/test_stage4_lease.py")
    mapfile -t files < <(printf '%s\n' "${slow[@]}"; ls $t/test_*.py | grep -v test_stage4_lease.py)
    skip=(); for item in "${slow[@]:0:3}"; do skip+=(--deselect "$item"); done
    pids=()
    for ((i=0; i<n; i++)); do
      lead=(); mine=()
      for ((j=i; j<${#files[@]}; j+=n)); do
        if ((j < 3)); then lead+=("${files[$j]}"); else mine+=("${files[$j]}"); fi
      done
      LEAD="${lead[*]}" CROWDLENS_TEST_PGDATA="/tmp/crowdlens-shard-$$-$i" unshare --net bash -c \
        'python3 -c "import fcntl,socket,struct; s=socket.socket(); fcntl.ioctl(s,0x8914,struct.pack(\"16sh\",b\"lo\",1))"; me="$0"; "$me" up >/dev/null 2>&1; rc=0; [ -z "$LEAD" ] || "$me" test -q "$LEAD" || rc=1; "$me" test -q "$@" || rc=1; "$me" down >/dev/null 2>&1; exit $rc' \
        "$ROOT/scripts/test_stack.sh" "${skip[@]}" "${mine[@]}" >"$logs/shard-$i.log" 2>&1 &
      pids+=($!)
    done
    rc=0; for p in "${pids[@]}"; do wait "$p" || rc=1; done
    grep -hE '^(FAILED|ERROR|SKIPPED)' "$logs"/shard-*.log || true
    for f in "$logs"/shard-*.log; do echo "$(basename "$f"): $(grep -E '^[0-9]+ (passed|failed|skipped|error)' "$f" | paste -sd'|')"; done
    exit $rc ;;
  browsers)
    # For machines whose Chromium was installed for another Playwright release and which cannot download one.
    # Test-only: the measured revision then differs from the shipped one, so production images never use this.
    want="$("$PY" -m playwright install --dry-run chromium | grep -o '[^/]*headless_shell-[0-9]*$' | head -1)"
    have="$(ls -d "${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}"/chromium_headless_shell-* | tail -1)"
    [ "$(basename "$have")" = "$want" ] && { echo "pinned revision present"; exit 0; }
    mkdir -p "$ALIASED"; rm -rf "${ALIASED:?}/$want"; cp -a "$have" "$ALIASED/$want"
    shell="$ALIASED/$want/chrome-headless-shell-linux64/chrome-headless-shell"
    [ ! -f "$shell.real" ] || mv "$shell.real" "$shell"
    id "$TEST_USER" >/dev/null 2>&1 || useradd -m "$TEST_USER"
    echo "aliased $(basename "$have") as $want" ;;
  down) as_pg "$PGBIN/pg_ctl" -D "$DATA" -m immediate stop || true; rm -rf "$DATA" ;;
  *) echo "usage: $0 up|reset|env|test|run|shards|browsers|down" >&2; exit 2 ;;
esac
