# Changelog

What changed in hostkit, newest first. Versions follow
[Semantic Versioning](https://semver.org/); a server folder pins the one it is
operated with (`hostkit_version`).

## 0.4.0 — 2026-12-06

A minor release: after a reboot every app comes back on its own, and nothing
installs updates by timer any more (the default update behaviour changes). A
server folder that sets none of the new settings renders the same files as
with 0.3.3 apart from the nginx log rotation's postrotate line.

### Upgrade
- Pin `hostkit_version: "0.4.0"`, render, then run **`hostkit host`** and
  **`hostkit deploy`** (either order).
- At its next `hostkit host` run a server coming from 0.3.x **stops installing
  updates on its own**: the monthly install timer is turned off
  (`updates_mode: check`), and two checks email instead. From then on install
  with `hostkit-update now` (or `now --reboot`) on the server, at a time you
  pick. To keep 0.3's monthly install window, set `updates_mode: install`
  (`updates_schedule` and `updates_reboot` work as before).
- The host run installs `openscap-scanner` (the critical check's evaluator)
  and removes `hostkit-update-after-boot.timer` and its service.
- The deploy installs and enables `hostkit-boot.service` (it runs at the next
  boot, not during the deploy) and installs the new log rotation file.
- Until the deploy, the nightly log rotation still marks the router as stopped
  by hand; a reboot before the deploy can still leave the sites down
  (`hostkit up` brings them back).

### Added
- `hostkit-boot.service` and `hostkit boot`: once per boot, after Docker,
  every stack is brought to its app.yml state as `hostkit up` does (images as
  they are on the server; `paused` apps stay stopped, `down` apps are left
  alone), with a wait for health (4 minutes per stack, 20 for all), then one
  email: `back after reboot: all N stacks healthy`, or which container is not
  healthy and why. It also says when the boot followed an update reboot (the
  separate `back after update reboot` email is gone). The last report is in
  `/var/lib/hostkit/last-boot.txt`; a failed or stuck unit (30 minutes) is
  emailed. `hostkit_boot_recovery: false` turns it off.
- `updates_mode` (`check`, the new default, or `install`). With `check`, no
  timer installs or reboots:
  - a **critical check** (`updates_critical_schedule`, first Sunday of the
    month) emails when a published Ubuntu security fix with a CVE of a
    priority in `updates_critical_priorities` (default `[critical]`) is not
    in effect on the server, once per new finding. Source: Canonical's USN
    OVAL for the release (security-metadata.canonical.com), evaluated by
    OpenSCAP against the installed packages and the running kernel. A check
    that cannot run (data not reachable or unreadable) fails its unit, which
    is emailed: never silent.
  - a **full report** (`updates_report_schedule`, first Sunday of January,
    April, July and October) emails every pending update, security or not,
    and whether a reboot would be needed. It installs nothing.
- `hostkit-update now --reboot`; `hostkit-update critical` and `report` run
  the checks by hand.

### Changed
- `hostkit-update now` never reboots unless given `--reboot`; when a reboot
  is needed it says so (and emails `reboot needed`).

### Fixed
- After a reboot the router (nginx) stayed down: the nightly log rotation
  sent it `docker kill -s USR1`, which Docker records as a stop by hand, so
  `restart: unless-stopped` skipped it at boot. Log rotation now reopens the
  logs with `docker exec <router> nginx -s reopen`. No other hostkit command
  signals or stops a container that should come back at boot (`hostkit
  lifecycle` stops paused apps on purpose).
- After a reboot a container with a `type: image` volume could not start
  (`cannot access path <overlay>/merged/<subpath>`), and `hostkit up` stopped
  on that error. `hostkit up` (so the deploy and the boot recovery too) now
  removes such a container and recreates it through compose, labels included;
  any other start failure still stops with its error.

## 0.3.3 — 2026-12-02

A patch release: one new optional setting. A server folder that does not turn
`edge.tunnel` on renders the same files as with 0.3.2.

### Added
- `edge.tunnel` (default off, `tls: proxy` only): hostkit runs a Cloudflare
  Tunnel (`cloudflared`, pinned by digest) in the edge stack, next to nginx,
  at a fixed address on the edge network (`172.23.0.250` by default), and
  nginx trusts that address without a `trusted_proxies` entry. The token
  stays on the server in `<root_dir>/infra/tunnel.env` (`TUNNEL_TOKEN=`);
  the deploy stops before changing anything when the file is missing. Being
  hostkit's own container, the tunnel is no longer reported by `hostkit
  drift` nor, once a day, by the security watch ("a container hostkit did
  not start"), as a tunnel started by hand was. docs/edge.md says how to
  move one started by hand without a gap.

### Fixed
- docs/edge.md and defaults.yml: a `drift.ignore` pattern is matched against
  the whole container name (`container proxy-*` for Compose's
  `proxy-proxy-1`); the example `container tunnel` matched nothing.

## 0.3.2 — 2026-11-14

A patch release: one new optional setting, and a fix for fresh Netdata
installs. A server folder that does not set `edge.publish` renders the same
files as with 0.3.1.

### Added
- `edge.publish` (default `true`). With `tls: proxy` and `publish: false`,
  nginx publishes no host port: a proxy on the server's own edge network (a
  tunnel such as `cloudflared` reaching `nginx:8080`) is the only way in, so
  nothing answers on the server's address even though Docker's published
  ports skip ufw. The render refuses `publish: false` with `caddy` or
  `certs`, and anything other than true or false. Server folders that do not
  set it render the same files as before.

### Fixed
- A fresh install of Netdata no longer fails once Netdata publishes a newer
  release than `monitoring_netdata_version`: its plugin packages are pinned to
  the same version (`/etc/apt/preferences.d/netdata`). Before, apt picked the
  newest plugins, which require the newest `netdata`, and stopped with "held
  broken packages" (seen with 2.12.2 pinned and 2.12.3 out).

## 0.3.1 — 2026-11-02

A patch release: nothing a server folder must contain changes, and a server
folder renders the same files as with 0.3.0.

### Fixed
- The backup role creates the restic repository only when restic says there
  is none: exit code 10 (restic 0.17+), or on 0.16 a config file that is not
  there (local folder, or S3's "key does not exist"). Any other error (access
  refused, a wrong key, a missing bucket, a provider's daily cap, the network)
  stops the host setup with restic's message, instead of trying to create a
  repository that may well exist.
- MongoDB restores no longer fail their first attempt on a fresh server: the
  data goes first, users and roles last (replacing the root user ended the
  restore's own session). A failed restore reports mongorestore's own error.
- A rebuild's restore removes its work copy of the backup
  (`/var/lib/hostkit-restore`, env files included) once it has finished.
- An edge recreation that fails (anything going wrong once the new edge's
  files are installed: the install itself, its volumes, the new containers
  not starting or not getting healthy) puts the previous edge back, its
  certificates included, and stops the deploy. The copy of
  the previous edge (certificate keys included) is removed once it is back.
- The 0.3.0 rename clears the failed records of the old unit names.
- The security watch no longer reports the files a `hostkit host` or
  `hostkit deploy` run writes itself: the run records the watched files when
  it starts and learns, at its end, those that changed during the run; it
  prints that list. A change someone else makes during the run is learnt and
  listed with the run's own; a file that already differed when the run
  started (changed, added or removed before it) is still reported, also
  when the run puts it back as it was learnt, provided that run reaches its
  end (not when it fails afterwards or a second run overlaps it). A run
  that stops early delays the watch's file comparison by up to an hour.

### Added
- `hostkit-egress host-open` / `host-close`: run `hostkit host` on an
  isolated copy, the containers kept cut off. `status` names a partial
  lockdown and the "containers only" state.

### Docs
- A provider's daily caps during a restore (rebuild-server, operations).
- How long an edge recreation takes and how to see where the time goes.
- A tunnel container reported by drift, and `drift.ignore` for a container.
- The example's ACME contact must be a real address.
- The old `~/.cache/kit*` folders can be deleted after the 0.3.0 upgrade.

## 0.3.0 — 2026-11-01

One name everywhere: what hostkit puts on a server is called `hostkit` too.
Upgrading a server: [docs/upgrade-0.3.md](docs/upgrade-0.3.md) (with the way
back to 0.2.0).

### Changed
- On the server: the command `/usr/local/sbin/kit` is `/usr/local/sbin/hostkit`;
  the `kit-*` scripts, units, timers and drop-ins are `hostkit-*`;
  `/etc/kit.conf` is `/etc/hostkit.conf`; `/etc/kit-*`, `/var/lib/kit*`,
  `/var/cache/kit-*`, `/var/log/kit` and `/usr/local/lib/kit-security` are
  `hostkit` folders; the firewall chain `KIT-EGRESS` is `HOSTKIT-EGRESS`;
  container labels `kit.app`, `kit.role`, `kit.mounted-images` are
  `hostkit.*`; each stack's overlay `kit.yml` is `hostkit.yml` (`KIT_STATE`
  is `HOSTKIT_STATE`); backup tags `kit-backup`, `kit-final`, `kit-logs` are
  `hostkit-*`; Netdata alarms `kit_*` are `hostkit_*`.
- In the server folder: the settings key `kit:` is `hostkit:` (render stops
  with a message while the old key is there); `kit_*` variables are
  `hostkit_*` (`-e hostkit_stacks=…`).
- On your machine: `KIT_*` environment variables are `HOSTKIT_*`; throwaway
  droplets are tagged `hostkit-ephemeral`.
- Comments in rendered files name hostkit's own paths (`hostkit render`,
  hostkit's `defaults.yml`) instead of the layout hostkit came from.

### Added
- The rename runs by itself, first, in `hostkit host` and `hostkit deploy` on
  a server set up before 0.3.0 (`ops/rename-names.sh`): old units stopped and
  removed, folders and files moved with their contents, the new firewall
  chain built before the old one is removed, an egress lockdown carried over;
  idempotent. `--check` only reports it. The deploy then recreates every
  container once (new labels).
- `hostkit backup-retag <server-folder>` renames the backup tags in place, per
  host, with the counts before and after (`--dry-run`, `--back`).
- `ops/rename-names.sh back` for the way back to 0.2.0.
- Restores and `fetch-logs` read backups made before 0.3.0 too (either tag,
  either dumps folder); a snapshot without database dumps stops the restore.
- `hostkit deploy` refuses on a server that still has old names: `hostkit host`
  renames first and puts the host's units back. An edge from before 0.3.0 is
  recreated right after its new config is installed; paused apps are
  recreated without starting. Leftover `kit_*` variables are refused at render.

## 0.2.0 — 2026-10-31

### Added
- `edge.tls: caddy | proxy | certs` chooses what terminates TLS in front of
  nginx ([docs/edge.md](docs/edge.md#what-terminates-tls)). `caddy` stays the
  default and renders exactly as before.
  - `proxy`: another proxy in front (CDN, tunnel, load balancer). No Caddy;
    nginx publishes port 80 and refuses (403) any connection that is not
    from `edge.trusted_proxies` or localhost; the visitor's address and
    scheme come from the proxy; plain HTTP at the proxy gets a 301.
  - `certs`: nginx terminates TLS with certificate files you supply
    (`edge.certs`, under `<root_dir>/infra/certs/`). No Caddy; nginx publishes
    80 (301 to HTTPS) and 443. Each deploy stages the files, tests them with
    the new config as nginx's user, and only then swaps them in, keeping the
    previous set; a missing file or a mismatched key and certificate stops
    the deploy before anything is installed. The files are root-owned and
    read by nginx through its group; a symlink in their folder is refused.
    A daily check emails when a certificate expires within 21 days (its timer
    is removed again outside certs mode).
  - Changing the mode recreates the edge during the deploy, before any other
    stack, so the old front never runs with the new mode's config; then
    `hostkit host --tags security,backup` updates the backup list and the
    expiry check. `edge.ipv6` is refused with `proxy` and `certs` for now.
- `edge.trusted_proxies`: proxies (CIDR) trusted to say who the visitor is.
  With `caddy`, Caddy's `trusted_proxies` and nginx's real-IP ranges both
  get them, so logs and rate limits see the visitor behind a CDN.
- `hostkit validate` and the edge test cover `proxy` (the probe stands in
  as the trusted proxy; an untrusted client must get 403) and `certs`
  (self-signed stand-ins; TLS probes per site name).

### Changed
- Caddy's data volume is backed up only in `caddy` mode.
- `rebuild --create` records which server folder its Terraform state belongs
  to and refuses state from another folder, also a copy with the same name
  (and says how to re-own a folder that moved). State from before 0.2.0 that
  holds a machine is refused until adopted with the printed command.
- The new nginx config is tested before anything of a deploy is installed
  (it was tested after the other files were copied).
- Host setup (the `docker` role) creates `/var/log/nginx` and
  `/var/cache/nginx` with nginx's ownership, so a rebuild's restore no longer
  starts the edge on root-owned folders (nginx restarted until the deploy).

### Fixed
- No Ansible deprecation warning ("PluginLoader with aliases", removed in
  ansible-core 2.25) when the model is built.

## 0.1.0 — 2026-10-31

First release. hostkit is extracted from an existing infrastructure
repository and now installs as a tool; the server-side files are unchanged
otherwise (the `kit` command, `kit-*` units, `/etc/kit.conf` and the `kit:`
settings key keep their names).

### Added
- The `hostkit` command, one entry point for rendering, validating, deploying,
  host setup, bootstrap, rebuilds and the operator scripts.
- Scripts and playbooks run from any folder, with hostkit's own Ansible and
  collections, against a server folder kept anywhere in your own repository.
- A secrets file for backup access, `$HOSTKIT_SECRETS` (default
  `~/.config/hostkit/secrets.env`), instead of a `.env` in the repository.
  hostkit refuses a secrets file that git tracks.
- Fetched logs go to `${XDG_STATE_HOME:-~/.local/state}/hostkit/logs/<host>` by
  default.
- A version pin, `hostkit_version` in the server folder's settings:
  `deploy`, `host`, `bootstrap` and `rebuild` stop on a mismatch and print the
  `uvx --from … @v<pin>` command to run; `render` and `validate` warn.
  `HOSTKIT_ALLOW_VERSION_MISMATCH=1` overrides.
- Dev builds (installed from a source folder) are refused by `deploy`, `host`,
  `bootstrap` and `rebuild` unless `HOSTKIT_ALLOW_DEV=1`.
- Each deploy records hostkit's version in the server's manifest (what
  `kit drift` compares against), `+dev.<sha>[.dirty]` for a source build.
- `examples/hello-server`, a starting point for a server folder.

### Changed
- `rebuild --create` keeps its Terraform state beside the server folder, in
  `<server-folder>/.hostkit/terraform/` (git must ignore `.hostkit/`). It
  refuses while that state still holds a machine (refreshed first, so one
  deleted elsewhere is forgotten): use `--address`, or `--replace`. State
  holding another server's droplet (a copied server folder) is refused, also
  with `--replace`.
- Paths in a server folder's `edge-test.args` (`--real <compose>:<service>`)
  are relative to the server folder.
- Python 3.12 to 3.14 (ansible-core 2.21's range).
- `test-server down` waits until the droplet is gone, so a `rebuild --create`
  right after it no longer sees the deleted machine.
- `updates_schedule` defaults to the first Sunday of the month at 04:00 in the
  server's own timezone (it was a fixed timezone). Add a zone name to pin one.
- The MinIO engine has no default image: upstream stopped publishing images.
  `hostkit render` refuses `minio` enabled without
  `kit.services.engines.minio.image` ([docs/services.md](docs/services.md)).
- Documentation rewritten for the tool: command forms, server-folder paths and
  neutral examples throughout.

### Removed
- Shell, ansible-lint, unit-test and secret-scan checks from `validate`: they
  are hostkit's own CI. Scanning your repository for secrets is your own CI's
  job.
