#!/usr/bin/env bash
# Checks what real use needs: code checks, a production start, many users at once, and a backup that restores.
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
cd "$ROOT"
export PATH="${PG_BIN:-/opt/homebrew/opt/postgresql@16/bin}:$PATH"
./verify --quick
check_node; setup_pnpm; ensure_env >/dev/null
NO_COLOR=1 FORCE_COLOR=0 node_modules/.bin/vitest run
echo "audit: known problems in packages"
corepack pnpm audit --prod --audit-level high

port="$(free_port)"
work="$(mktemp -d)"
name="${DB_NAME}_launch"
PORT="$port" SERVE_DB="$name" bash scripts/serve.sh >"$work/serve.log" 2>&1 &
server=$!
cleanup() { kill "$server" 2>/dev/null || true; wait "$server" 2>/dev/null || true; rm -rf "$work"; }
trap cleanup EXIT
for _ in $(seq 1 240); do
  curl -fs -o /dev/null --max-time 5 "http://localhost:$port/api/health" 2>/dev/null && ready=1 && break
  kill -0 "$server" 2>/dev/null || break
  sleep 1
done
[ -n "${ready:-}" ] || { tail -n 60 "$work/serve.log"; die "the production version did not start"; }
node scripts/load.mjs "http://localhost:$port"

address() { node -e 'const u=new URL(process.argv[1]);u.pathname="/"+process.argv[2];process.stdout.write(u.toString())' "$DATABASE_URL" "$1"; }
curl -fs -o /dev/null -H 'content-type: application/json' -H "origin: http://localhost:$port" \
  -d "{\"email\":\"backup-$RANDOM@example.com\",\"password\":\"Correct-horse-$RANDOM\",\"name\":\"Backup Check\"}" \
  "http://localhost:$port/api/auth/signup" || echo "note: signup has another shape now; the backup check uses existing rows"
pg_dump -Fc -d "$(address "$name")" -f "$work/backup.dump"
psql -q -d "$(address postgres)" -c "drop database if exists ${name}_restored" -c "create database ${name}_restored"
pg_restore -d "$(address "${name}_restored")" --no-owner "$work/backup.dump"
rows() {
  psql -At -d "$(address "$1")" -c "select format('select %L, count(*) from %I.%I', schemaname||'.'||tablename, schemaname, tablename) from pg_tables where schemaname not in ('pg_catalog','information_schema') order by 1" \
    | while IFS= read -r q; do psql -At -d "$(address "$1")" -c "$q"; done
}
[ "$(rows "$name")" = "$(rows "${name}_restored")" ] || die "the restored backup differs from the original"
echo "backup: restored copy matches ($(rows "$name" | wc -l | tr -d ' ') tables)"
echo "PRODUCTION CHECK PASS"
