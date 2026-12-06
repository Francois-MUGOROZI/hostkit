# Ansible — host setup

Run on your own machine with the `hostkit` command, which brings its own
Ansible and collections. `<server-folder>` is the folder describing one
server, kept in your own repository. Nothing is installed on the servers
beyond what the roles manage; Ansible connects over SSH.

```bash
# Preview exactly what would change on a server — changes nothing
hostkit host <server-folder> --check --diff

# Apply
hostkit host <server-folder>

# One role only: each role is a tag
hostkit host <server-folder> --tags firewall
```

Before pushing, run the checks your CI should run on every pull request:
`hostkit validate <server-folder>` (needs Docker).

Each server has its own folder holding only its values; everything else comes
from each role's `defaults/main.yml`. To set up a new server, copy
`examples/hello-server` (`cp -R "$(hostkit path)/examples/hello-server" <folder>
&& chmod -R u+w <folder>`: the copy keeps the install's modes) and edit it. A machine is taken over once with
`hostkit bootstrap`, or the whole way by `hostkit rebuild` (see
[`docs/rebuild-server.md`](../../../docs/rebuild-server.md)). The scripts are described in
[`ops/README.md`](../ops/README.md).

| Role | What it sets up |
|---|---|
| `base` | Time zone (`base_timezone`, default `Etc/UTC`; the timers run in it), the tools hostkit's scripts use, a swap file when `base_swap_gb` is above 0 (default 0 = none; swappiness 10; apps get none), the journal's size and age (`base_journal_*`, 4 GB, 90 days) |
| `docker` | Docker at pinned versions (held; moving them: [`docs/upgrades.md`](../../../docs/upgrades.md)), `daemon.json` (`docker_daemon_config`; a change restarts every container), registry logins (below) |
| `firewall` | ufw (80, 443, SSH), fail2ban, blocked addresses, egress control for containers (`firewall_egress_mode`: off by default) — below |
| `ssh` | Root by key only for `ssh_admin_keys`, password login off; `ssh_revoked_keys` removed (an operator who left, a lost laptop: [`docs/operators.md`](../../../docs/operators.md)); `sshd -t` checks the change before SSH reloads |
| `backup` | Nightly encrypted off-box backup, hourly copy of the logs (below) |
| `monitoring` | Netdata alerts by email (below); emails when Docker restarts a container on its own, and when a container tries an outbound connection the egress allowlist refuses |
| `security` | Security checks by email: suspicious activity hourly, system files and the apps' errors daily, image flaws and a digest of attacks weekly (below) |
| `updates` | Update checks by email (monthly: critical fixes pending; quarterly: everything pending); installs only through `hostkit-update now [--reboot]` (below) |

## What runs when

Times are server time (`base_timezone`) unless the schedule names a zone.
`+≤ n min` is a random delay added to each run.

| When | Unit | What | Settings |
|---|---|---|---|
| every 5 min, from 5 min after boot | `hostkit-restarts.timer` | containers Docker restarted on their own | `monitoring_restart_alerts`, `monitoring_restart_check_every` |
| every 5 min, from 5 min after boot, when egress control is on | `hostkit-egress-alerts.timer` | outbound connections the allowlist refuses | `monitoring_egress_alerts`, `monitoring_egress_check_every` |
| hourly at :00 +≤ 5 min | `hostkit-security-watch.timer` | the security watch | `security_schedule`; `security_checks` (all five) |
| hourly at :05 +≤ 5 min | `hostkit-logs.timer` | the logs' copy off the server | `backup_logs_schedule`, `backup_logs` |
| daily 03:30 +≤ 15 min | `hostkit-backup.timer` | the nightly backup; on Sundays also the repository check, which on the first Sunday of a month reads 1/12 of the data | `backup_schedule`, `backup_check_weekday`, `backup_check_read_parts`; `backup_timer_enabled` (both backup timers) |
| daily 05:15 +≤ 5 min | `hostkit-security-files.timer` | package files changed on disk | `security_schedule` |
| daily 07:15 +≤ 10 min | `hostkit-drift.timer` | the drift check | `hostkit_drift_schedule`, `hostkit_drift_timer_enabled` |
| daily 07:30 +≤ 5 min | `hostkit-security-apps.timer` | the apps' errors and slowness | `security_schedule` |
| daily | `logrotate.timer` (Ubuntu's) | nginx's logs rotated | the app's `log_retention_days` |
| Sunday 04:30 +≤ 5 min | `hostkit-security-images.timer` | image flaws | `security_schedule` |
| Monday 07:00 +≤ 5 min | `hostkit-security-digest.timer` | the weekly digest | `security_schedule` |
| first Sunday of the month, 04:00 (the server's own timezone) +≤ 10 min | `hostkit-update-critical.timer` | the critical check (installs nothing) | `updates_critical_schedule`, `updates_critical_priorities`, `updates_enabled` |
| first Sunday of Jan, Apr, Jul, Oct, 05:00 +≤ 10 min | `hostkit-update-report.timer` | every pending update by email (installs nothing) | `updates_report_schedule`, `updates_enabled` |
| `updates_mode: install` only: first Sunday of the month, 04:00 | `hostkit-update.timer` | security updates installed | `updates_schedule`, `updates_reboot` |
| at every boot, after Docker | `hostkit-boot.service` | every stack back to its app.yml state, then one email: all healthy, or what is not | `hostkit_boot_recovery` |
| at boot, and whenever Docker restarts | `hostkit-firewall.service` | blocked addresses and egress rules | — |

A run missed while the server was off happens at the next boot
(`Persistent=true`), except `hostkit-update` (install mode): a missed window waits for the next
month. On the server, `systemctl list-timers 'hostkit-*'` shows each timer's last
and next run.

## Apps and the edge (`roles/hostkit`)

The edge (Caddy for TLS, nginx for routing), the shared engines and every app
are rendered from settings, then deployed:

| Source (edit these) | What it sets |
|---|---|
| hostkit's `defaults.yml` (`hostkit path` shows where) | Every platform default: security headers, request filters, rate tiers, log format and retention, engines (images pinned by digest), container hardening |
| `<server-folder>/host_vars/<host>.yml`, `hostkit:` | This server's changes to those defaults (names, enabled engines, ACME email, subnets) |
| `<server-folder>/apps/<app>/` | Each app: `app.yml` + `compose.yml` — see [`docs/app-contract.md`](../../../docs/app-contract.md) |

Any key of `defaults.yml` can be changed under `hostkit:`. A few that
only a server sets:

| `hostkit:` key | What it does |
|---|---|
| `edge.acme_ca` | The ACME directory Caddy gets certificates from (default Let's Encrypt's); e.g. a staging directory on a test server |
| `edge.ipv6` | Also publish 80 and 443 on IPv6. Turn on Docker's own IPv6 networking first, or every IPv6 visitor's address is hidden behind the bridge gateway |
| `services.engines.<engine>.memory`, `.memory_min`, `.priority` | The engine's memory ceiling, the memory the kernel keeps for it under pressure, its OOM and CPU priority (over `services.priority`) |
| `relax: {<app>: [<guardrail>, …]}` | Lifts one guardrail for one app; render warns about it |
| `drift.ignore` | What the drift check does not report (below) |

What the edge does to a request (headers, rate tiers, filters, log format,
status codes): [`docs/edge.md`](../../../docs/edge.md).

```bash
# Render (local; writes <server-folder>/rendered/, commit it with the change)
hostkit render <server-folder>

# Preview: the files that would change and what app states would do
# (hostkit install --dry-run); changes nothing but hostkit's staging folder
hostkit deploy <server-folder> --check --diff

# Deploy: refuses when rendered/ is not what the settings produce
hostkit deploy <server-folder>
```

| Option | What it does |
|---|---|
| `-e hostkit_stacks=shop,edge` | `hostkit up` starts only these stacks (`services` only when listed). Every stack's files, the nginx and Caddy reloads, `hostkit lifecycle` and `hostkit provision` still cover the whole server |
| `-e hostkit_pull=always` | Newer images for moving references such as `:main` (default `missing`) |
| `-e hostkit_start=false` | Files only: nginx and Caddy are still installed and reloaded; networks, folders and volumes created; the manifest and the drift timer written. No `hostkit up`, `hostkit lifecycle` or `hostkit provision` |
| `-e hostkit_confirm_remove=shop[,…]` | Allows deleting these apps' data (`state: down`, or removed from the server folder) |

The deploy, in order:
1. renders into a scratch folder and stops if `rendered/` differs;
2. installs the `hostkit` command and `/etc/hostkit.conf`, and unpacks the rendered
   files into `<root>/.hostkit-staging/bundle` on the server;
3. `hostkit install`:
   - refuses, before installing anything, when an app would lose its data
     without `hostkit_confirm_remove`;
   - copies the changed files into place;
   - checks nginx's new configuration in a throwaway container, installs it,
     has the live nginx check it again, then reloads it. If the live nginx
     refuses it, the previous one (kept in `<root>/config/edge/nginx.previous`)
     is put back and the deploy stops;
   - Caddy is reloaded when its file changed;
4. `hostkit networks` (fixed subnets; a network with another subnet stops the
   deploy, since recreating it would detach every container), `hostkit folders`,
   `hostkit volumes`;
5. `hostkit up services`: an unhealthy shared service stops the deploy here;
6. `hostkit lifecycle`: paused apps stopped, down apps emptied, removed apps
   destroyed
   ([app-contract.md](../../../docs/app-contract.md#pausing-emptying-or-removing-an-app));
7. `hostkit provision`: missing databases, users and buckets are created,
   existing ones are left alone, and every credential is checked;
8. the apps and the edge, in one `hostkit up`. A stack not healthy within 240 s
   does not stop the others; a stack Compose cannot start stops the rest.
   Either fails the deploy at the end;
9. `hostkit manifest <commit>` for the drift check, and the drift timer.

So new edge configuration is live before the apps start. A container whose
configuration did not change keeps running.

### The `hostkit` command (on the server)

`ops/hostkit.py`, installed as `/usr/local/sbin/hostkit` by the deploy. It
works on `<root>/stacks/<name>/`. Its settings, in `/etc/hostkit.conf`, are
written by the deploy: `ROOT_DIR` and `IMAGES_KEEP_PREVIOUS`.

| Command | What it does |
|---|---|
| `hostkit status` | Every stack: container, state, health, restarts; apps not `running`; services on a rolled-back build |
| `hostkit up [<stack>…] [--pull missing\|always\|never] [--timeout 240]` | Starts stacks in order (all by default, `--remove-orphans`) and waits until healthy; skips paused and down apps; then records the builds (below) |
| `hostkit pull [<stack>…] [--always]` | Fetches every image a stack runs, mounted ones included: missing ones, or newer ones too with `--always` |
| `hostkit provision [--check] [<app>…]` | Creates missing databases, users and buckets (`--check`: reports only), and checks every credential logs in. Prints no secret |
| `hostkit drift` | What no longer matches the deployment (below); exit 1 when anything differs |
| `hostkit lifecycle [--plan] [--confirm-remove <app>,…]` | Applies the app states; `--plan` only lists what it would do |
| `hostkit images [--prune [--dry-run]]` | The builds each moving reference ran here, newest first; `--prune` deletes older ones now |
| `hostkit rollback <stack> <service> [--timeout 240]` | Runs the previous build again; `hostkit up <stack> --pull always` returns to the newest |
| `hostkit folders [--check]` | Creates the apps' declared folders and gives them their owner and mode |
| `hostkit networks`, `hostkit volumes` | Create the missing shared networks and external volumes |
| `hostkit install <bundle> [--dry-run] [--confirm-remove <app>,…]` | Puts an unpacked deploy bundle in place (step 3 above) |
| `hostkit nginx <dir>` | Checks, installs and reloads an nginx configuration |
| `hostkit caddy-reload` | Reloads Caddy |
| `hostkit manifest <commit>` | Records the deployed files' checksums |

The deploy runs `install`, `caddy-reload`, `networks`, `folders`, `volumes`,
`up`, `lifecycle`, `provision` and `manifest` itself; the drift timer runs
`drift`.

Each stack folder has a `.env` naming its project, its files and the app's
state, so plain `docker compose` works there for reading:

```bash
cd <root>/stacks/<app> && docker compose logs -f
```

Start and recreate with `hostkit up`, not `docker compose up -d`. Plain Compose
ignores `state:` (it starts a paused or down app) and leaves `HOSTKIT_IMAGES_*`
unset, so a service that mounts images gets an empty `hostkit.mounted-images`
label: that label is how a changed mounted image recreates the service.

**Drift check.** Daily at 07:15 (`hostkit-drift.timer`), `hostkit drift` reports:
- files changed, added or removed by hand since the deploy (against the
  deploy's manifest and commit);
- containers that no longer match their files (`compose --dry-run`);
- env files whose setting names differ from the `.example` files. A setting
  added to an env file on the server must be added to its `.example` too,
  or it is reported every day;
- env values pointing at one of this server's domains that it no longer
  serves;
- env files no stack uses;
- apps removed from the server folder but still on the server, containers that
  belong to no stack, and paused or down apps that still run;
- the apps' declared folders missing, or with another owner or mode;
- credentials that fail to log in.

Any difference fails the unit, and its `OnFailure=` emails the report. To
leave something out on purpose, list shell globs under the server's
`hostkit: drift: ignore:`. Each is matched against a report line's text before
its first `:`: an env file's path, a stack's name, `container <name>`. A
deployed file changed by hand cannot be left out this way.

**Image builds.** Apps keep moving references (`:main`); nothing in this
repository changes when a new build is deployed. After each `hostkit up`, the
server records the build behind every image reference not pinned by digest,
mounted images included (`/var/lib/hostkit/images.json`). Once the stack is
healthy, it deletes older builds, keeping the current one and
`hostkit_images_keep_previous` (host_vars, default 1) before it, so
`hostkit rollback` has something to go back to. `hostkit status` says when a service
runs a rolled-back build.

**nginx logs** are rotated daily by Ubuntu's logrotate timer
(`/etc/logrotate.d/hostkit-nginx`, rendered) and kept 90 days, or the app's
`log_retention_days`. Container output goes to the system journal (90 days,
4 GB; see Logs under Backups).

## Image registries (`roles/docker`)

Apps' private images are pulled with a read-only token per registry, kept on
the server in `<root_dir>/infra/registry-<host>.env` (`USER=`, `TOKEN=`;
never in git, restored with the backup). `docker_registries` lists the
registries (for example `[ghcr.io]`). The role runs `hostkit-registry-login` for them:
it logs Docker in only where its stored login differs, and prints one line
per registry (`unchanged`, `logged in`, `adopted`, `missing`,
`login FAILED`), never a credential. A missing token does not stop the
role; it says how to add one. With `docker_registry_adopt` (default true), a
registry Docker is already logged in to without a file gets its file written
from that login, so the token reaches the backup.

```bash
ssh <server> 'umask 077; cat > <root_dir>/infra/registry-ghcr.io.env'   # USER=..., TOKEN=..., Enter, Ctrl-D
hostkit host <server-folder> --tags docker
hostkit-registry-login --dir <root_dir>/infra [--adopt] [<host>…]          # on the server; no host: every file there
```

## Firewall (`roles/firewall`)

ufw refuses every incoming connection except TCP 80, 443 and the SSH port
(`ansible_port`, else 22). `firewall_ssh_allow_from` (addresses or ranges,
e.g. a VPN's) allows SSH from those only and removes the open rule.
`firewall_remove_rules` deletes old ufw rules. Ports Docker publishes never
pass through ufw, which is why containers publish only to 127.0.0.1, apart
from Caddy's 80 and 443 (a `docker_daemon_config` can make 127.0.0.1 the
default).

`hostkit-firewall` adds what ufw cannot express. `hostkit-firewall.service` applies
it at boot and whenever Docker restarts:
- `firewall_block_ips`: addresses neither the host nor any container may
  reach. Removing one takes effect at the next reboot.
- Egress control for containers, `firewall_egress_mode`: `off` (default),
  `log` (record what would be refused) or `enforce` (refuse and record). A container may open new connections out only to TCP
  53, 80, 443, 465 and 587 and UDP 53 and 123 (`firewall_egress_allow_tcp`,
  `firewall_egress_allow_udp`). The host's own connections are not
  filtered. Refused attempts are emailed (Monitoring, below).

```bash
hostkit-firewall report                 # refused outbound attempts (would-be refused in log mode), last 7 days
hostkit-firewall report '1 day ago'     # any start journalctl --since takes
```

**fail2ban** (`firewall_fail2ban`, on): an address with 3 failed SSH logins
within 600 s is banned through ufw for 86400 s (`firewall_fail2ban_sshd`).
That includes an operator's own address: three failures lock it out for a
day. Lift a ban from another address or the provider's console:
`fail2ban-client set sshd unbanip <ip>`.

## Backups (`roles/backup`)

Daily at 03:30 server time (`backup_schedule`, up to 15 min later at random),
`hostkit-backup` dumps every database on the shared engines, then restic
encrypts and uploads the dumps plus the configured paths and volumes to an
S3-compatible bucket. Retention (`backup_retention`): 7 daily, 4 weekly,
6 monthly. On `backup_check_weekday` (7, Sunday) the run also checks the
repository's structure. On the first such day of a month it also downloads
and verifies one part of the stored data, a different part each month
(`backup_check_read_parts`, 12: all of it in a year).

**Before the first run**, create `<root_dir>/infra/backup.env` on the server
(mode 600). It is the only file that names the storage provider:

```bash
RESTIC_REPOSITORY=s3:https://<s3-endpoint>/<bucket>/<server-name>
AWS_DEFAULT_REGION=<region>
AWS_ACCESS_KEY_ID=<key id>
AWS_SECRET_ACCESS_KEY=<key>
RESTIC_PASSWORD_FILE=<root_dir>/infra/backup.restic-password
```

Give the server a key that can list, read and write but **not delete**, scoped
to its own prefix, and set the bucket to remove hidden files after 30 days.
On Backblaze B2 that is `b2 key create --bucket <bucket> --name-prefix
<server-name>/ <key-name> listBuckets,listFiles,readFiles,writeFiles`; restic's
deletes then only hide files, so a compromised server cannot erase history.

The role generates the repository password on first run. **Copy it into your
password manager** — without it the backups cannot be read:

```bash
ssh <server> cat <root_dir>/infra/backup.restic-password
```

| Setting | Default | What |
|---|---|---|
| `backup_host` | the server's name in `hosts.yml` | The name its snapshots are filed under. Keep it when the server moves to another machine: retention, `hostkit-restore`, `hostkit fetch-logs` and the secrets file's sections go by it |
| `backup_paths` | `<root>/apps`, `infra`, `config`, `stacks` | Folders copied as files |
| `backup_engines`, `backup_volumes` | from `rendered/model.yml` | Engines dumped; volumes copied as files (MinIO, Caddy's certificates), never a live database's |
| `backup_exclude_databases` | none | MSSQL and PostgreSQL databases not dumped (MongoDB is dumped whole) |
| `backup_saved_images` | none | Images no registry serves any more: saved into each backup, loaded again by `hostkit-restore fetch` |
| `backup_storage_alert_gb` | 8 | Email when the repository holds more (set it under your provider's free allowance, if any) |
| `backup_final_keep_days` | 180 | How long final backups are kept (below) |
| `backup_timer_enabled` | true | false on rehearsal copies: no backups, no log copy, the repository untouched |

**Final backups.** Before `hostkit lifecycle` empties or destroys an app, it runs
`hostkit-backup --final <app> <path>…`: every database dump plus the app's
folders and volumes, tagged `hostkit-final` and `app:<app>`. They are kept
`backup_final_keep_days` whatever the nightly retention; the nightly run
forgets older ones. Nothing restores one for you. `hostkit-restore` is for whole
servers: its `latest` is the newest `hostkit-backup` snapshot, and given a
`hostkit-final` one it would load every engine from that snapshot's dumps. To
take files out of one, on the server:

```bash
set -a; . <root_dir>/infra/backup.env; set +a
restic snapshots --tag hostkit-final                              # the app:<app> tag names the app
restic restore <id> --target /root/final-<app> [--include <path>]
```

The dumps are under `var/lib/hostkit-backup/staging/` in what it restores; to
load one database from them, see
[`docs/database-onboarding.md`](../../../docs/database-onboarding.md#backups--restore).

On the server:

```bash
systemctl start hostkit-backup.service         # run now
journalctl -u hostkit-backup.service -n 50     # last run's log
hostkit-backup --dump-only                     # dumps into /var/lib/hostkit-backup/staging only, no upload
set -a; . <root_dir>/infra/backup.env; set +a; restic snapshots
```

A whole server comes back with `hostkit rebuild`
([`docs/rebuild-server.md`](../../../docs/rebuild-server.md)), which runs
`hostkit-restore` ([the operations reference](../ops/README.md)).

### Logs (`hostkit-logs`, hourly)

Every container writes to the system journal (`defaults.yml`
`app.container.logging`), so its output outlives the container and sits with
the server's own logs: `docker logs <name>` and
`journalctl CONTAINER_NAME=<name>` both read it. The journal keeps 90 days
within 4 GB; nginx keeps its own files 90 days.

Every hour at :05 `hostkit-logs` writes the journal's new lines as text
(`/var/log/hostkit/journal/<UTC day>/<hour>.log.gz`) and sends them, nginx's logs
and the security reports to the same repository as snapshots tagged
`hostkit-logs`: for analysis, never restored (restore and rebuild take
`hostkit-backup`). Only what is new is sent each hour; uploads cost nothing on B2,
storage grows with the logs (a few MB a day for a small server). Kept 90 days on the server,
then 3 monthly snapshots: about 6 months in all. Netdata alerts when the copy
is 6 hours late. The nightly run emails when the repository passes
`backup_storage_alert_gb` (8). `hostkit-logs --export` writes the text files
without uploading.

Read a range of days on your machine, also when the server is gone:

```bash
hostkit fetch-logs my-server 2026-10-27 [2026-10-28]   # into ${XDG_STATE_HOME:-~/.local/state}/hostkit/logs/<host>/
zgrep -h ' shop-shop-web-1: ' ~/.local/state/hostkit/logs/my-server/journal/2026-10-27/*.gz
```

## Monitoring and alerts (`roles/monitoring`)

Alerts go by email to `SMTP_TO` in the server's mail settings (below), or to
`monitoring_alert_email` in host_vars when that is not set.

| What | How |
|---|---|
| Host memory, swap, CPU (10-minute average), disk space | Netdata stock alerts |
| Containers unhealthy or down | Netdata stock alerts (Docker collector) |
| OOM kills, disk filling within hours, a container near its memory limit (only containers that have one) | `health.d/hostkit-alerts.conf` — stock alerts Netdata ships silent, set to email |
| A container Docker restarted after it stopped on its own (crash, killed at its memory limit) | `hostkit-restarts.timer` (every 5 min): name, exit codes, memory kills, restart count; at most one email per container per hour (`monitoring_restart_alert_throttle_minutes`) |
| A container tried a new outbound connection the egress allowlist refuses (or would, in `log` mode) | `hostkit-egress-alerts.timer` (every 5 min, only while `firewall_egress_mode` is not `off`): container, destination, attempts; at most one email per container and destination per 24 h (`monitoring_egress_alert_throttle_hours`) |
| A backup run fails | `OnFailure=` on `hostkit-backup.service` → `hostkit-alert` emails the unit's log |
| The drift check finds a difference; a security check run fails | `OnFailure=` on `hostkit-drift.service` and `hostkit-security@.service` → `hostkit-alert` |
| No successful backup for `monitoring_backup_max_age_hours` (26), no log copy for `monitoring_logs_max_age_hours` (6) | Netdata checks on `/var/lib/hostkit-backup/last-success` and `logs-success` |
| An app's server errors or slowness that lasted | not from Netdata: the daily `hostkit-security apps` report (below). Netdata charts each app's requests and response times (`monitoring_web`) and its stock web_log alerts are off |
| A container above half a core for 15 minutes, the server sending over 20 Mbit/s for 10 minutes, unusual behaviour across the server's metrics (Netdata's anomaly detection) | `health.d/hostkit-alerts.conf`; thresholds (`monitoring_container_cpu_percent`, `monitoring_sent_mbit`, `monitoring_anomaly_percent`) sit far above a normal week on prod |
| Site or server down | **Optional.** UptimeRobot (free plan, from outside, so it still works when the server is down): `monitoring_uptime_checks` |

Everything except the last row runs on the server itself and needs only the
SMTP settings below. Netdata is core, like the engines and the edge: under
memory pressure the kernel kills an app before it and keeps 256 MB for it
(`monitoring_netdata_oom_score_adj`, `monitoring_netdata_memory_min`), so the
alerts still go out. What to do about each email:
[`docs/operations.md`](../../../docs/operations.md#emails-and-what-to-do-about-each).

**Uptime checks** (optional; off until `monitoring_uptime: true` in the
server's host_vars) watch every app's `uptime:` URL (app.yml), or
`monitoring_uptime_checks` when set: the account's monitors named
`<server>: …` are created or deleted to match; others are left alone. The
UptimeRobot **Main API key** lives on the server (mode 600, never in git),
and the alert address must exist as an UptimeRobot alert contact (the
sign-up email does):

```bash
ssh <server> 'umask 077; cat > <root_dir>/infra/uptimerobot.env'   # type UPTIMEROBOT_API_KEY=..., Enter, Ctrl-D
hostkit host <server-folder> --tags uptime
```

**Outgoing mail** comes from `<root_dir>/infra/smtp.env` on the server (mode
600, never in git) — any SMTP provider:

```bash
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USER=...
SMTP_PASS=...
SMTP_FROM=alerts@example.com
SMTP_TLS=starttls        # the default; or tls (port 465)
SMTP_TO=you@example.com  # where alerts go
```

`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS` and `SMTP_FROM` are
required: `host.yml` stops at the monitoring role without them. So does it
without an alert address (`SMTP_TO`, or `monitoring_alert_email`).

To switch provider: edit that file, then
`hostkit host <server-folder> --tags monitoring`.
Some providers only accept mail from authorised IP addresses (Brevo answers
`525 Unauthorized IP address`) — authorise the server's IP there first.

On the server:

```bash
hostkit-alert --test                                   # send a test email
journalctl -t msmtp -n 5                           # delivery log
curl -s localhost:19999/api/v1/alarms | head       # active alerts
hostkit-restarts --show                                # what the restart check would send now
hostkit-egress-alerts --show                           # what the egress check would send now
```

The Netdata dashboard listens on `127.0.0.1:19999` only — see
[`docs/connect-via-tunnel.md`](../../../docs/connect-via-tunnel.md).

## Security checks (`roles/security`)

`hostkit-security` (`ops/security.py`) runs as systemd timers
(`security_schedule`; `security_checks: false` turns them all off). Each
run is light on the server: lowest CPU and disk priority, at most 2 GB of
memory, and the first thing the kernel stops under memory pressure
(`Nice=19`, idle IO, `MemoryMax=2G`, `OOMScoreAdjust=500`). A run that
fails is emailed (`OnFailure=`).

Each run writes a report to `/var/log/hostkit/security/<UTC day>/` (copied off
the server hourly with the logs; findings are the lines starting `! `) and
emails what is new. A finding that lasts is repeated every
`security_remind_hours` (24); a one-off event (a login, a port, a changed
file) is sent once. The digest is emailed every week whatever it holds; the
apps check each day it finds a problem.

| Check | When | What it looks for |
|---|---|---|
| `watch` | hourly | programs running from `/tmp`, `/var/tmp`, `/dev/shm`, under a hidden name or from a deleted file; scripts fed to an interpreter from there; attack tools (known miners and droppers); programs, hidden executables and known intrusion file names in any container's or the host's temporary folders; containers hostkit did not start or that can reach the host; `/etc/ld.so.preload`; a second uid 0; a new listening port; an SSH login from a network not seen before (/24); a change to the login and start-up files (`security_watch_files`) |
| `files` | daily | package files that differ from what the package installed (debsums); expected ones go in `security_debsums_ignore` |
| `images` | weekly | flaws rated Critical or High that have a fix, in every image in use, by app and publisher (Grype, pinned and checked against its sha256); a full list on the first run of each month |
| `apps` | daily | each app's server errors and slowness over the last day, in 10-minute periods; emailed only when the bad periods add up to 30 min, counting only visitors the edge never refused (`security_apps`) |
| `digest` | weekly | requests refused at the edge (filters, unknown names, rate limits) with the top addresses and paths, server errors per app, what the report-only CSP would block (per site, directive and origin), SSH failures and bans, refused outbound connections, the week's findings |

The first `watch` learns what is normal (ports, SSH networks, files) without
reporting it. A change you made (host.yml run, new login location) is reported
once and then remembered.

```bash
hostkit-security watch --show        # what it would report now; sends and remembers nothing
systemctl list-timers 'hostkit-security-*'
ls /var/log/hostkit/security/$(date -u +%F)/
```

## Updates (`roles/updates`)

Updates are installed only when you decide to (`updates_mode: check`, the
default since 0.4.0): no timer installs or reboots. Two checks email instead,
and install nothing:

- **critical check** (monthly): emails only when a published Ubuntu security
  fix of a priority in `updates_critical_priorities` (default: critical only)
  is not in effect on the server yet, once per new finding. The source is
  Canonical's USN OVAL for the release (`updates_oval_url`,
  security-metadata.canonical.com): each Ubuntu Security Notice is a fix in
  the security pocket, with its CVEs, their Ubuntu priority and the fixed
  versions; OpenSCAP (`oscap`, installed by the role) evaluates it against the
  installed packages and the running kernel, as Canonical documents. A kernel
  fix installed but not yet booted still counts. If the data cannot be
  fetched or read, the unit fails and `FAILED: hostkit-update-critical.service`
  says why: the check is never silent.
- **full report** (every 3 months): every pending update, security or not,
  held ones marked, and "a reboot would be needed" when the kernel, its
  modules, the C library, D-Bus or systemd are among them.

Ubuntu's own daily install is off; the package lists still refresh daily.
Held packages (Docker, Netdata) are left alone. Moving a pinned version:
[`docs/upgrades.md`](../../../docs/upgrades.md).

| Setting | Default | What |
|---|---|---|
| `updates_enabled` | true | false: no update timer at all |
| `updates_mode` | `check` | `check`: only the two checks. `install`: hostkit 0.3's behaviour as well, the monthly install window (`updates_schedule`, `updates_reboot`) |
| `updates_critical_schedule` | `Sun *-*-01..07 04:00:00` | The critical check: first Sunday of the month, 04:00 in the server's own timezone (`base_timezone`; add a zone name to pin one). Missed while the server was off: runs at the next boot |
| `updates_critical_priorities` | `[critical]` | Ubuntu priorities that make the check email (`negligible`, `low`, `medium`, `high`, `critical`) |
| `updates_report_schedule` | `Sun *-01,04,07,10-01..07 05:00:00` | The full report: first Sunday of January, April, July, October, 05:00 |
| `updates_oval_url` | Canonical's USN OVAL for the release | Where the critical check reads the notices |
| `updates_schedule` | `Sun *-*-01..07 04:00:00` | `install` mode only: the window. A window missed while the server was off is skipped |
| `updates_reboot` | true | `install` mode only: reboot in the window when an update requires it. false: emails "reboot needed" and waits for you |

Installing, on the server, at a time you pick:

```bash
hostkit-update now                     # the security updates; never reboots, says when a reboot is needed
hostkit-update now --reboot            # the same, then reboots if an update needs it
hostkit-update critical                # the critical check now (emails only a new finding)
hostkit-update report                  # the full report now (always emails)
cat /var/lib/hostkit-update/last.log   # the last install's output
```

After an update reboot, the boot report (`hostkit-boot.service`, [operations.md](../../../docs/operations.md#after-a-reboot))
says the server is back and that the boot followed the update. A failed run is emailed too.
