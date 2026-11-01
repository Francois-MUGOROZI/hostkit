#!/usr/bin/env bash
#
# Packs everything the deploy puts on a server into one archive, laid out as
# under the server's root directory, so it travels in one transfer:
#   stacks/<name>/   rendered compose/hostkit.yml, .env (from stack.env), needs.json,
#                    the app's own files (or an outside app's source/), examples/
#   stacks/{ORDER,networks.txt,hosts.txt}
#   config/edge/, config/services/
#   etc/logrotate.d/hostkit-nginx
#   .hostkit/hostkit.py      hostkit command of this version
# Usage: bundle.sh <inventory dir> <output .tar.gz>

set -euo pipefail
INV="$1"; OUT="$2"
R="$INV/rendered"
B="$(mktemp -d)"; trap 'rm -rf "$B"' EXIT

mkdir -p "$B/stacks" "$B/config" "$B/etc/logrotate.d"
cp -R "$R/config/." "$B/config/"
cp "$R/logrotate/hostkit-nginx" "$B/etc/logrotate.d/hostkit-nginx"
cp "$R/stacks/ORDER" "$R/stacks/networks.txt" "$R/stacks/hosts.txt" "$R/stacks/drift-ignore.txt" "$B/stacks/"
for d in "$R"/stacks/*/; do
  s="$(basename "$d")"
  mkdir -p "$B/stacks/$s"
  for f in "$d"*; do
    case "$(basename "$f")" in
      stack.env) cp "$f" "$B/stacks/$s/.env" ;;
      source|source.lock) ;;
      *) cp "$f" "$B/stacks/$s/" ;;
    esac
  done
  # The app's own files: an outside app's as fetched, otherwise its folder.
  if [ -d "$d/source" ]; then src="$d/source"; else src="$INV/apps/$s"; fi
  if [ -d "$src" ]; then
    for f in "$src"/*; do
      [ -f "$f" ] || continue
      case "$(basename "$f")" in app.yml|README.md|*.example) ;; *) cp "$f" "$B/stacks/$s/" ;; esac
    done
  fi
  # Env-file examples (names only), for hostkit drift. The services' are in apps/data.
  ex="$INV/apps/$s"; [ "$s" = services ] && ex="$INV/apps/data"
  if compgen -G "$ex/.*.example" >/dev/null || compgen -G "$ex/*.example" >/dev/null; then
    mkdir -p "$B/stacks/$s/examples"
    find "$ex" -maxdepth 1 -name '*.example' -exec cp {} "$B/stacks/$s/examples/" \;
  fi
done
# hostkit command that comes with this bundle (the --check dry run uses it;
# `hostkit install` skips .hostkit/).
mkdir -p "$B/.hostkit"; cp "$(dirname "$0")/../../../../ops/hostkit.py" "$B/.hostkit/hostkit.py"
chmod -R u=rwX,go=rX "$B"
# COPYFILE_DISABLE: macOS tar would otherwise add ._* metadata files.
COPYFILE_DISABLE=1 tar -C "$B" -czf "$OUT" .
