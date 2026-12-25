#!/usr/bin/env bash
# The whole product in a browser: web, API, worker and PostgreSQL as separate processes, against a site on loopback.
# Everything runs in its own network namespace with no route out, and model answers are scripted. Root only.
#
#   scripts/e2e.sh [playwright arguments]     needs "npm run build" in apps/web first
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ "${1:-}" != --inside ]; then
  export CROWDLENS_TEST_PGDATA="${TMPDIR:-/tmp}/crowdlens-e2e-$$"
  exec unshare --net "$0" --inside "$@"
fi
shift
python3 -c 'import fcntl,socket,struct; s=socket.socket(); fcntl.ioctl(s,0x8914,struct.pack("16sh",b"lo",1))'
cd "$ROOT"
logs="${CROWDLENS_E2E_LOGS:-/tmp/crowdlens-e2e-logs}"; mkdir -p "$logs"
stack=""; web=""
finish() {
  # Each runs in its own process group, so its children end with it.
  for group in $stack $web; do kill -- "-$group" 2>/dev/null || true; done
  wait 2>/dev/null || true
  scripts/test_stack.sh down >/dev/null 2>&1 || true
}
trap finish EXIT
scripts/test_stack.sh up >"$logs/database.log" 2>&1
APP_BASE_URL=http://127.0.0.1:3100 API_BASE_URL=http://127.0.0.1:3100 ADMIN_EMAILS=operator@crowdlens.local INFERENCE_MICROS_PER_CREDIT=200000 \
  setsid scripts/test_stack.sh run -m backend.tests.e2e_stack >"$logs/stack.log" 2>&1 & stack=$!
setsid node apps/web/node_modules/next/dist/bin/next start apps/web --port 3100 --hostname 127.0.0.1 >"$logs/web.log" 2>&1 & web=$!
for _ in $(seq 60); do
  curl -sf --noproxy '*' http://127.0.0.1:8000/api/auth/providers >/dev/null && curl -sf --noproxy '*' http://127.0.0.1:3100/whop >/dev/null && break
  kill -0 "$stack" "$web" || { tail -n 60 "$logs"/*.log; exit 1; }
  sleep 1
done
cd apps/web
E2E_BASE_URL=http://127.0.0.1:3100 npx playwright test --trace off "$@" || { tail -n 80 "$logs/stack.log" "$logs/web.log"; exit 1; }
