# hostkit

Run Docker servers with Ansible: host setup, a rendered edge, deploys, backups
and checks.

hostkit installs as a tool and gives you one command, `hostkit`. It operates
Docker servers described by a **server folder** that you keep in your own
repository:

- host setup roles (Docker, firewall, SSH, time zone, monthly critical-update
  checks and quarterly update reports);
- an edge of nginx (routing, headers, rate limits, one log per app) behind
  Caddy (TLS from Let's Encrypt), another proxy, or certificate files you
  supply (`edge.tls`), rendered from settings and committed so a pull request
  shows the real change;
- app stacks declared in an `app.yml` and a plain `compose.yml`, with shared
  database, cache and object-storage engines created on demand;
- encrypted off-box backups with restic, alerts by email, and security checks;
- rebuilds: one command from a machine to a working server.

hostkit brings its own Ansible and collections. Nothing is installed on a
server beyond what the roles manage.

## Install

```bash
uv tool install git+https://github.com/Francois-MUGOROZI/hostkit@v0.4.0
# or run it once, without installing:
uvx --from git+https://github.com/Francois-MUGOROZI/hostkit@v0.4.0 hostkit --version
```

To work on hostkit itself: `uv tool install --editable <checkout>`. That counts
as a **dev build** (`0.4.0+dev.<sha>`): see [the version pin](#the-version-pin).

Prerequisites on your machine:

| Needs | For |
|---|---|
| `uv` (Python 3.12 or newer) | installing hostkit |
| Docker | `hostkit validate` (nginx, Compose) and the backup scripts |
| `ssh`, `ssh-copy-id`, `dig` | every operation on a server; DNS checks |
| Terraform and `doctl` | only `hostkit rebuild --create digitalocean` |

## Quick start

```bash
# 1. A server folder, anywhere in your own repository
cp -R "$(hostkit path)/examples/hello-server" ./my-server && chmod -R u+w ./my-server
#    (chmod: files copied from the install keep its modes, which may be read-only)
#    edit my-server/hosts.yml (address) and my-server/host_vars/my-server.yml
#    (ssh_admin_keys, hostkit.edge.acme_email, the engines), and my-server/apps/
#    acme_email must be a real address: Let's Encrypt refuses example.com

# 2. Write my-server/rendered/ from the settings and apps, and read the diff
hostkit render my-server
git diff my-server/rendered

# 3. The checks: rendered files up to date, nginx -t, compose config, edge answers
hostkit validate my-server

# 4. A machine you already have, set up as a new server (no backup to restore)
hostkit rebuild my-server --address <ip> --fresh
```

`--fresh` sets up the host and then stops, listing the env files still missing
on the server. Fill them in, then run `hostkit host my-server` and
`hostkit deploy my-server`. The full procedure, including restoring from a
backup: [docs/rebuild-server.md](docs/rebuild-server.md).

Add `.hostkit/` and `.rebuild/` to the repository's `.gitignore`: hostkit keeps
Terraform state and rebuild reports there, beside the server folder.

## The server folder

A server folder describes one server. Its shape is fixed; its name and its
place in your repository are yours (`deploy/`, `infra/`, `infra/prod/`):

```
deploy/                      any name, at any depth
  hosts.yml                  the server's address and SSH user
  host_vars/<server>.yml     its settings (`hostkit:`) and `hostkit_version`
  apps/<app>/app.yml         one folder per app: domains, routes, needs, limits
  apps/<app>/compose.yml     the app's plain Compose file
  apps/<app>/.env*.example   the names of its env files (the values stay on the server)
  rendered/                  written by `hostkit render`; commit it
  edge-responses.txt         the edge's recorded answers (`hostkit validate … edge --update`)
```

- **One app:** `deploy/apps/myapp/`; nothing else to add.
- **Several servers** (say staging and production): one folder each, e.g.
  `deploy/staging/` and `deploy/prod/`, each with its own `hostkit_version`.
  The same app on both: keep its `app.yml` and `compose.yml` in the app's
  repository and pin a commit from each server ([`source:`](docs/app-contract.md#apps-in-their-own-repository)),
  so staging can run a newer commit than production; or symlink the folder.
- **A throwaway copy** of a server, for rehearsing a risky change: a second
  folder whose `host_vars`, `apps` and `rendered` are symlinks to the
  server's, with its own `hosts.yml` (the same server name, another address,
  `backup_timer_enabled: false`) and `hostkit rebuild … --from-backup <server> --isolate`
  ([docs/rebuild-server.md](docs/rebuild-server.md)).
- **Folders on different hostkit versions:** install one with `uv tool
  install`; for a folder pinned to another, hostkit prints the `uvx` command
  that runs that version without installing it ([the version pin](#the-version-pin)).

## The version pin

A server folder names the hostkit it is operated with, in its `host_vars`:

```yaml
hostkit_version: "0.4.0"
```

| Operation | Another version runs it | A dev build runs it |
|---|---|---|
| `deploy`, `host`, `bootstrap`, `rebuild` | stops, and prints the command to run the pinned version: `uvx --from git+https://github.com/Francois-MUGOROZI/hostkit@v<pin> hostkit …` | refused |
| `render`, `validate` | warns | allowed |

- `HOSTKIT_ALLOW_VERSION_MISMATCH=1` goes ahead despite a mismatch (with a warning).
- `HOSTKIT_ALLOW_DEV=1` allows a dev build to change a server (with a warning).
- Several different `hostkit_version` values in one folder are refused.
- `hostkit --version` prints the build; each deploy records it in the server's
  manifest (`0.4.0`, or `0.4.0+dev.<sha>[.dirty]` for a source build).

## Operations

On a server, the server command is `hostkit` too (`/usr/local/sbin/hostkit`):
`hostkit status`, `hostkit drift` and the like run there, over SSH. The
commands below run on your machine.

Every operation runs from any folder. For a playbook, extra arguments pass
through to `ansible-playbook` (`--check --diff`, `-e hostkit_stacks=shop,edge`,
`--tags backup`).

| Command | What it does |
|---|---|
| `hostkit render <folder>` | Writes `<folder>/rendered/` from the settings and apps (local only) |
| `hostkit deploy <folder>` | Ships the rendered state and starts the stacks (`--check --diff` previews) |
| `hostkit host <folder>` | Host setup roles (`--tags backup`, `--tags ssh`, …) |
| `hostkit bootstrap <folder>` | Takes over a machine once (`-e ansible_host=<ip> …`) |
| `hostkit validate <folder>… [render\|nginx\|keepalive\|compose\|edge] [--update]` | The checks; `edge --update` records the edge's new answers |
| `hostkit rebuild <folder> …` | Machine to working server: `--create digitalocean` or `--address <ip>`, then `--fresh` or `--from-backup <host>` |
| `hostkit operator-check <folder>` | Is this machine ready to operate the server |
| `hostkit check-server [-i <folder>] <ip> [port]` | A diffable snapshot of how a server behaves |
| `hostkit check-backup-access <ip> [port]` | Proves the backup access you hold still opens the backup |
| `hostkit fetch-logs <host> <from day> [<to day>]` | Downloads logs from the backup, also when the server is gone |
| `hostkit test-server up\|down\|ip\|sweep\|list` | Throwaway droplets for rehearsals |
| `hostkit restore-server`, `hostkit egress-lockdown` | The scripts a rebuild uses |
| `hostkit path` | Where hostkit is installed (`defaults.yml`, the roles, the examples) |
| `hostkit ansible-version` | The Ansible hostkit runs |

Secrets for backup access live in `$HOSTKIT_SECRETS` (default
`~/.config/hostkit/secrets.env`), never in a repository; hostkit refuses a
file that git tracks. Layout: [docs/secrets.env.example](docs/secrets.env.example).

The server-side command is still `hostkit` (`hostkit status`, `hostkit drift`, `hostkit up`),
with `hostkit-*` units, `/etc/hostkit.conf` and the `hostkit:` settings key.

## Documentation

| Page | For |
|---|---|
| [docs/operations.md](docs/operations.md) | Day to day: making a change, looking at a server, logs, rolling back, and what to do about each email |
| [docs/app-contract.md](docs/app-contract.md) | Adding or changing an app: domains, routes, CSP sources, databases, memory, writable folders; pausing or removing an app |
| [docs/edge.md](docs/edge.md) | What terminates TLS (`edge.tls`), and what Caddy and nginx do to a request: headers, limits, filters, logs, CSP, HSTS, status codes |
| [docs/services.md](docs/services.md) | The shared engines, and the MinIO image you must choose |
| [docs/database-onboarding.md](docs/database-onboarding.md) | What hostkit creates for an app, per engine; backups and restore of one database |
| [docs/operators.md](docs/operators.md) | Who can operate the servers; adding or removing an operator; break-glass access |
| [docs/rebuild-server.md](docs/rebuild-server.md) | A new server, or one rebuilt from the backup, in one command |
| [docs/upgrades.md](docs/upgrades.md) | Moving a pinned version: nginx, Caddy, the engines, Docker, Netdata, Grype, Ubuntu |
| [docs/upgrade-0.3.md](docs/upgrade-0.3.md) | Upgrading a server from 0.2.0 to 0.3.0: every `kit` name on the server becomes `hostkit` (with the way back) |
| [docs/adr/](docs/adr/) | Why things are the way they are (decisions 0001 to 0005) |
| [src/hostkit/ansible/README.md](src/hostkit/ansible/README.md) | Reference: every role and setting, the deploy, the `hostkit` command, backups, alerts, security checks |
| [src/hostkit/ops/README.md](src/hostkit/ops/README.md) | Reference: every script |
| [src/hostkit/terraform/servers/digitalocean/README.md](src/hostkit/terraform/servers/digitalocean/README.md) | The DigitalOcean machine adapter |

## What an app must do

The edge takes care of TLS, security headers and rate limits. An app must:

- listen on `0.0.0.0`: a Next.js standalone image needs `HOSTNAME=0.0.0.0`, or
  about half the requests get 502;
- trust the edge's forwarded headers, so it sees the visitor's address and HTTPS;
- write only where its `app.yml` allows: its files are read-only;
- not pass hop-by-hop headers (`Connection`, `Keep-Alive`) from a backend to
  its own replies.

Why, and how per framework: [docs/edge.md](docs/edge.md) and
[docs/app-contract.md](docs/app-contract.md).

## License

Hostkit is source-available under the [Hostkit Source-Available Use License](LICENSE).
You may use and modify it for operations, including commercial operations and
paid services, but may not sell or redistribute Hostkit itself or provide it
to others for independent use. This is not an open-source license.

Hostkit is a tool, not a managed service or a security guarantee. You are
responsible for your infrastructure, configuration, security, backups, and
operational decisions. The license disclaims warranties and liability to the
maximum extent permitted by law.
