# A server from a machine: rebuild or new

One command takes a machine to a working server, the same way whatever the
machine is:
- created by a provider adapter (today: DigitalOcean);
- made by hand in a provider's portal;
- handed over by someone else.

Use it after losing a server, to move one, or to set up a new one.

## The machine (the server contract)

| Needs | Why |
|---|---|
| Ubuntu 24.04 LTS, amd64 | The Docker version is pinned for 24.04; the app images are amd64 |
| A public IPv4; SSH reachable; 80 and 443 open (a provider firewall included) | Caddy and Let's Encrypt |
| A login: root, or a user with sudo; by key or password | Enough to take it over once |
| RAM and disk for the apps | The server's `bootstrap_min_ram_mb` / `bootstrap_min_disk_gb` |
| Nothing else on it | A web server on 80/443, Docker with containers, or another web server package: `bootstrap.yml` reports it and stops, removing nothing |

SSH only through a VPN: connect to the VPN first, then run the commands as
usual. If the SSH address is not the one the domains point to, set
`public_ip` (and optionally `firewall_ssh_allow_from`) in the server's
`host_vars`.

## What you need

- **The backup's access:** repository address, region, key id and key, and
  the **restic password**, from your password manager. Without the
  password the backups cannot be read. The backup holds everything else:
  app env files, keys, the mail, storage and registry settings.
  They can also live in your secrets file, `$HOSTKIT_SECRETS` (default
  `~/.config/hostkit/secrets.env`; layout in
  [secrets.env.example](secrets.env.example)): `hostkit rebuild` then uses
  them without asking. hostkit refuses a secrets file that git tracks. Check that
  they still open the backup, without changing anything:
  `hostkit check-backup-access <ip> <ssh-port> [--env <backup host>]`
  (typed, or from the secrets file; it says per value whether it matches the server's
  copy; add `--ask-password` to check your password manager's copy). Run it
  whenever a key or the password changes.
- On your machine: hostkit (it brings Ansible), ssh and ssh-copy-id, dig. For `--create
  digitalocean`: Terraform, doctl, `HOSTKIT_DO_CONTEXT` (the doctl context, i.e.
  the account billed) and Python 3 with PyYAML, which reads that context's
  token when `DIGITALOCEAN_TOKEN` is not set.

## Rebuild a server from its backup

```bash
# A new droplet (DigitalOcean account = doctl context)
HOSTKIT_DO_CONTEXT=<context> hostkit rebuild <server-folder> \
  --create digitalocean --size s-4vcpu-8gb --region fra1 --from-backup <old backup host>

# Or a machine you already have (portal, handed over; typed password if it has no key)
hostkit rebuild <server-folder> --address <ip> [--user ubuntu] [--port 22] \
  --from-backup <old backup host>
```

It asks for the backup's access and the restic password (or reads them from
the secrets file, or `--secrets-from` another server), then:

1. takes the machine over (`hostkit bootstrap`);
2. sets up the host (`hostkit host`), with backups off for now and without alerts
   and security checks, which need the mail settings from the backup;
3. fetches the latest nightly backup (`hostkit-restore fetch`): files, every
   database with its logins, the volumes;
4. sets up alerts and the security checks (`host.yml --tags
   monitoring,security`), then cuts the internet if `--isolate`;
5. starts the stacks (`hostkit-restore start`), then removes its work copy
   of the backup (`/var/lib/hostkit-restore`, env files included); a run that
   fails keeps it for another `start`;
6. deploys the server folder's exact state (`hostkit deploy`);
7. requests every site at the new address, without using DNS
   (`hostkit check-server`);
8. prints the DNS records to change: host, new address, and where each
   points now.

Reports go to `<server-folder>/.rebuild/` (git should ignore it).

**Then:**
1. Change the DNS records listed. Caddy already holds the certificates from
   the backup.
2. Set `ansible_host` and `ansible_port` in `<server-folder>/hosts.yml`
   and commit. The new machine answers SSH on the port it came with (22 on a
   new droplet): no role changes sshd's port.
3. Turn backups back on:
   `hostkit host <server-folder> --tags backup`.

Backups stay off until then, so the new server cannot upload itself as the
"latest" snapshot before you have checked it.

### Restores and a provider's daily caps

A restore downloads the whole snapshot. On a storage account with daily caps
(Backblaze B2's free daily download and Class B transaction allowances, for
example), one full restore, or a couple of rehearsals, can use up the day's
allowance. From then until the provider resets it (00:00 UTC for B2), every
call to the repository is refused: the nightly backup, the hourly log copy,
`fetch-logs`, and the host setup's repository check all fail with an
"Access Denied" or "cap exceeded" error from restic. The host setup then stops
with that message rather than creating a repository (since 0.3.1). The fix is
to raise the cap in the provider's console (or wait for the reset); plan
rehearsals of large servers with that in mind.

The host setup creates the repository itself only when restic says there is
none. restic 0.17 and later say so for every backend. restic 0.16 (Ubuntu
24.04's) is understood on a local folder and on S3 only: on `rest:`, `b2:` or
`sftp:` a new repository stops the host setup with restic's message instead.
Create it by hand on the server once (`set -a; . <root>/infra/backup.env;
set +a; restic init`), then run the host setup again.

## A new server (no backup)

```bash
hostkit rebuild <server-folder> --address <ip> --fresh
```

Start the server folder from `examples/hello-server` (see the README). The command sets up the
host without backups, alerts or security checks, then stops and lists the
files still missing on the server:
- the apps' env files: setting names in `<server-folder>/apps/<app>/*.example`;
- `infra/smtp.env`, the mail settings ([monitoring](../src/hostkit/ansible/README.md#monitoring-and-alerts-rolesmonitoring));
- `infra/backup.env`, the backup's storage ([Backups](../src/hostkit/ansible/README.md#backups-rolesbackup)).

Fill them in on the server, then run, in this order:
1. `hostkit host <server-folder>`: adds
   backups, alerts and security checks;
2. `hostkit deploy <server-folder>`:
   creates every database, user and bucket the apps declare, and starts
   everything.

## Where the machine's state lives

`--create digitalocean` keeps its Terraform state in
`<server-folder>/.hostkit/terraform/`, never in hostkit's install folder, so
each server has its own. Add `.hostkit/` to the repository's `.gitignore`;
`--create` stops when git would track it.

`--create` also refuses while that state still holds a machine (it refreshes
first, so a machine deleted elsewhere is forgotten). Then either rebuild the
machine in place with `--address <ip>`, or destroy and recreate it on purpose
with `--replace`.

The state records which server folder it belongs to (`.hostkit/terraform/folder`).
A copy of the folder, even under the same name, carries the original's
state: `--create` refuses it, also with `--replace` (delete the copy's
`.hostkit/`). A folder that moved is re-owned with the `echo` line the
refusal prints. State made before hostkit 0.2.0 records no folder: while it
holds a machine, `--create` refuses until you adopt it with that same
`echo` line.

## Another provider

The machine is the only provider-specific part. A provider with an API gets
a folder under hostkit's `terraform/servers/`, with the same inputs (name, size,
region, SSH keys) and outputs (ip, user, port) as `digitalocean/`. Without
one, create the machine in the portal and use `--address`. Nothing after
the machine changes.

## A rehearsal copy

A copy holds real data and real credentials, so it must not reach real
services:
- `--isolate` cuts its internet access between the restore's download and
  its start;
- its server folder keeps `backup_timer_enabled: false`, which also stops the
  hourly log copy. Make the rehearsal folder a copy of the real one (or share
  its host_vars, apps and rendered files) and have its `hosts.yml` read the
  machine's address from an environment variable. With that variable unset it
  fails instead of reaching the real server;
- it is destroyed afterwards: `terraform destroy` in `<server-folder>/.hostkit/terraform/`, or
  `hostkit test-server down <name>`. `test-server` sees only
  droplets tagged `hostkit-ephemeral`, so create a copy with
  `hostkit rebuild <server-folder> --create digitalocean --tag hostkit-ephemeral`; then
  `hostkit test-server sweep` also finds a forgotten one.

### Host setup on an isolated copy

The lockdown also cuts off the host itself, so `hostkit host` fails on an
isolated copy (packages, downloads). Open the host for the run and close it
again; the containers stay cut off throughout:

```bash
ssh root@<copy> hostkit-egress host-open    # status: "containers only"
hostkit host <server-folder>
ssh root@<copy> hostkit-egress host-close   # status: "on"
```

A reboot always comes back fully locked down (the boot unit applies all four
rules). `hostkit deploy` needs the same opening only when it must pull an
image the copy does not have yet (Docker pulls through the host).
