#!/usr/bin/env bash
#
# Throwaway DigitalOcean droplets for rehearsing changes before they reach a
# real server. Billed per second; every droplet is tagged so a forgotten one
# is found and destroyed by `sweep`. Runs on the operator's machine and needs
# an authenticated `doctl`. Never touches droplets without the tag.
#
# Usage:
#   test-server.sh up <name> [size] [region]   # prints the IP when ready; size defaults to
#                                               # the smallest plan (a full prod copy needs ~8 GB)
#   test-server.sh ip <name>
#   test-server.sh down <name>
#   test-server.sh sweep [max-hours]           # destroy tagged droplets older than this (default 6)
#   test-server.sh list
#
# HOSTKIT_DO_CONTEXT must name the doctl context (account/team) to bill: doctl's
# *current* context may belong to another team, and droplets created there
# are invisible from your own account. `up` prints the account it uses.
#
# The SSH key is the DigitalOcean key whose fingerprint matches a local
# ~/.ssh/*.pub, unless HOSTKIT_DO_SSH_KEY (ID or fingerprint) is set.

set -euo pipefail

: "${HOSTKIT_DO_CONTEXT:?set HOSTKIT_DO_CONTEXT to the doctl context to use (doctl auth list)}"
dctl() { doctl --context "$HOSTKIT_DO_CONTEXT" "$@"; }

TAG="hostkit-ephemeral"
IMAGE="${HOSTKIT_DO_IMAGE:-ubuntu-24-04-x64}"

ssh_key() {
  if [ -n "${HOSTKIT_DO_SSH_KEY:-}" ]; then echo "$HOSTKIT_DO_SSH_KEY"; return; fi
  local fp
  for pub in "$HOME"/.ssh/*.pub; do
    fp="$(ssh-keygen -lf "$pub" -E md5 2>/dev/null | awk '{print $2}' | sed 's/^MD5://')"
    [ -n "$fp" ] || continue
    if dctl compute ssh-key list --format FingerPrint --no-header | grep -cx "$fp" >/dev/null; then
      echo "$fp"; return
    fi
  done
  echo "no local SSH key is registered with DigitalOcean; set HOSTKIT_DO_SSH_KEY" >&2
  exit 1
}

droplet_field() {
  dctl compute droplet list --tag-name "$TAG" --format "Name,$2" --no-header \
    | awk -v n="$1" '$1 == n { print $2 }'
}

up() {
  local name="$1" size="${2:-s-1vcpu-1gb}" region="${3:-fra1}"
  if [ -n "$(droplet_field "$name" ID)" ]; then
    echo "droplet $name already exists: $(droplet_field "$name" PublicIPv4)" >&2
    exit 1
  fi
  echo "account: $(dctl account get --format Email,Team --no-header)" >&2
  dctl compute droplet create "$name" --tag-name "$TAG" --size "$size" \
    --region "$region" --image "$IMAGE" --ssh-keys "$(ssh_key)" --wait \
    --format ID --no-header >/dev/null
  # The address can lag behind "active" by a few seconds.
  local ip=""
  for _ in $(seq 1 30); do
    ip="$(droplet_field "$name" PublicIPv4)"; [ -n "$ip" ] && break; sleep 2
  done
  [ -n "$ip" ] || { echo "droplet $name has no public address" >&2; exit 1; }
  # Wait for SSH, then accept the new host key once (it is a fresh machine).
  for _ in $(seq 1 30); do
    ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=5 \
      "root@$ip" true 2>/dev/null && break
    sleep 5
  done
  echo "$ip"
}

down() {
  local id; id="$(droplet_field "$1" ID)"
  [ -n "$id" ] || { echo "no $TAG droplet named $1" >&2; exit 1; }
  local ip; ip="$(droplet_field "$1" PublicIPv4)"
  dctl compute droplet delete "$id" --force
  # The API keeps answering for the droplet for a few seconds after the
  # delete; wait it out so what runs next (e.g. rebuild --create, which
  # refreshes its state) sees it gone.
  for _ in $(seq 1 30); do
    dctl compute droplet get "$id" --format ID --no-header >/dev/null 2>&1 || break
    sleep 2
  done
  if [ -n "$ip" ]; then ssh-keygen -R "$ip" >/dev/null 2>&1 || true; fi
  echo "destroyed $1"
}

tagged_json() { dctl compute droplet list --tag-name "$TAG" -o json; }

sweep() {
  local max_hours="${1:-6}"
  tagged_json | python3 -c '
import json, sys, datetime
now = datetime.datetime.now(datetime.timezone.utc)
for d in json.load(sys.stdin):
    age = now - datetime.datetime.fromisoformat(d["created_at"].replace("Z", "+00:00"))
    if age.total_seconds() >= float(sys.argv[1]) * 3600:
        print(d["id"], d["name"], d["created_at"])
' "$max_hours" | while read -r id name created; do
    dctl compute droplet delete "$id" --force && echo "swept $name (created $created)"
  done
}

list() {
  tagged_json | python3 -c '
import json, sys
for d in json.load(sys.stdin):
    ip = next((n["ip_address"] for n in d["networks"]["v4"] if n["type"] == "public"), "-")
    print(d["name"], ip, d["size_slug"], d["region"]["slug"], d["created_at"])
'
}

case "${1:-}" in
  up)    shift; up "$@" ;;
  ip)    droplet_field "$2" PublicIPv4 ;;
  down)  down "$2" ;;
  sweep) shift; sweep "$@" ;;
  list)  list ;;
  *) echo "usage: $0 {up <name> [size] [region]|ip <name>|down <name>|sweep [hours]|list}" >&2; exit 2 ;;
esac
