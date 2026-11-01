# Apps on a server: `app.yml`

Every app on a server is a folder under `<server-folder>/apps/<app>/` (the server folder lives in your own repository):

| File | What it is |
|---|---|
| `app.yml` | The contract: which domains go to which service, security exceptions, what the app needs (databases, buckets). |
| `compose.yml` | The app's containers, volumes and env files, as plain Compose. Paths on the server use `${APP_DIR}` (= `<root>/apps/<app>`). |
| `*.example` | The names (never values) of each env file the app reads on the server. |
| other files | Shipped next to `compose.yml` on the server: only the folder's top-level regular files (no subfolders, no dotfiles; `app.yml`, `README.md` and `*.example` stay behind). A container gets one through Compose `configs:` (`file: ./files-site.conf`): a bind mount of it is outside `${APP_DIR}`, which the mounts guardrail refuses. |

From these and hostkit's `defaults.yml` (`hostkit path` shows where it is installed) hostkit renders everything else:
- the app's nginx file;
- the certificate allowlist;
- `hostkit.yml`, which adds networks, hardening and logging to the app's
  containers without editing `compose.yml`;
- the backup lists;
- the uptime-check list.

You never edit the rendered files (`<server-folder>/rendered/`). You
change `app.yml` or `compose.yml`, render, review the diff, and deploy:

```bash
hostkit render <server-folder>              # writes rendered/, local only
git diff <server-folder>/rendered           # the exact nginx/Compose change
hostkit deploy <server-folder>              # [-e hostkit_stacks=<app>]
```

- `-e hostkit_stacks=<app>` only limits which stacks `hostkit up` starts. The files,
  the nginx and Caddy reload, `hostkit lifecycle` and `hostkit provision` still run
  for the whole server.
- Keys hostkit does not know, misspelt ones included, are ignored without an
  error. Check that the rendered diff shows the change.

`hostkit validate <server-folder>` re-renders and fails if `rendered/` was not committed with
the change. It also checks the edge's answers per host against
`edge-responses.txt`. Run it in your repository's CI on every pull request.

## A complete example

```yaml
# <server-folder>/apps/shop/app.yml
project: shop                      # Compose project name (default: the folder name)
site: {body_size: 20M}             # every site's default below; a site's own value wins

sites:                             # one nginx server block each
  - hosts: [shop.example.com, www.shop.example.com]
    uptime: /                      # optional: outside check of https://<first host>/
    routes:                        # path prefix -> service; "/" is required
      /: {service: shop-web}       # port: the service's `expose:` in compose.yml
      /api/: {service: shop-api, rate: api}
  - hosts: ["*.shops.example.com"] # wildcard: one level (a.shops…, not shops… or a.b.shops…)
    body_size: 50M
    routes:
      /: {service: shop-web}
      /files: {service: shop-files, rate: none, methods: [GET, HEAD],
               headers: {Cache-Control: "public, max-age=86400"}}

security:                          # changes to the platform's security headers
  csp:
    first_party: [example.com]     # https://example.com https://*.example.com on script/style/img/font/connect/frame
    extra:
      script-src: [https://js.stripe.com]
      frame-src: [https://js.stripe.com]
  permissions: {payment: [self]}   # one feature; every other stays denied

needs:                             # shared engines and object storage
  postgres:
    services: [shop-api]           # these containers join postgres_network
    database: shop
    user: shop_app
    env: [{file: .env.api, url: DATABASE_URL}]
  redis:
    services: [shop-api]
    env: [{file: .env.api, password: REDIS_PASSWORD}]
  minio:
    services: [shop-api]
    bucket: shop
    env: [{file: .env.api, access_key: S3_ACCESS_KEY_ID, secret_key: S3_SECRET_ACCESS_KEY}]

container:                         # changes to what hostkit.yml adds
  mem_limit: 768m                  # every service of the app (default 512m)
  services:                        # one service; wins over the app's
    shop-api: {mem_limit: 1g}
    shop-web: {node_heap: true, writable: {/app/.next/cache: 128m}}  # Node 18 heap; scratch in memory
    shop-mail: {hardening: {cap_add: [SETUID, SETGID]}}  # starts as root, then switches user
    shop-legacy: {hardening: false} # only if the image cannot run without capabilities

folders:                           # server folders the containers write to
  uploads: {owner: "1000:1000", mode: "0750"}   # as the image runs (numeric uid:gid)

log_retention_days: 180            # this app's nginx logs (server default: 90)
backup: {exclude: [shop_cache]}    # named volumes not worth backing up
```

## Fields

### `sites`

| Field | Meaning | Default |
|---|---|---|
| `hosts` | Hostnames of one server block; `*.domain` for one level of subdomains | required |
| `routes` | `path: {service, port?, rate?, methods?, headers?}`; the path is a plain prefix; `service` is a service of this app's compose or a shared one (`minio`) | `/` required |
| `rate` | Request-rate tier for every route: `web`, `api`, `auth`, `none` ([values](edge.md#request-rate)) | the app's `site.rate`, else `web` |
| `body_size` | Largest request body (uploads) | the app's `site.body_size`, else the server's (`100M`) |
| `security` | Same keys as the app's `security`, for this site only | — |
| `uptime`, `uptime_hosts` | Path (and hosts) for outside uptime checks | none |

`site:` at the top of `app.yml` sets `rate` and `body_size` for all the app's
sites. How routes match, and what `methods` does:
[edge.md](edge.md#routes).

Adding a domain is one line under `hosts`. The same line produces the nginx
`server_name` and the certificate allowlist entry, so the two cannot drift
apart. DNS can point at the server after the deploy
([edge.md](edge.md#a-new-domain)). A hostname belongs to one site of one
app: the render refuses a second. On a server with `edge.tls: certs`, a new
host also needs a certificate entry covering it in the server's
`hostkit.edge.certs` ([edge.md](edge.md#certs)); the render says which site lacks
one.

### `security`

The platform defaults (`app.security` in `defaults.yml`) are today's
policy for every site:
- a CSP naming no outside source until the app or site opts into one, plus
  a stricter version that is only reported on;
- every powerful browser feature denied, and no framing;
- HSTS for a year, subdomains included (`preload` only when the domain's
  owner asks);
- `nosniff`, `Referrer-Policy`, `COOP`;
- four request filters (dotfiles, `/backup`-like folders, secret files at
  the root, TRACE).

What each does to a request: [edge.md](edge.md) (the
[headers](edge.md#what-the-edge-adds-and-removes), [CSP](edge.md#csp),
[HSTS](edge.md#hsts), [filters](edge.md#request-filters)).

An app or a site changes single keys:

| Key | Example |
|---|---|
| `csp.first_party` | `[example.com]` |
| `csp.use` | `[google-maps, google-fonts]`: named sets of outside sources ([the sets](edge.md#outside-sources)) |
| `csp.extra.<directive>` | `script-src: [https://cdn.example.org]` (wildcards like `https://*.x.com` are CSP syntax) |
| `csp.report_only.<directive>` | `connect-src: ["'self'", "https://api.example.org"]`; `report_only: null` sends no report-only header |
| `csp.directives.frame-ancestors` | `["'self'"]` → also `X-Frame-Options SAMEORIGIN`; an origin → no `X-Frame-Options` |
| `permissions.<feature>` | `camera: [self]`, `payment: ["https://pay.example.org"]` |
| `hsts.preload`, `hsts.include_subdomains` | `true` / `false`, per app or site |
| `headers` | `Referrer-Policy: no-referrer` |
| `filters.<name>` | `ops-dirs: false` when an app has a real `/logs` route ([names](edge.md#request-filters)) |

**Guardrails.** An app cannot turn these off:
- HSTS (`hsts`);
- `nosniff`;
- the dotfile filter (`hidden-files`);
- the Compose rules below marked with their name.

The server can relax one guardrail for one app, by name, in its host_vars
(`hostkit.relax: {<app>: [<guardrail>]}`). Each relaxation is a warning: the
render prints it, and it is listed under `hostkit_warnings` in
`rendered/model.yml`, so it shows in the pull request's diff.

### `needs`

On deploy, `hostkit provision` makes sure each need exists on the shared engine:

| Engine | Created when missing | Credentials (`env`) |
|---|---|---|
| `mssql` | login, database, user (`db_owner`, `DENY VIEW ANY DATABASE`) | `connection_string: VAR` |
| `mongo` | user with `readWrite` on the database | `url: VAR` (`authSource` = the database) |
| `postgres` | role, database owned by it, `CONNECT` revoked from `PUBLIC` | `url: VAR` |
| `redis` | nothing (shared instance password) | `password: VAR` |
| `minio` | bucket, a user and a policy limited to it | `access_key: VAR, secret_key: VAR` |

**It only adds.**
- An existing database or user is never changed, including its password.
- When the env file of the need's first `env` entry already holds
  credentials, they are used. The other entries are not read for them.
- Otherwise a new one is generated and written into every entry's env file,
  only if the variable is not there yet. No existing line is rewritten.

On every deploy, and daily in the drift check, it also logs in with each
credential the env files hold, without printing any of them. It reports any
that fail. `services` lists which containers join the engine's network;
nothing else can reach it.

**Checks.**
- The render refuses a need for an engine the server does not run
  (`hostkit.services.enabled`), and a `services` entry that is not in
  `compose.yml`.
- `database`, `user` and `bucket` are 1 to 64 letters, digits, `_` or `-`.
  `hostkit provision` refuses other names.
- For `mssql` and `postgres`, a URL or connection string that names another
  user or database than `app.yml` is reported as a problem. Any problem
  makes `hostkit provision` fail, and the deploy stops there, before the apps
  start.

### `compose.yml` rules

hostkit reads the app's compose as Compose resolves it. It refuses an app
that:
- publishes ports (`no-published-ports`; nginx reaches the app over the
  apps network);
- runs privileged, sets any `network_mode` (`host`, `none`, `service:…`),
  uses the host's PID or IPC, or has devices (`no-privileged`);
- mounts the Docker socket (`no-docker-socket`), or anything outside
  `${APP_DIR}` (`mounts-in-app-dir`);
- uses an env file outside `${APP_DIR}`;
- declares an external network (hostkit adds the shared ones), or joins a
  network it does not declare;
- declares a `name:` other than its `project`, or has the same `project` as
  another app.

It warns about:
- a single file mounted writable (mount secrets `:ro`);
- a service without a healthcheck (Netdata cannot tell when it stops working).

A container that does not run as root can only write to a folder it owns.
Docker creates a missing bind folder as root. List such folders under
`folders:` with the uid:gid the image runs as (`docker exec <c> id`). The
deploy (`hostkit folders`) creates them and sets the owner and mode before
anything starts, and the daily drift check reports a folder whose owner or
mode changed. `recursive: true` also re-owns the files already inside.

The port nginx uses is the service's `expose:`. A folder shared by several
services is listed in each of them with its own mode (`:ro` where it is only
read).

### What `hostkit.yml` adds to every service

`restart: unless-stopped`, `init`, `cap_drop: [ALL]`, `no-new-privileges`, a
pids limit, the `journald` log driver (the system journal: 90 days, 4 GB
in all, copied off the server hourly), a memory ceiling, a read-only
filesystem with `/tmp` in memory, and the networks:
- `apps_network` for every service a route points at;
- the engine network for each service a need lists;
- the project's default network, for a service with none of its own that has
  siblings to talk to.

`container:` changes any of these for every service of the app, and
`container.services.<name>` for one service, which wins. `hardening` goes
key by key: `hardening: {cap_add: [SETUID, SETGID]}` gives back those
capabilities and keeps the rest; `hardening: false` drops all of it
(capabilities, `init`, `no-new-privileges`, the pids limit).

**Memory.** Every service gets a ceiling, `mem_limit` (default `512m`). It
is a limit, not an allocation: nothing is used until the app needs it. Size
it at about twice the service's measured peak (`docker stats`, Netdata).
- Netdata emails at 80 % of the ceiling. At the ceiling the container is
  killed and Docker restarts it; `hostkit-restarts` then emails which one, how
  often and why.
- Apps get no swap (`swap: false`): a leaking app is restarted cleanly
  instead of slowing the server down.
- .NET and Node 20+ size their heap from the ceiling by themselves. Node 18
  sizes it from the whole server, so it piles up garbage until it is killed:
  set `node_heap: true` and hostkit adds
  `NODE_OPTIONS=--max-old-space-size` at 75 % of the ceiling. That replaces
  any `NODE_OPTIONS` from the app's env file.

**Read-only.** A service cannot change its own files (`read_only: true`), so
whoever gets into it cannot drop a program there and run it. It writes to:
- its volumes and folders in `compose.yml`, unchanged: the data to keep;
- `/tmp` (`tmp_size`, default `64m`) and each `writable: {path: size}`: in
  memory, emptied at restart, counted in `mem_limit`, nothing in them can be
  run. For caches and logs (`.next/cache`, `~/.npm`).

`writable` rules:
- a path is absolute, as inside the container;
- a path that is already a volume in `compose.yml` is an error: data to keep
  stays there;
- a path the compose file already mounts as a tmpfs keeps that tmpfs as it
  is;
- `writable: {/tmp: 512m}` replaces `tmp_size` for that service.

Next.js writes `.next/cache` (image optimisation, the fetch and ISR cache):
declare it, at its path in the image (`/app/apps/web/.next/cache` in a
monorepo build). A missed path shows in the app's log as a read-only error,
such as `EROFS: read-only file system`, or `ENOENT` on `mkdir .next/cache`
from Next.js. To find a service's paths, run it once without `read_only`
(locally, for example), then `docker diff <container>` after it has worked
for a while: it lists what the container wrote in its own files.

`read_only: false` turns it off for one service; the render lists every such
service. A script can still be fed to the app's own interpreter: the
capabilities, no root and the egress block cover that.

**Serving another image's files.** A single-page app whose image only holds
its build is served by a small static server that mounts the build
read-only (`volumes: - type: image`, `image: {subpath: app/build}`), as
a `shop-dashboard` service would. Compose does not recreate a service when an image it
mounts changes; `hostkit up` pulls such images like the service's own and puts
their IDs in a label, so a newer one does.

The shared engines, MinIO, Caddy and nginx are the core. The engines have
their own memory ceiling (`services.engines.<engine>.memory`: MSSQL `3g`,
MongoDB `1g`, Redis `768m`, Postgres `512m`); MinIO, Caddy and nginx have
none. All of them get memory the kernel keeps for them under pressure
(`memory_min`), last place in line for the out-of-memory killer, and four
times an app's CPU share when the CPU is contended (`services.priority`,
`edge.priority` in `defaults.yml`).

## Apps in their own repository

An app team can keep its contract in its own repository: a folder (say
`deploy/`) holding `compose.yml` and an `app.yml` that declares what the app
needs (`needs`, `security`, `container`). The server's
`apps/<app>/app.yml` then pins it and adds what belongs to the server, such
as domains, project name and limits. An example:

```yaml
# <server-folder>/apps/shop/app.yml
project: shop
source:
  git: git@github.com:example/shop.git
  ref: 880829b                     # a commit or tag; never a moving branch
  path: deploy
sites:
  - hosts: [shop.example.com]
    routes: {/: {service: shop-web}}
```

Render fetches the repository at `ref` into `hostkit_sources_dir` (by default
`~/.cache/hostkit/sources/<host>` on your machine) and merges this file over the
repository's `app.yml`; the server's file wins key by key. It keeps a copy of
the folder in `rendered/stacks/<app>/source/`, with `source.lock`. Deploy
ships that copy. `hostkit validate` renders from it (`-e hostkit_sources_offline=true`), since
CI often cannot read the app's repository; a render on your machine can do the
same. Updating the app's deployment is a one-line change of `ref`, reviewed
like any other. The env-file examples stay in the server's `apps/<app>/`.

## Apps without a domain

Workers and internal services are services with no route. They get the same
`hostkit.yml` (hardening, limits, logs, networks from `needs`), and their
healthcheck raises Netdata's container alerts.

## On the server

```
<root>/apps/<app>/        env files and data folders (never in git)
<root>/stacks/<app>/      compose.yml, hostkit.yml, .env (project, files, APP_DIR), needs.json
```

`cd <root>/stacks/<app> && docker compose ps|logs -f` works as usual: the
`.env` there names the project and both compose files. Start an app with
`hostkit up <app>`, not `docker compose up -d`. Plain Compose ignores the app's
`state` (it starts a paused or down app), and leaves the `HOSTKIT_IMAGES_*`
variables unset: a service that mounts an image gets an empty
`hostkit.mounted-images` label. The `hostkit` command on the server (`hostkit status`,
`hostkit up <app>`, `hostkit provision --check`, `hostkit drift`) is described in
[the Ansible reference](../src/hostkit/ansible/README.md#apps-and-the-edge-roleskit).

nginx keeps one access log and one error log per app,
`/var/log/nginx/<app>.access.log` and `<app>.error.log`. They rotate daily
and are kept 90 days (`log_retention_days` per app). What a line holds and
how to read it: [edge.md](edge.md#logs).

## Pausing, emptying or removing an app

Set in the repository and applied by the deploy, like everything else:

| | `state: paused` | `state: down` | app deleted from the repository |
|---|---|---|---|
| Containers | stopped, kept | removed | removed |
| Its sites | answer 503 (temporarily unavailable), `Retry-After: 3600` | not served | not served |
| Data (folders it writes, volumes, its databases, its buckets) | kept | **emptied** | **deleted** |
| Database users, passwords, storage keys, env files | kept | kept | **deleted** |
| Back with `state: running` | as it was | empty, same credentials | add it again: new |

- Default `state: running`.
- **Deleting data needs the app's name.** A deploy that would empty or destroy
  an app refuses, before installing anything, until it is run with
  `-e hostkit_confirm_remove=<app>[,<app>]`.
- A final backup comes first: every database dump plus the app's folders and
  volumes, tagged `hostkit-final` and `app:<app>` and kept 180 days
  (`backup_final_keep_days`) whatever the nightly retention. The nightly
  backups hold the app's data for their own retention too.
- Redis: every app shares one Redis database, so its keys are left.
- Remove the app's hosts from DNS once it is down or destroyed.
