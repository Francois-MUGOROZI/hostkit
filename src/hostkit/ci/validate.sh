#!/usr/bin/env bash
#
# Server folder checks: rendered files up to date, nginx -t, every upstream
# with keepalive 0, compose config of every stack, and the edge's recorded
# answers. Run by `hostkit validate`; a workspace's CI runs it on every pull
# request. Needs Docker; Ansible and Python come from hostkit's environment.
#
# Usage: hostkit validate <server-folder>... [render|nginx|keepalive|compose|edge]...   (default: all)
#        hostkit validate <server-folder> edge --update   record the edge's new
#                                               answers after an intended change
# A server folder is checked when it is a real folder (not a symlinked copy)
# with apps/; others are skipped with a notice.

set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
HOSTKIT_HOME="${HOSTKIT_HOME:-$(dirname "$HERE")}"

failed=()
run() {
  local name="$1"; shift
  echo "::group::$name"
  if "$@"; then echo "PASS $name"; else echo "FAIL $name"; failed+=("$name"); fi
  echo "::endgroup::"
}

# The server folders to check (absolute): a real folder (not a symlinked
# copy) with apps.
hostkit_inventories() { printf '%s\n' "${FOLDERS[@]}"; }

# The nginx image a rendered edge stack runs.
edge_image() { awk '/^  nginx:/{f=1} f && /image:/{print $2; exit}' "$1/rendered/stacks/edge/compose.yml"; }

check_render() {
  # Committed rendered files must be exactly what the settings produce.
  local inv tmp rc=0
  for inv in $(hostkit_inventories); do
    tmp="$(mktemp -d)"
    # shellcheck disable=SC2086
    # Outside apps are rendered from their committed copy (rendered/stacks/<app>/source):
    # CI cannot read their repositories.
    if ! (${ANSIBLE_PLAYBOOK:-ansible-playbook} -i "$inv" "$HOSTKIT_HOME/ansible/render.yml" \
          -e "hostkit_out=$tmp/rendered" -e hostkit_sources_offline=true >"$tmp/log" 2>&1); then
      tail -20 "$tmp/log"; rc=1
    elif ! diff -r "$inv/rendered" "$tmp/rendered"; then
      echo "BAD  $inv/rendered is out of date: run hostkit render and commit"; rc=1
    else
      echo "ok   $inv/rendered"
    fi
    rm -rf "$tmp"
  done
  return "$rc"
}

# Self-signed stand-ins for the certificate files a certs-mode config names
# (edge.tls: certs; the real ones exist only on the server). Prints a folder
# for /etc/nginx/certs, empty for the other modes.
stand_in_certs() {
  local inv="$1" dir name
  dir="$(mktemp -d)"
  for name in $(grep -rhoE 'ssl_certificate /etc/nginx/certs/[^;]+[.]crt;' "$inv/rendered/config/edge/nginx" \
                | sed -E 's#.*/certs/(.+)[.]crt;#\1#' | sort -u); do
    openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=$name" \
      -keyout "$dir/$name.key" -out "$dir/$name.crt" >/dev/null 2>&1 || { echo "openssl failed for $name" >&2; return 1; }
  done
  chmod 755 "$dir"
  find "$dir" -type f -exec chmod 644 {} +
  echo "$dir"
}

check_nginx() {
  # The rendered edge config, mounted the way the edge stack mounts it.
  local inv rc=0 certs
  for inv in $(hostkit_inventories); do
    certs="$(stand_in_certs "$inv")" || { rc=1; continue; }
    docker run --rm --network none --read-only --user 101:1001 \
      --tmpfs /tmp --tmpfs /var/cache/nginx:uid=101,gid=1001 --tmpfs /var/log/nginx:uid=101,gid=1001 \
      -v "$inv/rendered/config/edge/nginx:/etc/nginx/hostkit:ro" -v "$certs:/etc/nginx/certs:ro" \
      "$(edge_image "$inv")" nginx -t -q -c /etc/nginx/hostkit/nginx.conf \
      && echo "ok   $inv" || rc=1
    rm -rf "$certs"
  done
  return "$rc"
}

check_keepalive() {
  # nginx >= 1.29.7 reuses upstream connections unless told not to; an app
  # answering "Connection: keep-alive" then gets a second request it refuses
  # (bare 400). Every upstream must say keepalive 0.
  local inv rc=0 reuse
  for inv in $(hostkit_inventories); do
    reuse="$(grep -h '^upstream ' "$inv"/rendered/config/edge/nginx/sites/*.conf 2>/dev/null | grep -v 'keepalive 0;')"
    if [ -n "$reuse" ]; then echo "BAD  $inv: upstream without keepalive 0: $reuse"; rc=1
    else echo "ok   $inv"; fi
  done
  return "$rc"
}

# Empty stand-ins for the env files a compose file names (Compose 2.x checks
# they exist; the real ones are only on servers). Paths starting with $2 are
# created under $3 instead; prints the file to pass to Compose.
stand_in_env_files() {
  local file="$1" from="$2" to="$3" out
  out="$to/$(basename "$file")"
  python3 - "$file" "$from" "$to" "$out" <<'PY'
import os, re, sys, yaml
src, frm, to, out = sys.argv[1:]
text = open(src).read()
for svc in (yaml.safe_load(text).get("services") or {}).values():
    files = svc.get("env_file") or []
    for e in [files] if isinstance(files, (str, dict)) else files:
        p = e.get("path") if isinstance(e, dict) else e
        if p.startswith(frm):
            p = to + p[len(frm):]
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, "a").close()
os.makedirs(os.path.dirname(out), exist_ok=True)
open(out, "w").write(text.replace(frm, to) if frm.startswith("/") else text)
PY
  echo "$out"
}

check_compose() {
  # Every stack as the server runs it: an app's compose.yml with its hostkit.yml.
  # Env files and bind sources live only on servers; structure and syntax only.
  local inv s app src root tmp f rc=0
  for inv in $(hostkit_inventories); do
    root="$(awk '/^hostkit_root_dir:/{print $2}' "$inv/rendered/model.yml")"
    tmp="$(mktemp -d)"
    for s in services edge; do
      mkdir -p "$tmp/$s"
      f="$(stand_in_env_files "$inv/rendered/stacks/$s/compose.yml" "$root/" "$tmp/$s/root/")"
      docker compose -p "$s" -f "$f" config -q --no-env-resolution \
        && echo "ok   $inv $s" || rc=1
    done
    for app in "$inv"/apps/*/; do
      app="$(basename "$app")"
      [ -f "$inv/apps/$app/app.yml" ] || continue
      src="$inv/apps/$app"
      [ -d "$inv/rendered/stacks/$app/source" ] && src="$inv/rendered/stacks/$app/source"
      mkdir -p "$tmp/$app"
      stand_in_env_files "$src/compose.yml" '${APP_DIR}/' "$tmp/$app/" >/dev/null
      APP_DIR="$tmp/$app" docker compose -p "$app" -f "$src/compose.yml" \
        -f "$inv/rendered/stacks/$app/hostkit.yml" config -q --no-env-resolution \
        && echo "ok   $inv $app" || rc=1
    done
    rm -rf "$tmp"
  done
  return "$rc"
}

check_edge() {
  # What nginx answers per host and path (ci/edge-test/) must match
  # the committed edge-responses.txt: a change to it shows in the pull request.
  local inv out rc=0 args certs
  for inv in $(hostkit_inventories); do
    [ -f "$inv/edge-responses.txt" ] || continue
    certs="$(stand_in_certs "$inv")" || { rc=1; continue; }
    # Per-folder probe options (e.g. --real apps/<app>/compose.yml:<service>
    # for a service an app serves itself, --extra-host for names that must be
    # refused), one per line. Paths are relative to the server folder.
    args=()
    if [ -f "$inv/edge-test.args" ]; then
      local line parts
      while read -r line; do
        case "$line" in ''|'#'*) continue ;; esac
        read -ra parts <<<"$line"; args+=("${parts[@]}")
      done <"$inv/edge-test.args"
    fi
    # certs mode: the stand-ins answer the TLS probes.
    if compgen -G "$certs/*.crt" >/dev/null; then args+=(--certs "$certs"); fi
    out="$(mktemp)"
    # The test network takes a free subnet when the edge's own is taken locally
    # (HOSTKIT_EDGE_TEST_SUBNET forces one).
    if ! (cd "$inv" && python3 "$HERE/edge-test/edge-test.py" --config "$inv/rendered/config/edge/nginx" \
         --image "$(edge_image "$inv")" --subnet "${HOSTKIT_EDGE_TEST_SUBNET:-auto}" ${args[@]+"${args[@]}"}) >"$out"; then
      echo "BAD  $inv: the edge test did not run"; rc=1
    elif diff -u "$inv/edge-responses.txt" "$out"; then
      echo "ok   $inv"
    elif $UPDATE; then
      cp "$out" "$inv/edge-responses.txt"
      echo "updated $inv/edge-responses.txt: check the diff above is what you meant, commit it"
    else
      echo "BAD  $inv: answers differ from edge-responses.txt (if intended: hostkit validate <folder> edge --update)"; rc=1
    fi
    rm -f "$out"
    rm -rf "$certs"
  done
  return "$rc"
}

UPDATE=false checks=() FOLDERS=()
for c in "$@"; do
  case "$c" in
    --update) UPDATE=true ;;
    render|nginx|keepalive|compose|edge) checks+=("$c") ;;
    -*) echo "unknown option: $c" >&2; exit 2 ;;
    *)
      if [ ! -d "$c" ]; then echo "no such server folder: $c" >&2; exit 2; fi
      d="$(cd "$c" && pwd)"
      if [ -d "$d/apps" ] && [ ! -L "$d/apps" ]; then FOLDERS+=("$d")
      else echo "skipped $c: not a server folder with its own apps/ (a symlinked copy is checked through its original)"; fi
      ;;
  esac
done
[ "${#FOLDERS[@]}" -gt 0 ] || { echo "nothing to check"; exit 0; }
[ "${#checks[@]}" -gt 0 ] || checks=(render nginx keepalive compose edge)
for c in "${checks[@]}"; do
  case "$c" in
    render) run "rendered files up to date" check_render ;;
    nginx) run "nginx -t (rendered edge)" check_nginx ;;
    keepalive) run "keepalive 0 on every upstream" check_keepalive ;;
    compose) run "compose config (every stack)" check_compose ;;
    edge) run "edge answers (edge-responses.txt)" check_edge ;;
  esac
done

if [ "${#failed[@]}" -gt 0 ]; then echo "FAILED: ${failed[*]}"; exit 1; fi
echo "all checks passed"
