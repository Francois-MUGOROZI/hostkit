# Scripts (`platform/ops/`)

What each script is for, where it runs and how to call it. The procedures
that use them are in [`docs/operations.md`](../../docs/operations.md),
[`docs/rebuild-server.md`](../../docs/rebuild-server.md) and
[`docs/operators.md`](../../docs/operators.md); the host roles and the deploy
in [`platform/ansible/README.md`](../ansible/README.md).

| Script | Runs on | Installed as | Put there by |
|---|---|---|---|
| `kit.py` | server | `/usr/local/sbin/kit` | `deploy.yml` (`roles/kit`); also copied by `rebuild.sh --from-backup` before the restore |
| `backup.sh` | server | `/usr/local/sbin/kit-backup` | `host.yml` (`roles/backup`) |
| `logs.sh` | server | `/usr/local/sbin/kit-logs` | `host.yml` (`roles/backup`) |
| `security.py` | server | `/usr/local/sbin/kit-security` | `host.yml` (`roles/security`) |
| `restore-server.sh` | server | `/usr/local/sbin/kit-restore` | copied by `rebuild.sh --from-backup`; no role installs it |
| `egress-lockdown.sh` | server | `/usr/local/sbin/kit-egress` | copied by `rebuild.sh --from-backup`; no role installs it |
| `rebuild.sh` | operator's machine | — | — |
| `test-server.sh` | operator's machine | — | — |
| `check-server.sh` | operator's machine | — | — |
| `fetch-logs.sh` | operator's machine | — | — |
| `operator-check.sh` | operator's machine | — | — |
| `check-backup-access.sh` | operator's machine; the comparison runs on the server over SSH | — | — |
| `backup-access.sh` | operator's machine, sourced by the scripts above | — | — |

The operator's scripts find the repository from their own path, so they run
from anywhere. Those that need a server's backup access read it from the
repository's gitignored `.env` (layout in `.env.example`). `kit.py` and
`security.py` have tests in `platform/ansible/tests/` (pytest, run by
`platform/ci/validate.sh`).

## On the server

### `kit.py` → `kit`

The server side of the kit: status, starting stacks, provisioning, drift,
app states, image builds and rollback. Every subcommand:
[`platform/ansible/README.md`](../ansible/README.md#the-kit-command-on-the-server).
Settings in `/etc/kit.conf`: `ROOT_DIR` (default `/root`) and
`IMAGES_KEEP_PREVIOUS` (default 1). Python 3 standard library only.

### `backup.sh` → `kit-backup`

```bash
kit-backup                          # dumps, upload, retention; weekly the repository check (the nightly timer)
kit-backup --dump-only              # dumps into /var/lib/kit-backup/staging only, no upload
kit-backup --final <app> <path>…    # every dump plus these paths, tagged kit-final and app:<app>
```

- Dumps: each MSSQL database and the logins, MongoDB whole (users
  included), each PostgreSQL database and the roles, Redis. Engines are found
  by their Compose service label; credentials are read inside each container,
  so none is on a command line.
- Config: `/etc/kit-backup/backup.conf`, from `roles/backup`
  (`KIT_BACKUP_CONF` overrides the path). The storage:
  `<root>/infra/backup.env`.
- One run at a time (`/run/kit-backup.lock`). A success writes
  `/var/lib/kit-backup/last-success`, which Netdata's age alert reads.
- `kit lifecycle` runs `--final` before it deletes an app's data, and
  refuses to delete without it.

Settings, schedule, retention and final backups:
[Backups](../ansible/README.md#backups-rolesbackup).

### `logs.sh` → `kit-logs`

```bash
kit-logs              # the journal's new hours as text, then upload (tag kit-logs) and retention
kit-logs --export     # write the text files only, no upload
```

- Writes `/var/log/kit/journal/<UTC day>/<UTC hour>.log.gz`, one line per
  entry: `<time UTC> <container or service>: <message>`. The first run
  writes the last 90 days, one `day.log.gz` per day.
- Uploads that folder (security reports included) and `/var/log/nginx`.
- Same config as `kit-backup`. Waits up to 30 min for the nightly backup's
  lock. A success writes `/var/lib/kit-backup/logs-success`.

Reading them, also when the server is gone: `fetch-logs.sh` below.

### `security.py` → `kit-security`

```bash
kit-security watch|files|images|digest|apps [--show]   # --show: print the report; send and remember nothing
```

- Config: `/etc/kit-security/security.conf`, from `roles/security`
  (`KIT_SECURITY_CONF` overrides the path).
- Reports: `/var/log/kit/security/<UTC day>/<check>-<HHMM>.txt`; findings
  are the lines starting `! `. State: `/var/lib/kit-security`.

What each check looks for, and when it runs:
[Security checks](../ansible/README.md#security-checks-rolessecurity).

### `restore-server.sh` → `kit-restore`

Rebuilds a server's content from the backup, in two stages, so a rehearsal
copy can be cut off from the internet in between.

```bash
kit-restore fetch --host <backup host> [--snapshot <id>]   # needs internet
kit-restore start
```

- `fetch` restores the snapshot into `/var/lib/kit-restore` and copies its
  `<root>` folders into place, loads saved images, logs in to the registries
  and pulls every stack's images (`kit pull`).
- `latest` is the newest `kit-backup` snapshot only: a `kit-final` or
  `kit-logs` snapshot may be newer.
- `start`: networks, volumes (filled from the backup), the shared services,
  then every engine's data replaced by the snapshot's dumps, then the apps
  and the edge. It is for a new machine, never a running server.
- Needs Docker, restic, `kit`, `<root>/infra/backup.env` and its password
  file. `KIT_ROOT_DIR` sets `<root>` (default `/root`).

`rebuild.sh` copies it and runs both stages:
[`docs/rebuild-server.md`](../../docs/rebuild-server.md).

### `egress-lockdown.sh` → `kit-egress`

Cuts the host and its containers off from the internet. Replies to incoming
connections still go out, so SSH and the sites keep answering. For
rehearsal copies: they hold real data and real credentials, and must not
send mail or reach real services.

```bash
kit-egress on [iface]        # until the next reboot
kit-egress off [iface]       # the same iface as for on
kit-egress status
kit-egress persist [iface]   # also at every boot, before Docker starts
kit-egress unpersist         # no longer at boot
```

- `iface` defaults to `eth0`, DigitalOcean's. Elsewhere check it with
  `ip route show default`.
- `persist` copies the script to `/usr/local/sbin/kit-egress-lockdown` and
  enables `kit-egress-lockdown.service`.
- `rebuild.sh --isolate` runs `on` and `persist`. To lift it:
  `kit-egress unpersist && kit-egress off`.

## On the operator's machine

### `rebuild.sh`

One command from a machine to a working server: one restored from a backup,
or a new one. The procedure, what it needs and what to do afterwards:
[`docs/rebuild-server.md`](../../docs/rebuild-server.md).

```bash
platform/ops/rebuild.sh -i inventories/<server> MACHINE MODE [options]
platform/ops/rebuild.sh --help
```

| Flag | What it does |
|---|---|
| `--create digitalocean` | Creates the machine with `terraform/servers/digitalocean` (one Terraform workspace per name) |
| `--name <n>`, `--size <slug>`, `--region <r>`, `--tag <t>` | With `--create`. Defaults: the inventory folder's name, `s-4vcpu-8gb`, `fra1`, no tag. `--tag` may repeat; `--tag kit-ephemeral` lets `test-server.sh` see and sweep the machine |
| `--address <ip> [--user <u>] [--port <p>]` | A machine you already have; defaults `root`, 22 |
| `--from-backup <backup host>` | Restores that host's newest nightly backup |
| `--fresh` | No backup. While env files are missing on the server, stops before the deploy (exit 3) and lists them |
| `--secrets-from <user@host:port>` | Copies the backup's access from another server instead of `.env` or typing |
| `--password-file <f>` | The first login's password, for a machine that accepts only a password (else typed) |
| `--isolate` | Cuts the server off the internet between `kit-restore fetch` and `start` (`kit-egress`) |

| Variable | What it does |
|---|---|
| `KIT_DO_CONTEXT` | Required with `--create`: the doctl context, i.e. the account billed |
| `DIGITALOCEAN_TOKEN` | The API token; unset, it is read from that doctl context's config (needs PyYAML) |
| `KIT_REBUILD_OUT` | Where the step logs and reports go; default `<inventory>/.rebuild` |

Needs Ansible, ssh, ssh-copy-id and dig; Terraform and doctl with
`--create`. The rehearsal inventory (a copy of a server folder, see below)
takes its address from `KIT_REHEARSAL_IP`; unset, it fails instead of
reaching prod.

### `test-server.sh`

Throwaway DigitalOcean droplets for trying changes before they reach a real
server. Every droplet is tagged `kit-ephemeral`; the script never touches one
without the tag. Billed per second.

```bash
platform/ops/test-server.sh up <name> [size] [region]   # prints the IP once SSH answers
platform/ops/test-server.sh ip <name>
platform/ops/test-server.sh down <name>                 # destroys it and forgets its host key
platform/ops/test-server.sh sweep [max-hours]           # destroys tagged droplets older than this (default 6)
platform/ops/test-server.sh list
```

- `size` defaults to the smallest plan, `s-1vcpu-1gb`; a copy of prod needs
  about 8 GB (`s-4vcpu-8gb`). `region` defaults to `fra1`.
- `KIT_DO_CONTEXT` (required): the doctl context to bill. doctl's current
  context may belong to another team, whose droplets your account cannot
  see.
- `KIT_DO_SSH_KEY`: the DigitalOcean SSH key (ID or fingerprint); unset, the
  one matching a local `~/.ssh/*.pub`. `KIT_DO_IMAGE`: default
  `ubuntu-24-04-x64`.
- For trying roles on a bare droplet: `inventories/sandbox`, whose address
  comes from `KIT_SANDBOX_IP`, with `host.yml --tags <role>`.

### `check-server.sh`

A snapshot of how a server behaves, written to be diffed: before and after a
change, or prod against a rehearsal copy.

```bash
platform/ops/check-server.sh <ip> [ssh-port] > before.txt
# … the change …
platform/ops/check-server.sh <ip> [ssh-port] > after.txt; diff before.txt after.txt
```

| Section | What it holds |
|---|---|
| `## sites` | Every hostname over HTTPS and HTTP, forced to `<ip>` (DNS is not used): status, HSTS, X-Frame-Options, nosniff, CSP and Permissions-Policy as short hashes |
| `## ports open from outside` | Each port in `KIT_CHECK_PORTS` (default: the list at the top of the script), open or closed |
| `## containers` | Each container's state, health and restart count (over SSH as root) |
| `## host` | sshd's authentication settings, `daemon.json`, the rule blocking the 2026 command-and-control address (over SSH as root) |

`KIT_CHECK_HOSTS`: the hostnames to request, space-separated. By default,
every `server_name` in the rendered nginx configuration of
`KIT_CHECK_INVENTORY`, or of every inventory.

### `fetch-logs.sh`

```bash
platform/ops/fetch-logs.sh <backup host> <from YYYY-MM-DD> [<to YYYY-MM-DD>] [--out <dir>]
```

- Downloads a range of days (UTC) of a server's logs from its `kit-logs`
  snapshots, also when the server is gone. Read-only: the repository is not
  locked.
- Needs Docker (restic runs in its official image) and the server's backup
  access in `.env`.
- Writes into `--out`, default `_workspace/logs/<backup host>`
  (gitignored): `journal/<day>/`, `security/<day>/`, `nginx/`. The logs hold
  visitors' addresses: delete them once the analysis is done.

Reading them: [`docs/operations.md`](../../docs/operations.md#logs).

### `operator-check.sh`

```bash
platform/ops/operator-check.sh -i inventories/<server>
```

Is this machine ready to operate that server? The tools (git, ssh, python3,
docker, ansible-core 2.16 or newer, the community.general collection), the
server's backup access in `.env` (names only), SSH as root with a key, and
Ansible reaching it. Read-only; ends with `Ready.` or what is missing. See
[`docs/operators.md`](../../docs/operators.md).

### `check-backup-access.sh`

```bash
platform/ops/check-backup-access.sh <ip> [ssh-port]                                      # type the five values
platform/ops/check-backup-access.sh <ip> [ssh-port] --env <backup host> [--ask-password]  # from .env
```

Proves the backup's access you hold (password manager, or `.env`) still
opens the backup. The server compares each value with its own copy
(`same` or `DIFFERS`), then lists the newest nightly snapshot using your
values alone. Nothing is written or printed, and the repository is only
read. `--ask-password` takes the rest from `.env` but asks for the restic
password. Without a terminal, the five values are read from stdin, one per
line.

### `backup-access.sh`

Sourced, not run. `backup_access_from_env <file> <backup host>` reads a
server's backup access from the repository's `.env` and returns 1 unless all
five values are there. The names are the backup host in capitals, `-` and
`.` as `_`, then `_BACKUP_REPOSITORY`, `_BACKUP_REGION`, `_BACKUP_KEY_ID`,
`_BACKUP_KEY` and `_BACKUP_RESTIC_PASSWORD`. Prints nothing. Used by
`rebuild.sh`, `check-backup-access.sh`, `fetch-logs.sh` and
`operator-check.sh`.

## Server commands that live in the roles

Not in this folder; each role installs its own, described in
[`platform/ansible/README.md`](../ansible/README.md).

| Command | Role | Usage |
|---|---|---|
| `kit-firewall` | `firewall` | `kit-firewall` applies the rules; `kit-firewall report [since]` |
| `kit-alert` | `monitoring` | `kit-alert <subject> < body`, `kit-alert --unit <unit>`, `kit-alert --test` |
| `kit-restarts` | `monitoring` | `kit-restarts [--show]` |
| `kit-egress-alerts` | `monitoring` | `kit-egress-alerts [--show]` |
| `kit-registry-login` | `docker` | `kit-registry-login [--dir <dir>] [--adopt] [<host>…]` |
| `kit-update` | `updates` | `kit-update window\|now\|after-boot` |
