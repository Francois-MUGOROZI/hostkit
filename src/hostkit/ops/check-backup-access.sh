#!/usr/bin/env bash
#
# Proves the backup's access details kept in your password manager still open
# the backup: the five values rebuild.sh asks for when there is no old server
# to copy them from. You type them (hidden); the server tries them on the
# repository and compares each one with its own copy. Nothing is written to
# disk and no value is printed, only "same" / "DIFFERS" per value. Read-only:
# the repository is listed, never changed. Runs on the operator's machine.
#
# Usage: hostkit check-backup-access <ip> [ssh-port] [--env <backup host> [--ask-password]]
#   --env           the values from that host's section of the secrets file
#                   ($HOSTKIT_SECRETS, default ~/.config/hostkit/secrets.env)
#                   instead of typing them
#   --ask-password  but type the restic password: checks your password
#                   manager's copy against the server's

set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SECRETS="${HOSTKIT_SECRETS:-$HOME/.config/hostkit/secrets.env}"

ARGS=() FROM_ENV="" ASK_PASSWORD=false
while [ $# -gt 0 ]; do
  case "$1" in
    --env) FROM_ENV="$2"; shift 2 ;;
    --ask-password) ASK_PASSWORD=true; shift ;;
    *) ARGS+=("$1"); shift ;;
  esac
done
IP="${ARGS[0]:?usage: $0 <ip> [ssh-port] [--env <backup host> [--ask-password]]}"
SSH_PORT="${ARGS[1]:-22}"

# Runs on the server; the five values arrive on stdin, one per line.
REMOTE=$(cat <<'EOF'
set -uo pipefail
names=(RESTIC_REPOSITORY AWS_DEFAULT_REGION AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY RESTIC_PASSWORD)
declare -A typed
for v in "${names[@]}"; do IFS= read -r "typed[$v]"; done
root=$(sed -n 's/^ROOT_DIR=//p' /etc/hostkit.conf 2>/dev/null); root=${root:-/root}
env_file="$root/infra/backup.env"
value() {
  if [ "$1" = RESTIC_PASSWORD ]; then head -n1 "$(sed -n 's/^RESTIC_PASSWORD_FILE=//p' "$env_file")" 2>/dev/null
  else sed -n "s/^$1=//p" "$env_file" | sed -E "s/^[\"']//; s/[\"']\$//"; fi
}
digest() { printf '%s' "$1" | sha256sum | cut -c1-16; }
echo "Compared with this server's copy ($env_file):"
for v in "${names[@]}"; do
  if [ "$(digest "${typed[$v]}")" = "$(digest "$(value "$v")")" ]; then r=same; else r=DIFFERS; fi
  printf '  %-22s %s\n' "$v" "$r"
done
echo "Opening the backup with these values only:"
if out=$(env -i PATH="$PATH" HOME=/nonexistent \
    RESTIC_REPOSITORY="${typed[RESTIC_REPOSITORY]}" AWS_DEFAULT_REGION="${typed[AWS_DEFAULT_REGION]}" \
    AWS_ACCESS_KEY_ID="${typed[AWS_ACCESS_KEY_ID]}" AWS_SECRET_ACCESS_KEY="${typed[AWS_SECRET_ACCESS_KEY]}" \
    RESTIC_PASSWORD="${typed[RESTIC_PASSWORD]}" \
    restic --no-cache snapshots --tag hostkit-backup --tag kit-backup --latest 1 --compact 2>&1); then
  echo "  OK: they open it. Newest nightly backup:"
  grep -E '^[0-9a-f]{8} ' <<<"$out" | sort -k2,3 | tail -1 | sed 's/^/    /'
else
  echo "  FAILED: $(grep -m1 -iE 'fatal|wrong password|denied|invalid|error' <<<"$out" | cut -c1-160)"
  exit 1
fi
EOF
)

if [ -n "$FROM_ENV" ]; then
  # shellcheck source=backup-access.sh
  . "$HERE/backup-access.sh"
  backup_access_from_env "$SECRETS" "$FROM_ENV" \
    || { echo "$SECRETS lacks some of $FROM_ENV's backup access (see docs/secrets.env.example)" >&2; exit 2; }
  echo "The backup's access from $SECRETS ($FROM_ENV)."
  if $ASK_PASSWORD; then read -r -s -p "  restic password, from your password manager: " restic_pw; echo; fi
elif [ -t 0 ]; then
  echo "The backup's access, from your password manager (nothing is stored or shown):"
  read -r -p "  restic repository (s3:https://…/bucket/prefix): " repo
  read -r -p "  region: " region
  read -r -p "  key id: " key_id
  read -r -s -p "  key secret: " key_secret; echo
  read -r -s -p "  restic password: " restic_pw; echo
else
  # The same five lines on stdin (e.g. from a password manager's CLI).
  IFS= read -r repo; IFS= read -r region; IFS= read -r key_id
  IFS= read -r key_secret; IFS= read -r restic_pw
fi

printf '%s\n' "$repo" "$region" "$key_id" "$key_secret" "$restic_pw" \
  | ssh -p "$SSH_PORT" -o BatchMode=yes "root@$IP" "bash -c $(printf '%q' "$REMOTE")"
