# ADR 0002 — Shared database and cache engines instead of one per app

- **Status:** Accepted; backup and restore amended by [ADR 0003](0003-off-box-encrypted-backups.md); compose files and onboarding amended by [ADR 0004](0004-app-contract-rendered-platform.md)
- **Update:** the engines' compose files are now the rendered `services`
  stack (the engines are set in hostkit's `defaults.yml`). Onboarding by hand
  is now `needs` in `app.yml`, and `hostkit provision` creates what is missing
  ([`database-onboarding.md`](../database-onboarding.md)). PostgreSQL and
  MinIO are shared engines in that stack too. Redis is unchanged: every app
  still uses database 0.
- **Date:** 2026-08-17
- **Context owner:** François
- **Scope:** run one shared instance per engine on a server, with per-app
  credentials; segment network reachability per engine; back the engines up.

## Problem

When every self-hosted app brings its own database container, a server ends
up with, say, two separate MSSQL instances, two MongoDB instances and three
Redis instances. This meant:

- No backups existed for any of them.
- Onboarding a new app's data need meant standing up a whole new container,
  not just a login and a database.
- Apps connected as `sa` or as their instance's root user: no least-privilege
  boundary between an app and its own data, let alone anyone else's.
- Every app container shared one flat `apps_network` with every database and
  with the object store: a pure frontend with no legitimate reason to reach a
  database had network-level line-of-sight to all of them anyway.

## Decision

One shared instance per engine (`data-mssql`, `data-mongo`, `data-redis`,
`data-postgres`, and `minio` for object storage), each hosting multiple
per-app databases with per-app scoped credentials, replacing the per-app
containers. A server runs only the engines it lists in
`hostkit.services.enabled`.

### Redis is a partial exception

Apps typically configure Redis through three **discrete** env vars
(`REDIS_HOST`, `REDIS_PORT`, `REDIS_PASSWORD`) and do not read a
database-index field. Redis's only real multi-tenancy primitive is selecting
one of 16 logical databases per connection; since these apps select none, a
true merge into one process would need an app-code change (read `REDIS_DB`,
pass it to the client). That is outside what infrastructure can do alone.

**Accepted risk.** Redis is still consolidated into one `data-redis`
container, with one shared `requirepass`, on the basis that the apps' code
can be updated separately to read a `REDIS_DB` index. Until then every app
lands on `db0`, and apps whose keys are not namespaced can collide. This is a
tolerated risk, not an unknown one: check an app's keys before onboarding it
onto a Redis another app already uses.

## Network segmentation

Reaching one engine no longer means reaching all of them, and reaching any
engine at all requires actually needing it. `apps_network` is purely for
nginx routing. An example:

| Network | Members |
|---|---|
| `mssql_network` | `data-mssql`, `api-web` |
| `mongo_network` | `data-mongo`, `blog-api` |
| `redis_network` | `data-redis`, `blog-api`, `shop-api`, `shop-worker` |
| `minio_network` | `minio`, `nginx` (proxies directly to MinIO for a media host), `shop-api` |

One network per engine **instance**, not per database within it: a network
cannot tell which database inside a shared server a connection is destined
for, only whether the server is reachable at all. Two apps that share the
same MSSQL server share its network too; isolation between their databases is
enforced at the SQL layer (below), not the network layer.

The `needs.<engine>.services` list in `app.yml` decides which containers join
an engine's network. A pure frontend (on `apps_network` only) cannot reach
any database; a `blog-api` on `mongo_network` and `redis_network` cannot
open a TCP connection to `data-mssql` or `minio`.

## Credential model

- **MSSQL:** `sa` is admin-only, never handed to an app. Each app gets a
  server `LOGIN` mapped to a `USER` inside only its own database, `db_owner`
  scoped to that database, `guest` access revoked, and `VIEW ANY DATABASE`
  denied at the server level. Without the deny, SQL Server's default
  `public` server role lets any login see `sys.databases` for the whole
  instance (every other database's name, size, creation date), which a
  single-tenant instance never exposed.
- **MongoDB:** each app gets a database-scoped user
  (`db.createUser({..., roles: [{role: "readWrite", db: "<app_db>"}]})`), no
  shared root credential. Mongo's own auth model gives a db-scoped user no
  visibility into other databases by default, so no equivalent hardening step
  is needed.
- **PostgreSQL:** a role per app, a database owned by it, and `CONNECT`
  revoked from `PUBLIC`.
- **MinIO:** a bucket per app and a user whose policy covers that bucket only.
- **Redis:** one shared `requirepass` for the instance (see the accepted-risk
  note above).

## Options considered

| Option | Fixes the least-privilege gap | Reduces container count | Migration cost | Notes |
|---|---|---|---|---|
| **A. One instance per engine, per-app credentials** ✅ chosen | Yes | Yes | Low to moderate: data moves once | Matches what is actually needed; no new infra dependency |
| B. Managed DBaaS (cloud-hosted MSSQL/Mongo/Redis) | Yes | Yes | Higher (new vendor, cost) | A fair choice for bigger stakes; rejected here: small footprint, the server has spare capacity, and it keeps one environment to operate |
| C. Leave per-app containers, only fix credentials and networking | Yes | No | Low | Does not address the actual goal (resource waste, no backups); rejected |
| D. Kubernetes / StatefulSets | Yes | Yes | High | Full platform rearchitecture for a single-server Compose deployment; not warranted |

## Consequences

- Fewer database containers per server, and no app connects with `sa` or
  root credentials.
- A shared instance is a new correlated-failure risk (one engine going down
  now affects every app that uses it) and a larger confidentiality blast
  radius (one instance-level compromise reaches every co-located tenant's
  data, not just one app's). These are explicit trade-offs of consolidation on
  a single server, not solved. Revisit with replication or separate servers if
  traffic or stakes grow.
- Backups cover every engine from one place
  ([ADR 0003](0003-off-box-encrypted-backups.md)).
- Onboarding a new app's database is a `needs` entry in `app.yml`, never a new
  standalone compose stack.

## References

- [`database-onboarding.md`](../database-onboarding.md): operational runbook.
- [`services.md`](../services.md): which engines a server runs, and the
  MinIO image.
