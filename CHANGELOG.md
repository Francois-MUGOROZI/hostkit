# Changelog

What changed in hostkit, newest first. Versions follow
[Semantic Versioning](https://semver.org/); a server folder pins the one it is
operated with (`hostkit_version`).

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
