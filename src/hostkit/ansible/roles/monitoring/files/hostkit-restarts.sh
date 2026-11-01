#!/usr/bin/env bash
#
# Emails when Docker restarted a container that stopped on its own: a crash,
# or killed at its memory limit. For each: name, how many times since the last
# report, the exit codes seen, whether the kernel killed it for memory.
# Docker counts only these restarts (RestartCount); a deploy creates new
# containers and `docker restart` does not count, so neither is reported.
# Run by hostkit-restarts.timer. Managed by Ansible (roles/monitoring).
#   hostkit-restarts           check and email (THROTTLE seconds between emails per container)
#   hostkit-restarts --show    print what would be sent, change nothing
set -euo pipefail
STATE=/var/lib/hostkit-monitoring/restarts
THROTTLE="${THROTTLE:-3600}"
SHOW=false; [ "${1:-}" = --show ] && SHOW=true
mkdir -p "$(dirname "$STATE")"
now=$(date +%s)

# State: one line per container: <id> <restart count already reported> <last email epoch>.
declare -A seen at
first=true
if [ -f "$STATE" ]; then
  first=false
  since=$(stat -c %Y "$STATE")
  while read -r id count when; do seen[$id]=$count; at[$id]=$when; done < "$STATE"
else
  since=$now
fi

body="" new=""
while read -r id count name; do
  [ -n "$id" ] || continue
  name=${name#/}
  # A container seen for the first time starts from 0, unless this is the
  # very first run (then today's counts are the baseline).
  if [ -n "${seen[$id]+x}" ]; then base=${seen[$id]}; elif $first; then base=$count; else base=0; fi
  # `docker restart` / `docker start` reset Docker's count: start again from 0.
  [ "$count" -lt "$base" ] && base=0
  last=${at[$id]:-0}
  if [ "$count" -gt "$base" ] && [ $((now - last)) -ge "$THROTTLE" ]; then
    from=$since; [ "$last" -gt 0 ] && [ "$last" -lt "$since" ] && from=$last
    events=$(docker events --since "$from" --until "$now" --filter "container=$id" \
               --filter event=die --filter event=oom --format '{{.Action}} {{index .Actor.Attributes "exitCode"}}' 2>/dev/null || true)
    codes=$(awk '$1 == "die" {print $2}' <<< "$events" | sort | uniq -c | awk '{printf "%s (x%s) ", $2, $1}')
    ooms=$(grep -c '^oom' <<< "$events" || true)
    body+="$name: restarted $((count - base)) time(s) since the last report, $count in all."$'\n'
    body+="  exit codes: ${codes:-not in the recent Docker events}"$'\n'
    [ "${ooms:-0}" -gt 0 ] && body+="  killed by the kernel for memory $ooms time(s): it reached its memory limit"$'\n'
    base=$count; last=$now
  fi
  new+="$id $base $last"$'\n'
done < <(docker ps -aq | xargs -r docker inspect -f '{{.Id}} {{.RestartCount}} {{.Name}}')

if $SHOW; then
  printf '%s' "${body:-nothing to report}"; [ -z "$body" ] && echo
  exit 0
fi
printf '%s' "$new" > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
if [ -n "$body" ]; then
  { printf '%s\n' "$body"
    echo "Exit 137 = killed (with a memory kill above: it hit mem_limit in its app.yml); 134 = aborted"
    echo "(Node: 'JavaScript heap out of memory'); anything else = the app exited with that code."
    echo "Logs: docker logs --tail 100 <name>"
  } | hostkit-alert "containers restarted on their own"
fi
