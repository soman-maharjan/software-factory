#!/usr/bin/env bash
# Puts the app online on a server with Docker, or takes the last launch back.
#
#   WEB_ORIGIN=https://example.com ./launch.sh    back up, build, migrate and start
#   ./launch.sh undo                              go back to the version before
#   ./launch.sh backup                            save the database to backups/
#
# Undo changes the app's version, not its data. To restore data, see backups/.
set -euo pipefail
cd "$(dirname "$0")"
die() { echo "error: $*" >&2; exit 1; }
docker info >/dev/null 2>&1 || die "Docker is not running"
mkdir -p .launch backups; chmod 700 .launch backups
if [ ! -f .launch/env ]; then
  [ -n "${WEB_ORIGIN:-}" ] || die "set WEB_ORIGIN to the public https address, e.g. WEB_ORIGIN=https://example.com ./launch.sh"
  case "$WEB_ORIGIN" in https://*) ;; *) die "WEB_ORIGIN must start with https://" ;; esac
  name="$(basename "$PWD" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' | sed 's/^-*//; s/-*$//')"
  (umask 077; printf 'PROJECT=%s\nWEB_ORIGIN=%s\nDB_PASSWORD=%s\nSESSION_SECRET=%s\n' "$name" "$WEB_ORIGIN" \
    "$(openssl rand -hex 24)" "$(openssl rand -hex 32)" > .launch/env)
fi
set -a; . .launch/env; set +a
compose() { VERSION="$1" docker compose -p "$PROJECT" -f compose.production.yml "${@:2}"; }
now="$(cat .launch/current 2>/dev/null || true)"
backup() {
  [ -n "$now" ] || return 0
  file="backups/$(date +%Y%m%d-%H%M%S).dump"
  (umask 077; compose "$now" exec -T db pg_dump -U app -Fc app > "$file")
  echo "backup saved: $file"
}
case "${1:-up}" in
  up)
    backup
    next="$(date +%Y%m%d%H%M%S)"
    compose "$next" build
    if compose "$next" up -d --wait; then
      [ -z "$now" ] || echo "$now" > .launch/previous
      echo "$next" > .launch/current
      echo "running on http://127.0.0.1:${LAUNCH_PORT:-3000}. Point your https address at it."
    else
      compose "$next" logs --tail 40
      [ -z "$now" ] || { echo "putting the last version back"; compose "$now" up -d --wait --no-deps --no-build api web; }
      die "the new version did not start"
    fi ;;
  undo)
    before="$(cat .launch/previous 2>/dev/null || true)"
    [ -n "$before" ] || die "there is no earlier version"
    compose "$before" up -d --wait --no-deps --no-build api web
    echo "$before" > .launch/current; rm -f .launch/previous
    echo "back on version $before" ;;
  backup) [ -n "$now" ] || die "nothing is running yet"; backup ;;
  *) die "usage: ./launch.sh [undo|backup]" ;;
esac
