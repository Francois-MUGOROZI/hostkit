#!/usr/bin/env bash
#
# Is this machine ready to operate a server? Read-only checks, run on the
# operator's machine (docs/operators.md):
#   - the tools this repository's commands need;
#   - the server's backup access in the secrets file (names only, no
#     value is printed);
#   - root login over SSH with a key, and Ansible reaching the server.
#
# Usage: hostkit operator-check <server-folder>

set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SECRETS="${HOSTKIT_SECRETS:-$HOME/.config/hostkit/secrets.env}"
INV=""
while [ $# -gt 0 ]; do
  case "$1" in
    -i) INV="$2"; shift 2 ;;
    *) echo "usage: hostkit operator-check <server-folder>" >&2; exit 2 ;;
  esac
done
[ -n "$INV" ] || { echo "usage: hostkit operator-check <server-folder>" >&2; exit 2; }

bad=0
ok() { printf '  ok       %s\n' "$*"; }
no() { printf '  MISSING  %s\n' "$*"; bad=1; }

echo "Tools"
for t in git ssh python3 docker; do
  if command -v "$t" >/dev/null; then ok "$t"; else no "$t"; fi
done
v="$(ansible --version 2>/dev/null | sed -nE '1s/.*core ([0-9]+\.[0-9]+).*/\1/p')"
if [ -z "$v" ]; then no "ansible (2.16 or newer)"
elif printf '2.16\n%s\n' "$v" | sort -V -C; then ok "ansible-core $v"
else no "ansible-core $v (2.16 or newer)"; fi
if ansible-galaxy collection list community.general 2>/dev/null | grep -q '^community.general'; then
  ok "community.general collection"
else
  no "community.general (reinstall hostkit: its ansible package carries it)"
fi

hosts="$(ansible-inventory -i "$INV" --list 2>/dev/null | python3 -c '
import json, sys
d = json.load(sys.stdin)
for name, v in d.get("_meta", {}).get("hostvars", {}).items():
    print(name, v.get("ansible_host", name), v.get("ansible_port", 22), v.get("backup_host") or name)')"
[ -n "$hosts" ] || { no "hosts in $INV"; exit 1; }

# shellcheck source=backup-access.sh
. "$HERE/backup-access.sh"
while read -r name address port backup_host; do
  echo "Server $name ($address:$port)"
  if backup_access_from_env "$SECRETS" "$backup_host"; then
    ok "backup access for $backup_host in $SECRETS (prove it opens the backup: hostkit check-backup-access)"
  else
    no "backup access for $backup_host in $SECRETS (from the password manager; layout in docs/secrets.env.example)"
  fi
  key="$(ssh -n -v -o BatchMode=yes -o ConnectTimeout=10 -p "$port" "root@$address" true 2>&1 \
    | sed -nE 's/.*Server accepts key: ([^ ]+).*/\1/p' | tail -1)"
  if ssh -n -o BatchMode=yes -o ConnectTimeout=10 -p "$port" "root@$address" true 2>/dev/null; then
    ok "SSH as root with ${key:-a key}"
  else
    no "SSH as root (your public key in ssh_admin_keys, applied with host.yml --tags ssh)"
  fi
  if ansible -i "$INV" "$name" -m ping -o </dev/null >/dev/null 2>&1; then ok "Ansible reaches it"
  else no "Ansible reaches it"; fi
done <<<"$hosts"

[ "$bad" = 0 ] && echo "Ready." || echo "Not ready: see MISSING above."
exit "$bad"
