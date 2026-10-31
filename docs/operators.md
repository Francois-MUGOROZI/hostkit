# Operators: who can run the servers, and what if they can't

Everything is done from an operator's machine with hostkit and the server
folder's repository: Ansible deploys, hostkit's scripts, SSH as root with a key. No server keeps a
secret that is not also in the backup, and the backup's own access lives in
the password manager. So an operator needs four things:

| What | Where it comes from |
|---|---|
| Access to the server folder's repository | your Git host |
| An SSH key that logs in as root | its public half in `ssh_admin_keys` (host_vars), applied by `hostkit host <server-folder> --tags ssh` |
| The server's backup access | the password manager, copied into the secrets file `$HOSTKIT_SECRETS` (default `~/.config/hostkit/secrets.env`; layout in [secrets.env.example](secrets.env.example)) |
| The tools | git, ssh, Docker (for the checks), dig, and hostkit (`uv tool install`, which brings Ansible and its collections) |

Check a machine: `hostkit operator-check <server-folder>`.
It reports each of these as ok or missing, and prints no secret.

## Adding an operator

1. They send their **public** key (`~/.ssh/id_ed25519.pub`).
2. Add it to `ssh_admin_keys` in the server's host_vars, commit, and apply:
   `hostkit host <server-folder> --tags ssh`.
3. Give them access to the repository on your Git host.
4. Share the server's backup access with them in the password manager.
5. They install hostkit, clone the repository, fill their secrets file from
   the password manager, and run `hostkit operator-check <server-folder>`.
   `hostkit check-backup-access` proves their copy opens the backup.

## Removing an operator (or a lost laptop)

1. Move their key from `ssh_admin_keys` to `ssh_revoked_keys` (the key's
   comment is enough), commit, apply `hostkit host <server-folder> --tags ssh`: it is removed
   from root's authorised keys.
2. Remove their Git host access and their share in the password manager.
3. Whatever they could read, they may have kept. Root sees every env file, so
   if they left on bad terms, change:
   - the backup's access: a new storage application key (in
     `infra/backup.env` on the server) and a new restic password (`restic
     key add`, then `restic key remove` the old one; the server keeps it in
     `infra/backup.restic-password`). Update the password manager and each
     remaining operator's secrets file, then prove it with
     `hostkit check-backup-access`;
   - the registry token, the SMTP login, the uptime-monitor key;
   - the apps' credentials that work from outside the server (your own list
     of such credentials).

## Break-glass: when the usual machine or key is gone

In order of preference:

1. **The break-glass key.** A dedicated SSH key whose private half exists
   only in the password manager, listed in `ssh_admin_keys` like any other.
   From any machine: take it out of the password manager, use it, and delete
   the local copy.
2. **The provider's console** (its customer panel, a VNC console). Root's password
   works there only; SSH refuses passwords. Log in, add a key to
   `/root/.ssh/authorized_keys`, then put the server back in order with
   `hostkit host <server-folder> --tags ssh`. The provider login (with its second factor) and
   root's password belong in the password manager.
3. **The server itself is lost:** rebuild it from the backup
   ([rebuild-server.md](rebuild-server.md)). That needs only your Git host and the
   password manager.

## A new machine

1. Install the tools and hostkit.
2. Clone the repository; copy [secrets.env.example](secrets.env.example) to
   `$HOSTKIT_SECRETS` (outside any repository, `chmod 600`) and fill it from
   the password manager.
3. Add the machine's public key as above (an existing operator, or the
   break-glass key, applies it).
4. `hostkit operator-check <server-folder>` until it says
   Ready.
