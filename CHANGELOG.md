# Changelog

What changed in hostkit, newest first. Versions follow
[Semantic Versioning](https://semver.org/); a server folder pins the one it is
operated with (`hostkit_version`).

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
