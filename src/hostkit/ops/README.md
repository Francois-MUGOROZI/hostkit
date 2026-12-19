# Scripts (`ops/`)

What each script is for, where it runs and how to call it. The ones that run
on your machine are operations of the `hostkit` command (`hostkit --help`);
the others are installed on the server. The procedures that use them are in
[`docs/operations.md`](../../../docs/operations.md),
[`docs/rebuild-server.md`](../../../docs/rebuild-server.md) and
[`docs/operators.md`](../../../docs/operators.md); the host roles and the deploy
in [the Ansible reference](../ansible/README.md).

| Script | Runs on | Installed as | Put there by |
|---|---|---|---|
| `hostkit.py` | server | `/usr/local/sbin/hostkit` | `hostkit deploy` (`roles/hostkit`); also copied by `hostkit rebuild --from-backup` before the restore |
| `backup.sh` | server | `/usr/local/sbin/hostkit-backup` | `hostkit host` (`roles/backup`) |
| `logs.sh` | server | `/usr/local/sbin/hostkit-logs` | `hostkit host` (`roles/backup`) |
| `security.py` | server | `/usr/local/sbin/hostkit-security` | `hostkit host` (`roles/security`) |
| `restore-server.sh` | server | `/usr/local/sbin/hostkit-restore` | copied by `hostkit rebuild --from-backup`; no role installs it |
| `egress-lockdown.sh` | server | `/usr/local/sbin/hostkit-egress` | copied by `hostkit rebuild --from-backup`; no role installs it (also `hostkit egress-lockdown`) |
| `rebuild.sh` | operator's machine | — | `hostkit rebuild` |
| `test-server.sh` | operator's machine | — | `hostkit test-server` |
| `check-server.sh` | operator's machine | — | `hostkit check-server` |
| `fetch-logs.sh` | operator's machine | — | `hostkit fetch-logs` |
| `operator-check.sh` | operator's machine | — | `hostkit operator-check` |
| `check-backup-access.sh` | operator's machine; the comparison runs on the server over SSH | — | `hostkit check-backup-access` |
| `backup-access.sh` | operator's machine, sourced by the scripts above | — | — |

`hostkit` runs the operator's scripts from any folder, with its own Ansible
and Python. Those that need a server's backup access read it from the
secrets file, `$HOSTKIT_SECRETS` (default `~/.config/hostkit/secrets.env`;
layout in [`docs/secrets.env.example`](../../../docs/secrets.env.example)).
hostkit refuses to run them while git tracks that file. `hostkit.py` and
`security.py` have tests in hostkit's `tests/` (pytest).

## On the server

### `hostkit.py` → `hostkit`

The server side of hostkit: status, starting stacks, provisioning, drift,
app states, image builds and rollback. Every subcommand:
[the Ansible reference](../ansible/README.md#the-hostkit-command-on-the-server).
Settings in `/etc/hostkit.conf`: `ROOT_DIR` (default `/root`) and
`IMAGES_KEEP_PREVIOUS` (default 1). Python 3 standard library only.

### `backup.sh` → `hostkit-backup`

```bash
hostkit-backup                          # dumps, upload, retention; weekly the repository check (the nightly timer)
hostkit-backup --dump-only              # dumps into /var/lib/hostkit-backup/staging only, no upload
hostkit-backup --final <app> <path>…    # every dump plus these paths, tagged hostkit-final and app:<app>
```

- Dumps: each MSSQL database and the logins, MongoDB whole (users
  included), each PostgreSQL database and the roles, Redis. Engines are found
  by their Compose service label; credentials are read inside each container,
  so none is on a command line.
- Config: `/etc/hostkit-backup/backup.conf`, from `roles/backup`
  (`HOSTKIT_BACKUP_CONF` overrides the path). The storage:
  `<root>/infra/backup.env`.
- One run at a time (`/run/hostkit-backup.lock`). A success writes
  `/var/lib/hostkit-backup/last-success`, which Netdata's age alert reads.
- `hostkit lifecycle` runs `--final` before it deletes an app's data, and
  refuses to delete without it.

Settings, schedule, retention and final backups:
[Backups](../ansible/README.md#backups-rolesbackup).

### `logs.sh` → `hostkit-logs`

```bash
hostkit-logs              # the journal's new hours as text, then upload (tag hostkit-logs) and retention
hostkit-logs --export     # write the text files only, no upload
```

- Writes `/var/log/hostkit/journal/<UTC day>/<UTC hour>.log.gz`, one line per
  entry: `<time UTC> <container or service>: <message>`. The first run
  writes the last 90 days, one `day.log.gz` per day.
- Uploads that folder (security reports included) and `/var/log/nginx`.
- Same config as `hostkit-backup`. Waits up to 30 min for the nightly backup's
  lock. A success writes `/var/lib/hostkit-backup/logs-success`.

Reading them, also when the server is gone: `hostkit fetch-logs` below.

### `security.py` → `hostkit-security`

```bash
hostkit-security watch|files|images|digest|apps [--show]   # --show: print the report; send and remember nothing
```

- Config: `/etc/hostkit-security/security.conf`, from `roles/security`
  (`HOSTKIT_SECURITY_CONF` overrides the path).
- Reports: `/var/log/hostkit/security/<UTC day>/<check>-<HHMM>.txt`; findings
  are the lines starting `! `. State: `/var/lib/hostkit-security`.

What each check looks for, and when it runs:
[Security checks](../ansible/README.md#security-checks-rolessecurity).

### `restore-server.sh` → `hostkit-restore`

Rebuilds a server's content from the backup, in two stages, so a rehearsal
copy can be cut off from the internet in between.

```bash
hostkit-restore fetch --host <backup host> [--snapshot <id>]   # needs internet
hostkit-restore start
```

- `fetch` restores the snapshot into `/var/lib/hostkit-restore` and copies its
  `<root>` folders into place, loads saved images, logs in to the registries
  and pulls every stack's images (`hostkit pull`).
- `latest` is the newest `hostkit-backup` snapshot only: a `hostkit-final` or
  `hostkit-logs` snapshot may be newer.
- `start`: networks, volumes (filled from the backup), the shared services,
  then every engine's data replaced by the snapshot's dumps, then the apps
  and the edge. It is for a new machine, never a running server.
- Needs Docker, restic, `hostkit`, `<root>/infra/backup.env` and its password
  file. `HOSTKIT_ROOT_DIR` sets `<root>` (default `/root`).

`hostkit rebuild` copies it and runs both stages:
[`docs/rebuild-server.md`](../../../docs/rebuild-server.md).

### `egress-lockdown.sh` → `hostkit-egress`

Cuts the host and its containers off from the internet. Replies to incoming
connections still go out, so SSH and the sites keep answering. For
rehearsal copies: they hold real data and real credentials, and must not
send mail or reach real services.

```bash
hostkit-egress on [iface]        # until the next reboot (iface: default eth0)
hostkit-egress off               # every lockdown rule, whatever its iface
hostkit-egress status            # on | off | partial (n of 4 rules: run on again)
hostkit-egress persist [iface]   # also at every boot, before Docker starts
hostkit-egress unpersist         # no longer at boot
hostkit-egress host-open         # the host may reach out (to run hostkit host); containers stay cut off
hostkit-egress host-close        # the host cut off again (refused when no lockdown is in place)
```

"On" means all four rules (two for the containers, two for the host). A run
cut short can leave some of them: `status` then says `partial`, and `on`
replaces them with the full set. The rules are found by their comment,
`hostkit-egress-lockdown`, as a whole word.

- `iface` defaults to `eth0`; on a machine with another interface name, check
  it with `ip route show default`.
- `persist` copies the script to `/usr/local/sbin/hostkit-egress-lockdown` and
  enables `hostkit-egress-lockdown.service`.
- `hostkit rebuild --isolate` runs `on` and `persist`. To lift it:
  `hostkit-egress unpersist && hostkit-egress off`.

## On the operator's machine

### `hostkit rebuild`

One command from a machine to a working server: one restored from a backup,
or a new one. The procedure, what it needs and what to do afterwards:
[`docs/rebuild-server.md`](../../../docs/rebuild-server.md).

```bash
hostkit rebuild <server-folder> MACHINE MODE [options]
hostkit rebuild <server-folder> --help
```

| Flag | What it does |
|---|---|
| `--create digitalocean` | Creates the machine with `terraform/servers/digitalocean` (its Terraform state is kept in `<server-folder>/.hostkit/terraform/`, which git must ignore) |
| `--name <n>`, `--size <slug>`, `--region <r>`, `--tag <t>` | With `--create`. Defaults: the server folder's name, `s-4vcpu-8gb`, `fra1`, no tag. `--tag` may repeat; `--tag hostkit-ephemeral` lets `hostkit test-server` see and sweep the machine |
| `--address <ip> [--user <u>] [--port <p>]` | A machine you already have; defaults `root`, 22 |
| `--from-backup <backup host>` | Restores that host's newest nightly backup |
| `--fresh` | No backup. While env files are missing on the server, stops before the deploy (exit 3) and lists them |
| `--secrets-from <user@host:port>` | Copies the backup's access from another server instead of the secrets file or typing |
| `--password-file <f>` | The first login's password, for a machine that accepts only a password (else typed) |
| `--isolate` | Cuts the server off the internet between `hostkit-restore fetch` and `start` (`hostkit-egress`) |

| Variable | What it does |
|---|---|
| `HOSTKIT_DO_CONTEXT` | Required with `--create`: the doctl context, i.e. the account billed |
| `DIGITALOCEAN_TOKEN` | The API token; unset, it is read from that doctl context's config (needs PyYAML) |
| `HOSTKIT_REBUILD_OUT` | Where the step logs and reports go; default `<server-folder>/.rebuild` |

Needs ssh, ssh-copy-id and dig (hostkit brings Ansible); Terraform and doctl
with `--create`. `--create` stops while the Terraform state in
`<server-folder>/.hostkit/terraform/` still holds a machine (refreshed first,
so one deleted elsewhere is forgotten): use `--address <ip>`, or `--replace`
to destroy and recreate it. It also stops when git would track `.hostkit/`.
A rehearsal copy is another server folder (a copy of the real one) whose
`hosts.yml` reads the machine's address from an environment variable; unset,
it fails instead of reaching the real server.

### `hostkit test-server`

Throwaway DigitalOcean droplets for trying changes before they reach a real
server. Every droplet is tagged `hostkit-ephemeral`; the script never touches one
without the tag. Billed per second.

```bash
hostkit test-server up <name> [size] [region]   # prints the IP once SSH answers
hostkit test-server ip <name>
hostkit test-server down <name>                 # destroys it and forgets its host key
hostkit test-server sweep [max-hours]           # destroys tagged droplets older than this (default 6)
hostkit test-server list
```

- `size` defaults to the smallest plan, `s-1vcpu-1gb`; a copy of a full server needs
  about 8 GB (`s-4vcpu-8gb`). `region` defaults to `fra1`.
- `HOSTKIT_DO_CONTEXT` (required): the doctl context to bill. doctl's current
  context may belong to another team, whose droplets your account cannot
  see.
- `HOSTKIT_DO_SSH_KEY`: the DigitalOcean SSH key (ID or fingerprint); unset, the
  one matching a local `~/.ssh/*.pub`. `HOSTKIT_DO_IMAGE`: default
  `ubuntu-24-04-x64`.
- For trying roles on a bare droplet: a server folder whose `hosts.yml` takes
  the droplet's address, with `hostkit host <server-folder> --tags <role>`.

### `hostkit check-server`

A snapshot of how a server behaves, written to be diffed: before and after a
change, or a server against a rehearsal copy.

```bash
hostkit check-server -i <server-folder> <ip> [ssh-port] > before.txt
# … the change …
hostkit check-server -i <server-folder> <ip> [ssh-port] > after.txt; diff before.txt after.txt
```

| Section | What it holds |
|---|---|
| `## sites` | Every hostname over HTTPS and HTTP, forced to `<ip>` (DNS is not used): status, HSTS, X-Frame-Options, nosniff, CSP and Permissions-Policy as short hashes |
| `## ports open from outside` | Each port in `HOSTKIT_CHECK_PORTS` (default: the list at the top of the script), open or closed |
| `## containers` | Each container's state, health and restart count (over SSH as root) |
| `## host` | sshd's authentication settings, `daemon.json`, the rule blocking a known command-and-control address (over SSH as root) |

`HOSTKIT_CHECK_HOSTS`: the hostnames to request, space-separated. By default,
every `server_name` in the rendered nginx configuration of the server folder
given with `-i` (or `HOSTKIT_CHECK_INVENTORY`). One of the two is required.

### `hostkit fetch-logs`

```bash
hostkit fetch-logs <backup host> <from YYYY-MM-DD> [<to YYYY-MM-DD>] [--out <dir>]
```

- Downloads a range of days (UTC) of a server's logs from its `hostkit-logs`
  snapshots, also when the server is gone. Read-only: the repository is not
  locked.
- Needs Docker (restic runs in its official image) and the server's backup
  access in the secrets file.
- Writes into `--out`, default
  `${XDG_STATE_HOME:-~/.local/state}/hostkit/logs/<backup host>`: `journal/<day>/`, `security/<day>/`, `nginx/`. The logs hold
  visitors' addresses: delete them once the analysis is done.

Reading them: [`docs/operations.md`](../../../docs/operations.md#logs).

### `hostkit operator-check`

```bash
hostkit operator-check <server-folder>
```

Is this machine ready to operate that server? The tools (git, ssh, python3,
docker, ansible-core 2.16 or newer, the community.general collection), the
server's backup access in the secrets file (names only), SSH as root with a key, and
Ansible reaching it. Read-only; ends with `Ready.` or what is missing. See
[`docs/operators.md`](../../../docs/operators.md).

### `hostkit check-backup-access`

```bash
hostkit check-backup-access <ip> [ssh-port]                                      # type the five values
hostkit check-backup-access <ip> [ssh-port] --env <backup host> [--ask-password]  # from the secrets file
```

Proves the backup's access you hold (password manager, or the secrets file) still
opens the backup. The server compares each value with its own copy
(`same` or `DIFFERS`), then lists the newest nightly snapshot using your
values alone. Nothing is written or printed, and the repository is only
read. `--ask-password` takes the rest from the secrets file but asks for the restic
password. Without a terminal, the five values are read from stdin, one per
line.

### `backup-access.sh`

Sourced, not run. `backup_access_from_env <file> <backup host>` reads a
server's backup access from the secrets file and returns 1 unless all
five values are there. The names are the backup host in capitals, `-` and
`.` as `_`, then `_BACKUP_REPOSITORY`, `_BACKUP_REGION`, `_BACKUP_KEY_ID`,
`_BACKUP_KEY` and `_BACKUP_RESTIC_PASSWORD`. Prints nothing. Used by
`hostkit rebuild`, `check-backup-access`, `fetch-logs` and
`operator-check`.

## Server commands that live in the roles

Not in this folder; each role installs its own, described in
[the Ansible reference](../ansible/README.md).

| Command | Role | Usage |
|---|---|---|
| `hostkit-firewall` | `firewall` | `hostkit-firewall` applies the rules; `hostkit-firewall report [since]` |
| `hostkit-alert` | `monitoring` | `hostkit-alert <subject> < body`, `hostkit-alert --unit <unit>`, `hostkit-alert --test` |
| `hostkit-restarts` | `monitoring` | `hostkit-restarts [--show]` |
| `hostkit-egress-alerts` | `monitoring` | `hostkit-egress-alerts [--show]` |
| `hostkit-registry-login` | `docker` | `hostkit-registry-login [--dir <dir>] [--adopt] [<host>…]` |
| `hostkit-update` | `updates` | `hostkit-update now [--reboot]\|critical\|report\|window` |
