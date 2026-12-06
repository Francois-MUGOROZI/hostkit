# Day-to-day operations

How a change reaches a server, how to check one, and what to do about each
email hostkit sends. The commands and settings themselves are described in
[the Ansible reference](../src/hostkit/ansible/README.md) (roles, deploy,
the `hostkit` command, what runs when) and
[the operations reference](../src/hostkit/ops/README.md) (the scripts).

Commands run on your machine, unless marked "on the server". `<server-folder>`
is the folder describing one server (for example `my-server`), kept in your own
repository. `<server>` in an email subject or a script argument is the
server's name (its backup host).


## Making a change

Nothing is edited on a server. A change is made in the server folder, in your repository:

1. **A branch** from `main`.
2. **The edit:** an app's `app.yml` or `compose.yml`, or the server's host_vars.
3. **Render**, then read the real change in the rendered nginx, Caddy and
   Compose files:
   ```bash
   hostkit render <server-folder>
   git diff <server-folder>/rendered
   ```
   A typo in `app.yml` is ignored silently, so a change that renders nothing
   did not take.
4. **Check** what your CI should check: `hostkit validate <server-folder>`. When the edge should
   answer differently (a new domain or route), record it with
   `hostkit validate <server-folder> edge --update` and commit the result.
5. **Preview** on the server, which changes nothing:
   `hostkit deploy <server-folder> --check --diff`.
6. **Apply.**
   - Apps, the edge or the shared services: `hostkit deploy <server-folder>`.
     `-e hostkit_stacks=<app>` restarts only that app's containers; files, the
     edge reload and provisioning still cover the whole server.
   - The host (firewall, alerts, backups, …): `hostkit host <server-folder> --tags <role>`.
7. **Check it live:**
   - `hostkit status` on the server;
   - the sites themselves;
   - the app's log;
   - `hostkit drift`.
8. **A pull request**, CI, then a squash merge, so `main` is what runs.

The deploy refuses a `rendered/` that does not match the settings, and it
refuses to delete an app's data without `-e hostkit_confirm_remove=<app>`.

## Looking at a server

On the server:

```bash
hostkit status                         # every container: state, health, restarts
hostkit drift                          # what no longer matches the deployment
hostkit lifecycle --plan               # what app states would do
hostkit-security watch --show          # what the security watch would report now
systemctl list-timers 'hostkit-*'      # when each check last ran and runs next
```

The Netdata dashboard (memory, CPU, each container, each app's requests and
response times) listens on the server's loopback only. Open it through an SSH
tunnel (`ssh -N -L 19999:127.0.0.1:19999 <user>@<server>`; the other tunnels are in
[database-onboarding.md](database-onboarding.md#access)).

## Logs

| What | Where |
|---|---|
| A container's output | `docker logs <container>` or `journalctl CONTAINER_NAME=<container>`, kept 90 days |
| An app's requests | `/var/log/nginx/<app>.access.log` and `<app>.error.log` on the server, kept 90 days. The format is in [edge.md](edge.md#logs) |
| Host services (backup, checks) | `journalctl -u <unit>`, e.g. `hostkit-backup.service` |
| Security reports | `/var/log/hostkit/security/<UTC day>/` |
| Any of these after 90 days, or with the server gone | `hostkit fetch-logs <backup host> <from day> [<to day>]` reads the hourly copies, about 6 months back |

`X-Request-ID` ties a request in nginx's log to the app's own log when the
app logs it.

## Rolling back

| What went wrong | Back |
|---|---|
| An app's new build | `hostkit rollback <stack> <service>` runs the previous build; `hostkit up <stack> --pull always` returns to the newest |
| A change from your repository | revert the commit, render, deploy |
| An nginx configuration nginx refuses | nothing to do: the deploy checks it in a throwaway container first, and the live nginx keeps the previous one if it still refuses |
| Lost data | restore from the backup: one database ([database-onboarding.md](database-onboarding.md#backups--restore)) or the whole server ([rebuild-server.md](rebuild-server.md)) |

## After a reboot

Docker's restart policy alone does not bring everything back: it skips a
container it counts as stopped by hand, and one whose image mount (a
`type: image` volume) it can no longer prepare. So at every boot, once Docker
is up, `hostkit-boot.service` runs `hostkit boot`:

- every stack in start order (engines, apps, edge) is brought to its app.yml
  state as `hostkit up` does, with the images already on the server: `running`
  ones are started and waited for (each up to 4 minutes, all within 20); a
  container whose image mount Docker lost is recreated; `paused` apps stay
  stopped; `down` apps are left alone;
- then one email: `back after reboot: all N stacks healthy`, or `back after
  reboot: K of N stacks NOT healthy` with, for each, the container, its state,
  its last health check output or Docker's error. After an update reboot the
  same email says so.

If the unit itself fails or runs past 30 minutes, `FAILED: hostkit-boot.service`
is emailed. On the server:

```bash
cat /var/lib/hostkit/last-boot.txt              # the last boot's report
systemctl status hostkit-boot                   # did it run, and how it ended
journalctl -u hostkit-boot -b                   # its output at this boot
```

`hostkit_boot_recovery: false` turns it off (the unit stays installed, not enabled).

## Emails, and what to do about each

Every hostkit email has a subject starting with `[<server>]`. Netdata's alerts
have their own format.

| Email | It means | First steps |
|---|---|---|
| Netdata: RAM, swap, CPU, disk space, a container down or unhealthy | the host or a container is short of something | `hostkit status`; the dashboard shows which container. Short of memory: raise its `mem_limit` in `app.yml` |
| Netdata: a container near its memory limit, an OOM kill | an app grows towards its ceiling | the same; an app that keeps growing has a leak (its team) |
| Netdata: CPU above half a core for 15 min, outbound traffic, anomalies | unusual activity | an app's own work (a batch, a video) explains most; otherwise treat it as a possible intrusion: read `hostkit-security watch --show` and the reports in `/var/log/hostkit/security/` |
| Netdata: no backup for 26 h, no log copy for 6 h | a backup or log copy stopped | `journalctl -u hostkit-backup.service` or `-u hostkit-logs.service` |
| `FAILED: hostkit-backup.service` (or another unit) | a run failed; the log is in the email | fix the cause, then `systemctl start <unit>` |
| `FAILED: hostkit-backup.service` or `hostkit-logs.service` with "Access Denied" or "cap exceeded" from restic | the storage account's daily allowance is used up (a restore or rehearsal that day can do it) | raise the cap in the provider's console, or wait for its reset (00:00 UTC for Backblaze B2): [rebuild-server.md](rebuild-server.md#restores-and-a-providers-daily-caps) |
| `backup storage above 8 GB` | the backup repository grew | look at what grew (`restic stats`); the retention is in the backup role |
| `containers restarted on their own` | Docker restarted a container that stopped by itself | exit code 137 with a memory kill: raise `mem_limit`. Otherwise the container's log just before the restart |
| `outbound connection refused` | a container tried to reach the internet on a port the allowlist refuses | a real need (an API on another port): add it to `firewall_egress_allow_tcp`. Unknown: possible intrusion, read the security reports |
| `FAILED: hostkit-drift.service` | the server differs from the deployment; the report lists how | a file changed by hand: redeploy, or bring the change into your repository. An env setting not in the `.example`: add it there. A failing credential: fix that app's env file |
| `security: …` from `watch` | something an attacker leaves behind, or a change to logins, ports or start-up files | your own change (a new login location, a file you edited) is reported once and then learnt. Anything else: read the report, then treat it as a possible intrusion |
| `security: …` from `files` | a system file differs from its package | reinstall the package, or list an expected difference in `security_debsums_ignore` |
| `security: new image flaws that have a fix` | an image in use has a fixable Critical or High flaw | a platform image: move its pin ([upgrades.md](upgrades.md)). An app's image: its team rebuilds it |
| `apps: errors or slowness lasting 30 min or more` | an app failed or was slow for real visitors (refused addresses left out) | the times and paths are in the email; the app's access log; its team |
| `security: weekly digest` | what was refused at the edge, SSH failures, CSP reports | reading only, unless something stands out |
| `back after reboot: all N stacks healthy` | the server rebooted and everything came back | nothing; a reboot you did not plan (the provider, a crash) is worth a look at `journalctl -b -1` |
| `back after reboot: … NOT healthy` | after a reboot, a stack did not come back | the email names the container and why; `hostkit status`, `docker logs <container>`; then `hostkit up <stack>` |
| `FAILED: hostkit-boot.service` | the boot recovery itself failed or took over 30 minutes | `journalctl -u hostkit-boot -b`; then `hostkit up` |
| `security fix pending (critical): USN-…` | the monthly check: a published Ubuntu fix of critical priority is not in effect here (each finding once) | install it soon, at a time you pick: `hostkit-update now --reboot` (a kernel fix needs the reboot), or `hostkit-update now` and `systemctl reboot` later |
| `pending updates: N (S security)` | the quarterly list of every pending update; nothing was installed | plan a time: `hostkit-update now [--reboot]` for the security ones; the others by hand (`apt-get upgrade`) if wanted |
| `FAILED: hostkit-update-critical.service` / `-report.service` | the check could not run (Canonical's data not reachable or not readable, oscap failed); the reason is in the email | look again the next day (`hostkit-update critical` by hand); a lasting failure means the check is blind |
| `updates installed` / `rebooting` | `hostkit-update now` ran (or the window, in `install` mode) | nothing; the boot report follows a reboot |
| `update run FAILED` / `reboot needed` | the update did not finish, or waits for a reboot | `/var/lib/hostkit-update/last.log`; reboot in a quiet hour: `systemctl reboot` |

#### hostkit's own runs and the watch

A `hostkit host` or `hostkit deploy` run records the watched login and
start-up files when it starts and learns, when it ends, the files that changed
during the run, so its own writes raise no alert. It prints that list at the
end of its output ("What the security watch learnt from this run"): a change
someone else made to a watched file *during* the run is learnt with the run's
own, so read the list. A file that already differed from what the watch had
learnt when the run started (changed, added or removed before it) is not
learnt, and the next watch reports it, also when the run puts the file back
as it was learnt (the run lists it as well). That last case holds only when
the run reaches its end: a file put back by a run that then fails, or by a run
that a second run overlaps, is not reported. A path newly added to
`security_watch_files` is learnt by the next `hostkit host` run (listed in its
output), not reported as new.

While a run is in progress the watch leaves these files for later. A run that
stops early (a failed task, Ctrl-C) leaves its mark: the watch compares the
files as usual once the mark is an hour old, so a change made meanwhile is
reported up to an hour later, not missed (and the run's own writes are then
reported once). On a 0.3.0 server, until a `hostkit host` run with 0.3.1
installs the new `hostkit-security`, runs are reported as before.

## Other tasks

| Task | Where |
|---|---|
| Add an app, a domain, a database; pause or remove an app | [app-contract.md](app-contract.md) |
| What the edge does to a request; status codes | [edge.md](edge.md) |
| Add or remove an operator; break-glass | [operators.md](operators.md) |
| Move a pinned version | [upgrades.md](upgrades.md) |
| A new server, or one rebuilt from the backup | [rebuild-server.md](rebuild-server.md) |
| The shared engines, and the MinIO image | [services.md](services.md) |
