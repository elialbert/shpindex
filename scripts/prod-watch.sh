#!/usr/bin/env bash
# Periodic read-only health watch for a shpindex compose stack (task 46).
# Checks: GET /healthz, 5xx + traceback counts in the app's recent compose logs,
# and new diagnostics rows of kind 'crash'. Alerts go to ALERT_LOG and, if `hc`
# exists, `hc send $HC_TARGET`. Read-only: no restarts, SELECT-only SQL.
#
# Env (all optional):
#   PROJECT=shpindex  URL=http://127.0.0.1:8027  ALERT_LOG=~/factory/logs/prod-alerts.log
#   HC_TARGET=t1b (or "none")  LOG_WINDOW=10m  ERR_THRESHOLD=1  STATE_DIR=~/.local/state/shpindex-watch/$PROJECT
#   PGUSER=booksync  PGDATABASE=booksync
# Alert policy: on transition to failing, on recovery, and at most one reminder per
# hour while failing. A new crash row alerts once (last seen id is kept in STATE_DIR).
# Never prints log contents or tokens, only counts and short signatures.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 2

PROJECT=${PROJECT:-shpindex}
URL=${URL:-http://127.0.0.1:8027}
ALERT_LOG=${ALERT_LOG:-$HOME/factory/logs/prod-alerts.log}
HC_TARGET=${HC_TARGET:-t1b}
LOG_WINDOW=${LOG_WINDOW:-10m}
ERR_THRESHOLD=${ERR_THRESHOLD:-1}
STATE_DIR=${STATE_DIR:-$HOME/.local/state/shpindex-watch/$PROJECT}
REMIND_SECS=3600

[[ $PROJECT =~ ^[A-Za-z0-9_-]+$ ]] || { echo "bad PROJECT" >&2; exit 2; }
[[ $LOG_WINDOW =~ ^[0-9]{1,4}[smh]$ ]] || { echo "bad LOG_WINDOW" >&2; exit 2; }
[[ $ERR_THRESHOLD =~ ^[0-9]{1,6}$ ]] || { echo "bad ERR_THRESHOLD" >&2; exit 2; }
mkdir -p "$STATE_DIR" "$(dirname "$ALERT_LOG")"

alert() { # alert MESSAGE: log it and notify the coordinator
  local msg="shpindex-watch[$PROJECT] $1"
  printf '%s %s\n' "$(date -Is)" "$msg" >>"$ALERT_LOG"
  echo "$msg"
  if [ "$HC_TARGET" != none ] && command -v hc >/dev/null 2>&1; then
    hc send "$HC_TARGET" "$msg" >/dev/null 2>&1 || true
  fi
}

compose() { docker compose -p "$PROJECT" "$@"; }

problems=()

# 1. healthz
code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$URL/healthz" 2>/dev/null) || true
[ "${code:-000}" = 200 ] || problems+=("healthz http=${code:-000}")

# 2. 5xx responses and tracebacks in recent app logs (counts only)
if logs=$(compose logs --no-color --since "$LOG_WINDOW" app 2>/dev/null); then
  n5xx=$(grep -cE '" 5[0-9]{2}( |$)' <<<"$logs" || true)
  nexc=$(grep -cE 'Traceback \(most recent call last\)' <<<"$logs" || true)
  [ "${n5xx:-0}" -lt "$ERR_THRESHOLD" ] || problems+=("${n5xx} 5xx in ${LOG_WINDOW}")
  [ "${nexc:-0}" -lt "$ERR_THRESHOLD" ] || problems+=("${nexc} tracebacks in ${LOG_WINDOW}")
else
  problems+=("compose logs failed")
fi

# 3. new diagnostics crash rows (read-only SELECT). Until a 'crash' kind is
# emitted (a later task) this sees no rows and reports 0.
crash_max=$(compose exec -T -e PGOPTIONS='-c default_transaction_read_only=on' db \
  psql -X -q -A -t -v ON_ERROR_STOP=1 -U "${PGUSER:-booksync}" -d "${PGDATABASE:-booksync}" \
  -c "SELECT COALESCE(max(id), 0) FROM diagnostics WHERE kind = 'crash'" 2>/dev/null) || crash_max=""
crash_max=${crash_max//[[:space:]]/}
if [[ $crash_max =~ ^[0-9]+$ ]]; then
  last_file=$STATE_DIR/crash_last_id
  if [ -f "$last_file" ]; then
    last=$(<"$last_file")
    [[ $last =~ ^[0-9]+$ ]] || last=$crash_max
  else
    last=$crash_max # first run: baseline, don't alert on history
  fi
  if [ "$crash_max" -gt "$last" ]; then
    alert "new crash diagnostics (latest id $crash_max, previous $last)"
  fi
  echo "$crash_max" >"$last_file"
else
  problems+=("crash query failed")
fi

# Failure state machine: alert on ok->fail, fail->ok, and hourly reminders.
now=$(date +%s)
fail_file=$STATE_DIR/failing_since
remind_file=$STATE_DIR/last_alert
if [ ${#problems[@]} -gt 0 ]; then
  sig=$(IFS=';'; echo "${problems[*]}")
  if [ ! -f "$fail_file" ]; then
    echo "$now" >"$fail_file"; echo "$now" >"$remind_file"
    alert "FAILING: $sig"
  else
    lastalert=$(<"$remind_file")
    [[ $lastalert =~ ^[0-9]+$ ]] || lastalert=0
    if [ $((now - lastalert)) -ge "$REMIND_SECS" ]; then
      echo "$now" >"$remind_file"
      alert "STILL FAILING (since $(date -d "@$(<"$fail_file")" -Is)): $sig"
    else
      echo "still failing, already alerted: $sig"
    fi
  fi
  exit 1
fi
if [ -f "$fail_file" ]; then
  rm -f "$fail_file" "$remind_file"
  alert "RECOVERED: healthz ok, no error spike"
else
  echo "ok"
fi
