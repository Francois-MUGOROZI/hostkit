#!/usr/bin/env bash
#
# Installs pending security updates (Ubuntu security pocket, as
# unattended-upgrades is configured), then reboots only if an update needs it,
# and emails a short report. Held packages (Docker, Netdata) stay as they are.
# Managed by Ansible (roles/updates).
#   kit-update window      what the monthly timer runs (reboot allowed if configured)
#   kit-update now         the same, by hand, for an urgent fix
#   kit-update after-boot  emails that the server came back after an update reboot
set -euo pipefail
. /etc/kit-update.conf          # REBOOT=true|false
STATE=/var/lib/kit-update
mkdir -p "$STATE"
log() { echo "kit-update: $*"; }
alert() { command -v kit-alert >/dev/null && kit-alert "$1" || true; }

run() {
  local out
  log "refreshing package lists"
  apt-get update -qq
  local before; before="$(dpkg-query -W -f '${Package} ${Version}\n' | sort)"
  log "installing security updates"
  unattended-upgrade -v > "$STATE/last.log" 2>&1 || { tail -40 "$STATE/last.log" | alert "update run FAILED"; exit 1; }
  out="$(comm -13 <(echo "$before") <(dpkg-query -W -f '${Package} ${Version}\n' | sort))"
  if [ -f /var/run/reboot-required ]; then
    if [ "$REBOOT" = true ]; then
      { echo "Updated packages:"; echo "${out:-none}"; echo; echo "Needs a reboot ($(tr '\n' ' ' < /var/run/reboot-required.pkgs 2>/dev/null)); rebooting now."; } \
        | alert "updates installed, rebooting"
      date -u +%FT%TZ > "$STATE/rebooted-for-update"
      systemctl reboot
    else
      { echo "Updated packages:"; echo "${out:-none}"; echo; echo "A reboot is needed; pick a time: systemctl reboot"; } \
        | alert "updates installed, reboot needed"
    fi
  else
    { echo "Updated packages:"; echo "${out:-none (nothing pending)}"; } | alert "updates installed"
  fi
}

after_boot() {
  [ -f "$STATE/rebooted-for-update" ] || exit 0
  { echo "Back after the update reboot of $(cat "$STATE/rebooted-for-update")."; echo
    kit status 2>/dev/null || docker ps --format '{{.Names}} {{.Status}}'; } | alert "back after update reboot"
  rm -f "$STATE/rebooted-for-update"
}

case "${1:-}" in
  window|now) run ;;
  after-boot) after_boot ;;
  *) echo "usage: $0 {window|now|after-boot}" >&2; exit 2 ;;
esac
