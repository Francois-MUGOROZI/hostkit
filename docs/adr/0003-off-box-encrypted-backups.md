# ADR 0003 — Off-box encrypted backups with restic over S3

- **Status:** Accepted
- **Update:** later versions added hourly `hostkit-logs` snapshots of the logs
  to the same repository, and `hostkit-final` backups taken before an app's data
  is deleted, kept 180 days. Restore from `--tag hostkit-backup`: `latest` alone
  may now be a `hostkit-logs` snapshot.
- **Date:** 2026-10-21
- **Amends:** [ADR 0002](0002-shared-engines.md) (its backup/restore consequence)
- **Affected components:** the `backup` role, `hostkit restore-server`,
  the server's host_vars
- **Scope:** where backups live, what they contain, how a server is rebuilt
  from them.

## Problem

[ADR 0002](0002-shared-engines.md) introduced the first backups: one unencrypted `tar.gz` a day on the
same disk as the data, 7-day retention. That copy could not survive the loss
of the server, held every app's secrets in the clear, and could not rebuild a
fresh server when tested: it lacked MSSQL logins, Postgres roles, Mongo users,
MinIO IAM, Redis (which can hold job queues), the MinIO root credentials and
the Caddy certificates, and its database list was hard-coded. A server can
also be compromised for weeks before anyone notices, so an attacker with root
must not be able to erase the backup history.

## Decision

- **restic** encrypts, deduplicates and uploads each night's dumps plus the
  app/config directories and file-safe volumes (MinIO data incl. IAM, Caddy
  data). Retention 7 daily / 4 weekly / 6 monthly.
- **Storage: S3-compatible object storage**, configured through restic's
  generic S3 backend. The endpoint and credentials are named only in the
  server's `<root_dir>/infra/backup.env`; changing providers is an edit there.
- **The server's key can add and hide but not permanently delete**
  (list/read/write capabilities, scoped to the server's own prefix); configure
  the bucket to remove hidden files after 30 days.
- Databases are discovered at run time; engines are found by compose service
  label; credentials are read inside each container, never on a command line.
- Images no registry serves any more can be carried in the backup
  (`backup_saved_images`).
- A full rebuild (`hostkit restore-server fetch|start`) is part of hostkit.

## Options considered

| Option | Why not |
|---|---|
| Keep local tar.gz | Dies with the server; plaintext secrets; incomplete |
| SFTP-only storage | Not S3 — changing to it is not just a configuration edit |
| Object storage with a limited free tier | Pricing and payment requirements vary by provider |
| Object storage with a request cap or expiring trial | Request limits or trial terms may affect backup availability |
| Object storage with a monthly minimum | A minimum charge applies even at low usage |
| Same provider as the server | One account problem loses server and backups together |

## Consequences

- Cost: small. The first full snapshot is the size of the data; deduplication
  makes a normal day add very little. Check the provider's current pricing.
- The repository password lives only on the server and in the operator's
  password manager. Losing both loses the backups.
- Restoring one database means `restic restore latest --include <dump path>`
  and loading it by hand; there is no per-component scratch restore script.

## References

- [Ansible reference](../../src/hostkit/ansible/README.md) — setup and day-to-day commands
- [`rebuild-server.md`](../rebuild-server.md) — rebuilding a server from backup
- restic S3-compatible repositories: https://restic.readthedocs.io/en/stable/030_preparing_a_new_repo.html
