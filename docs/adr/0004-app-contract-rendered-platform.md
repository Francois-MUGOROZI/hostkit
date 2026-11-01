# ADR 0004 — Apps declared in app.yml; the edge, stacks and backups are rendered

- **Status:** Accepted
- **Update:** memory limits are set: every app service has a
  ceiling (default `512m`, others per service in `app.yml`) and no swap.
  App services run read-only, with `/tmp` and `writable:` paths in memory.
  The deploy has steps the list below leaves out: networks, folders and
  volumes first, and `hostkit lifecycle` (paused, emptied or removed apps)
  before `hostkit provision`; the apps and the edge then start in one `hostkit up`.
- **Date:** 2026-10-26
- **Context owner:** François
- **Supersedes:** hand-written nginx and Caddy files, per-app compose files
  and a hand-kept network list (see [ADR 0001](0001-nginx-dynamic-upstream-resolution.md))
- **Affected components:** `defaults.yml`, hostkit's Ansible playbooks
  (`render`, `deploy`, `roles/hostkit`, `filter_plugins/hostkit.py`), the server-side
  `hostkit` command, `<server-folder>/{apps,rendered}/`, every stack on the
  server (`/root/stacks/`)

## Problem

Adding an app or a domain meant editing 5–12 files by hand: compose, the
nginx site, the certificate allowlist, CSP maps, the network bootstrap list,
backup lists and docs. Copies of the same fact drifted:
- a hostname was in the allowlist but not in a `server_name`, so it served a 502;
- another was in a `server_name` but not in the allowlist, so it got no
  certificate;
- the port of every app was written only in nginx;
- backup lists were typed by hand.

Nothing could be reused on a second server without copying and editing all
of it, and the security policy lived in nginx `map`s that only nginx could
read.

## Decision

**One source per fact.**
- `defaults.yml` holds every platform default.
- A server's `hostkit:` settings change single keys of those defaults.
- Each app is `<server-folder>/apps/<app>/app.yml` (domains → services,
  security exceptions, needs) plus its own `compose.yml` (containers,
  volumes, env files, ports via `expose:`).

**Rendered, committed, checked.**
- `hostkit render` (Ansible, run locally) writes `<server-folder>/rendered/`:
  - one plain nginx file per app, with literal header values;
  - the allowlist;
  - the services and edge stacks;
  - each app's `hostkit.yml` overlay, which adds networks, hardening and logging
    without editing its compose;
  - backup lists, log rotation and the stack order.
- The files are committed, so a pull request shows the real nginx and
  Compose change.
- `hostkit validate` re-renders and fails on any difference. It also runs
  `nginx -t` and `compose config` on every stack.
- The edge test records what nginx answers for every host and probe path,
  and `hostkit validate` compares it with `edge-responses.txt`.
- The model's merge and safety checks are unit-tested.

**Guardrails.** An app cannot turn these off; only the server can relax one,
by name, and the render prints each relaxation:
- HSTS, `nosniff` and the dotfile filter;
- no published ports, no privileged or host-namespace containers, no Docker
  socket, bind mounts only under the app's folder.

**Deploy.** `hostkit deploy`, run by the operator, refuses an out-of-date
`rendered/`. It validates nginx in a throwaway container before reloading it.
It starts stacks in order:
1. the shared services;
2. `hostkit provision`: creates missing databases, users and buckets, takes an
   existing password from the app's env file, never rewrites a line, and
   checks every credential;
3. the apps;
4. the edge.

On the server each stack is `/root/stacks/<name>/` with a `.env`, so plain
`docker compose` works there.

**Drift.** `hostkit drift` runs daily and emails any difference:
- files changed since the deploy;
- containers that no longer match their files;
- env names that differ from the examples;
- our domains in env files that the server no longer serves;
- unused env files;
- credentials that fail.

**Tiers.**
- MinIO moves from the edge stack to the services stack, same volume.
- an app's uploads are served by a small static service in the app's own
  stack, read-only, so nginx mounts no app data and adding an app never
  recreates the edge.

**Edge kept as Caddy (TLS, on-demand certificates, the free way to allow
wildcard hostnames) + nginx (routing).** Evidence:
- nginx already logged the real client address for almost every request;
- the rate-limit problem was an app's server-side calls to its own public
  URL, which all arrive from one address.

The edge now trusts `X-Forwarded-For` only from Caddy's network and sends
apps one value plus an `X-Request-ID`. nginx's ACME module has no DNS-01 and
is not in our image.

## Equivalence

Before the switch, the rendered config was compared with the hand-written
one probe by probe. Every CSP and Permissions-Policy value was byte-identical,
once two intended changes were taken out:
- one `X-Forwarded-For` value instead of `client, client`;
- `X-Request-ID` passed on.

The few other differences were fixes:
- a hostname missing from the allowlist is allowed a certificate;
- a path such as `/storage` redirects to `/storage/` instead of
  `http://<host>:8080/storage/`.

## Options considered

| Option | Why not |
|---|---|
| Keep hand-written files, add a checker | Still 5–12 edits per app, and the checker would need the same model anyway |
| Docker-label discovery (Traefik, docker-gen) | Needs the Docker socket; CSP strings in every compose file |
| Caddy only, or nginx with its ACME module | Caddy-only loses nginx's rate limiting (an unofficial plugin) and the team's nginx; nginx ACME has no wildcards and is not in the image |
| Render only at deploy, do not commit | No reviewable diff; the server's real config could not be read without running the renderer |

## Consequences

- Ansible and Docker are needed on the operator's machine to render. CI does
  the same.
- Generated files are duplicated in git. CI keeps them exact.
- Project, container and volume names from before hostkit are kept through
  the server's settings (`edge.project`, `container_names`, volume names), so
  no data moved and no container changed identity.
- Memory ceilings need measuring: size each at about twice a service's peak
  (`container.services.<svc>.mem_limit`).
