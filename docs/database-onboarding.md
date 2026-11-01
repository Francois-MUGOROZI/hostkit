# Database & storage onboarding

How the shared Data Platform works (the `services` stack:
`<server-folder>/rendered/stacks/services/compose.yml`, from the engines in
hostkit's `defaults.yml`), and how an app gets a database, cache or bucket on
it instead of standing up a new container. Which engines a server runs, and
the MinIO image: [services.md](services.md). Rationale:
[ADR 0002](adr/0002-shared-engines.md).

## What an app gets

A server lists the engines it runs in `hostkit.services.enabled`. Each app then
declares a need per engine, and the deploy creates the rest. An example of a
server with three apps:

| App | Engine | Database/index | Login/user |
|---|---|---|---|
| shop | PostgreSQL (`data-postgres`) | `shop` | `shop_app` |
| shop | MinIO (`minio`) | bucket `shop` | scoped S3 keys |
| blog | MongoDB (`data-mongo`) | `blog` | `blog_app` |
| api | MSSQL (`data-mssql`) | `ApiDb` | `api_app` |
| shop, blog, api | Redis (`data-redis`) | database 0, shared ([Redis](#redis)) | shared instance password |

## Access

The server's address, SSH port and user are in
`<server-folder>/hosts.yml`. Login is by SSH key only.

Nothing administrative is open to the internet: the shared engines and the
MinIO console listen on the server's `127.0.0.1` only. Connect through an SSH
tunnel, then point DBeaver, MongoDB Compass, RedisInsight or the MinIO
console at the local end:

| Service | On the server | Tunnel (`ssh -N -L …`) |
|---|---|---|
| SQL Server | `127.0.0.1:1433` | `-L 14330:127.0.0.1:1433` |
| MongoDB | `127.0.0.1:27017` | `-L 27018:127.0.0.1:27017` |
| PostgreSQL | `127.0.0.1:5432` | `-L 54320:127.0.0.1:5432` |
| Redis | `127.0.0.1:6379` | `-L 63790:127.0.0.1:6379` |
| MinIO console | `127.0.0.1:9001` | `-L 9001:127.0.0.1:9001` |
| MinIO S3 API | `127.0.0.1:9000` | `-L 9000:127.0.0.1:9000` |
| Netdata | `127.0.0.1:19999` | `-L 19999:127.0.0.1:19999` |

Use `127.0.0.1` (not the server's public address) as the host in the client,
with the local port.

MinIO's S3 API is also reachable from the internet, read-only, through a
media host (`methods: [GET, OPTIONS]` in the
owning app's `app.yml`; nginx's `limit_except GET` also lets HEAD through). Apps upload
over the internal endpoint only.

**Never run `docker compose down` in `/root/stacks/services`.** Every app's
database lives in that one stack, so it would stop all of them at once.
`hostkit up services` (or `docker compose up -d` there) recreates only the
engines whose configuration changed. To restart one engine, name it:
`cd /root/stacks/services && docker compose restart data-postgres`.

## Onboarding a new app

Declare what the app needs in its `app.yml`
([`app-contract.md`](app-contract.md#needs)). On deploy, `hostkit provision`
creates whatever is missing, following the patterns below: least privilege,
never `sa`/root. When the app's env file already holds a password, it uses
that one. Otherwise it generates one (32 letters and digits, so it needs no
escaping in a URL or connection string) and adds the connection setting to
the env file. It never rewrites an existing line, and it checks that every
credential logs in.

Below, for each engine: what `hostkit provision` does, written out as the
equivalent by hand, and the exact setting it writes. Use them for review and
for manual work; prefer `needs` and the deploy.

### MSSQL

```sql
-- on data-mssql, as sa; hostkit skips a login, database or user that exists
CREATE LOGIN [newapp_app] WITH PASSWORD = N'<password>';
CREATE DATABASE [NewAppDb];
USE [NewAppDb];
CREATE USER [newapp_app] FOR LOGIN [newapp_app];
ALTER ROLE db_owner ADD MEMBER [newapp_app];
REVOKE CONNECT FROM guest;
USE master;
DENY VIEW ANY DATABASE TO [newapp_app];
```

The setting (`connection_string: VAR`):

```
Server=data-mssql,1433;Database=NewAppDb;User Id=newapp_app;Password=<password>;TrustServerCertificate=True
```

### MongoDB

```js
// on data-mongo, as the root user, authenticationDatabase admin
db.getSiblingDB('newapp_db').createUser({
  user: 'newapp_app',
  pwd: '<password>',
  roles: [{ role: 'readWrite', db: 'newapp_db' }]
})
```

The setting (`url: VAR`). `authSource` is the app's own database, not
`admin`: a db-scoped user's auth record lives there.

```
mongodb://newapp_app:<password>@data-mongo:27017/newapp_db?authSource=newapp_db
```

### Redis

Apps share `data-redis` and its one password. `needs.redis` in `app.yml`
takes only `services` (which containers join `redis_network`) and the
variable that holds the password. There is nothing to create: hostkit checks
that the password logs in.

Every app uses database 0. An app's env file may set `REDIS_DB`, but unless
the app's code reads it, it has no effect. Per-app Redis databases and
logins would need each app to read `REDIS_DB` and `REDIS_USERNAME` first.
Until then:
- hostkit has no setting for a Redis database or user;
- `state: down` and removing an app leave its Redis keys
  ([`app-contract.md`](app-contract.md#pausing-emptying-or-removing-an-app)).

A Redis of its own for one app would need changes to hostkit's code: `needs`
accepts only the five built-in engines, and provisioning and backups are
written per engine.

### PostgreSQL

`data-postgres` (`postgres:18-alpine` by default) runs on `postgres_network`
once `postgres` is in `hostkit.services.enabled`.

```sql
-- on data-postgres, as the superuser; role and database only when missing
CREATE ROLE "newapp_app" LOGIN PASSWORD '<password>';
CREATE DATABASE "newapp_db" OWNER "newapp_app";
REVOKE CONNECT ON DATABASE "newapp_db" FROM PUBLIC;
GRANT CONNECT ON DATABASE "newapp_db" TO "newapp_app";
```

The setting (`url: VAR`):

```
postgresql://newapp_app:<password>@data-postgres:5432/newapp_db
```

### MinIO (S3-compatible object storage)

`minio` (in the services stack) is shared and needs an image you choose
([services.md](services.md#minio)). It is reached over `minio_network`.
Each app gets its own bucket and a user limited to it, never another app's
key or the root credential. hostkit runs, with `<app>` the app's folder
name:

```bash
mc mb --ignore-existing kitroot/newapp
mc admin policy create kitroot newapp-rw policy.json   # s3:* on bucket "newapp" and its objects only
mc admin user add kitroot <access-key> <secret-key>
mc admin policy attach kitroot newapp-rw --user <access-key>
```

The access key is `hostkit-<app>-` plus 8 random characters, the secret key 32
letters and digits. It writes them to the variables `needs.minio.env` names
(`access_key: VAR, secret_key: VAR`); nothing else.

The rest of the app's S3 settings are the app's own, set by hand:
`S3_ENDPOINT=http://minio:9000` (internal), `S3_BUCKET=newapp`,
`S3_FORCE_PATH_STYLE=true`. If the app mints signed URLs a browser fetches
directly, it also needs `S3_PUBLIC_ENDPOINT` set to the public media domain
nginx routes for that bucket — a signed URL is tied to the host in its
signature, so this cannot default to the internal endpoint.

## Backups & restore

The nightly `hostkit-backup` lists the databases on each engine at run time, so
a new app's database, login or bucket is backed up from the next night with
no change anywhere. MinIO buckets and IAM are backed up with the MinIO volume.
An app set to `state: down` or removed from your repository gets a final
backup first (tag `hostkit-final`, kept 180 days).
Details: [ADR 0003](adr/0003-off-box-encrypted-backups.md).

To restore one database, take its dump out of the latest nightly snapshot
(tag `hostkit-backup`; the hourly `hostkit-logs` snapshots hold no dumps) and load it
into a scratch database first (on the server):

```bash
set -a; . /root/infra/backup.env; set +a
restic snapshots --tag hostkit-backup                  # pick one, or use latest
restic restore latest --tag hostkit-backup --target /tmp/r \
  --include /var/lib/hostkit-backup/staging/postgres/shop.dump
# then e.g. pg_restore into a scratch database. Under the same staging/:
# mssql/<db>.bak, mongo/all.archive (every database), redis/dump.rdb
```

A whole server: [`docs/rebuild-server.md`](rebuild-server.md).
