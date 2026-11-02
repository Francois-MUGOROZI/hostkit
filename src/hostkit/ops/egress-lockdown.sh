#!/usr/bin/env bash
#
# Cuts a server (host and containers) off from the internet, except replies
# to connections that come in — SSH and the sites keep answering. For
# rehearsal copies of production: they run real data and real credentials,
# and must not send email, SMS or push notifications, call payment providers
# or work through queued jobs against real services.
#
# `on` lasts until reboot. `persist` installs a unit that applies it at boot
# before Docker starts, so a rebooted copy never gets a window with internet
# access; `unpersist` removes that unit.
#
# Usage: egress-lockdown.sh {on|off|status|persist|unpersist} [iface]   (iface default: eth0)

set -euo pipefail

IFACE="${2:-eth0}"
TAG="hostkit-egress-lockdown"

# grep -c, not -q: under pipefail, -q exiting early makes iptables die of
# SIGPIPE and the whole test read as false.
# The whole comment: kit-egress-lockdown is also a substring of
# hostkit-egress-lockdown (0.2.0's name, during the 0.3.0 rename).
ours() { iptables -S | grep -E -- "--comment ($TAG|\"$TAG\")( |\$)" || true; }
count() { local n; n="$(ours | grep -c .)" || true; echo "${n:-0}"; }
# On means all four rules: a run cut short may have left only some.
active() { [ "$(count)" -ge 4 ]; }
# Every rule of ours, whatever is left of them.
clear_rules() {
  local rule
  while read -r rule; do
    [ -n "$rule" ] || continue
    # shellcheck disable=SC2086  # the rule's words are iptables arguments
    iptables ${rule/#-A/-D}
  done < <(ours)
}

rules() {
  # $1 = -I or -D
  iptables "$1" DOCKER-USER -o "$IFACE" -m comment --comment "$TAG" -j DROP
  iptables "$1" DOCKER-USER -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$TAG" -j RETURN
  iptables "$1" OUTPUT -o "$IFACE" -m comment --comment "$TAG" -j DROP
  iptables "$1" OUTPUT -o "$IFACE" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$TAG" -j ACCEPT
}

case "${1:-}" in
  on)
    if active; then echo "already on"; exit 0; fi
    clear_rules                             # a partial set from a cut-short run
    # At boot Docker has not created its chain yet; it reuses an existing one.
    iptables -N DOCKER-USER 2>/dev/null || true
    # Inserted in reverse so the ESTABLISHED exceptions sit above the DROPs.
    rules -I
    echo "egress locked down on $IFACE"
    ;;
  off)
    clear_rules
    echo "egress restored"
    ;;
  status)
    n="$(count)"
    if [ "$n" -ge 4 ]; then echo "on"; elif [ "$n" -gt 0 ]; then echo "partial ($n of 4 rules: run on again)"; else echo "off"; fi
    ;;
  persist)
    # Already in place when run from there (e.g. by the 0.3.0 rename).
    self="$(readlink -f "$0")"
    [ "$self" = /usr/local/sbin/hostkit-egress-lockdown ] || install -m 0700 "$self" /usr/local/sbin/hostkit-egress-lockdown
    cat > /etc/systemd/system/hostkit-egress-lockdown.service <<UNIT
[Unit]
Description=Cut this rehearsal copy off from the internet before Docker starts
Before=docker.service
After=network-pre.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/hostkit-egress-lockdown on $IFACE

[Install]
WantedBy=multi-user.target docker.service
UNIT
    # Two steps, so a failing daemon-reload stops here (set -e).
    systemctl daemon-reload
    systemctl enable hostkit-egress-lockdown.service >/dev/null
    echo "lockdown will be applied at every boot, before Docker"
    ;;
  unpersist)
    systemctl disable hostkit-egress-lockdown.service >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/hostkit-egress-lockdown.service && systemctl daemon-reload
    echo "boot-time lockdown removed"
    ;;
  *) echo "usage: $0 {on|off|status|persist|unpersist} [iface]" >&2; exit 2 ;;
esac
