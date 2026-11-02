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
# `host-open` lets the host itself reach out again (apt, downloads: to run
# `hostkit host` on the copy) while the containers stay cut off; `host-close`
# cuts the host off again. A reboot always comes back fully locked down.
#
# Usage: egress-lockdown.sh {on|off|status|persist|unpersist|host-open|host-close} [iface]   (iface default: eth0)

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

# Two rules for the containers (DOCKER-USER), two for the host (OUTPUT).
container_rules() {
  # $1 = -I or -D
  iptables "$1" DOCKER-USER -o "$IFACE" -m comment --comment "$TAG" -j DROP
  iptables "$1" DOCKER-USER -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$TAG" -j RETURN
}
host_rules() {
  iptables "$1" OUTPUT -o "$IFACE" -m comment --comment "$TAG" -j DROP
  iptables "$1" OUTPUT -o "$IFACE" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment "$TAG" -j ACCEPT
}
rules() { container_rules "$1"; host_rules "$1"; }
# Our rules in one chain.
count_in() { local n; n="$(ours | grep -c -- "^-A $1 ")" || true; echo "${n:-0}"; }
clear_chain() {
  local rule
  while read -r rule; do
    [ -n "$rule" ] || continue
    # shellcheck disable=SC2086  # the rule's words are iptables arguments
    iptables ${rule/#-A/-D}
  done < <(ours | grep -- "^-A $1 " || true)
}

case "${1:-}" in
  on)
    if active; then echo "already on"; exit 0; fi
    # At boot Docker has not created its chain yet; it reuses an existing one.
    iptables -N DOCKER-USER 2>/dev/null || true
    # Each half on its own: a complete one is left as it is (after host-open
    # the containers' rules never lapse); a partial one (a run cut short) is
    # cleared and set again. Inserted in reverse so the ESTABLISHED
    # exceptions sit above the DROPs.
    if [ "$(count_in DOCKER-USER)" -ne 2 ]; then clear_chain DOCKER-USER; container_rules -I; fi
    if [ "$(count_in OUTPUT)" -ne 2 ]; then clear_chain OUTPUT; host_rules -I; fi
    echo "egress locked down on $IFACE"
    ;;
  off)
    clear_rules
    echo "egress restored"
    ;;
  status)
    n="$(count)"
    if [ "$n" -ge 4 ]; then echo "on"
    elif [ "$(count_in DOCKER-USER)" -ge 2 ] && [ "$(count_in OUTPUT)" -eq 0 ]; then
      echo "containers only (the host is open: host-close cuts it off again)"
    elif [ "$n" -gt 0 ]; then echo "partial ($n of 4 rules: run on again)"
    else echo "off"; fi
    ;;
  host-open)
    # Only on a locked-down copy: the containers' rules stay, the host's go.
    if [ "$(count_in DOCKER-USER)" -lt 2 ]; then
      echo "the containers are not locked down here (status: $("$0" status)): run on first" >&2; exit 1
    fi
    while read -r rule; do
      [ -n "$rule" ] || continue
      # shellcheck disable=SC2086  # the rule's words are iptables arguments
      iptables ${rule/#-A/-D}
    done < <(ours | grep -- "^-A OUTPUT ")
    echo "the host can reach out again; the containers stay cut off (host-close when done)"
    ;;
  host-close)
    if [ "$(count_in DOCKER-USER)" -lt 2 ]; then
      echo "no lockdown in place here (status: $("$0" status)): run on to cut the copy off" >&2; exit 1
    fi
    # The interface the containers' rules name, unless one is given.
    if [ -z "${2:-}" ]; then
      IFACE="$(ours | grep -- "^-A DOCKER-USER " | grep -oE -- '-o [^ ]+' | head -1 | awk '{print $2}' || true)"
      IFACE="${IFACE:-eth0}"
    fi
    if [ "$(count_in OUTPUT)" -eq 0 ]; then host_rules -I; fi
    echo "the host is cut off again"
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
  *) echo "usage: $0 {on|off|status|persist|unpersist|host-open|host-close} [iface]" >&2; exit 2 ;;
esac
