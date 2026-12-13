#!/usr/bin/env bash
# Periodic read-only health watch for a shpindex compose stack (task 46).
# Checks: GET /healthz, 5xx + traceback counts in the app's recent compose logs,
# and new diagnostics rows of kind 'crash'. Alerts go to ALERT_LOG and, if `hc`
# exists, `hc send $HC_TARGET`. Read-only: no restarts, SELECT-only SQL.
#
# Env (all optional):
#   PROJECT=shpindex  URL=http://127.0.0.1:8027  ALERT_LOG=~/factory/logs/prod-alerts.log
#   HC_TARGET=t1b (or "none")  LOG_WINDOW=10m (first scan only; later scans start at the last good scan)  PROBE_TIMEOUT=60  ERR_THRESHOLD=1  STATE_DIR=~/.local/state/shpindex-watch/$PROJECT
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
PROBE_TIMEOUT=${PROBE_TIMEOUT:-60}
MAX_SCAN_SECS=21600 # cap on a catch-up log scan after failed/missed runs

[[ $PROJECT =~ ^[A-Za-z0-9_-]+$ ]] || { echo "bad PROJECT" >&2; exit 2; }
[[ $LOG_WINDOW =~ ^[0-9]{1,4}[smh]$ ]] || { echo "bad LOG_WINDOW" >&2; exit 2; }
[[ $ERR_THRESHOLD =~ ^[0-9]{1,6}$ ]] || { echo "bad ERR_THRESHOLD" >&2; exit 2; }
[[ $PROBE_TIMEOUT =~ ^[0-9]{1,4}$ ]] || { echo "bad PROBE_TIMEOUT" >&2; exit 2; }
# Exit codes: 0 ok, 1 currently failing (alerted), 2 bad config, 3 state dir/write error.
mkdir -p "$STATE_DIR" "$(dirname "$ALERT_LOG")" || { echo "cannot create state/log dir" >&2; exit 3; }

alert() { # alert MESSAGE: log it and notify the coordinator
  local msg="shpindex-watch[$PROJECT] $1"
  printf '%s %s\n' "$(date -Is)" "$msg" >>"$ALERT_LOG" || echo "cannot write ALERT_LOG" >&2
  echo "$msg"
  if [ "$HC_TARGET" != none ] && command -v hc >/dev/null 2>&1; then
    timeout 20 hc send "$HC_TARGET" "$msg" >/dev/null 2>&1 || true
  fi
}

# write_state NAME VALUE: atomic (tmp + mv); a failure is fatal (exit 3) since
# lost state would cause duplicate or missed alerts.
write_state() {
  local tmp="$STATE_DIR/.$1.tmp.$$"
  if ! { printf '%s\n' "$2" >"$tmp" && mv -f "$tmp" "$STATE_DIR/$1"; }; then
    rm -f "$tmp"
    alert "STATE WRITE FAILED ($1 in $STATE_DIR)"
    exit 3
  fi
}
# read_num NAME: print the stored decimal (leading zeros normalized) or return 1.
read_num() {
  local v
  [ -f "$STATE_DIR/$1" ] || return 1
  v=$(<"$STATE_DIR/$1") || return 1
  [[ $v =~ ^[0-9]{1,18}$ ]] || return 1
  echo $((10#$v))
}

compose() { timeout "$PROBE_TIMEOUT" docker compose -p "$PROJECT" "$@"; }

problems=()
now=$(date +%s)

# 1. healthz: transport success AND HTTP 200
code=$(curl -s -o /dev/null --connect-timeout 5 -m 10 -w '%{http_code}' "$URL/healthz" 2>/dev/null)
crc=$?
[ "$crc" -eq 0 ] && [ "$code" = 200 ] || problems+=("healthz curl_rc=$crc http=${code:-000}")

# 2. 5xx responses and tracebacks in app logs since the last successful scan
# (so consecutive runs are overlap-free but gap-free), counts only.
if last_scan=$(read_num last_scan) && [ "$last_scan" -le "$now" ]; then
  [ $((now - last_scan)) -le "$MAX_SCAN_SECS" ] || last_scan=$((now - MAX_SCAN_SECS))
  since=$(date -u -d "@$last_scan" +%Y-%m-%dT%H:%M:%SZ)
else
  since=$LOG_WINDOW
fi
if logs=$(compose logs --no-color --since "$since" app 2>/dev/null); then
  n5xx=$(grep -cE '" 5[0-9]{2}( |$)' <<<"$logs" || true)
  nexc=$(grep -cE 'Traceback \(most recent call last\)' <<<"$logs" || true)
  [ "${n5xx:-0}" -lt "$ERR_THRESHOLD" ] || problems+=("${n5xx} 5xx since ${since}")
  [ "${nexc:-0}" -lt "$ERR_THRESHOLD" ] || problems+=("${nexc} tracebacks since ${since}")
  write_state last_scan "$now"
else
  problems+=("compose logs failed/timed out")
fi

# 3. new diagnostics crash rows (read-only SELECT). Until a 'crash' kind is
# emitted (a later task) this sees no rows and reports nothing.
crash_max=$(compose exec -T -e PGOPTIONS='-c default_transaction_read_only=on' db \
  psql -X -q -A -t -v ON_ERROR_STOP=1 -U "${PGUSER:-booksync}" -d "${PGDATABASE:-booksync}" \
  -c "SELECT COALESCE(max(id), 0) FROM diagnostics WHERE kind = 'crash'" 2>/dev/null) || crash_max=""
crash_max=${crash_max//[[:space:]]/}
if [[ $crash_max =~ ^[0-9]{1,18}$ ]]; then
  crash_max=$((10#$crash_max))
  if [ -f "$STATE_DIR/crash_last_id" ]; then
    if last=$(read_num crash_last_id); then
      if [ "$crash_max" -gt "$last" ]; then
        alert "new crash diagnostics (latest id $crash_max, previous $last)"
        write_state crash_last_id "$crash_max"
      fi
    else
      # corrupt checkpoint: report, never silently re-baseline (delete the file to reset)
      problems+=("crash checkpoint corrupt (rm $STATE_DIR/crash_last_id)")
    fi
  else
    write_state crash_last_id "$crash_max" # first run: baseline, no alert on history
  fi
else
  problems+=("crash query failed/timed out")
fi

# Failure state machine: alert on ok->fail, fail->ok, and hourly reminders.
if [ ${#problems[@]} -gt 0 ]; then
  sig=$(IFS=';'; echo "${problems[*]}")
  if [ ! -f "$STATE_DIR/failing_since" ]; then
    write_state failing_since "$now"; write_state last_alert "$now"
    alert "FAILING: $sig"
  else
    if lastalert=$(read_num last_alert) && [ "$lastalert" -le "$now" ]; then
      note=""
    else
      lastalert=0; note=" [reminder state invalid, reset]"
    fi
    if [ $((now - lastalert)) -ge "$REMIND_SECS" ]; then
      write_state last_alert "$now"
      since_txt=unknown
      if since_ts=$(read_num failing_since); then since_txt=$(date -d "@$since_ts" -Is); fi
      alert "STILL FAILING (since $since_txt)$note: $sig"
    else
      echo "still failing, already alerted: $sig"
    fi
  fi
  exit 1
fi
if [ -f "$STATE_DIR/failing_since" ]; then
  rm -f "$STATE_DIR/failing_since" "$STATE_DIR/last_alert" || { alert "STATE WRITE FAILED (clearing failure state)"; exit 3; }
  alert "RECOVERED: healthz ok, no error spike"
else
  echo "ok"
fi
