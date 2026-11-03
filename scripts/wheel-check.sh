#!/usr/bin/env bash
#
# Builds the wheel and proves it works on its own: installed with
# `uv tool install` into an empty HOME, with PATH holding only /usr/bin:/bin,
# uv's tool bin folder and Docker's folder, so no other Ansible, Python
# package or collection is reachable. Then, with the install folder made
# read-only, renders and validates a copy of the example from a temporary
# folder and checks nothing was written inside the install folder.
#
# Usage: scripts/wheel-check.sh          (needs uv and Docker)

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UV="$(command -v uv)"
DOCKER_DIR="$(dirname "$(command -v docker)")"
WORK="$(cd "$(mktemp -d)" && pwd -P)"
cleanup() { chmod -R u+w "$WORK" 2>/dev/null || true; rm -rf "$WORK"; }
trap cleanup EXIT
fail() { echo "FAIL $*" >&2; exit 1; }

want="$(tr -d '[:space:]' < "$ROOT/src/hostkit/VERSION")"
"$UV" build --quiet --wheel --out-dir "$WORK/dist" "$ROOT"
wheel="$(ls "$WORK"/dist/hostkit-*.whl)"
echo "built $(basename "$wheel")"

mkdir -p "$WORK/home" "$WORK/run"
# Docker reads its own settings (context, plugins) from DOCKER_CONFIG; point
# it at the real ones, since HOME is empty.
export DOCKER_CONFIG="${DOCKER_CONFIG:-$HOME/.docker}"
export HOME="$WORK/home" UV_TOOL_DIR="$WORK/tools" UV_TOOL_BIN_DIR="$WORK/bin"
export UV_CACHE_DIR="$WORK/cache" UV_PYTHON_INSTALL_DIR="$WORK/python"
# The cache starts empty, so every package downloads again: uv's default 30 s
# per request is too short on a slow PyPI day.
export UV_HTTP_TIMEOUT="${UV_HTTP_TIMEOUT:-300}"
unset VIRTUAL_ENV PYTHONPATH ANSIBLE_CONFIG ANSIBLE_COLLECTIONS_PATH ANSIBLE_COLLECTIONS_PATHS
"$UV" tool install --quiet --python ">=3.12,<3.15" "$wheel"
export PATH="$WORK/bin:/usr/bin:/bin:$DOCKER_DIR"

got="$(hostkit --version)"
[ "$got" = "$want" ] || fail "hostkit --version is $got, want $want"
echo "ok   hostkit --version = $got"

av="$(hostkit ansible-version)"
echo "$av" | sed 's/^/     /'
grep -q "^ansible-core 2.21.5 ($WORK/tools/" <<<"$av" || fail "ansible-core is not 2.21.5 from hostkit's own environment"
grep -q "^collections path $WORK/tools/" <<<"$av" || fail "collections path is outside hostkit's environment"
echo "ok   pinned ansible-core and collections inside hostkit's environment"

install="$(hostkit path)"
case "$install" in "$WORK/tools/"*) ;; *) fail "install folder $install is not the tool install" ;; esac
chmod -R a-w "$WORK/tools/hostkit"
touch "$WORK/marker"

cd "$WORK/run"
cp -R "$install/examples/hello-server" hello
chmod -R u+w hello
hostkit render hello > render.log 2>&1 || { tail -20 render.log; fail "hostkit render"; }
diff -r "$install/examples/hello-server/rendered" hello/rendered || fail "render differs from the shipped example"
echo "ok   hostkit render (identical to the shipped example)"
hostkit validate hello || fail "hostkit validate"
echo "ok   hostkit validate"

written="$(find "$WORK/tools/hostkit" -newer "$WORK/marker" -print | head -5)"
[ -z "$written" ] || fail "written inside the install folder: $written"
echo "ok   nothing written inside the install folder"
echo "wheel check passed"
