#!/usr/bin/env bash
#
# Sends an alert email through msmtp (provider set in /etc/msmtprc, rendered
# from the server's smtp.env). Managed by Ansible (roles/monitoring).
#
# Usage: hostkit-alert <subject> < body
#        hostkit-alert --unit <systemd unit>    # failure report for OnFailure=
#        hostkit-alert --test

set -euo pipefail
# shellcheck source=/dev/null
. /etc/hostkit-monitoring/alert.conf   # ALERT_EMAIL, ALERT_FROM, ALERT_HOST

send() {
  { printf 'From: %s\nTo: %s\nSubject: [%s] %s\nContent-Type: text/plain; charset=UTF-8\n\n' \
      "$ALERT_FROM" "$ALERT_EMAIL" "$ALERT_HOST" "$1"; cat; } \
    | msmtp --read-envelope-from -t
}

case "${1:-}" in
  --unit)
    unit="$2"
    { echo "$unit failed on $ALERT_HOST at $(date -u '+%Y-%m-%d %H:%M UTC')."; echo
      systemctl status --no-pager --lines=0 "$unit" 2>&1 || true; echo
      echo "Last log lines:"; journalctl -u "$unit" -n 40 --no-pager -o cat 2>&1 || true
    } | send "FAILED: $unit" ;;
  --test)
    echo "Test alert from $ALERT_HOST at $(date -u '+%Y-%m-%d %H:%M UTC'). Mail delivery works." | send "test alert" ;;
  "") echo "usage: $0 <subject> < body | --unit <unit> | --test" >&2; exit 2 ;;
  *) send "$1" ;;
esac
