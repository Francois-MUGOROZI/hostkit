#!/usr/bin/env bash
#
# Rebuilds a server from an off-box backup made by backup.sh: files, the four
# shared database engines (including logins/roles/users), Redis, file-safe
# volumes, then every stack under <root>/stacks in the order a deploy uses
# (stacks/ORDER: services, apps, edge).
#
# Two stages, so a rehearsal copy can be cut off from the internet in between
# (ops/egress-lockdown.sh) — it must not reach real services:
#   fetch  restore files from restic, pull every stack's images   (needs internet)
#   start  networks → volumes → services → load dumps → apps → edge
#
# Prerequisites on the target: Docker + compose plugin, restic, hostkit
# command (ops/hostkit.py as /usr/local/sbin/hostkit), a registry login able
# to pull the app images, and the backup target file
# (<root_dir>/infra/backup.env + its password file).
#
# Usage: restore-server.sh fetch --host <backup-host> [--snapshot <id>]
#        restore-server.sh start
# Env:   HOSTKIT_ROOT_DIR (default /root)

set -Eeuo pipefail

ROOT_DIR="${HOSTKIT_ROOT_DIR:-/root}"
ENV_FILE="$ROOT_DIR/infra/backup.env"
WORK="${HOSTKIT_RESTORE_WORK:-/var/lib/hostkit-restore}"   # overridable for tests
RETRY_SLEEP="${HOSTKIT_RESTORE_RETRY_SLEEP:-10}"
STACKS="$ROOT_DIR/stacks"
# Where the restored snapshot keeps its dumps: hostkit-backup since 0.3.0,
# kit-backup in snapshots made before (they stay restorable).
staging_of() {
  local d
  for d in "$WORK/var/lib/hostkit-backup/staging" "$WORK/var/lib/kit-backup/staging"; do
    [ -d "$d" ] && { echo "$d"; return 0; }
  done
  return 1
}
STAGING="$(staging_of || true)"

log() { echo "hostkit-restore: $*"; }
trap 'log "FAILED at line $LINENO"' ERR

stacks() { grep -v '^#' "$STACKS/ORDER"; }
in_stack() { local s="$1"; shift; (cd "$STACKS/$s" && docker compose "$@"); }

service_container() { docker ps -aq --filter "label=com.docker.compose.service=$1" | awk 'NR == 1'; }

# A fresh Mongo/Postgres container reports healthy while its first-boot init
# (creating the admin user) is still running and about to restart the server,
# so the first load can hit a server that goes away. Loads are idempotent.
retry() {
  local n=1
  until "$@"; do
    [ "$n" -ge 5 ] && return 1
    log "attempt $n failed, retrying in ${RETRY_SLEEP}s: $1"; n=$((n + 1)); sleep "$RETRY_SLEEP"
  done
}

wait_healthy() {
  local c="$1" status
  for _ in $(seq 1 60); do
    status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$c")"
    case "$status" in healthy|running) return 0 ;; esac
    sleep 5
  done
  log "$c not healthy after 5 minutes (status: $status)"; return 1
}

fetch() {
  local host="" snapshot="latest"
  while [ $# -gt 0 ]; do
    case "$1" in
      --host) host="$2"; shift 2 ;;
      --snapshot) snapshot="$2"; shift 2 ;;
      *) echo "unknown option $1" >&2; exit 2 ;;
    esac
  done
  [ -n "$host" ] || { echo "--host <backup-host> is required" >&2; exit 2; }

  set -a
  # shellcheck source=/dev/null
  . "$ENV_FILE"
  set +a
  export RESTIC_CACHE_DIR=/var/cache/hostkit-restore

  log "restoring snapshot $snapshot of $host into $WORK"
  rm -rf "$WORK"; mkdir -p "$WORK"; chmod 700 "$WORK"
  if [ "$snapshot" = "latest" ]; then
    # The nightly backups only: an archive snapshot (other tag) may be newer.
    # Two --tag options mean either: snapshots made before hostkit 0.3.0 (and
    # not retagged) carry kit-backup.
    restic restore latest --host "$host" --tag hostkit-backup --tag kit-backup --target "$WORK"
  else
    restic restore "$snapshot" --target "$WORK"
  fi
  # A nightly snapshot always holds the dumps folder: without it the
  # databases would start empty while everything else looks restored.
  STAGING="$(staging_of)" || { log "snapshot $snapshot holds no database dumps (var/lib/hostkit-backup/staging or var/lib/kit-backup/staging): not a nightly backup; nothing placed"; exit 1; }
  log "dumps from ${STAGING#"$WORK"}"

  log "placing files under $ROOT_DIR"
  local d
  for d in "$WORK$ROOT_DIR"/*; do
    [ -e "$d" ] || continue
    cp -a "$d" "$ROOT_DIR/"
  done

  local img
  for img in "$STAGING"/images/*.tar; do
    [ -f "$img" ] || continue
    log "loading saved image $(basename "$img")"
    docker load -q -i "$img"
  done

  # The registry tokens came back with infra/; log in before pulling.
  if command -v hostkit-registry-login >/dev/null; then
    hostkit-registry-login --dir "$ROOT_DIR/infra" || log "registry login: see above (public images still pull)"
  fi
  log "pulling images"
  # `hostkit pull`, not `docker compose pull`: it also fetches the images services
  # mount (e.g. a build step's output), which `start` (--pull never) cannot.
  local s
  while read -r s; do
    hostkit pull "$s" || log "$s: some images could not be fetched (see above)"
  done < <(stacks)
  log "fetch complete — next: start"
}

load_mssql() {
  local c; c="$(service_container data-mssql)"; [ -n "$c" ] || return 0
  [ -d "$STAGING/mssql" ] || return 0
  # shellcheck disable=SC2016  # expanded inside the container
  local sqlcmd='SQLCMDPASSWORD="$MSSQL_SA_PASSWORD" /opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -C -b -h -1 -W -i /dev/stdin'
  docker exec -u root "$c" sh -c 'mkdir -p /var/opt/mssql/backup && chown mssql /var/opt/mssql/backup'
  local bak db
  for bak in "$STAGING"/mssql/*.bak; do
    db="$(basename "$bak" .bak)"
    log "mssql: restoring $db"
    docker cp "$bak" "$c:/var/opt/mssql/backup/restore_$db.bak"
    # Files copied in are root-owned; the mssql service user must read them.
    docker exec -u root "$c" chown mssql "/var/opt/mssql/backup/restore_$db.bak"
    echo "RESTORE DATABASE [$db] FROM DISK = N'/var/opt/mssql/backup/restore_$db.bak' WITH REPLACE;" \
      | docker exec -i "$c" sh -c "$sqlcmd" >/dev/null
    docker exec -u root "$c" rm -f "/var/opt/mssql/backup/restore_$db.bak"
  done
  log "mssql: logins"
  docker exec -i "$c" sh -c "$sqlcmd" < "$STAGING/mssql/logins.sql" >/dev/null
}

# Two passes. A full restore with --drop also replaces admin's users,
# including the root user the restore is logged in as: on a fresh server that
# user has another id than the one in the backup, so replacing it ends the
# restore's own session and the index builds after it are refused ("command
# createIndexes requires authentication"). Data, indexes and the rest first;
# users and roles (with the auth schema document) last, when nothing else
# needs the session.
mongo_pass() {
  local c="$1" name="$2"; shift 2
  docker exec -i "$c" sh -c '
    umask 077; f=/tmp/.hostkit-mongorestore.yaml; trap "rm -f $f" EXIT
    printf "password: '\''%s'\''\n" "$(printf %s "$MONGODB_INITDB_ROOT_PASSWORD" | sed "s/'\''/'\'''\''/g")" > "$f"
    mongorestore --config "$f" --username "$MONGODB_INITDB_ROOT_USERNAME" \
      --authenticationDatabase admin --archive --drop "$@"' _ "$@" \
    < "$STAGING/mongo/all.archive" > "$WORK/mongorestore-$name.log" 2>&1 && return 0
  # mongorestore's own error ("Failed: …"), not its closing summary line.
  log "mongo ($name): $(grep -iE 'Failed:|error' "$WORK/mongorestore-$name.log" | grep -v 'document(s) restored' | tail -1 | cut -f2)"
  return 1
}

mongo_restore_once() {
  mongo_pass "$1" data --nsExclude 'admin.system.users' --nsExclude 'admin.system.roles' || return 1
  mongo_pass "$1" users --nsInclude 'admin.system.users' --nsInclude 'admin.system.roles' \
    --nsInclude 'admin.system.version' || return 1
  log "mongo: $(grep 'document(s) restored' "$WORK/mongorestore-data.log" | tail -1 | cut -f2)"
}

load_mongo() {
  local c; c="$(service_container data-mongo)"; [ -n "$c" ] || return 0
  [ -f "$STAGING/mongo/all.archive" ] || return 0
  log "mongo: restoring all databases"
  retry mongo_restore_once "$c"
}

load_postgres() {
  local c; c="$(service_container data-postgres)"; [ -n "$c" ] || return 0
  [ -d "$STAGING/postgres" ] || return 0
  log "postgres: roles"
  # The bootstrap superuser already exists; its CREATE ROLE fails harmlessly.
  docker exec -i "$c" sh -c 'psql -q -U "$POSTGRES_USER" -d postgres -f -' \
    < "$STAGING/postgres/globals.sql" >/dev/null 2>&1 || true
  local dump
  for dump in "$STAGING"/postgres/*.dump; do
    log "postgres: restoring $(basename "$dump" .dump)"
    retry pg_restore_once "$c" "$dump"
  done
}

pg_restore_once() {
  docker exec -i "$1" sh -c 'pg_restore -U "$POSTGRES_USER" --clean --if-exists --create -d postgres' < "$2"
}

load_redis() {
  local c; c="$(service_container data-redis)"; [ -n "$c" ] || return 0
  [ -f "$STAGING/redis/dump.rdb" ] || return 0
  log "redis: loading snapshot"
  # Stopping first: redis saves its (empty) dataset on shutdown and would
  # overwrite a file copied in while it runs.
  in_stack services stop data-redis >/dev/null
  docker cp "$STAGING/redis/dump.rdb" "$c:/data/dump.rdb"
  in_stack services start data-redis >/dev/null
  docker exec -u root "$c" chown redis:redis /data/dump.rdb
  wait_healthy "$c"
}

restore_volumes() {
  local src name mp
  for src in "$WORK"/var/lib/docker/volumes/*/_data; do
    [ -d "$src" ] || continue
    name="$(basename "$(dirname "$src")")"
    docker volume inspect "$name" >/dev/null 2>&1 || docker volume create "$name" >/dev/null
    mp="$(docker volume inspect -f '{{.Mountpoint}}' "$name")"
    log "volume: $name"
    cp -a "$src/." "$mp/"
  done
}

start() {
  [ -d "$WORK" ] || { echo "run fetch first" >&2; exit 2; }
  [ -n "$STAGING" ] || { log "$WORK holds no database dumps: run fetch again"; exit 1; }
  log "networks"
  hostkit networks
  # External volumes first, filled from the backup before anything that uses
  # them runs: certificates and objects are in place when Caddy/MinIO start.
  log "volumes"
  hostkit volumes
  restore_volumes
  log "services"
  hostkit up services --pull never || log "services: not all healthy yet (dumps are retried)"
  load_mssql
  load_mongo
  load_postgres
  load_redis
  local s
  while read -r s; do
    case "$s" in services|edge) continue ;; esac
    log "stack: $s"
    hostkit up "$s" --pull never || log "$s: not healthy yet — see hostkit status"
  done < <(stacks)
  log "edge"
  hostkit up edge --pull never || true
  # The work copy holds the whole backup (env files and dumps included): it
  # goes once the restore is done. A failed run stops above and keeps it for
  # another `start`.
  rm -rf "$WORK"
  log "start complete (work copy $WORK removed)"
  hostkit status
}

case "${1:-}" in
  fetch) shift; fetch "$@" ;;
  start) start ;;
  *) echo "usage: $0 {fetch --host <backup-host> [--snapshot <id>]|start}" >&2; exit 2 ;;
esac
