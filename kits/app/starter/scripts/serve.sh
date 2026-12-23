#!/usr/bin/env bash
# Runs the production web build and the API together in the foreground on $PORT and $PORT + 1.
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
cd "$ROOT"
web_port="${PORT:?PORT is not set}"
check_node; setup_pnpm; ensure_env >/dev/null; ensure_deps
export WEB_PORT="$web_port" API_PORT="$((web_port + 1))"
export WEB_ORIGIN="http://localhost:$WEB_PORT" RATE_LIMIT_AUTH_MAX=1000 RATE_LIMIT_MAX=10000
unset PORT
$NODE apps/api/scripts/testdb.ts ensure "${SERVE_DB:-$DB_NAME}"
if [ -n "${SERVE_DB:-}" ]; then
  DATABASE_URL="$(node -e 'const u=new URL(process.argv[1]);u.pathname="/"+process.argv[2];process.stdout.write(u.toString())' "$DATABASE_URL" "$SERVE_DB")"
  export DATABASE_URL
fi
(cd apps/web && ./node_modules/.bin/next build)
trap 'kill 0' EXIT INT TERM
(cd apps/api && exec $NODE src/server.ts) &
(cd apps/web && exec ./node_modules/.bin/next start --port "$WEB_PORT") &
while kill -0 %1 2>/dev/null && kill -0 %2 2>/dev/null; do sleep 1; done
echo "error: a server stopped" >&2
exit 1
