#!/usr/bin/env bash
#
# Repository checks: shell scripts, Ansible, the kit (model tests, rendered
# files up to date, nginx -t, compose config, the edge's answers) and secrets.
# CI runs this on every pull request; run it locally before pushing. Needs
# Docker, ansible-playbook + ansible-lint (with the collections in
# platform/ansible/requirements.yml) and Python with pytest + PyYAML.
#
# Usage: platform/ci/validate.sh [shell|ansible|unit|render|nginx|compose|edge|secrets]...   (default: all)
#        platform/ci/validate.sh edge --update   record the edge's new answers
#                                                after an intended change
# Env:   ANSIBLE_LINT, ANSIBLE_PLAYBOOK, PYTEST   override the commands, e.g.
#        PYTEST="uvx --with pyyaml pytest"

set -uo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SHELLCHECK_IMAGE="koalaman/shellcheck:v0.11.0"
GITLEAKS_IMAGE="zricethezav/gitleaks:v8.30.1"

failed=()
run() {
  local name="$1"; shift
  echo "::group::$name"
  if "$@"; then echo "PASS $name"; else echo "FAIL $name"; failed+=("$name"); fi
  echo "::endgroup::"
}

# Inventories that use the kit: a real folder (not a symlinked copy) with apps.
kit_inventories() {
  local d
  for d in "$ROOT"/inventories/*/; do
    d="${d%/}"
    [ -d "$d/apps" ] && [ ! -L "$d/apps" ] && echo "$d"
  done
}

# The nginx image a rendered edge stack runs.
edge_image() { awk '/^  nginx:/{f=1} f && /image:/{print $2; exit}' "$1/rendered/stacks/edge/compose.yml"; }

check_shell() {
  local files
  files="$(cd "$ROOT" && git ls-files '*.sh')"
  # shellcheck disable=SC2086  # word splitting of the file list is intended
  # Warnings and errors fail the check; style/info notes do not.
  docker run --rm -v "$ROOT:/mnt:ro" -w /mnt "$SHELLCHECK_IMAGE" --severity=warning $files
}

check_ansible() {
  # ANSIBLE_LINT overrides the command, e.g. "uvx --from ansible-lint ansible-lint".
  # shellcheck disable=SC2086
  (cd "$ROOT" && ${ANSIBLE_LINT:-ansible-lint} --offline platform/ansible/host.yml platform/ansible/bootstrap.yml \
    platform/ansible/render.yml platform/ansible/deploy.yml)
}

check_unit() {
  # shellcheck disable=SC2086
  (cd "$ROOT" && ${PYTEST:-python3 -m pytest} -q platform/ansible/tests) \
    && python3 -m py_compile "$ROOT/platform/ops/kit.py" "$ROOT/platform/ops/security.py" "$ROOT/platform/ci/edge-test/edge-test.py" \
         "$ROOT/platform/ci/edge-test/stub.py"
}

check_render() {
  # Committed rendered files must be exactly what the settings produce.
  local inv tmp rc=0
  for inv in $(kit_inventories); do
    tmp="$(mktemp -d)"
    # shellcheck disable=SC2086
    # Outside apps are rendered from their committed copy (rendered/stacks/<app>/source):
    # CI cannot read their repositories.
    if ! (cd "$ROOT" && ${ANSIBLE_PLAYBOOK:-ansible-playbook} -i "$inv" platform/ansible/render.yml \
          -e "kit_out=$tmp/rendered" -e kit_sources_offline=true >"$tmp/log" 2>&1); then
      tail -20 "$tmp/log"; rc=1
    elif ! diff -r "$inv/rendered" "$tmp/rendered"; then
      echo "BAD  ${inv#"$ROOT"/}/rendered is out of date: run platform/ansible/render.yml and commit"; rc=1
    else
      echo "ok   ${inv#"$ROOT"/}/rendered"
    fi
    rm -rf "$tmp"
  done
  return "$rc"
}

check_nginx() {
  # The rendered edge config, mounted the way the edge stack mounts it.
  local inv rc=0 reuse
  for inv in $(kit_inventories); do
    # nginx >= 1.29.7 reuses upstream connections unless told not to; an app
    # answering "Connection: keep-alive" then gets a second request it refuses
    # (bare 400). Every upstream must say keepalive 0.
    reuse="$(grep -h '^upstream ' "$inv"/rendered/config/edge/nginx/sites/*.conf 2>/dev/null | grep -v 'keepalive 0;')"
    if [ -n "$reuse" ]; then echo "BAD  ${inv#"$ROOT"/}: upstream without keepalive 0: $reuse"; rc=1; fi
    docker run --rm --network none --read-only --user 101:1001 \
      --tmpfs /tmp --tmpfs /var/cache/nginx:uid=101,gid=1001 --tmpfs /var/log/nginx:uid=101,gid=1001 \
      -v "$inv/rendered/config/edge/nginx:/etc/nginx/kit:ro" \
      "$(edge_image "$inv")" nginx -t -q -c /etc/nginx/kit/nginx.conf \
      && echo "ok   ${inv#"$ROOT"/}" || rc=1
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
  # Every stack as the server runs it: an app's compose.yml with its kit.yml.
  # Env files and bind sources live only on servers; structure and syntax only.
  local inv s app src root tmp f rc=0
  for inv in $(kit_inventories); do
    root="$(awk '/^kit_root_dir:/{print $2}' "$inv/rendered/model.yml")"
    tmp="$(mktemp -d)"
    for s in services edge; do
      mkdir -p "$tmp/$s"
      f="$(stand_in_env_files "$inv/rendered/stacks/$s/compose.yml" "$root/" "$tmp/$s/root/")"
      docker compose -p "$s" -f "$f" config -q --no-env-resolution \
        && echo "ok   ${inv#"$ROOT"/} $s" || rc=1
    done
    for app in "$inv"/apps/*/; do
      app="$(basename "$app")"
      [ -f "$inv/apps/$app/app.yml" ] || continue
      src="$inv/apps/$app"
      [ -d "$inv/rendered/stacks/$app/source" ] && src="$inv/rendered/stacks/$app/source"
      mkdir -p "$tmp/$app"
      stand_in_env_files "$src/compose.yml" '${APP_DIR}/' "$tmp/$app/" >/dev/null
      APP_DIR="$tmp/$app" docker compose -p "$app" -f "$src/compose.yml" \
        -f "$inv/rendered/stacks/$app/kit.yml" config -q --no-env-resolution \
        && echo "ok   ${inv#"$ROOT"/} $app" || rc=1
    done
    rm -rf "$tmp"
  done
  return "$rc"
}

check_edge() {
  # What nginx answers per host and path (platform/ci/edge-test/) must match
  # the committed edge-responses.txt: a change to it shows in the pull request.
  local inv out rc=0 args
  for inv in $(kit_inventories); do
    [ -f "$inv/edge-responses.txt" ] || continue
    # Per-inventory probe options (e.g. --real for a service an app serves
    # itself, --extra-host for names that must be refused), one per line.
    args=()
    if [ -f "$inv/edge-test.args" ]; then
      local line parts
      while read -r line; do
        case "$line" in ''|'#'*) continue ;; esac
        read -ra parts <<<"$line"; args+=("${parts[@]}")
      done <"$inv/edge-test.args"
    fi
    out="$(mktemp)"
    # The test network takes a free subnet when the edge's own is taken locally
    # (KIT_EDGE_TEST_SUBNET forces one).
    if ! (cd "$ROOT" && python3 platform/ci/edge-test/edge-test.py --config "$inv/rendered/config/edge/nginx" \
         --image "$(edge_image "$inv")" --subnet "${KIT_EDGE_TEST_SUBNET:-auto}" "${args[@]}") >"$out"; then
      echo "BAD  ${inv#"$ROOT"/}: the edge test did not run"; rc=1
    elif diff -u "$inv/edge-responses.txt" "$out"; then
      echo "ok   ${inv#"$ROOT"/}"
    elif $UPDATE; then
      cp "$out" "$inv/edge-responses.txt"
      echo "updated ${inv#"$ROOT"/}/edge-responses.txt: check the diff above is what you meant, commit it"
    else
      echo "BAD  ${inv#"$ROOT"/}: answers differ from edge-responses.txt (if intended: validate.sh edge --update)"; rc=1
    fi
    rm -f "$out"
  done
  return "$rc"
}

check_secrets() {
  # Files git would commit (tracked + new, not ignored) must hold no secrets.
  # Ignored files — server-only env files, Terraform tokens on an operator's
  # machine — are out of scope here. History is scanned in CI for the pull
  # request's own commits (GITLEAKS_LOG_OPTS), not from the beginning.
  local tree rc=0
  tree="$(mktemp -d)"
  (cd "$ROOT" && git ls-files -z --cached --others --exclude-standard | tar --null -T - -cf -) | tar -C "$tree" -xf -
  docker run --rm -v "$tree:/repo:ro" "$GITLEAKS_IMAGE" dir /repo --redact --no-banner || rc=1
  rm -rf "$tree"
  [ "$rc" = 0 ] || return 1
  if [ -n "${GITLEAKS_LOG_OPTS:-}" ]; then
    docker run --rm -v "$ROOT:/repo:ro" "$GITLEAKS_IMAGE" git /repo --redact --no-banner \
      --log-opts "$GITLEAKS_LOG_OPTS"
  fi
}

UPDATE=false checks=()
for c in "$@"; do if [ "$c" = --update ]; then UPDATE=true; else checks+=("$c"); fi; done
[ "${#checks[@]}" -gt 0 ] || checks=(shell ansible unit render nginx compose edge secrets)
for c in "${checks[@]}"; do
  case "$c" in
    shell) run "shellcheck" check_shell ;;
    ansible) run "ansible-lint" check_ansible ;;
    unit) run "kit model tests" check_unit ;;
    render) run "rendered files up to date" check_render ;;
    nginx) run "nginx -t (rendered edge)" check_nginx ;;
    compose) run "compose config (every stack)" check_compose ;;
    edge) run "edge answers (edge-responses.txt)" check_edge ;;
    secrets) run "secret scan" check_secrets ;;
    *) echo "unknown check: $c" >&2; exit 2 ;;
  esac
done

if [ "${#failed[@]}" -gt 0 ]; then echo "FAILED: ${failed[*]}"; exit 1; fi
echo "all checks passed"
