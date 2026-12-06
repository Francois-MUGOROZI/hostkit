# ADR 0005 — Any machine, one rebuild command; secrets live in the backup

- **Status:** Accepted
- **Update:** later versions added a break-glass SSH key (its private half
  only in the password manager) and `ssh_revoked_keys`, which removes a key
  from root's authorised keys ([`operators.md`](../operators.md)).
- **Date:** 2026-10-27
- **Context owner:** François
- **Affected components:** `bootstrap.yml`, `hostkit rebuild`,
  `terraform/servers/digitalocean`, host roles (`base`, `ssh`, `firewall`, `docker`,
  `updates`), [`rebuild-server.md`](../rebuild-server.md)

## Problem

Rebuilding a lost server worked, but only through hand steps:
- secrets copied over by hand;
- a personal registry login;
- fail2ban and update settings that existed only because someone set them
  on that one machine;
- several scripts, each run by hand.

Servers also come in different ways. One may be created by Terraform, made
in a provider's portal, or handed over by someone else, sometimes reachable only
through a VPN. Providers will change, and we cannot know their specifics
ahead of time.

## Decision

**A server contract, then one path.** Any machine qualifies if it runs
Ubuntu 24.04 on amd64, is reachable over SSH, and has 80 and 443 open.
However it was obtained, it becomes an address plus a login.
`hostkit bootstrap` takes it over once:
1. it checks the contract, and stops and reports if anything is already on
   the machine, removing nothing;
2. it waits out first-boot package updates;
3. it gives the admin keys root login and turns password login off.

From there on, nothing is provider-specific: host roles, then the restore
or a fresh deploy, then checks. `hostkit rebuild` runs the whole path as one
command and ends with the DNS records to change. Provider adapters
(`terraform/servers/<provider>`, all with the same inputs and outputs) only
create the machine. DigitalOcean is the first and, for now, the only one.

**Secrets are not in git.** The encrypted off-box backup already holds every
env file, key, and mail, storage and registry setting, and a restore puts
them back. Only the backup's own access stays out of band, in the
operator's password manager: the repository address and key, and the
restic password. The registry token is one read-only token per registry,
kept in `infra/` on the server (and so in the backup). An existing login is
adopted into that file.

**Hosts carry no hand-made state.**
- fail2ban is managed by the firewall role.
- Security updates install once a month, in a fixed window, with a reboot
  only when one is needed and an email report. Ubuntu's daily automatic
  upgrades are off, because a change every day or week is too disruptive;
  `hostkit-update now` handles urgent fixes. (Since hostkit 0.4.0 nothing
  installs by timer: a monthly check emails pending critical fixes, a
  quarterly report lists every pending update, and `hostkit-update now`
  installs at a time the operator picks.)
- Root logs in with keys only, everywhere.

## Options considered

| Option | Why not |
|---|---|
| Secrets encrypted in git (SOPS + age) | A second copy to keep in step with the server and backup; the backup already restores them |
| One provider's tooling end to end | Providers change; a handed-over machine has no tooling at all |
| Cloud-init doing the setup | Provider-specific, and does nothing for a handed-over machine; Ansible already owns the host |
| Daily or weekly automatic updates | Too disruptive; the monthly window was chosen, with a manual run for urgent fixes |

## Consequences

- Losing the restic password means losing the backups: it must be in the
  password manager, and checked.
- An OS flaw published just after a window can stay open up to a month,
  unless `hostkit-update now` is run.
- The rebuild needs DNS changed by each domain's owner, and the command
  lists them. One place for DNS, or a movable IP, is a possible later step.
- The provider adapters are the only way to create a server; the machine's
  Terraform state lives beside the server folder, not in hostkit.
