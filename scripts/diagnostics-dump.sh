#!/usr/bin/env bash
# Read-only dump of uploaded diagnostics for one user (spec §25).
#   COMPOSE_PROJECT_NAME=shpindex scripts/diagnostics-dump.sh eli --kind perf --since 1h
# Options: --kind perf|log|crash|metrics|report   --since N{m,h,d}   --limit N (default 500)
# Runs one SELECT through `docker compose exec` + psql. The username and filters
# are bound as psql variables (never interpolated into the SQL text), the session
# is read-only, and nothing about tokens is selected.
set -euo pipefail
cd "$(dirname "$0")/.."

usage() { echo "usage: $0 USERNAME [--kind perf|log|crash|metrics|report] [--since 1h] [--limit N]" >&2; exit 2; }
[ $# -ge 1 ] || usage
user=$1; shift
kind=""; since=""; limit=500
while [ $# -gt 0 ]; do
  [ $# -ge 2 ] || usage
  case $1 in
    --kind) kind=$2 ;;
    --since) since=$2 ;;
    --limit) limit=$2 ;;
    *) usage ;;
  esac
  shift 2
done
case $kind in ""|perf|log|crash|metrics|report) ;; *) echo "bad --kind" >&2; exit 2 ;; esac
[[ $limit =~ ^[0-9]{1,5}$ ]] && [ "$limit" -ge 1 ] || { echo "bad --limit" >&2; exit 2; }
interval=""
if [ -n "$since" ]; then
  [[ $since =~ ^([0-9]{1,6})([mhd])$ ]] || { echo "bad --since (e.g. 30m, 1h, 2d)" >&2; exit 2; }
  case ${BASH_REMATCH[2]} in m) unit=minutes ;; h) unit=hours ;; d) unit=days ;; esac
  interval="${BASH_REMATCH[1]} $unit"
fi

# stdin is fed to psql with -f -, which (unlike -c) expands :'var' bindings.
docker compose exec -T -e PGOPTIONS='-c default_transaction_read_only=on' db \
  psql -X -q -v ON_ERROR_STOP=1 -U "${PGUSER:-booksync}" -d "${PGDATABASE:-booksync}" \
  -A -t -F $'\t' \
  -v "uname=$user" -v "kind=$kind" -v "since=$interval" -v "lim=$limit" -f - <<'SQL'
SELECT * FROM (
  SELECT d.received_at, d.kind, d.device_id, d.build, d.ts,
         regexp_replace(d.text, E'[\\r\\n]+', ' ⏎ ', 'g') AS text, d.id
  FROM diagnostics d JOIN users u ON u.id = d.user_id
  WHERE lower(u.username) = lower(:'uname')
    AND (:'kind' = '' OR d.kind = :'kind')
    AND (:'since' = '' OR d.received_at > now() - NULLIF(:'since', '')::interval)
  ORDER BY d.id DESC
  LIMIT :lim
) recent ORDER BY id;
SQL
