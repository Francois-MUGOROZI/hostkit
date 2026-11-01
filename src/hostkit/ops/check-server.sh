#!/usr/bin/env bash
#
# Snapshot of how a server behaves from the outside and inside, written so two
# runs can be diffed: before vs after a change, or production vs a rehearsal
# copy. Runs on the operator's machine.
#
#   - every site nginx serves, requested over HTTPS and HTTP with the hostname
#     forced to the target IP (real DNS is not used or changed): status code
#     and the security headers, CSP/Permissions-Policy as short hashes;
#   - which ports answer from outside;
#   - containers: state, health, restart count;
#   - SSH auth settings, Docker daemon config, the C2 block rule.
#
# Usage: hostkit check-server [-i <server-folder>] <ip> [ssh-port] > report.txt
# Env:   HOSTKIT_CHECK_HOSTS  space-separated hostnames (default: every server_name
#                         in the rendered nginx config of the server folder,
#                         -i or HOSTKIT_CHECK_INVENTORY)
#        HOSTKIT_CHECK_PORTS  ports to probe from outside

set -uo pipefail

USAGE="usage: hostkit check-server [-i <server-folder>] <ip> [ssh-port]"
if [ "${1:-}" = -i ]; then HOSTKIT_CHECK_INVENTORY="${2:?$USAGE}"; shift 2; fi
IP="${1:?$USAGE}"
SSH_PORT="${2:-22}"
if [ -z "${HOSTKIT_CHECK_HOSTS:-}" ] && [ -z "${HOSTKIT_CHECK_INVENTORY:-}" ]; then
  echo "name the server folder (-i <server-folder>) or the hosts (HOSTKIT_CHECK_HOSTS)" >&2; exit 2
fi
PORTS="${HOSTKIT_CHECK_PORTS:-22 80 202 443 1433 1434 1435 5432 6379 7002 9000 9001 15000 15001 15002 15003 27017 27021}"

hosts() {
  if [ -n "${HOSTKIT_CHECK_HOSTS:-}" ]; then tr ' ' '\n' <<<"$HOSTKIT_CHECK_HOSTS"; return; fi
  grep -rhoE "^[[:space:]]*server_name[[:space:]]+[^;]+;" "${HOSTKIT_CHECK_INVENTORY%/}/rendered/config/edge/nginx/" \
    | sed -E 's/^[[:space:]]*server_name[[:space:]]+//; s/;$//' | tr ' ' '\n' \
    | grep -vxE '_|localhost|~.*' | grep . | sort -u
}

short() { if [ -n "$1" ]; then printf '%s' "$1" | shasum -a 256 | cut -c1-8; else echo "-"; fi; }

# Every occurrence joined (an app and nginx may each send one); per-request
# nonces replaced so identical policies hash the same.
header() {
  grep -i "^$1:" <<<"$2" | cut -d: -f2- | sed "s/^ *//; s/\r$//; s/'nonce-[^']*'/'nonce'/g" | paste -sd '|' -
}

site() {
  local h="$1" hdrs code plain
  hdrs="$(curl -s -o /dev/null -D - --max-time 15 --resolve "$h:443:$IP" "https://$h/" 2>/dev/null)"
  code="$(head -1 <<<"$hdrs" | awk '{print $2}')"; code="${code:-ERR}"
  plain="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 --resolve "$h:80:$IP" "http://$h/" 2>/dev/null)"
  printf '%-40s https=%s http=%s hsts=%s xfo=%s nosniff=%s csp=%s pp=%s\n' "$h" "$code" "${plain:-ERR}" \
    "$( [ -n "$(header strict-transport-security "$hdrs")" ] && echo yes || echo no )" \
    "$(header x-frame-options "$hdrs" | tr -d ' ')" \
    "$( [ -n "$(header x-content-type-options "$hdrs")" ] && echo yes || echo no )" \
    "$(short "$(header content-security-policy "$hdrs")")" \
    "$(short "$(header permissions-policy "$hdrs")")"
}

echo "## sites (https / http, forced to $IP)"
# In parallel: a hostname with no certificate waits for the full timeout.
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
for h in $(hosts); do site "$h" > "$tmp/$h" & done
wait
cat "$tmp"/* 2>/dev/null | sort

echo "## ports open from outside"
# A real 3-second connect timeout (macOS nc waits ~75 s on a dropped port).
# shellcheck disable=SC2086  # one argument per port
python3 - "$IP" $PORTS <<'PY'
import socket, sys
from concurrent.futures import ThreadPoolExecutor
ip, ports = sys.argv[1], sys.argv[2:]
def probe(p):
    try:
        socket.create_connection((ip, int(p)), timeout=3).close()
        return f"{p} open"
    except OSError:
        return f"{p} closed"
with ThreadPoolExecutor(len(ports) or 1) as ex:
    print("\n".join(ex.map(probe, ports)))
PY

echo "## containers"
ssh -p "$SSH_PORT" -o BatchMode=yes -o ConnectTimeout=10 "root@$IP" '
  for c in $(docker ps -aq); do
    docker inspect -f "{{.Name}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}} restarts={{.RestartCount}}" "$c"
  done | sed "s#^/##" | sort
  echo "## host"
  sshd -T 2>/dev/null | grep -E "^(passwordauthentication|permitrootlogin|kbdinteractiveauthentication|pubkeyauthentication) " | sort
  echo "daemon.json: $(tr -d " \n" < /etc/docker/daemon.json 2>/dev/null || echo absent)"
  echo "c2-block-rules: $(iptables -S 2>/dev/null | grep -c 185.177.72.3)"
' 2>/dev/null | grep -v -iE "post-quantum|store now|openssh.com/pq"
