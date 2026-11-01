#!/bin/sh
#
# Container entrypoint wrapper for databases whose image launcher does not pass
# a stop signal on (MSSQL's bash launcher, Mongo's Python entrypoint): it runs
# the image's own entrypoint and, on SIGTERM or SIGINT, signals every process
# in the container, then stays up until all of them have exited. Without it the
# launcher dies first, the container ends with it, and the database is killed
# mid-shutdown (crash recovery on the next start).
#   init: true                     # tini reaps orphans and passes the signal here
#   entrypoint: ["/usr/local/bin/stop-cleanly", "<image entrypoint>", ...]
#   command: ["<image command>", ...]   # setting entrypoint clears the image's

# Any process other than init and this script; zombies have already exited.
others_alive() {
  for p in /proc/[0-9]*; do
    case ${p#/proc/} in 1 | "$$") continue ;; esac
    while read -r key value _; do
      [ "$key" = State: ] || continue
      [ "$value" = Z ] || return 0
      break
    done 2>/dev/null <"$p/status"
  done
  return 1
}

stopping=
# -1: every process this user may signal, except init and this script. Both
# images' /bin/sh is dash, which rejects "--" before it.
trap 'stopping=1; kill -TERM -1 2>/dev/null' TERM INT

"$@" &
wait $!
rc=$?
[ -n "$stopping" ] || exit "$rc"

wait                                       # the launcher, which the signal ends
while others_alive; do sleep 1; done       # the database, which takes longer
exit 0
