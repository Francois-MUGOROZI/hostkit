#!/usr/bin/env bash
#
# Off-box, encrypted backup of everything a fresh server needs to be rebuilt:
#   - every database on the shared engines, discovered at run time (adding an
#     app's database needs no change here), plus server-level state that lives
#     outside those databases — MSSQL logins, Postgres roles, Mongo users;
#   - Redis (it holds BullMQ queues, not just cache);
#   - plain directories (app env files, uploads, deployed config) and Docker
#     volumes whose files are safe to copy (MinIO objects + IAM, Caddy certs);
#   - images that can no longer be pulled from any registry (SAVED_IMAGES),
#     so a rebuild does not depend on a copy cached on the old server.
#
# Engines are found by their compose service label, never by container name,
# and credentials are read inside each container from its own environment, so
# no password appears on a command line or in this script's config.
#
# Dumps land in STAGING_DIR (kept until the next run, as a local copy); restic
# then encrypts, deduplicates and uploads them with the listed paths to the
# repository named in RESTIC_ENV_FILE. Switching storage provider means
# editing that file only.
#
# Config: /etc/hostkit-backup/backup.conf (rendered by the Ansible `backup` role).
#
# Usage: hostkit-backup             # dump + upload + retention
#        hostkit-backup --dump-only # dumps into STAGING_DIR only (testing, drills)
#        hostkit-backup --final <app> <path>...
#                               # before `hostkit lifecycle` deletes an app's data:
#                               # every dump plus those paths, tagged hostkit-final
#                               # and app:<app>, kept FINAL_KEEP_DAYS whatever
#                               # the nightly retention

set -Eeuo pipefail

CONF="${HOSTKIT_BACKUP_CONF:-/etc/hostkit-backup/backup.conf}"
# shellcheck source=/dev/null
. "$CONF"

: "${RESTIC_ENV_FILE:?}" "${BACKUP_HOST:?}" "${STAGING_DIR:?}" "${STATE_DIR:?}"
MSSQL_SERVICE="${MSSQL_SERVICE:-}"
MONGO_SERVICE="${MONGO_SERVICE:-}"
POSTGRES_SERVICE="${POSTGRES_SERVICE:-}"
REDIS_SERVICE="${REDIS_SERVICE:-}"
BACKUP_PATHS="${BACKUP_PATHS:-}"
BACKUP_VOLUMES="${BACKUP_VOLUMES:-}"
SAVED_IMAGES="${SAVED_IMAGES:-}"
EXCLUDE_DATABASES="${EXCLUDE_DATABASES:-}"
RETENTION="${RETENTION:---keep-daily 7 --keep-weekly 4 --keep-monthly 6}"
STORAGE_ALERT_GB="${STORAGE_ALERT_GB:-0}"
CHECK_WEEKDAY="${CHECK_WEEKDAY:-7}"
CHECK_READ_PARTS="${CHECK_READ_PARTS:-12}"
FINAL_KEEP_DAYS="${FINAL_KEEP_DAYS:-180}"
FINAL_APP=""
if [ "${1:-}" = "--final" ]; then
  FINAL_APP="${2:?usage: hostkit-backup --final <app> <path>...}"
  shift 2
fi

log() { echo "hostkit-backup: $*"; }

on_error() {
  log "FAILED at line $1"
  date -u '+%Y-%m-%dT%H:%M:%SZ line '"$1" > "$STATE_DIR/last-failure"
  exit 1
}
trap 'on_error $LINENO' ERR

exec 9>/run/hostkit-backup.lock
flock -n 9 || { log "another backup is already running"; exit 1; }

service_container() {
  local c
  # awk, not head: head exiting early could kill docker with SIGPIPE under pipefail.
  c="$(docker ps -q --filter "label=com.docker.compose.service=$1" | awk 'NR == 1')"
  [ -n "$c" ] || { log "no running container for compose service '$1'"; return 1; }
  echo "$c"
}

excluded() {
  local db
  for db in $EXCLUDE_DATABASES; do [ "$db" = "$1" ] && return 0; done
  return 1
}

dump_mssql() {
  local c db dbs
  c="$(service_container "$MSSQL_SERVICE")"
  mkdir -p "$STAGING_DIR/mssql"
  # shellcheck disable=SC2016  # expanded inside the container, not here
  local sqlcmd='SQLCMDPASSWORD="$MSSQL_SA_PASSWORD" /opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -C -b -h -1 -W -i /dev/stdin'

  # Captured first: a failure inside $(...) in a for list would not stop the run.
  dbs="$(echo "SET NOCOUNT ON; SELECT name FROM sys.databases WHERE database_id > 4 AND state_desc = 'ONLINE';" \
         | docker exec -i "$c" sh -c "$sqlcmd")"
  for db in $dbs; do
    excluded "$db" && continue
    log "mssql: $db"
    echo "BACKUP DATABASE [$db] TO DISK = N'/var/opt/mssql/backup/hostkit_$db.bak' WITH INIT, COPY_ONLY;" \
      | docker exec -i "$c" sh -c "$sqlcmd" >/dev/null
    docker cp "$c:/var/opt/mssql/backup/hostkit_$db.bak" "$STAGING_DIR/mssql/$db.bak"
    docker exec "$c" rm -f "/var/opt/mssql/backup/hostkit_$db.bak"
  done

  # Logins live in master, not in the database backups. Re-created with the
  # same SID and password hash, the restored databases' users map to them.
  log "mssql: logins"
  docker exec -i "$c" sh -c "$sqlcmd" > "$STAGING_DIR/mssql/logins.sql" <<'SQL'
SET NOCOUNT ON;
SELECT 'IF NOT EXISTS (SELECT 1 FROM sys.server_principals WHERE name = N''' + p.name COLLATE DATABASE_DEFAULT + ''') '
     + 'CREATE LOGIN ' + QUOTENAME(p.name)
     + ' WITH PASSWORD = ' + CONVERT(varchar(512), l.password_hash, 1) + ' HASHED'
     + ', SID = ' + CONVERT(varchar(256), p.sid, 1)
     + ', DEFAULT_DATABASE = ' + QUOTENAME(p.default_database_name)
     + ', CHECK_POLICY = OFF;'
FROM sys.server_principals p
JOIN sys.sql_logins l ON l.principal_id = p.principal_id
WHERE p.type = 'S' AND p.name NOT LIKE '##%' AND p.name <> 'sa';
SELECT pe.state_desc COLLATE DATABASE_DEFAULT + ' ' + pe.permission_name COLLATE DATABASE_DEFAULT
     + ' TO ' + QUOTENAME(pr.name) + ';'
FROM sys.server_permissions pe
JOIN sys.server_principals pr ON pr.principal_id = pe.grantee_principal_id
WHERE pr.type = 'S' AND pr.name NOT LIKE '##%' AND pr.name <> 'sa'
  AND pe.permission_name <> 'CONNECT SQL';
SQL
}

dump_mongo() {
  local c
  c="$(service_container "$MONGO_SERVICE")"
  mkdir -p "$STAGING_DIR/mongo"
  # Whole instance, including admin (users and roles). The password goes in a
  # short-lived config file inside the container, not on the command line.
  log "mongo: all databases"
  docker exec "$c" sh -c '
    umask 077; f=/tmp/.hostkit-mongodump.yaml; trap "rm -f $f" EXIT
    printf "password: '\''%s'\''\n" "$(printf %s "$MONGODB_INITDB_ROOT_PASSWORD" | sed "s/'\''/'\'''\''/g")" > "$f"
    mongodump --quiet --config "$f" --username "$MONGODB_INITDB_ROOT_USERNAME" \
      --authenticationDatabase admin --archive' > "$STAGING_DIR/mongo/all.archive"
}

dump_postgres() {
  local c db dbs
  c="$(service_container "$POSTGRES_SERVICE")"
  mkdir -p "$STAGING_DIR/postgres"
  log "postgres: roles"
  docker exec "$c" sh -c 'pg_dumpall -U "$POSTGRES_USER" --globals-only' > "$STAGING_DIR/postgres/globals.sql"
  dbs="$(docker exec "$c" sh -c "psql -U \"\$POSTGRES_USER\" -At -c \"SELECT datname FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres'\"")"
  for db in $dbs; do
    excluded "$db" && continue
    log "postgres: $db"
    # Uncompressed (-Z0): restic compresses and deduplicates it better.
    docker exec "$c" sh -c 'pg_dump -U "$POSTGRES_USER" -Fc -Z0 "$1"' _ "$db" > "$STAGING_DIR/postgres/$db.dump"
  done
}

dump_redis() {
  local c
  c="$(service_container "$REDIS_SERVICE")"
  mkdir -p "$STAGING_DIR/redis"
  log "redis: snapshot"
  docker exec "$c" sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --rdb - 2>/dev/null' > "$STAGING_DIR/redis/dump.rdb"
  [ "$(head -c 5 "$STAGING_DIR/redis/dump.rdb")" = "REDIS" ] || { log "redis: output is not an RDB file"; false; }
}

save_images() {
  local img
  mkdir -p "$STAGING_DIR/images"
  for img in $SAVED_IMAGES; do
    log "image: $img"
    # Byte-identical from run to run, so restic stores it once.
    docker save "$img" -o "$STAGING_DIR/images/$(echo "$img" | tr '/:' '__').tar"
  done
}

log "started (host $BACKUP_HOST)"
mkdir -p "$STATE_DIR"
rm -rf "$STAGING_DIR"
mkdir -p "$STAGING_DIR"
chmod 700 "$STAGING_DIR" "$STATE_DIR"

# `if` rather than `[ ] && fn`: bash ignores errexit inside a function called
# from an && list, which would let a failed dump pass silently.
if [ -n "$MSSQL_SERVICE" ]; then dump_mssql; fi
if [ -n "$MONGO_SERVICE" ]; then dump_mongo; fi
if [ -n "$POSTGRES_SERVICE" ]; then dump_postgres; fi
if [ -n "$REDIS_SERVICE" ]; then dump_redis; fi
if [ -n "$SAVED_IMAGES" ]; then save_images; fi

if [ -n "$FINAL_APP" ]; then
  set -a
  # shellcheck source=/dev/null
  . "$RESTIC_ENV_FILE"
  set +a
  log "final backup of $FINAL_APP"
  restic backup --host "$BACKUP_HOST" --tag hostkit-final --tag "app:$FINAL_APP" "$STAGING_DIR" "$@"
  log "done"
  exit 0
fi

if [ "${1:-}" = "--dump-only" ]; then
  log "dump-only: $(du -sh "$STAGING_DIR" | cut -f1) in $STAGING_DIR"
  exit 0
fi

paths=("$STAGING_DIR")
for p in $BACKUP_PATHS; do
  if [ -e "$p" ]; then paths+=("$p"); else log "skipping missing path $p"; fi
done
for v in $BACKUP_VOLUMES; do
  paths+=("$(docker volume inspect -f '{{.Mountpoint}}' "$v")")
done

set -a
# shellcheck source=/dev/null
. "$RESTIC_ENV_FILE"
set +a

log "uploading"
restic backup --host "$BACKUP_HOST" --tag hostkit-backup --exclude-caches "${paths[@]}"

log "applying retention: $RETENTION"
# shellcheck disable=SC2086
# Grouped by tag, not by path list: a change to the paths keeps one history.
restic forget --host "$BACKUP_HOST" --tag hostkit-backup --group-by host,tags $RETENTION --prune

# Final backups of removed apps (hostkit lifecycle) go after FINAL_KEEP_DAYS.
old=$(restic snapshots --host "$BACKUP_HOST" --tag hostkit-final --json | python3 -c '
import datetime as dt, json, re, sys
cut = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=int(sys.argv[1]))
for s in json.load(sys.stdin) or []:
    m = re.match(r"(.{19})(?:\.\d+)?(Z|[+-]\d\d:\d\d)$", s["time"])
    if dt.datetime.fromisoformat(m.group(1) + ("+00:00" if m.group(2) == "Z" else m.group(2))) < cut:
        print(s["id"])' "$FINAL_KEEP_DAYS")
if [ -n "$old" ]; then
  log "final backups older than $FINAL_KEEP_DAYS days: forgetting $(wc -w <<<"$old")"
  # shellcheck disable=SC2086
  restic forget $old --prune
fi

# The whole repository (nightly backups and hostkit-logs), as stored.
used=$(restic stats --mode raw-data --json 2>/dev/null | jq -e '.total_size') || used=0
log "repository: $(( used / 1048576 )) MB"
if [ "$STORAGE_ALERT_GB" -gt 0 ] && [ "$used" -gt $(( STORAGE_ALERT_GB * 1073741824 )) ] && command -v hostkit-alert >/dev/null; then
  { echo "The backup repository of $BACKUP_HOST holds $(( used / 1048576 )) MB, over the $STORAGE_ALERT_GB GB set in backup_storage_alert_gb."
    echo "Past the provider's free allowance, storage is billed. Shorter retention (backup_retention,"
    echo "backup_logs_retention, backup_logs_keep_days) makes it smaller after the next nightly prune."
  } | hostkit-alert "backup storage above $STORAGE_ALERT_GB GB" || log "storage alert not sent"
fi

if [ "$(date +%u)" = "$CHECK_WEEKDAY" ]; then
  if [ "$CHECK_READ_PARTS" -gt 0 ] && [ "$(date +%-d)" -le 7 ]; then
    # Monthly, also read back and verify one part of the stored data, a
    # different part each month: all of it within CHECK_READ_PARTS months.
    part=$(( ($(date +%-m) - 1) % CHECK_READ_PARTS + 1 ))
    log "monthly repository check, reading data part $part/$CHECK_READ_PARTS"
    restic check --read-data-subset "$part/$CHECK_READ_PARTS"
  else
    log "weekly repository check"
    restic check
  fi
fi

date -u '+%Y-%m-%dT%H:%M:%SZ' > "$STATE_DIR/last-success"
log "done"
