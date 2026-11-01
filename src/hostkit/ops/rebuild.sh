#!/usr/bin/env bash
#
# One command from a machine to a working server, on the operator's machine.
# The same path whatever the machine is: created here by a provider adapter,
# made in a provider's portal, or handed over.
#
#   hostkit rebuild <server-folder> MACHINE MODE [options]
#
#   MACHINE  --create digitalocean [--name N] [--size S] [--region R] [--tag T]
#                                   [--replace]
#            --address <ip> [--user <given user>] [--port <ssh port>]
#   MODE     --from-backup <host>   restore that host's latest backup (a rebuild)
#            --fresh                no backup: a new server (its env files must
#                                   be filled in; the command lists them)
#   options  --secrets-from <user@host:port>  copy the backup's secrets from
#                                   another server instead of typing them (tests)
#            (neither: the backup host's section of the secrets file,
#             $HOSTKIT_SECRETS, default ~/.config/hostkit/secrets.env;
#             else they are typed)
#            --isolate              cut the server off the internet between
#                                   restore fetch and start (a copy of real data)
#            --password-file <f>    first login's password, for a machine that
#                                   accepts only a password (tests; else typed)
#
# Steps:
#   1. machine
#   2. bootstrap.yml (contract, root by key)
#   3. the backup's secrets
#   4. host.yml (backup timer off; alerts once the mail settings are back)
#   5. hostkit-restore fetch, alerts (mail settings come back with the backup), start
#   6. deploy.yml
#   7. check-server.sh
#   8. the DNS change list
# Backups are turned back on only at the end, by hand, once DNS has moved:
#   hostkit host <server-folder> --tags backup
#
# --create keeps the machine's Terraform state beside the server folder
# (<server-folder>/.hostkit/terraform/, which git must ignore). It refuses when
# that state still holds a machine (refreshed first, so one deleted elsewhere
# is forgotten): use --address, or --replace to rebuild it on purpose. State
# recorded for another folder (a copy) is refused, also with --replace.
#
# Needs: ansible, ssh (ssh-copy-id), terraform + doctl (--create digitalocean),
# dig. Secrets are never printed, and stored on this machine only in the
# secrets file, if you keep them there.

set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
HOSTKIT_HOME="${HOSTKIT_HOME:-$(dirname "$HERE")}"
PB="$HOSTKIT_HOME/ansible"
SECRETS="${HOSTKIT_SECRETS:-$HOME/.config/hostkit/secrets.env}"

INV="" CREATE="" ADDRESS="" GIVEN_USER=root PORT=22 MODE="" BACKUP_HOST="" SECRETS_FROM="" ISOLATE=false
PASSWORD_FILE="" NAME="" SIZE="s-4vcpu-8gb" REGION="fra1" TAGS=() REPLACE=false
while [ $# -gt 0 ]; do
  case "$1" in
    -i) INV="${2%/}"; shift 2 ;;
    --create) CREATE="$2"; shift 2 ;;
    --address) ADDRESS="$2"; shift 2 ;;
    --user) GIVEN_USER="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --from-backup) MODE=restore; BACKUP_HOST="$2"; shift 2 ;;
    --fresh) MODE=fresh; shift ;;
    --secrets-from) SECRETS_FROM="$2"; shift 2 ;;
    --isolate) ISOLATE=true; shift ;;
    --password-file) PASSWORD_FILE="$2"; shift 2 ;;
    --name) NAME="$2"; shift 2 ;;
    --size) SIZE="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
    --tag) TAGS+=("$2"); shift 2 ;;
    --replace) REPLACE=true; shift ;;
    -h|--help) sed -n '2,42p' "$0"; exit 0 ;;
    *) echo "unknown option $1 (see --help)" >&2; exit 2 ;;
  esac
done
[ -d "$INV" ] || { echo "a server folder is required (hostkit rebuild <server-folder> …)" >&2; exit 2; }
[ -n "$MODE" ] || { echo "--from-backup <host> or --fresh is required" >&2; exit 2; }
{ [ -n "$CREATE" ] || [ -n "$ADDRESS" ]; } || { echo "--create <provider> or --address <ip> is required" >&2; exit 2; }

T0=$(date +%s)
step() { echo; echo "[$(date +%H:%M:%S) +$(( $(date +%s) - T0 ))s] $*"; }
q() { grep -v -iE "post-quantum|store now|openssh.com/pq" || true; }
OUT="${HOSTKIT_REBUILD_OUT:-$INV/.rebuild}"; mkdir -p "$OUT"

# ---------------------------------------------------------------- 1. machine
if [ -n "$CREATE" ]; then
  [ "$CREATE" = digitalocean ] || { echo "no adapter for $CREATE ($HOSTKIT_HOME/terraform/servers/)" >&2; exit 2; }
  NAME="${NAME:-$(basename "$INV")}"
  step "1. create $NAME on DigitalOcean ($SIZE, $REGION)"
  : "${HOSTKIT_DO_CONTEXT:?set HOSTKIT_DO_CONTEXT to the doctl context (account) to create in}"
  if [ -z "${DIGITALOCEAN_TOKEN:-}" ]; then
    DIGITALOCEAN_TOKEN="$(python3 -c 'import os, sys, yaml
c = yaml.safe_load(open(os.path.expanduser("~/Library/Application Support/doctl/config.yaml")
                        if sys.platform == "darwin" else os.path.expanduser("~/.config/doctl/config.yaml")))
print((c.get("auth-contexts") or {})[sys.argv[1]])' "$HOSTKIT_DO_CONTEXT")"
    export DIGITALOCEAN_TOKEN
  fi
  fps=()
  for pub in "$HOME"/.ssh/*.pub; do
    fp="$(ssh-keygen -lf "$pub" -E md5 2>/dev/null | awk '{print $2}' | sed 's/^MD5://')"
    [ -n "$fp" ] && doctl --context "$HOSTKIT_DO_CONTEXT" compute ssh-key list --format FingerPrint --no-header \
      | grep -qx "$fp" && fps+=("\"$fp\"")
  done
  [ "${#fps[@]}" -gt 0 ] || { echo "none of ~/.ssh/*.pub is in that DigitalOcean account" >&2; exit 1; }
  tags=""; for t in ${TAGS[@]+"${TAGS[@]}"}; do tags="${tags:+$tags,}\"$t\""; done
  # The machine's state lives beside the server folder, never in hostkit's
  # install folder and never shared with another server.
  STATE="$INV/.hostkit/terraform"
  if git -C "$INV" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
     && ! git -C "$INV" check-ignore -q .hostkit/; then
    echo "$INV/.hostkit/ is not ignored by git: add .hostkit/ to .gitignore (it holds Terraform state)" >&2; exit 2
  fi
  mkdir -p "$STATE"
  # Writable whatever the install folder's modes (a read-only install would
  # leave a 0444 copy that the next --create cannot replace).
  install -m 0644 "$HOSTKIT_HOME/terraform/servers/digitalocean/main.tf" "$STATE/main.tf"
  tf=(terraform -chdir="$STATE")
  tfvars=(-var "name=$NAME" -var "size=$SIZE" -var "region=$REGION"
          -var "ssh_key_fingerprints=[$(IFS=,; echo "${fps[*]}")]" -var "tags=[$tags]")
  # The folder this state belongs to: a copy of the server folder (same name
  # or not) carries the original's state and must never act on its machine.
  here="$(cd "$INV" && pwd -P)"
  recorded=""; [ -f "$STATE/folder" ] && recorded="$(cat "$STATE/folder")"
  if [ -f "$STATE/terraform.tfstate" ] && [ -n "$recorded" ] && [ "$recorded" != "$here" ]; then
    echo "$STATE belongs to $recorded, not $here: nothing was changed." >&2
    echo "  a copy of a server folder: delete $INV/.hostkit/ (it holds the original's machine)" >&2
    echo "  the same folder, moved: record its new place with: echo '$here' > '$STATE/folder'" >&2
    exit 2
  fi
  "${tf[@]}" init -input=false >/dev/null
  holds_machine() { "${tf[@]}" state list 2>/dev/null | grep -qx 'digitalocean_droplet.server'; }
  # State left by a create that failed holds no machine: nothing to refresh
  # (Terraform refuses a refresh-only plan there).
  if [ -f "$STATE/terraform.tfstate" ] && holds_machine; then
    # Forget a machine deleted elsewhere (e.g. test-server down), then refuse
    # to touch one that still exists unless asked to.
    "${tf[@]}" apply -refresh-only -input=false -auto-approve "${tfvars[@]}" >/dev/null
    if holds_machine; then
      held="$("${tf[@]}" state show -no-color digitalocean_droplet.server 2>/dev/null \
        | sed -nE 's/^[[:space:]]*name[[:space:]]*=[[:space:]]*"(.*)"$/\1/p' | head -1)"
      ip="$("${tf[@]}" output -raw ip 2>/dev/null || echo "address unknown")"
      if [ "$held" != "$NAME" ]; then
        # A copied server folder carries the original's state: never touch
        # that machine, not even with --replace.
        echo "$STATE holds droplet ${held:-?} ($ip), not $NAME: the state came from another server folder" \
             "(a copy?). Remove $INV/.hostkit/ if this folder is a copy; nothing was changed." >&2
        exit 2
      fi
      if [ -z "$recorded" ]; then
        # Made before hostkit 0.2.0: no folder recorded, so a copy with the
        # same name would pass every check. The operator adopts it explicitly.
        echo "$STATE holds droplet $held ($ip) but records no server folder (made before hostkit 0.2.0):" \
             "nothing was changed." >&2
        echo "  if $here created it: echo '$here' > '$STATE/folder', then run again" >&2
        echo "  if this folder is a copy: delete $INV/.hostkit/" >&2
        exit 2
      fi
      if [ "$REPLACE" = true ]; then
        tfvars+=(-replace=digitalocean_droplet.server)
      else
        echo "droplet $held already exists for $INV ($ip):" \
             "use --address <ip> to rebuild it in place, or --replace to destroy and recreate it" >&2
        exit 2
      fi
    fi
  fi
  printf '%s\n' "$here" > "$STATE/folder"          # this folder's state from now on
  "${tf[@]}" apply -input=false -auto-approve "${tfvars[@]}" | tail -3
  # The provider can answer before the machine has its address: ask again.
  ADDRESS="$("${tf[@]}" output -raw ip)"
  for _ in $(seq 1 12); do
    [ -n "$ADDRESS" ] && break
    sleep 5
    "${tf[@]}" apply -refresh-only -input=false -auto-approve "${tfvars[@]}" >/dev/null
    ADDRESS="$("${tf[@]}" output -raw ip)"
  done
  [ -n "$ADDRESS" ] || { echo "the machine has no address yet: run again with --address <ip> (see the provider's console)" >&2; exit 1; }
  GIVEN_USER="$("${tf[@]}" output -raw user)"; PORT="$("${tf[@]}" output -raw port)"
fi
step "   machine: $GIVEN_USER@$ADDRESS port $PORT"
SSH=(ssh -p "$PORT" -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new)
for _ in $(seq 1 60); do "${SSH[@]}" "$GIVEN_USER@$ADDRESS" true 2>/dev/null && break
  # A machine that only accepts a password: install our key once (typed, or from --password-file).
  # The probe always fails (no method tried); it only lists the methods offered.
  if { ssh -p "$PORT" -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new \
       -o PreferredAuthentications=none "$GIVEN_USER@$ADDRESS" true 2>&1 || true; } | grep -q "password"; then
    if [ -n "$PASSWORD_FILE" ]; then
      askpass="$(mktemp)"; printf '#!/bin/sh\ncat %q\n' "$PASSWORD_FILE" > "$askpass"; chmod 700 "$askpass"
      SSH_ASKPASS="$askpass" SSH_ASKPASS_REQUIRE=force ssh-copy-id -p "$PORT" -o StrictHostKeyChecking=accept-new \
        "$GIVEN_USER@$ADDRESS" </dev/null 2>&1 | q | tail -1
      rm -f "$askpass"
    else
      ssh-copy-id -p "$PORT" "$GIVEN_USER@$ADDRESS"
    fi
  fi
  sleep 5
done
"${SSH[@]}" "$GIVEN_USER@$ADDRESS" true 2>/dev/null || { echo "cannot log in to $GIVEN_USER@$ADDRESS" >&2; exit 1; }

AX=(-i "$INV" -e "ansible_host=$ADDRESS" -e "ansible_port=$PORT")
export ANSIBLE_FORCE_COLOR=0

# -------------------------------------------------------------- 2. bootstrap
step "2. take over the machine (bootstrap.yml: contract, root by key, passwords off)"
ansible-playbook "${AX[@]}" -e "bootstrap_user=$GIVEN_USER" "$PB/bootstrap.yml" > "$OUT/bootstrap.log" 2>&1 \
  || { grep -E "fatal|msg" "$OUT/bootstrap.log" | tail -5; echo "bootstrap stopped (nothing removed); full log: $OUT/bootstrap.log" >&2; exit 1; }
ROOT=(ssh -p "$PORT" -o BatchMode=yes -o ServerAliveInterval=30 "root@$ADDRESS")

# ------------------------------------------------------------------ 3. host
ROOT_DIR="$(awk '/^hostkit_root_dir:/{print $2}' "$INV/rendered/model.yml")"
if [ "$MODE" = restore ]; then
  # ------------------------------------------------------------ 4. secrets
  step "3. the backup's secrets (never printed)"
  if [ -n "$SECRETS_FROM" ]; then
    src_host="${SECRETS_FROM%:*}"; src_port="${SECRETS_FROM##*:}"
    ssh -p "$src_port" -o BatchMode=yes "$src_host" \
      "tar -C / -cf - ${ROOT_DIR#/}/infra/backup.env ${ROOT_DIR#/}/infra/backup.restic-password" 2>/dev/null \
      | "${ROOT[@]}" 'umask 077; mkdir -p '"$ROOT_DIR"'/infra && tar -C / -xf -' 2>&1 | q
  else
    # shellcheck source=backup-access.sh
    . "$HERE/backup-access.sh"
    if backup_access_from_env "$SECRETS" "$BACKUP_HOST"; then
      echo "  from $SECRETS ($BACKUP_HOST)"
    else
      read -r -p "  restic repository (s3:https://…/bucket/prefix): " repo
      read -r -p "  region: " region
      read -r -p "  key id: " key_id
      read -r -s -p "  key secret: " key_secret; echo
      read -r -s -p "  restic password: " restic_pw; echo
    fi
    printf 'RESTIC_REPOSITORY=%s\nAWS_DEFAULT_REGION=%s\nAWS_ACCESS_KEY_ID=%s\nAWS_SECRET_ACCESS_KEY=%s\nRESTIC_PASSWORD_FILE=%s\n%s\n' \
      "$repo" "$region" "$key_id" "$key_secret" "$ROOT_DIR/infra/backup.restic-password" "$restic_pw" \
      | "${ROOT[@]}" "umask 077; mkdir -p $ROOT_DIR/infra; : > $ROOT_DIR/infra/backup.env
          for _ in 1 2 3 4 5; do IFS= read -r l; printf '%s\\n' \"\$l\" >> $ROOT_DIR/infra/backup.env; done
          IFS= read -r l; printf '%s\\n' \"\$l\" > $ROOT_DIR/infra/backup.restic-password"
    unset key_secret restic_pw
  fi

fi

# Alerts need the server's mail settings (infra/smtp.env), which a rebuild
# gets from the backup: monitoring and the security checks (which email
# through it) are set up after the restore.
# A new server has no backup target or mail settings yet: those roles wait.
skip=monitoring,security; [ "$MODE" = fresh ] && skip=monitoring,security,backup
step "4. host setup (host.yml; backups stay off until you turn them on, alerts come after the restore)"
ansible-playbook "${AX[@]}" -e '{"backup_timer_enabled": false}' --skip-tags "$skip" \
  "$PB/host.yml" > "$OUT/host.log" 2>&1 || { tail -20 "$OUT/host.log"; exit 1; }
grep -E "ok=" "$OUT/host.log" | tail -1

if [ "$MODE" = restore ]; then
  # ------------------------------------------------------------ 5. restore
  step "5. restore $BACKUP_HOST's latest backup"
  "${ROOT[@]}" "set -a; . $ROOT_DIR/infra/backup.env; set +a; restic snapshots --host $BACKUP_HOST --tag hostkit-backup --tag kit-backup --latest 1 --compact 2>&1 | tail -3" 2>&1 | q
  scp -q -P "$PORT" "$HERE/restore-server.sh" "root@$ADDRESS:/usr/local/sbin/hostkit-restore"
  scp -q -P "$PORT" "$HERE/hostkit.py" "root@$ADDRESS:/usr/local/sbin/hostkit"
  scp -q -P "$PORT" "$HERE/egress-lockdown.sh" "root@$ADDRESS:/usr/local/sbin/hostkit-egress"
  "${ROOT[@]}" "chmod 755 /usr/local/sbin/hostkit-restore /usr/local/sbin/hostkit /usr/local/sbin/hostkit-egress; printf 'ROOT_DIR=%s\n' $ROOT_DIR > /etc/hostkit.conf
    HOSTKIT_ROOT_DIR=$ROOT_DIR hostkit-restore fetch --host $BACKUP_HOST 2>&1" | q | grep -E "^hostkit-restore|Error|error" | tee "$OUT/fetch.log"
  # Alerts need the mail settings the fetch just restored, and Netdata comes
  # from the internet: set them up before any isolation.
  step "   alerts and security checks (host.yml --tags monitoring,security)"
  ansible-playbook "${AX[@]}" -e '{"monitoring_uptime_sync": false}' --tags monitoring,security \
    "$PB/host.yml" > "$OUT/monitoring.log" 2>&1 || { tail -20 "$OUT/monitoring.log"; exit 1; }
  grep -E "ok=" "$OUT/monitoring.log" | tail -1
  if [ "$ISOLATE" = true ]; then
    step "   isolating it from the internet (it now holds real data and real credentials)"
    "${ROOT[@]}" 'hostkit-egress on && hostkit-egress persist >/dev/null' 2>&1 | q
  fi
  "${ROOT[@]}" "HOSTKIT_ROOT_DIR=$ROOT_DIR hostkit-restore start 2>&1" | q | grep -E "^hostkit-restore|hostkit: " | tee "$OUT/start.log"
fi

# ------------------------------------------------------------------ 6. deploy
if [ "$MODE" = fresh ]; then
  missing="$({ cat "$INV"/rendered/stacks/*/env-files.txt; echo "$ROOT_DIR/infra/smtp.env"
               echo "$ROOT_DIR/infra/backup.env"; } | grep . | sort -u \
    | "${ROOT[@]}" 'while read -r p; do [ -f "$p" ] || echo "$p"; done')"
  if [ -n "$missing" ]; then
    echo "  env files to fill in first (names in $INV/apps/<app>/*.example):"; sed 's/^/    /' <<<"$missing"
    echo "  then: hostkit host $INV -e ansible_host=$ADDRESS -e ansible_port=$PORT"
    echo "        hostkit deploy $INV -e ansible_host=$ADDRESS -e ansible_port=$PORT"
    exit 3
  fi
fi
step "6. the repository's state (deploy.yml)"
ansible-playbook "${AX[@]}" "$PB/deploy.yml" > "$OUT/deploy.log" 2>&1 || echo "  deploy reported a problem (see $OUT/deploy.log; e.g. an app not healthy yet)"
grep -E "hostkit: |failed=" "$OUT/deploy.log" | tail -12

# ------------------------------------------------------------------ 7. checks
PUBLIC_IP="$(ansible-inventory -i "$INV" --list 2>/dev/null | python3 -c 'import json, sys
h = json.load(sys.stdin)["_meta"]["hostvars"]; v = next(iter(h.values()))
print(v.get("public_ip") or "")')"
PUBLIC_IP="${PUBLIC_IP:-$ADDRESS}"
step "7. every site, asked at $PUBLIC_IP (DNS is not used)"
bash "$HERE/check-server.sh" -i "$INV" "$PUBLIC_IP" "$PORT" > "$OUT/check.txt" 2>&1 || true
sed -n '/## sites/,/## ports/p' "$OUT/check.txt" | grep -v "^##" | awk '{printf "  %-42s %s %s\n", $1, $2, $3}'
"${ROOT[@]}" 'hostkit status' 2>/dev/null | q | awk '$4 != "healthy" && $4 != "running"' | sed 's/^/  not healthy: /' || true

# ---------------------------------------------------------------------- 8. DNS
step "8. DNS: point these records at $PUBLIC_IP"
while read -r h; do
  case "$h" in ''|\~*) continue ;; esac
  now="$(dig +short A "$h" | tail -1)"
  if [ "$now" = "$PUBLIC_IP" ]; then st="done"; elif [ -z "$now" ]; then st="no record"; else st="now $now"; fi
  printf '  %-42s A %-16s (%s)\n' "$h" "$PUBLIC_IP" "$st"
done < "$INV/rendered/stacks/hosts.txt" | sort -t. -k2 | tee "$OUT/dns.txt"

step "done in $(( ($(date +%s) - T0) / 60 )) min — reports in $OUT/"
cat <<EOF
  Next, once the sites answer through DNS:
    - set ansible_host: $ADDRESS and ansible_port: $PORT in $INV/hosts.yml and commit
      (no role changes sshd's port: a server set to another port by hand is on $PORT now)
    - turn backups on: hostkit host $INV --tags backup
EOF
