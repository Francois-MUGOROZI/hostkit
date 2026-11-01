#!/usr/bin/env bash
#
# Renames a server's backup tags from kit-* to hostkit-* (hostkit 0.3.0), in
# place: restic rewrites only the snapshots' metadata, never their data. Run
# by hand, once per server, after the server runs 0.3.0 (its new backups
# already carry the new tags). Per tag, for this server's backup host only:
#   restic tag --host <h> --tag kit-backup --add hostkit-backup --remove kit-backup
# and the same for kit-final and kit-logs. Prints the counts before and
# after, and stops at the first tag whose counts do not add up.
#
# Usage: hostkit backup-retag <server-folder> [--dry-run] [--back]
#   --dry-run  counts only, nothing changed
#   --back     hostkit-* -> kit-* (the way back to 0.2.0)
#        backup-retag.sh --here --host <backup host> [--dry-run] [--back]
#              against the repository in RESTIC_REPOSITORY etc. of this shell
#              (rehearsals on a scratch repository)
#
# The repository is locked while each tag is rewritten: run it outside the
# nightly backup and the hourly log copy, or it waits for their lock (5 min).

set -euo pipefail

# Runs where the repository is reachable (the server, or --here): the
# function is sent to the server as text.
retag() {
  local host="$1" from="$2" to="$3" dry="$4" t old new b_old b_new a_old a_new
  count() {
    local out err
    err="$(mktemp)"
    if ! out="$(restic snapshots --no-lock --host "$host" --tag "$1" --json 2>"$err")"; then
      echo "backup-retag: restic snapshots failed: $(tail -3 "$err")" >&2
      rm -f "$err"; return 1
    fi
    rm -f "$err"
    printf '%s' "$out" | python3 -c 'import json, sys; print(len(json.load(sys.stdin) or []))'
  }
  for t in backup final logs; do
    old="$from-$t" new="$to-$t"
    b_old="$(count "$old")"; b_new="$(count "$new")"
    printf '%-16s %-16s before: %s=%s %s=%s\n' "$host" "$t" "$old" "$b_old" "$new" "$b_new"
    [ "$dry" = true ] && continue
    if [ "$b_old" -gt 0 ]; then
      restic tag --retry-lock 5m --host "$host" --tag "$old" --add "$new" --remove "$old" >/dev/null
    fi
    a_old="$(count "$old")"; a_new="$(count "$new")"
    printf '%-16s %-16s after:  %s=%s %s=%s\n' "$host" "$t" "$old" "$a_old" "$new" "$a_new"
    if [ "$a_old" -ne 0 ] || [ "$a_new" -ne $((b_old + b_new)) ]; then
      echo "backup-retag: $host $t: counts do not add up ($old $b_old + $new $b_new -> $old $a_old, $new $a_new); stopped" >&2
      return 1
    fi
  done
  echo "backup-retag: $host: done"
}

INV="" HERE=false HOST="" DRY=false FROM=kit TO=hostkit
while [ $# -gt 0 ]; do
  case "$1" in
    -i) INV="$2"; shift 2 ;;
    --here) HERE=true; shift ;;
    --host) HOST="$2"; shift 2 ;;
    --dry-run) DRY=true; shift ;;
    --back) FROM=hostkit TO=kit; shift ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *) echo "unknown option $1 (see --help)" >&2; exit 2 ;;
  esac
done

if $HERE; then
  [ -n "$HOST" ] || { echo "--here needs --host <backup host>" >&2; exit 2; }
  retag "$HOST" "$FROM" "$TO" "$DRY"
  exit $?
fi

[ -d "$INV" ] || { echo "usage: hostkit backup-retag <server-folder> [--dry-run] [--back]" >&2; exit 2; }
ROOT_DIR="$(awk '/^hostkit_root_dir:/{print $2}' "$INV/rendered/model.yml")"
hosts="$(ansible-inventory -i "$INV" --list 2>/dev/null | python3 -c '
import json, sys
d = json.load(sys.stdin)
for name, v in d.get("_meta", {}).get("hostvars", {}).items():
    print(name, v.get("ansible_host", name), v.get("ansible_port", 22), v.get("backup_host") or name)')"
[ -n "$hosts" ] || { echo "no hosts in $INV" >&2; exit 1; }
while read -r name address port backup_host; do
  echo "== $name ($address:$port), backup host $backup_host: $FROM-* -> $TO-*$($DRY && echo ' (dry run)')"
  {
    declare -f retag
    printf 'set -euo pipefail\nset -a; . %q/infra/backup.env; set +a\nretag %q %q %q %q\n' \
      "${ROOT_DIR:-/root}" "$backup_host" "$FROM" "$TO" "$DRY"
  } | ssh -p "$port" -o BatchMode=yes "root@$address" bash -s 2>&1 | grep -v -iE "post-quantum|store now|openssh.com/pq"
  [ "${PIPESTATUS[1]}" = 0 ] || exit 1
done <<<"$hosts"
