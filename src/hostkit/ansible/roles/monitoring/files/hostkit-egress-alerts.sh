#!/usr/bin/env bash
#
# Emails when a container tried a new outbound connection that the egress
# allowlist refuses (hostkit-firewall, mode enforce) or would refuse (mode log):
# which container, where to, how many attempts. Only new connections count
# (TCP SYN, and UDP): late packets of a connection already closed are left
# out. One email per container and destination per THROTTLE seconds.
# Run by hostkit-egress-alerts.timer. Managed by Ansible (roles/monitoring).
#   hostkit-egress-alerts           check and email
#   hostkit-egress-alerts --show    print what would be sent, change nothing
set -euo pipefail
DIR=/var/lib/hostkit-monitoring/egress
THROTTLE="${THROTTLE:-86400}"
SHOW=false; [ "${1:-}" = --show ] && SHOW=true
mkdir -p "$DIR"
now=$(date +%s)
since=$(cat "$DIR/last" 2>/dev/null || echo $((now - 600)))

# Container addresses -> names, for every network a container is on.
declare -A name_of
while read -r n ips; do
  for ip in $ips; do name_of[$ip]=${n#/}; done
done < <(docker ps -q | xargs -r docker inspect -f '{{.Name}} {{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}')

declare -A count mode_of
while read -r line; do
  mode=$(sed -nE 's/.*hostkit-egress\[([a-z]+)\].*/\1/p' <<< "$line")
  src=$(sed -nE 's/.* SRC=([^ ]+) .*/\1/p' <<< "$line")
  dst=$(sed -nE 's/.* DST=([^ ]+) .*/\1/p' <<< "$line")
  proto=$(sed -nE 's/.* PROTO=([A-Z]+) .*/\1/p' <<< "$line")
  dpt=$(sed -nE 's/.* DPT=([0-9]+).*/\1/p' <<< "$line")
  if [ "$proto" = TCP ]; then
    grep -q ' SYN ' <<< "$line" || continue        # not the start of a connection
    grep -q ' ACK ' <<< "$line" && continue
  fi
  key="${name_of[$src]:-$src} $proto $dst:${dpt:-?}"
  count[$key]=$(( ${count[$key]:-0} + 1 )); mode_of[$key]=$mode
done < <(journalctl -k --no-pager -o cat --since "@$since" --until "@$now" 2>/dev/null | grep 'hostkit-egress\[' || true)

declare -A sent
[ -f "$DIR/sent" ] && while read -r k1 k2 k3 when; do sent["$k1 $k2 $k3"]=$when; done < "$DIR/sent"

body=""
for key in "${!count[@]}"; do
  [ $((now - ${sent[$key]:-0})) -ge "$THROTTLE" ] || continue
  read -r who proto to <<< "$key"
  verb=$([ "${mode_of[$key]}" = enforce ] && echo "blocked" || echo "would be blocked (log mode)")
  body+="$who -> $to ($proto): ${count[$key]} attempt(s), $verb"$'\n'
  sent[$key]=$now
done

if $SHOW; then
  printf '%s' "${body:-nothing to report}"; [ -z "$body" ] && echo
  exit 0
fi
for key in "${!sent[@]}"; do
  [ $((now - ${sent[$key]})) -lt "$THROTTLE" ] && echo "$key ${sent[$key]}"
done > "$DIR/sent.tmp" && mv "$DIR/sent.tmp" "$DIR/sent"
echo "$now" > "$DIR/last"
if [ -n "$body" ]; then
  { printf '%s\n' "$body"
    echo "Allowed out: the ports in firewall_egress_allow_tcp / _udp (host_vars)."
    echo "If this is something an app needs, add its port there and run host.yml --tags firewall."
    echo "If not, look at the container: docker logs --tail 100 <name>; hostkit-firewall report"
  } | hostkit-alert "outbound connection refused"
fi
