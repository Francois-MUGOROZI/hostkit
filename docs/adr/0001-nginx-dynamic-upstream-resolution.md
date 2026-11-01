# ADR 0001 — Reliable app reachability behind the nginx edge

- **Status:** Accepted; implementation superseded by [ADR 0004](0004-app-contract-rendered-platform.md)
- **Update:** the decision stands; the hand-written files it names are gone.
  The shared-network bootstrap script became `hostkit networks`; the nginx image
  and the resolver are now `edge.*` in hostkit's `defaults.yml`; each app's
  site file is rendered to `config/edge/nginx/sites/<app>.conf`; the shared
  proxy include is rendered from a template in the `hostkit` role. Every
  upstream also says `keepalive 0`: nginx 1.29.7+ reuses upstream
  connections by default, and Node then answered some requests with a bare
  400. The per-app networks under "Secondary hardening" were never done:
  `apps_network` is still one flat network.
- **Date:** 2026-06-20
- **Context owner:** François
- **Scope:** two fixes — (1) app **bind address** (`HOSTNAME=0.0.0.0`), the
  primary cause; (2) nginx **dynamic upstream resolution**, for recreate
  resilience. Plus a shared-network bootstrap.

## Problem

After almost every `docker compose up` of an app stack, the edge returns
`502 upstream not available` even though the app containers are running, and
sometimes apps **swap roles** (e.g. `shop.example.com` renders the admin portal and
`admin.example.com` renders the shop). The only workaround today is
to `down`/`up`/`restart nginx` repeatedly until it happens to come good.

## Primary root cause — application bind address (confirmed on the server)

Live inspection of the running containers showed the dominant cause was **not**
nginx. The Next.js front-ends bind to `process.env.HOSTNAME`, which Docker sets
to the container id by default. That id resolves to the **first** entry in the
container's `/etc/hosts`, and since each app is multi-homed (its private network
+ `apps_network`), the "first" interface is non-deterministic per recreate.

Evidence (`/proc/net/tcp`, little-endian hex):

| App | bound to | nginx dials (`apps_network`) | result |
|---|---|---|---|
| shop-web | `172.22.0.4` (private net) | `172.20.0.4` | refused → 502 |
| blog-web | `172.20.0.3` (apps_network) | `172.20.0.3` | 200 (worked by luck) |

So whether an app came up reachable depended on which network attached first —
explaining the 502s, the "works after enough restarts", and (when an app *did*
bind `apps_network` but at an IP nginx had cached for another container) the
apparent **role swaps**.

**Fix:** set `HOSTNAME=0.0.0.0` on every Next.js front-end so it binds all
interfaces deterministically. (Node/.NET backends already bind `0.0.0.0` and are
unaffected. Some images already set this; others did not.)

A second, related hazard: `apps_network` is `external: true` in every stack. If
it is not pre-created, a stack auto-creates a project-prefixed copy and the edge
and apps split onto different networks — total resolution failure. Addressed by
a bootstrap step that creates the shared networks (`hostkit networks`) + a documented deploy order.

## Secondary cause — nginx caches upstream IPs at startup

nginx resolves the hostname in `proxy_pass http://shop-web:3000;` **once, at
config-load time**, and caches that IP for the life of the worker process. It
honours neither DNS TTL nor a `resolver` directive while the target is a bare
literal hostname. With the bind issue fixed, this remains as the reason a
**recreated** app (new IP) returns 502 until nginx reloads — addressed below.

Docker assigns container IPs from the shared `apps_network` pool **in start
order**, which is non-deterministic across recreate cycles. So:

- **502s** — nginx keeps sending traffic to the IP a container *used* to have.
- **Role swaps** — two containers exchange IPs on recreate; nginx, routing by
  stale IP, sends each host's traffic to the other container. This symptom can
  *only* be produced by stale cached IPs, which confirms the diagnosis.

The single shared, flat `apps_network` across every unrelated app widens the
reshuffle space and makes collisions more likely.

## Why the earlier fix attempt failed

The previous attempt — uncommenting `resolver 127.0.0.11` in
the shared proxy include — did not help and introduced new breakage. This is
expected and documented:

1. A `resolver` directive is **ignored** when `proxy_pass` uses a literal
   hostname. It only takes effect when the hostname is a **variable**
   (`set $u shop-web; proxy_pass http://$u:3000;`). So resolver-alone is a
   no-op against this bug.
2. Switching to the **variable** form to activate the resolver triggers a
   different class of bugs, which is almost certainly the "other issues" seen:
   - nginx **stops auto-adjusting redirect `Location` headers** (the docs:
     *"the default parameter is not permitted if proxy_pass is specified using
     variables"*). Apps that emit absolute redirects break. Our
     shared proxy include already sets `proxy_redirect off;`, compounding this.
   - **URI/path forwarding becomes manual** — query strings and path captures
     must be reconstructed with `$request_uri` / `$1$is_args$args` or routes
     silently break.
   - If the **same upstream** appears in one variable location and one literal
     location, the literal one pins the startup resolution and defeats dynamic
     resolution everywhere.

   Source: nginx-proxy-pitfalls (see References).

The variable + resolver pattern is therefore **not** the recommended fix.

## Decision (recommended)

Use nginx's **native upstream re-resolution**, which was open-sourced in nginx
**1.27.3 (mainline, Nov 2024)** and **1.28.0 (stable, Apr 2025)**. Previously a
NGINX Plus-only feature.

This keeps `proxy_pass` pointing at a **literal upstream name** (no variables),
so none of the variable-form pitfalls above apply, while nginx re-resolves the
backend hostname on a background timer and follows live container IPs.

### Required changes

1. **Bump the image** in the edge's compose file:
   `nginxinc/nginx-unprivileged:1.25-alpine` → `:1.28.2-alpine` (pin the patch).

2. **Add ONE global resolver line** to `nginx.conf` http{}. This is the only
   shared/global change — it is not per-app management, and every upstream uses
   it automatically:

   ```nginx
   resolver 127.0.0.11 valid=10s ipv6=off;   # Docker embedded DNS; ipv6=off avoids AAAA breakage
   resolver_timeout 5s;
   ```

   Note: a `resolver` is **mandatory** when any `server ... resolve` is used —
   nginx fails to start with `no resolver defined` otherwise. Dropping it is not
   an option; an upstream block *without* `resolve` simply reverts to one-time
   startup resolution (i.e. the original bug).

3. **Co-locate each app's `upstream` blocks at the top of its own
   `sites-enabled/<app>.conf`**, next to that app's server blocks — so each app
   is self-contained and there is no separate registry to maintain. The `zone`
   directive is **mandatory** for `resolve`. `proxy_pass` references the upstream
   name as a **literal** (no variables), so URI and redirect semantics are
   unchanged. Example — a full site file:

   ```nginx
   upstream shop_web   { zone shop_web 64k;   server shop-web:3000   resolve; }
   upstream shop_api   { zone shop_api 64k;   server shop-api:4000   resolve; }
   upstream shop_admin { zone shop_admin 64k; server shop-admin:3000 resolve; }

   server {
       listen 8080;
       server_name shop.example.com www.shop.example.com;
       location /     { proxy_pass http://shop_web;   include /etc/nginx/includes/proxy.conf; }
       location /api/ { proxy_pass http://shop_api;   include /etc/nginx/includes/proxy.conf; }
   }
   server {
       listen 8080;
       server_name admin.example.com www.admin.example.com;
       location /     { proxy_pass http://shop_admin; include /etc/nginx/includes/proxy.conf; }
   }
   ```

4. Keep the shared proxy include as-is (no resolver line, no variables). All existing
   hardening — CSP, rate limits, security headers, security.conf — is untouched.

### Why this is safe with the current container

- `read_only: true` is fine — `resolve`/`zone` use shared memory, not disk.
- `127.0.0.11` (Docker embedded DNS) is reachable because nginx is attached to
  user-defined networks (`edge_network`, `apps_network`).

## Options considered

| Option | Fixes root cause | Keeps nginx hardening | Migration cost | Notes |
|---|---|---|---|---|
| **A. Native upstream `resolve` (nginx 1.28)** ✅ chosen | Yes | Yes (untouched) | Low — image bump + config | Official OSS mechanism; literal `proxy_pass`, so no variable pitfalls |
| B. Variable + `resolver` (the earlier attempt) | Partially | Degraded | Low | Breaks redirects + path handling; **rejected** |
| C. Traefik, Docker-label routing | Yes (zero-touch) | No — re-implement all middleware | High | Best "compose up and forget", but rip-and-replace and lose tuned nginx config |
| D. nginx-proxy / docker-gen (regenerate + reload on Docker events) | Yes | Yes | Medium | Needs Docker socket mounted into a container (privilege/security cost); templating layer over hand-tuned configs |
| E. Static container IPs on `apps_network` | Yes | Yes | Medium | Manual IP bookkeeping; brittle, collision-prone; **not recommended** |

## Secondary hardening (optional, separate change)

- **Per-app networks** instead of one flat `apps_network`, so a reshuffle in one
  app can never reach another app's IP space. Defence-in-depth.
- Consider Traefik (Option C) only if/when zero-touch discovery becomes worth a
  deliberate migration off the hand-tuned nginx edge.

## Consequences

- `docker compose up` of any single app stack self-heals at the edge within
  `valid=10s`; no nginx restart, no role swaps, no 502 loop.
- One nginx version bump to maintain (1.28.x stable line).
- Each app's upstreams are declared at the top of its own site file —
  self-contained, nothing split across a separate registry. One global
  `resolver` line in `nginx.conf` is the only shared piece.

## References

- Dynamic DNS Resolution Open-Sourced in NGINX — https://blog.nginx.org/blog/dynamic-dns-resolution-open-sourced-in-nginx
- NGINX Upstream Resolve (syntax, `zone` requirement) — https://www.getpagespeed.com/server-setup/nginx/nginx-upstream-resolve
- nginx-proxy-pitfalls (variable/resolver pitfalls) — https://github.com/DmitryFillo/nginx-proxy-pitfalls
- nginx-proxy (Option D reference) — https://github.com/nginx-proxy/nginx-proxy
