#!/usr/bin/env bash
#
# The server's logs, copied off it every hour, kept for analysis rather than
# for a restore:
#   - the system journal (the server's services and every container's
#     output) as plain text, one gzip file per hour:
#     LOGS_DIR/journal/<UTC day>/<UTC hour>.log.gz, each line
#     "<time UTC> <container or service>: <message>";
#   - LOGS_DIR/security (the security checks' reports, roles/security) and
#     LOGS_PATHS (nginx's logs) as they are.
# restic sends only what is new since the last run, into the nightly backup's
# encrypted repository, as snapshots tagged hostkit-logs: a restore or rebuild
# never uses them (they take hostkit-backup), and ops/fetch-logs.sh
# downloads a range of days to read with zgrep. The nightly backup's prune
# frees what retention drops here.
#
# Kept: LOGS_KEEP_DAYS on the server; in the repository LOGS_RETENTION, so a
# day stays retrievable for LOGS_KEEP_DAYS plus the oldest monthly snapshot.
# A file holds the hours since the run before, so after a stop it can hold
# more than one hour; every line carries its time.
#
# Config: /etc/hostkit-backup/backup.conf (Ansible `backup` role).
#
# Usage: hostkit-logs            # write the hours since the last run, upload, retention
#        hostkit-logs --export   # write them only (testing)

set -Eeuo pipefail

CONF="${HOSTKIT_BACKUP_CONF:-/etc/hostkit-backup/backup.conf}"
# shellcheck source=/dev/null
. "$CONF"
: "${RESTIC_ENV_FILE:?}" "${BACKUP_HOST:?}" "${STATE_DIR:?}" "${LOGS_DIR:?}"
LOGS_PATHS="${LOGS_PATHS:-}"
LOGS_KEEP_DAYS="${LOGS_KEEP_DAYS:-90}"
LOGS_RETENTION="${LOGS_RETENTION:---keep-hourly 24 --keep-daily 7 --keep-weekly 4 --keep-monthly 3}"

log() { echo "hostkit-logs: $*"; }
trap 'log "FAILED at line $LINENO"' ERR

exec 9>/run/hostkit-logs.lock
flock -n 9 || { log "already running"; exit 1; }

CURSOR="$STATE_DIR/logs-cursor"
mkdir -p "$STATE_DIR" "$LOGS_DIR/journal" "$LOGS_DIR/security"
chmod 700 "$STATE_DIR" "$LOGS_DIR"

# One text line per journal entry; the name is the container's when Docker wrote it.
as_text() {
  jq -r '(.__REALTIME_TIMESTAMP | tonumber) as $us
    | (($us / 1000000 | floor | strftime("%Y-%m-%dT%H:%M:%S")) + "."
       + ("000000" + ($us % 1000000 | tostring))[-6:] + "Z") as $t
    | (.MESSAGE | if type == "array" then (try implode catch "(binary)") elif . == null then "" else . end) as $m
    | "\($t) \(.CONTAINER_NAME // .SYSLOG_IDENTIFIER // ._COMM // "-"): \($m)"'
}

# Appends (gzip members concatenate), so a second run in the same hour adds to it.
write() {  # <file> ; entries on stdin
  local tmp; tmp="$(mktemp)"
  as_text > "$tmp"
  if [ -s "$tmp" ]; then
    mkdir -p "$(dirname "$1")"
    gzip -c "$tmp" >> "$1"
  fi
  rm -f "$tmp"
}

until_s=$(( $(date -u +%s) / 3600 * 3600 ))          # the top of this hour
label="$(date -u -d "@$(( until_s - 3600 ))" +%Y-%m-%d/%H)"

if [ ! -s "$CURSOR" ]; then
  # First run: what the journal already holds, one file per day.
  log "first run: the last $LOGS_KEEP_DAYS days of the journal"
  for ((i = LOGS_KEEP_DAYS; i >= 0; i--)); do
    from=$(( until_s / 86400 * 86400 - i * 86400 ))
    to=$(( from + 86400 < until_s ? from + 86400 : until_s ))
    [ "$from" -lt "$to" ] || continue
    journalctl -q -o json --since "@$from" --until "@$to" \
      | write "$LOGS_DIR/journal/$(date -u -d "@$from" +%Y-%m-%d)/day.log.gz"
  done
  journalctl -q -n 1 -o json --until "@$until_s" | jq -r '.__CURSOR' > "$CURSOR"
else
  journalctl -q -o json --cursor-file="$CURSOR" --until "@$until_s" \
    | write "$LOGS_DIR/journal/$label.log.gz"
fi

# Older days leave the server (the repository keeps them per LOGS_RETENTION).
cutoff="$(date -u -d "-$LOGS_KEEP_DAYS days" +%Y-%m-%d)"
for d in "$LOGS_DIR"/journal/* "$LOGS_DIR"/security/*; do
  [ -d "$d" ] && [[ "$(basename "$d")" < "$cutoff" ]] && rm -rf "$d"
done

[ "${1:-}" = "--export" ] && { log "written: $LOGS_DIR/journal/$label.log.gz"; exit 0; }

paths=("$LOGS_DIR")
for p in $LOGS_PATHS; do [ -e "$p" ] && paths+=("$p"); done

set -a
# shellcheck source=/dev/null
. "$RESTIC_ENV_FILE"
set +a
# The nightly backup holds the repository's lock while it prunes: wait for it.
restic backup -q --host "$BACKUP_HOST" --tag hostkit-logs --retry-lock 30m "${paths[@]}"
# shellcheck disable=SC2086
restic forget -q --host "$BACKUP_HOST" --tag hostkit-logs --group-by host,tags --retry-lock 30m $LOGS_RETENTION
date -u '+%Y-%m-%dT%H:%M:%SZ' > "$STATE_DIR/logs-success"
