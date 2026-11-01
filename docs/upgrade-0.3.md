# Upgrading to 0.3.0: one name everywhere

hostkit 0.3.0 renames everything it puts on a server from `kit` to
`hostkit`: the server command (`/usr/local/sbin/hostkit`), scripts, systemd
units, folders, the firewall chain, container labels and backup tags. The
settings key and variables in your server folder change with it. Nothing else
changes: the same files are rendered under their new names.

On the server the command is now `hostkit` too (`hostkit status`,
`hostkit drift`, `hostkit up`…): the same name as the command on your
machine, run there over SSH.

## 1. The server folder

- Install 0.3.0 (`uv tool install git+ssh://…/hostkit@v0.3.0`).
- In `host_vars/<host>.yml`:
  - the settings key `kit:` becomes `hostkit:` (the values stay as they are;
    `hostkit render` stops with a message while the old key is there);
  - `hostkit_version: "0.3.0"`;
  - variables named `kit_*` become `hostkit_*` (for example
    `kit_images_keep_previous`, `kit_drift_timer_enabled`).
- On your machine: `KIT_*` environment variables become `HOSTKIT_*`
  (`HOSTKIT_DO_CONTEXT`, `HOSTKIT_CHECK_HOSTS`…), `-e kit_stacks=…` becomes
  `-e hostkit_stacks=…`, and throwaway droplets are tagged `hostkit-ephemeral`.
- `hostkit render <server-folder>`, read the diff (names and comments only:
  `kit.yml` becomes `hostkit.yml`, `kit.role` becomes `hostkit.role`,
  `logrotate/kit-nginx` becomes `logrotate/hostkit-nginx`), commit.

## 2. The window

Pick a time outside the nightly backup, the hourly log copy and the monthly
update window. Every container is recreated once (their labels change), so
plan for the restart of each app; MSSQL and MongoDB stop cleanly through the
usual wrapper.

1. Preview, which changes nothing: `hostkit host <server-folder> --check --diff`
   and `hostkit deploy <server-folder> --check --diff`. Both report "this
   server still uses kit-* names" (the deploy preview still shows the files
   that would change).
2. `hostkit host <server-folder>`: the rename runs first (old units stopped
   and removed, folders moved with their contents, the firewall's new chain
   built before the old one is removed, the marker and the server command
   replaced), then the host roles install everything under the new names.
3. Right after: `hostkit deploy <server-folder>`: the stacks get their new
   overlay (`hostkit.yml`) and labels, and every container is recreated in
   the usual order (services, apps, edge). The edge is recreated right after
   its new config is installed (its config folder moves from
   `/etc/nginx/kit` to `/etc/nginx/hostkit`), so a deploy that stops early
   never leaves an edge that cannot restart. A paused app's containers are
   recreated without starting.
4. `hostkit backup-retag <server-folder>`: the backup tags `kit-backup`,
   `kit-final` and `kit-logs` become `hostkit-*` for this server's backup
   host, with the counts per tag before and after (it stops if they differ).
   `--dry-run` shows the counts only.

`host` goes first: it renames, then puts back the host's units (backups,
alerts, updates, security checks). `deploy` refuses on a server that still
has old names, with "run `hostkit host <server-folder>` first"; nothing is
changed.

## 3. Checks

On the server, nothing may still carry the old name:

```bash
find /etc /var /usr/local -xdev \( -path /var/lib/docker -o -path /var/lib/containerd -o -path /var/lib/hostkit-restore \) -prune -o \
  \( -name kit -o -name 'kit-*' -o -name 'kit.*' -o -name kit-core.conf \) -print
find <root_dir> -xdev \( -path '<root_dir>/apps' \) -prune -o \( -name kit -o -name 'kit-*' -o -name 'kit.*' -o -name '.kit-*' \) -print
grep -lE '(^|[^a-z])kit\.yml|(^|[^A-Z_])KIT_' <root_dir>/stacks/*/.env
systemctl list-unit-files 'kit*'
iptables -S | grep -E '(^|[^A-Z])KIT-|(^|[^a-z])kit-'
docker ps -a --format '{{.Names}} {{.Labels}}' | grep -E '(^| |,)kit\.'
# after backup-retag; repeated --tag means any of them (a,b,c would mean all three on one snapshot)
restic snapshots --host <backup host> --tag kit-backup --tag kit-final --tag kit-logs --compact
```

Each prints nothing (restic: no snapshots). One exception is expected: an
app removed from the repository but not destroyed yet (its deploy waits for
`-e hostkit_confirm_remove=<app>`) keeps its old `kit.yml`, `.env` and labels
until it is destroyed. (`/var/lib/hostkit-restore`, left out above, is a
rebuild's working copy of the snapshot it restored: one made before 0.3.0
keeps its old paths there.) Then `hostkit drift` is clean,
`systemctl list-timers 'hostkit*'` shows the next runs, every site answers,
and the next nightly backup succeeds.

## Backups across the change

hostkit 0.3.0 restores every backup: snapshots made before the upgrade
(tagged `kit-backup`, dumps under `var/lib/kit-backup/staging`) as well as
its own; `fetch-logs` reads both kinds of log copies. A snapshot that holds no
database dumps at all stops the restore instead of starting empty databases.
hostkit 0.2.0 does not read the dumps of snapshots made by 0.3.0: after
going back to 0.2.0, restore those with 0.3.0.

## The way back to 0.2.0

In this order (rehearsed on a throwaway server; the apps stay up apart from
the containers' recreation in step 4):

1. On the server, with this release's script, the names back to `kit`:
   `scp "$(hostkit path)/ops/rename-names.sh" root@<server>:` then
   `ssh root@<server> bash rename-names.sh back <root_dir>`. The hostkit
   timers are gone with it, so no new backup takes a `hostkit-*` tag after
   this. An egress lockdown (rehearsal copies) moves back to
   `kit-egress-lockdown`, on its interface, kept at boot.
2. With 0.3.0, if the backup tags were renamed:
   `hostkit backup-retag <server-folder> --back` (still the 0.3.0 folder).
3. The server folder back to 0.2.0 with `git revert <upgrade commit>` (`kit:`
   key, `hostkit_version: "0.2.0"`, the 0.2.0 render). A
   `git checkout <commit> -- <folder>` would leave the newer rendered files
   (`hostkit.yml`, `logrotate/hostkit-nginx`) behind, and the deploy refuses.
   Then, with 0.2.0 (`uvx --from git+ssh://…/hostkit@v0.2.0 hostkit …`):
   `hostkit host <server-folder>`.
4. With 0.2.0: `hostkit deploy <server-folder>` (every container recreated
   with the old labels).
5. `ssh root@<server> bash rename-names.sh back <root_dir>` once more: it
   removes the `HOSTKIT-EGRESS` chain now that `KIT-EGRESS` is back, and the
   stacks' `hostkit.yml` files their `.env` no longer names.
6. With 0.2.0: `hostkit deploy <server-folder>` once more: nothing restarts;
   it records the cleaned state, so `kit drift` is clean.

0.2.0's own egress lockdown script finds its tag inside
`hostkit-egress-lockdown`: on a server whose lockdown still has the new name,
it reports "on" and its `off` leaves those rules in place. Step 1 moves the
lockdown to the old name first; to lift it, use `kit-egress-lockdown off`
after step 1, or `hostkit-egress-lockdown off` before it.
