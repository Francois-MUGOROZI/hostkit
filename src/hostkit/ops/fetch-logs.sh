#!/usr/bin/env bash
#
# Downloads a server's logs for a range of days from its backup repository
# (the hourly hostkit-logs snapshots, ops/logs.sh), to read with zgrep
# or any tool, also when the server itself is gone. Runs on the operator's
# machine with Docker (restic runs in its official image). The access comes
# from the secrets file ($HOSTKIT_SECRETS, default
# ~/.config/hostkit/secrets.env); nothing is typed or shown.
# Read-only: the repository is not locked or changed.
#
# Usage: hostkit fetch-logs <backup host> <from YYYY-MM-DD> [<to YYYY-MM-DD>] [--out <dir>]
#   --out  default ${XDG_STATE_HOME:-~/.local/state}/hostkit/logs/<backup host>. Logs hold
#          visitors' addresses and whatever the apps print: delete them once
#          the analysis is done.
#
# Days are UTC. For each one it takes the first snapshot made after the day
# ended (the newest for today) and writes into the out folder:
#   journal/<day>/   the server's services and every container, one gzip file
#                    per hour ("<time> <container or service>: <message>")
#   security/<day>/  the security checks' reports (lines "! " are findings)
#   nginx/           nginx's files last written on that day or the two after
#                    (a rotated file holds about a day; every line has its time)
# e.g.  zgrep -h ' shop-shop-web-1: ' out/journal/2026-10-27/*.gz
#       zgrep -h '"POST / ' out/nginx/shop.access.log-*

set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SECRETS="${HOSTKIT_SECRETS:-$HOME/.config/hostkit/secrets.env}"
RESTIC_IMAGE="restic/restic:0.16.4"

ARGS=() OUT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT="$2"; shift 2 ;;
    -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
    *) ARGS+=("$1"); shift ;;
  esac
done
HOST="${ARGS[0]:?usage: $0 <backup host> <from YYYY-MM-DD> [<to YYYY-MM-DD>] [--out <dir>]}"
FROM="${ARGS[1]:?usage: $0 <backup host> <from YYYY-MM-DD> [<to YYYY-MM-DD>] [--out <dir>]}"
TO="${ARGS[2]:-$FROM}"
OUT="${OUT:-${XDG_STATE_HOME:-$HOME/.local/state}/hostkit/logs/$HOST}"
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/hostkit-fetch-logs/$HOST"
mkdir -p "$OUT" "$CACHE"
chmod 700 "$OUT"

# shellcheck source=backup-access.sh
. "$HERE/backup-access.sh"
repo="" region="" key_id="" key_secret="" restic_pw=""   # set by backup_access_from_env
backup_access_from_env "$SECRETS" "$HOST" \
  || { echo "$SECRETS lacks some of $HOST's backup access (see docs/secrets.env.example)" >&2; exit 2; }
# Passed to the container by name only, so no value is on a command line.
export RESTIC_REPOSITORY="$repo" AWS_DEFAULT_REGION="$region" AWS_ACCESS_KEY_ID="$key_id" \
  AWS_SECRET_ACCESS_KEY="$key_secret" RESTIC_PASSWORD="$restic_pw"
restic() {
  docker run --rm --user "$(id -u):$(id -g)" -e RESTIC_REPOSITORY -e AWS_DEFAULT_REGION -e AWS_ACCESS_KEY_ID \
    -e AWS_SECRET_ACCESS_KEY -e RESTIC_PASSWORD -e RESTIC_CACHE_DIR=/cache -v "$CACHE:/cache" -v "$OUT:/out" \
    "$RESTIC_IMAGE" --no-lock "$@"
}

# "<snapshot> <day>" per day: the first snapshot made after the day ended.
# Either tag: log copies made before hostkit 0.3.0 (not retagged) carry kit-logs.
plan="$(restic snapshots --host "$HOST" --tag hostkit-logs --tag kit-logs --json | python3 -c '
import datetime as dt, json, re, sys
frm, to = (dt.date.fromisoformat(d) for d in sys.argv[1:3])
def when(t):  # restic: 2026-10-27T22:05:12.123456789+01:00
    m = re.match(r"(.{19})(?:\.\d+)?(Z|[+-]\d\d:\d\d)$", t)
    off = "+00:00" if m.group(2) == "Z" else m.group(2)
    return dt.datetime.fromisoformat(m.group(1) + off).astimezone(dt.timezone.utc)
snaps = sorted(json.load(sys.stdin), key=lambda s: when(s["time"]))
if not snaps:
    sys.exit("no hostkit-logs (or kit-logs) snapshots for this host")
day = frm
while day <= to:
    end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0, 30), dt.timezone.utc)
    s = next((s for s in snaps if when(s["time"]) >= end), snaps[-1])
    print(s["short_id"], day.isoformat())
    day += dt.timedelta(days=1)
' "$FROM" "$TO")"

for snap in $(awk '{print $1}' <<<"$plan" | sort -u); do
  inc=() days=()
  while read -r s day _; do
    [ "$s" = "$snap" ] || continue
    # /var/log/kit: a copy made before hostkit 0.3.0.
    inc+=(--include "/var/log/hostkit/journal/$day" --include "/var/log/hostkit/security/$day"
          --include "/var/log/kit/journal/$day" --include "/var/log/kit/security/$day")
    days+=("$day")
    echo "  $day from snapshot $snap"
  done <<<"$plan"
  # nginx: only the files last written on one of these days or the two after
  # (a rotated file is closed the morning after; the old per-domain files
  # nobody writes any more are left out).
  while read -r f; do inc+=(--include "$f"); done < <(restic ls --json "$snap" /var/log/nginx | python3 -c '
import datetime as dt, json, re, sys
days = [dt.date.fromisoformat(d) for d in sys.argv[1:]]
for line in sys.stdin:
    n = json.loads(line)
    if n.get("type") != "file" or not n.get("path", "").startswith("/var/log/nginx/"):
        continue
    m = re.match(r"(.{19})(?:\.\d+)?(Z|[+-]\d\d:\d\d)$", n["mtime"])
    t = dt.datetime.fromisoformat(m.group(1) + ("+00:00" if m.group(2) == "Z" else m.group(2)))
    if any(d <= t.astimezone(dt.timezone.utc).date() <= d + dt.timedelta(days=2) for d in days):
        print(n["path"])
' "${days[@]}")
  restic restore "$snap" --target "/out/.restore" "${inc[@]}" >/dev/null
done

# restic writes the server's paths; give them the short layout above.
mkdir -p "$OUT/journal" "$OUT/security" "$OUT/nginx"
for k in journal security; do
  for d in hostkit kit; do
    if [ -d "$OUT/.restore/var/log/$d/$k" ]; then cp -R "$OUT/.restore/var/log/$d/$k/." "$OUT/$k/"; fi
  done
done
[ -d "$OUT/.restore/var/log/nginx" ] && cp -R "$OUT/.restore/var/log/nginx/." "$OUT/nginx/"
rm -rf "$OUT/.restore"
echo "In $OUT: $(find "$OUT/journal" "$OUT/security" "$OUT/nginx" -type f | wc -l | tr -d ' ') files, $(du -sh "$OUT" | cut -f1)"
