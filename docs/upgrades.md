# Upgrading what hostkit pins

Nothing hostkit installs updates itself: Ubuntu's are checked and emailed,
and installed when you run `hostkit-update now` (below). Every other version is pinned, either in hostkit or in your server folder.
Moving a pin in your server folder is a change like any other: a pull request,
CI, then a deploy. There are no update bots on purpose: you check yourself.

## When to look

- **The weekly image scan** (`hostkit-security images`) lists Critical and High
  flaws that have a fix, per image. If a platform image is listed (nginx,
  Caddy, an engine, MinIO), update its pin. An app's image is its team's.
- **The monthly update email** lists what Ubuntu installed. Docker and
  Netdata are held, so they never appear there.
- **A security advisory** for one of the pins below.
- **Every few months anyway:** Grype, Netdata, Docker and the CI tools.

## What is pinned

| What | The pin | Where | Apply with |
|---|---|---|---|
| nginx, Caddy | image tag and digest | `defaults.yml`: `edge.nginx_image`, `edge.caddy_image` | `hostkit deploy <server-folder> -e hostkit_stacks=edge` |
| MSSQL, MongoDB, Redis, PostgreSQL, MinIO | image tag and digest | `defaults.yml`: `services.engines.<name>.image` | `hostkit deploy <server-folder> -e hostkit_stacks=services` |
| Docker | five apt package versions, held | `roles/docker/defaults/main.yml`: `docker_packages` | `hostkit host <server-folder> --tags docker` |
| Netdata | apt version, held | `roles/monitoring/defaults/main.yml`: `monitoring_netdata_version` | `hostkit host <server-folder> --tags monitoring` |
| Grype (image scanner) | release and its sha256 per architecture | `roles/security/defaults/main.yml`: `security_grype_*` | `hostkit host <server-folder> --tags security` |
| restic, msmtp, fail2ban and other Ubuntu packages | not pinned | Ubuntu's security updates | `hostkit-update now [--reboot]` on the server, when the update emails say so |
| CI tools | image tags and versions | your repository's CI workflow | the pull request itself |
| Apps' images | moving references (`:main`) | each app's `compose.yml` | the app team's build, then `hostkit up <app> --pull always` |

Pins inside hostkit (`defaults.yml`, the roles' defaults) move with a new
hostkit release: install it, set `hostkit_version` in the server folder to
match, and deploy. A server's `hostkit:` settings or host_vars can override any
of these for that server alone, without waiting for a release.

## An image (nginx, Caddy, an engine)

1. Find the new tag's digest:
   ```bash
   docker buildx imagetools inspect postgres:18-alpine --format '{{.Manifest.Digest}}'
   ```
2. Replace tag and digest together: for a server alone in its `hostkit:` settings,
   for every server in hostkit's `defaults.yml` (`<image>:<tag>@sha256:<digest>`). A moved tag alone changes nothing,
   because the digest decides what starts.
3. Render and commit the result with the change:
   `hostkit render <server-folder>`.
4. `hostkit validate <server-folder>`: for nginx this runs `nginx -t` and the edge
   test with the new image.
5. After the pull request is merged, deploy the one stack. Its containers are
   recreated: a few seconds without the edge, or without that engine for
   every app that uses it.

**A new major version of an engine** (PostgreSQL 18 → 19, MongoDB 8.0 → 8.2,
SQL Server 2022 → 2025, Redis 7 → 8) can change the data format. Rehearse it
first on a copy restored from the backup ([rebuild-server.md](rebuild-server.md#a-rehearsal-copy)). Follow the engine's upgrade notes, for example
`pg_upgrade` or a dump and restore for PostgreSQL, and MongoDB's
`featureCompatibilityVersion`.

**MinIO** has no default image: upstream stopped publishing images. Pin the
one you chose in `hostkit.services.engines.minio.image`
([services.md](services.md#minio)); a newer release has to be built or
mirrored there first.

## Docker

The five packages go together, at versions published for Ubuntu 24.04
(`apt-cache madison docker-ce` on the server lists them). Change
`docker_packages`, merge, then apply `hostkit host <server-folder> --tags docker`. The role
upgrades the held packages and holds them again. Upgrading the engine
restarts Docker, and with it **every container**, so do it in a quiet hour.
The databases stop cleanly first.

## Netdata

Change `monitoring_netdata_version`, then apply `hostkit host <server-folder> --tags monitoring`.
Afterwards check that the alerts load and the app charts still show
(`docs/connect-via-tunnel.md` opens the dashboard). Netdata's own changelog
can move configuration. For example, the web_log histogram is in seconds
although its docs say milliseconds.

## Grype

Take a release at least two weeks old. Set `security_grype_version`, and
copy the two sha256 values (amd64, arm64) from that release's checksums
file. Then apply
`hostkit host <server-folder> --tags security` and run `hostkit-security images` once on the server.
The install refuses a download whose sha256 differs.

## Ubuntu

Nothing installs Ubuntu's updates on its own (`updates_mode: check`, since
0.4.0). The `updates` role emails instead: on the first Sunday of each month
when a pending security fix is of Ubuntu priority critical
(`updates_critical_priorities`), and every 3 months a list of every pending
update with whether a reboot would follow. Install at a time you pick, on the
server: `hostkit-update now` (never reboots; says when a reboot is needed), or
`hostkit-update now --reboot`. It emails what changed; held packages are left
alone. After a reboot the boot report says whether every stack came back
([operations.md](operations.md#after-a-reboot)). `updates_mode: install` keeps
0.3's monthly install window instead ([the role](../src/hostkit/ansible/README.md#updates-rolesupdates)).

A new Ubuntu release is a change to hostkit itself, not an update. The server
contract names Ubuntu 24.04 (`bootstrap_os` in hostkit's `bootstrap.yml`), and the
Docker pins are built for it.
