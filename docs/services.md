# Shared services: the engines

A server can run shared database, cache and object-storage engines, one
instance of each, for all its apps. Why: [ADR 0002](adr/0002-shared-engines.md).
How an app gets a database on them: [database-onboarding.md](database-onboarding.md).

## Choosing the engines

A server lists the engines it runs in its host_vars:

```yaml
hostkit:
  services:
    enabled: [postgres, redis]       # any of: mssql, mongo, redis, postgres, minio
```

- Everything else about an engine (image, memory ceiling, health check, port)
  has a default in hostkit's `defaults.yml` under `services.engines.<name>`
  (`hostkit path` shows where it is installed). Change a key for one server in
  the same `hostkit.services.engines.<name>` place of its host_vars.
- Turning an engine off never removes its volume. The render refuses to turn
  one off while an app still has a `need` on it.
- Each engine has its own network (`mssql_network`, `mongo_network`,
  `redis_network`, `postgres_network`, `minio_network`). An app joins only the
  ones its `needs` list.
- The engines are core services: they get memory the kernel keeps for them
  under pressure (`memory_min`), last place for the out-of-memory killer and
  four times an app's CPU share. How to size them:
  [app-contract.md](app-contract.md#what-kityml-adds-to-every-service).

| Engine | Container | Default image | Pinned by digest |
|---|---|---|---|
| `mssql` | `data-mssql` | Microsoft's SQL Server 2022 | yes |
| `mongo` | `data-mongo` | MongoDB Community Server 8.0 | yes |
| `redis` | `data-redis` | Redis 7.4 (alpine) | yes |
| `postgres` | `data-postgres` | PostgreSQL 18 (alpine) | yes |
| `minio` | `minio` | none | you choose |

Moving a pinned image: [upgrades.md](upgrades.md#an-image-nginx-caddy-an-engine).

## MinIO

MinIO is the S3-compatible object store. **hostkit has no default MinIO
image.** The upstream project is archived and no longer publishes images, so
a default would be either stale or someone else's build. Enabling `minio`
without an image makes `hostkit render` stop.

Set the image in the server's host_vars, pinned by digest so a moved tag
cannot change what starts:

```yaml
hostkit:
  services:
    enabled: [postgres, minio]
    engines:
      minio:
        image: registry.example.com/storage/minio:<tag>@sha256:<digest>
```

Find the digest with
`docker buildx imagetools inspect <image:tag> --format '{{.Manifest.Digest}}'`.

### Where the image can come from

| Option | What it means | Trade-off |
|---|---|---|
| Build or mirror the last upstream release yourself | Build the last upstream source release, or copy a release image you already hold, into a registry you control | Full control and the same behaviour as today; you own security fixes from now on, and none will come upstream |
| A maintained fork | Use a fork that publishes images and keeps patching | Fixes keep arriving; you trust a new maintainer, and the fork may drift from upstream behaviour |
| Another S3-compatible server | Move apps to a different object store, outside the `minio` engine | Supported and maintained software; apps need their S3 settings changed, and hostkit's `minio` need (bucket, scoped user and policy) does not apply to it |

None of these is hostkit's recommendation: it depends on how long you expect
to run the server, who can keep an image patched, and how much the apps rely
on MinIO-specific behaviour.

### The risk

Upstream stopped publishing images and archived the project, so:
- the image you pin will not get upstream security fixes;
- the weekly image scan (`hostkit-security images`) will list its flaws once a fix
  exists somewhere else, and nobody will ship it to you;
- a registry that deletes the old image breaks the next rebuild. Keep your copy
  in a registry you control, and keep the digest pinned.

Plan an exit: a dated review of the option you chose, and the buckets'
contents are in the backup (the MinIO volume, IAM included) whichever
engine takes over.
