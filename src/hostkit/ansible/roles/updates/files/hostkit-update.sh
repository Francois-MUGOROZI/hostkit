#!/usr/bin/env bash
#
# Security updates, installed only when someone decides to (updates_mode: check,
# the default), or in a monthly window (updates_mode: install, hostkit 0.3's
# behaviour). Installs the Ubuntu security pocket's updates (as unattended-upgrades
# is configured) and emails what changed. Held packages (Docker, Netdata) stay
# as they are. Managed by Ansible (roles/updates).
#   hostkit-update now [--reboot]  install now; reboots only with --reboot, and only
#                                  when an update needs it (otherwise says so)
#   hostkit-update window          what the install-mode timer runs (reboots if REBOOT=true)
#   hostkit-update critical        the monthly check: emails a pending fix of a
#                                  priority in PRIORITIES (default critical); installs nothing
#   hostkit-update report          the quarterly report: every pending update; installs nothing
# After an update reboot, the boot report (hostkit boot, roles/hostkit) says so.
set -euo pipefail
. /etc/hostkit-update.conf          # MODE, REBOOT=true|false, PRIORITIES, OVAL_URL
STATE=/var/lib/hostkit-update
mkdir -p "$STATE"
log() { echo "hostkit-update: $*"; }
alert() { command -v hostkit-alert >/dev/null && hostkit-alert "$1" || true; }

run() {
  local reboot="$1" out
  log "refreshing package lists"
  apt-get update -qq
  local before; before="$(dpkg-query -W -f '${Package} ${Version}\n' | sort)"
  log "installing security updates"
  unattended-upgrade -v > "$STATE/last.log" 2>&1 || { tail -40 "$STATE/last.log" | alert "update run FAILED"; exit 1; }
  out="$(comm -13 <(echo "$before") <(dpkg-query -W -f '${Package} ${Version}\n' | sort))"
  log "updated: ${out:-nothing}"
  if [ -f /var/run/reboot-required ]; then
    if [ "$reboot" = true ]; then
      { echo "Updated packages:"; echo "${out:-none}"; echo; echo "Needs a reboot ($(tr '\n' ' ' < /var/run/reboot-required.pkgs 2>/dev/null)); rebooting now."; } \
        | alert "updates installed, rebooting"
      date -u +%FT%TZ > "$STATE/rebooted-for-update"
      log "rebooting"
      systemctl reboot
    else
      log "a reboot is needed: systemctl reboot (or hostkit-update now --reboot) at a time you pick"
      { echo "Updated packages:"; echo "${out:-none}"; echo; echo "A reboot is needed; pick a time: systemctl reboot"; } \
        | alert "updates installed, reboot needed"
    fi
  else
    { echo "Updated packages:"; echo "${out:-none (nothing pending)}"; } | alert "updates installed"
  fi
}

case "${1:-}" in
  now)
    case "${2:-}" in
      "") run false ;;
      --reboot) run true ;;
      *) echo "usage: $0 now [--reboot]" >&2; exit 2 ;;
    esac ;;
  window) run "$REBOOT" ;;
  critical|report) exec /usr/local/sbin/hostkit-update-check "$1" ;;
  *) echo "usage: $0 {now [--reboot]|window|critical|report}" >&2; exit 2 ;;
esac
