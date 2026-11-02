#!/usr/bin/env bash
#
# Renames a server's names between kit-* (before hostkit 0.3.0) and hostkit-*.
# Idempotent: a server already on the target names is left as it is.
#
#   rename-names.sh forward <root_dir>   kit -> hostkit (run first by host.yml and
#                                        deploy.yml of hostkit 0.3.0)
#   rename-names.sh back <root_dir>      hostkit -> kit (the way back to 0.2.0;
#                                        then re-apply 0.2.0's host and deploy,
#                                        then run it once more: it removes the
#                                        HOSTKIT-EGRESS chain once KIT-EGRESS is back)
#   rename-names.sh check <root_dir>     print "old" when kit-* names remain, else "none"
#
# What it does (forward; back mirrors it):
#   - stops and disables the old units, removes their files and drop-ins,
#     reloads systemd (the playbook then installs the new units);
#   - moves state, cache, log and config folders (last-success files kept),
#     and the single files the roles manage (sysctl, journald, logrotate,
#     Netdata health), so the server works the same until the roles rewrite them;
#   - replaces the marker (/etc/kit.conf -> /etc/hostkit.conf);
#   - carries an egress lockdown (rehearsal copies) over to the new name
#     without a gap; has the new firewall script build HOSTKIT-EGRESS before
#     KIT-EGRESS is removed;
#   - removes the old scripts, <root_dir>/.kit-staging, and renames the stacks'
#     .kit-wiped markers.
# Nothing here touches containers: the deploy recreates them (new labels).

set -euo pipefail

MODE="${1:?usage: $0 forward|back|check <root_dir>}"
ROOT="${2:-/root}"
case "$MODE" in
  forward|check) FROM=kit TO=hostkit ;;
  back) FROM=hostkit TO=kit ;;
  *) echo "usage: $0 forward|back|check <root_dir>" >&2; exit 2 ;;
esac
FROM_UP="$(tr a-z A-Z <<<"$FROM")" TO_UP="$(tr a-z A-Z <<<"$TO")"
log() { echo "rename: $*"; }

# Folders and files that move as they are, by suffix after /<dir>/<FROM>.
MOVES=(
  /etc/@-backup /etc/@-firewall /etc/@-monitoring /etc/@-security /etc/@-update.conf
  /var/lib/@ /var/lib/@-backup /var/lib/@-security /var/lib/@-monitoring /var/lib/@-update /var/lib/@-restore
  /var/cache/@-backup /var/cache/@-security /var/cache/@-restore
  /var/log/@ /usr/local/lib/@-security
  /etc/sysctl.d/60-@-swap.conf /etc/systemd/journald.conf.d/60-@.conf /etc/logrotate.d/@-nginx
  /etc/netdata/health.d/@-alerts.conf /etc/netdata/health.d/@-backup-age.conf
)

# Names only the server command uses for itself; the rest have the same
# basename apart from the prefix.
old_paths() {
  local p
  for p in "${MOVES[@]}" /etc/@.conf /usr/local/sbin/@; do
    p="${p//@/$1}"; [ -e "$p" ] && echo "$p"
  done
  compgen -G "/usr/local/sbin/$1-*" || true
  compgen -G "/etc/systemd/system/$1-*" || true
  [ -e "/etc/systemd/system/netdata.service.d/$1-core.conf" ] && echo "/etc/systemd/system/netdata.service.d/$1-core.conf"
  [ -e "$ROOT/.$1-staging" ] && echo "$ROOT/.$1-staging"
  compgen -G "$ROOT/stacks/*/.$1-wiped" || true
  stale_overlays "$1"
  return 0
}

# A stack's overlay under one name that its .env no longer names (the deploy
# of the other version installed the other overlay and .env).
stale_overlays() {
  local d
  for d in "$ROOT"/stacks/*/; do
    [ -e "$d$1.yml" ] && [ -e "$d.env" ] && ! grep -qE "(^|[:=])$1\.yml(:|$)" "$d.env" && echo "$d$1.yml"
  done
  return 0
}

# The old egress chain can outlive every old file (the way back keeps
# HOSTKIT-EGRESS until 0.2.0's host setup has built KIT-EGRESS again).
old_chain() { iptables -n -L "$(tr a-z A-Z <<<"$1")-EGRESS" >/dev/null 2>&1; }

if [ "$MODE" = check ]; then
  if [ -n "$(old_paths kit)" ] || old_chain kit; then echo old; else echo none; fi
  exit 0
fi
# kit-* matches nothing of hostkit-*: the two lists never overlap.
if [ -z "$(old_paths "$FROM")" ] && ! old_chain "$FROM"; then
  log "nothing to rename ($FROM -> $TO)"
  exit 0
fi

# -- egress lockdown (rehearsal copies): carried over first, while the old
# unit still exists, so a run cut short later never loses the boot state.
# Rules and boot unit are read each on their own: a lockdown can be on now
# and not at boot, or enabled at boot and lifted for now (0 rules). The
# interface is the one the old rules (or the old unit) name.
lockdown_rules="$(iptables -S 2>/dev/null | grep -- "--comment $FROM-egress-lockdown" || true)"
lockdown_boot=false boot_iface=""
if systemctl is-enabled --quiet "$FROM-egress-lockdown.service" 2>/dev/null; then
  lockdown_boot=true
  boot_iface="$(sed -nE 's/^ExecStart=[^ ]+ on ([^ ]+).*/\1/p' "/etc/systemd/system/$FROM-egress-lockdown.service" 2>/dev/null | head -1)"
fi
if [ -n "$lockdown_rules" ] || $lockdown_boot; then
  lockdown_iface="$(grep -oE -- '-o [^ ]+' <<<"$lockdown_rules" | head -1 | awk '{print $2}' || true)"
  lockdown_iface="${lockdown_iface:-${boot_iface:-eth0}}"
  if [ "$MODE" = back ] && [ ! -x /usr/local/sbin/kit-egress-lockdown ] && [ -x /usr/local/sbin/hostkit-egress-lockdown ]; then
    # 0.2.0's script under its own name: this one with the old tag.
    sed 's/hostkit-egress-lockdown/kit-egress-lockdown/g' /usr/local/sbin/hostkit-egress-lockdown \
      > /usr/local/sbin/kit-egress-lockdown
    chmod 0700 /usr/local/sbin/kit-egress-lockdown
  fi
  if [ -x "/usr/local/sbin/$TO-egress-lockdown" ]; then
    [ -n "$lockdown_rules" ] && "/usr/local/sbin/$TO-egress-lockdown" on "$lockdown_iface" >/dev/null
    $lockdown_boot && "/usr/local/sbin/$TO-egress-lockdown" persist "$lockdown_iface" >/dev/null
    while read -r rule; do
      [ -n "$rule" ] || continue
      # shellcheck disable=SC2086  # the rule's words are iptables arguments
      iptables ${rule/#-A/-D}
    done <<<"$lockdown_rules"
    log "egress lockdown carried over to $TO-egress-lockdown ($lockdown_iface; now: $([ -n "$lockdown_rules" ] && echo on || echo off), at boot: $lockdown_boot)"
  else
    log "egress lockdown kept under $FROM-egress-lockdown: no $TO-egress-lockdown script here"
  fi
fi

# -- units
mapfile -t units < <(systemctl list-unit-files --no-legend --plain "$FROM-*" 2>/dev/null | awk '{print $1}')
for u in "${units[@]}"; do
  systemctl disable --now "$u" >/dev/null 2>&1 || true
done
systemctl stop "$FROM-*" >/dev/null 2>&1 || true      # running instances of templates
find /etc/systemd/system -name "$FROM-*" -type l -delete
rm -rf /etc/systemd/system/"$FROM"-* "/etc/systemd/system/netdata.service.d/$FROM-core.conf"
systemctl daemon-reload
# A unit that failed once keeps a record after its file is gone: clear the
# old names' records so `systemctl --failed` lists none of them.
systemctl reset-failed "$FROM-*" >/dev/null 2>&1 || true
log "units removed: ${units[*]:-none}"

# -- folders and files
for p in "${MOVES[@]}"; do
  old="${p//@/$FROM}" new="${p//@/$TO}"
  [ -e "$old" ] || continue
  if [ -e "$new" ] && [ -d "$old" ]; then
    cp -a "$old/." "$new/"                              # a run cut short: merge
    rm -rf "$old"
  elif [ -e "$new" ]; then
    rm -f "$old"                                        # the new one wins
  else
    mv "$old" "$new"
  fi
  log "$old -> $new"
done
if [ -e "/etc/$FROM.conf" ]; then
  if [ -e "/etc/$TO.conf" ]; then rm -f "/etc/$FROM.conf"; else mv "/etc/$FROM.conf" "/etc/$TO.conf"; fi
  log "/etc/$FROM.conf -> /etc/$TO.conf"
fi
rm -rf "$ROOT/.$FROM-staging"
for o in $(stale_overlays "$FROM"); do rm -f "$o"; log "$o removed (its stack runs on $TO.yml)"; done
for w in "$ROOT"/stacks/*/".$FROM-wiped"; do
  [ -e "$w" ] && mv "$w" "$(dirname "$w")/.$TO-wiped" && log "$w -> .$TO-wiped"
done

# -- egress control: the new chain is built before the old one goes
if iptables -n -L "$FROM_UP-EGRESS" >/dev/null 2>&1; then
  if iptables -n -L "$TO_UP-EGRESS" >/dev/null 2>&1 || { [ -x "/usr/local/sbin/$TO-firewall" ] && "/usr/local/sbin/$TO-firewall" >/dev/null; }; then
    iface="$(ip route show default | awk '{print $5; exit}')"
    while iptables -D DOCKER-USER -o "$iface" -j "$FROM_UP-EGRESS" 2>/dev/null; do :; done
    iptables -F "$FROM_UP-EGRESS" && iptables -X "$FROM_UP-EGRESS"
    log "$FROM_UP-EGRESS removed ($TO_UP-EGRESS in place)"
  else
    log "$FROM_UP-EGRESS kept until $TO_UP-EGRESS exists (run again after the host setup)"
  fi
fi

# -- old commands
rm -f "/usr/local/sbin/$FROM" /usr/local/sbin/"$FROM"-*
log "done ($FROM -> $TO)"
