#!/usr/bin/env bash
#
# Host firewall rules ufw cannot express, because Docker-published traffic
# never passes ufw's chains. Idempotent. Run by hostkit-firewall.service at boot
# and whenever Docker restarts. Managed by Ansible (roles/firewall).
#
#   - blocked addresses, for containers (DOCKER-USER) and the host (OUTPUT);
#   - egress control for containers (HOSTKIT-EGRESS): new outbound connections
#     only to allowed ports. Mode off | log (record what would be refused) |
#     enforce (refuse and record).
#
# Usage: hostkit-firewall            apply
#        hostkit-firewall report     egress attempts that the allowlist refuses (or would)

set -euo pipefail

CONF=/etc/hostkit-firewall
CHAIN=HOSTKIT-EGRESS

ensure() { iptables -C "$@" 2>/dev/null || iptables -I "$@"; }

apply_blocklist() {
  while read -r ip _; do
    case "$ip" in '' | '#'*) continue ;; esac
    ensure DOCKER-USER -d "$ip" -j DROP
    ensure OUTPUT -d "$ip" -j DROP
  done < "$CONF/blocklist"
}

apply_egress() {
  local mode="off" tcp="" udp="" iface
  # shellcheck source=/dev/null
  [ -f "$CONF/egress.conf" ] && . "$CONF/egress.conf"
  mode="${EGRESS_MODE:-$mode}"; tcp="${EGRESS_ALLOW_TCP:-}"; udp="${EGRESS_ALLOW_UDP:-}"
  iface="$(ip route show default | awk '{print $5; exit}')"

  iptables -N "$CHAIN" 2>/dev/null || iptables -F "$CHAIN"
  # Remove the jump first, so "off" leaves no trace.
  while iptables -D DOCKER-USER -o "$iface" -j "$CHAIN" 2>/dev/null; do :; done
  [ "$mode" = "off" ] && { iptables -X "$CHAIN"; echo "egress control off"; return; }

  iptables -A "$CHAIN" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
  [ -n "$tcp" ] && iptables -A "$CHAIN" -p tcp -m multiport --dports "$tcp" -j RETURN
  [ -n "$udp" ] && iptables -A "$CHAIN" -p udp -m multiport --dports "$udp" -j RETURN
  iptables -A "$CHAIN" -m limit --limit 12/minute --limit-burst 20 -j LOG --log-prefix "hostkit-egress[$mode]: "
  [ "$mode" = "enforce" ] && iptables -A "$CHAIN" -j DROP
  # After the blocklist DROPs (inserted at the top), before anything Docker adds.
  iptables -A DOCKER-USER -o "$iface" -j "$CHAIN"
  echo "egress control $mode (tcp ${tcp:-none}; udp ${udp:-none}) on $iface"
}

report() {
  journalctl -k --no-pager -o cat --since "${1:-7 days ago}" 2>/dev/null \
    | grep -o 'hostkit-egress\[[a-z]*\]: .*' \
    | sed -E 's/.*SRC=([^ ]+) DST=([^ ]+).*PROTO=([A-Z]+).*DPT=([0-9]+).*/\3 \2:\4 from \1/' \
    | sort | uniq -c | sort -rn | head -40
}

case "${1:-apply}" in
  apply)  apply_blocklist; apply_egress ;;
  report) shift; report "$@" ;;
  *) echo "usage: $0 [apply|report [since]]" >&2; exit 2 ;;
esac
