#!/usr/bin/env bash
#
# hostkit's own static checks: shellcheck on every tracked shell script
# (warnings and errors fail; style notes do not), ansible-lint on the
# playbooks, and a compile of the Python the servers run.
#
# Usage: scripts/lint.sh          (needs uv and Docker)

set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SHELLCHECK_IMAGE="koalaman/shellcheck:v0.11.0"
failed=()
run() {
  local name="$1"; shift
  echo "::group::$name"
  if "$@"; then echo "PASS $name"; else echo "FAIL $name"; failed+=("$name"); fi
  echo "::endgroup::"
}

check_shell() {
  local files
  files="$(cd "$ROOT" && git ls-files '*.sh')"
  # shellcheck disable=SC2086  # word splitting of the file list is intended
  docker run --rm -v "$ROOT:/mnt:ro" -w /mnt "$SHELLCHECK_IMAGE" --severity=warning --external-sources $files
}

check_ansible() {
  local pb="$ROOT/src/hostkit/ansible"
  (cd "$pb" && ANSIBLE_CONFIG="$pb/ansible.cfg" \
    uvx --quiet --python 3.12 --from ansible-lint==26.10.1 --with ansible==14.5.0 ansible-lint --offline \
      host.yml bootstrap.yml render.yml deploy.yml)
}

check_python() {
  local tmp; tmp="$(mktemp -d)"
  PYTHONPYCACHEPREFIX="$tmp" python3 -m py_compile "$ROOT"/src/hostkit/*.py "$ROOT"/src/hostkit/ops/*.py "$ROOT"/src/hostkit/ansible/roles/*/files/*.py \
    "$ROOT"/src/hostkit/ci/edge-test/*.py "$ROOT"/src/hostkit/ansible/filter_plugins/*.py
  local rc=$?; rm -rf "$tmp"; return "$rc"
}

run shellcheck check_shell
run ansible-lint check_ansible
run "python compiles" check_python
if [ "${#failed[@]}" -gt 0 ]; then echo "FAILED: ${failed[*]}"; exit 1; fi
echo "all checks passed"
