# The edge: Caddy and nginx

Every request to an app passes two containers first: Caddy, which holds the
certificates, and nginx, which routes. This page says what each does to a
request, what the app receives, and what each status code means when
something goes wrong. Caddy is the default; another proxy in front, or
certificate files you supply, can take its place
([what terminates TLS](#what-terminates-tls)).

Everything here is rendered from `defaults.yml`, the server's
`hostkit:` settings and each `app.yml`. The result is committed in
`<server-folder>/rendered/config/edge/`, so the real configuration can
be read without the server. How to change an app's part is in
[app-contract.md](app-contract.md).

## What terminates TLS

`hostkit.edge.tls` in the server's settings chooses what sits in front of nginx.
nginx stays the router in every mode: sites, routes, headers, limits and logs
do not change.

| `edge.tls` | In front of nginx | Ports on the host | Certificates |
|---|---|---|---|
| `caddy` (default) | Caddy | Caddy: 80, 443 | Let's Encrypt, on first use (`edge.acme_email` required) |
| `proxy` | another proxy: a CDN, a tunnel (`edge.tunnel` runs one), a load balancer | nginx: 80 (none with `edge.publish: false`) | the proxy's |
| `certs` | nothing: nginx terminates TLS | nginx: 80, 443 | files you supply (`edge.certs`) |

Changing the mode:

1. `hostkit render <server-folder>`, review and commit `rendered/`;
2. `hostkit deploy <server-folder>`: the new config and certificates are
   tested first; then the edge is recreated at once, before any other stack,
   so the old front (Caddy, or nginx's published ports) never runs with the
   new mode's config. Expect a few seconds without the edge. Caddy's
   container is removed; its volumes are kept, so going back to `caddy`
   keeps its certificates;
3. `hostkit host <server-folder> --tags security,backup`: the backup list
   (Caddy's data volume only in `caddy` mode) and the certificate expiry
   check (only in `certs` mode) follow the mode only after this.

### `edge.trusted_proxies`

The addresses (CIDR ranges) of the proxies in front of the server, trusted
to say who the visitor is (`X-Forwarded-For`) and which scheme and port they
used (`X-Forwarded-Proto`, `X-Forwarded-Port`). Nobody else is believed.

```yaml
hostkit:
  edge:
    trusted_proxies: [173.245.48.0/20, 2400:cb00::/32]   # e.g. a CDN's published ranges
```

- `caddy`: optional, for a CDN in front of Caddy. Caddy keeps the CDN's
  `X-Forwarded-For` (its `trusted_proxies` option) and nginx trusts the same
  ranges, so the logs and the rate limits see the visitor, not the CDN.
- `proxy`: required. Only these addresses (and localhost) may connect at
  all: nginx answers anyone else 403. Docker publishes port 80 past the
  host's firewall, so nginx does this itself.
- A Cloudflare Tunnel: hostkit runs it in the edge stack, next to nginx
  (`edge.tunnel`). cloudflared connects out to Cloudflare and reaches
  `http://nginx:8080` from a fixed address on the edge network, which nginx
  trusts on its own (no `trusted_proxies` entry needed):

  ```yaml
  hostkit:
    edge:
      tls: proxy
      publish: false
      tunnel: {enabled: true}   # address 172.23.0.250, token in <root_dir>/infra/tunnel.env
  ```

  The tunnel's token never goes in the server folder: write
  `TUNNEL_TOKEN=<token>` (Cloudflare Zero Trust > Networks > Tunnels) into
  `<root_dir>/infra/tunnel.env` on the server, mode 600, before the deploy
  (the deploy stops before changing anything when the file is missing). Each
  public hostname of the tunnel points at `http://nginx:8080`. The settings
  are `image` (pinned by digest), `address` and `env_file`
  ([defaults.yml](../src/hostkit/defaults.yml)). The container has no
  healthcheck (the image has no shell): one that cannot connect, a wrong
  token for instance, keeps restarting and `hostkit up` reports it.

  `publish: false` leaves nginx without a host port: the tunnel reaches it
  over the edge network, and nothing on the server answers from outside,
  firewall or not (Docker's published ports skip ufw). Only `proxy` mode
  accepts it; `caddy` and `certs` must publish theirs. Pair it with
  `firewall_allow_tcp` limited to the SSH port in the host_vars, since nothing
  needs 80 or 443 open. `hostkit check-server` then finds no web port at the
  server's address: expected, the sites answer only through the tunnel.

  Moving a tunnel you started yourself into hostkit without a gap: Cloudflare
  spreads the traffic over every connector of a tunnel, so give hostkit's a
  different address (`address: 172.23.0.251`), deploy, check the new
  connector in Cloudflare, then stop the old container. Keep the old
  address in `trusted_proxies` until it is gone.
- Another proxy on the same host: run it yourself as a container on the edge
  network at a fixed address connecting to `http://nginx:8080`, and trust
  that address (`trusted_proxies: [172.23.0.250/32]`). hostkit did not start
  it, so `hostkit drift` reports it; name it in `drift.ignore` (a glob
  matched against the whole container name, e.g. `container proxy-*` for
  Compose's `proxy-proxy-1`). The hourly security watch reports it too ("a
  container hostkit did not start"), once a day while it runs: it has no
  setting to leave one out.

  Avoid trusting a Docker gateway address instead (a proxy running on the
  host, reaching nginx through the published port, arrives from one, e.g.
  `172.20.0.1`): every process on the host and every container that
  reaches the port through the gateway would be trusted too.
- `certs`: optional, for a CDN in front that connects with your origin
  certificate.

### `proxy`

```yaml
hostkit:
  edge:
    tls: proxy
    trusted_proxies: [203.0.113.0/24]
```

The proxy sends plain HTTP to port 80 with the visitor's address in
`X-Forwarded-For`. nginx takes the last address the proxy added
(`real_ip_recursive off`), so a visitor cannot pass one of their own. The
scheme comes from the proxy's `X-Forwarded-Proto`: a request the visitor
made over plain HTTP (`X-Forwarded-Proto: http`) gets a 301 to HTTPS. The
certificate allowlist (`/caddy/ask`) is not rendered.

### `certs`

```yaml
hostkit:
  edge:
    tls: certs
    certs:
      - {hosts: [example.com, "*.example.com"], cert: example.com/fullchain.pem, key: example.com/privkey.pem}
      - {hosts: [shop.example.org], cert: shop/fullchain.pem, key: shop/privkey.pem}
```

- **The files** live on the server under `<root_dir>/infra/certs/`, named
  relative to it. Symlinks are followed, so certbot's `live/<name>/` works.
  hostkit does not obtain or renew certificates: use certificates you
  bought, a CDN's origin certificates, or certificates from DNS-01 on
  another machine.
- **Every site** needs one entry whose `hosts` cover all of the site's
  hosts. `*.example.com` covers one level (`shop.example.com`); a wildcard
  site needs the same wildcard entry. The render refuses a site no entry
  covers.
- **The deploy** copies the files into the edge's own certificate folder,
  `<root_dir>/config/edge/certs/` (as `<first host>.crt` and `.key`),
  owned by root with nginx's group (1001): folder 0750, key 0640,
  certificate 0644, so nginx reads them and cannot change them, and no other
  account reads the key. A symlink inside that folder stops the deploy.
  The folder is mounted read-only into nginx. First the new set goes into a separate
  staging folder and nginx tests it with the new config, as nginx's user
  (`nginx -t`: every file readable, every key matching its certificate). A
  missing file, an unreadable one or a mismatched pair stops the deploy
  before the live edge is touched. Then the new set replaces the live one
  (the previous set is kept in `certs.previous`) and nginx reloads.
- **Replacing a certificate:** put the new files in place and run
  `hostkit deploy <server-folder>`.
- **Expiry:** a daily check (`hostkit-security certs`) emails when a
  certificate expires within 21 days (`security_cert_warn_days`).
- Port 80 answers each site with a 301 to HTTPS; an unknown name on 443 gets
  no certificate (the handshake is refused). HSTS is sent as in every mode.
- `hostkit validate` tests nginx with self-signed stand-ins for the files:
  the real ones exist only on the server.

`edge.ipv6: true` works only with `caddy` for now: in `proxy` and `certs`
modes nginx listens on IPv4, and the render refuses the combination.

## A request's path

This is the default mode, `caddy`. In `proxy` mode the proxy takes Caddy's
place and nginx publishes port 80; in `certs` mode nginx publishes 80 and
443 itself.

```
visitor ── Caddy :80/:443 ── nginx :8080 ─┬─ <service>:<port>    apps_network
           TLS, certificates  routing,     └─ minio:9000          minio_network
                              headers,         (media hosts)
                              limits, logs
```

1. **Caddy** owns ports 80 and 443 on the host. It ends TLS and passes every
   HTTPS request to nginx over the edge network. Its one site is `https://`,
   for any hostname: plain HTTP never reaches nginx. Caddy keeps no access
   log.
2. **A certificate on demand.** The first HTTPS request for a name makes
   Caddy ask nginx `http://nginx:8080/caddy/ask?domain=<name>`. nginx
   answers 204 (allowed), 403 (a name it does not serve) or 400 (no name).
   Only on 204 does Caddy get a certificate from Let's Encrypt. Otherwise
   the TLS handshake fails: the visitor sees a certificate error, not a
   status code.
3. **The allowlist** (`conf.d/allow.conf`) is rendered from every app's
   `sites[].hosts`, the same lines that make nginx's `server_name`, so the
   two cannot drift apart. A wildcard is one level deep:
   `*.shops.example.com` allows `a.shops.example.com`, not
   `shops.example.com` or `a.b.shops.example.com`. Each name gets its own
   certificate on its first visit.
4. **nginx** listens on 8080, which is not published. It picks the server
   block by hostname, then the route by path, and passes the request to the
   route's service as `<service>:<port>` over `apps_network`. A media host
   (`service: minio`) goes to the shared MinIO over `minio_network`.
5. **A hostname no app serves** lands on nginx's default server, which
   closes the connection without an answer (444).

### Upstreams

Each service a route points at becomes one upstream:

```nginx
upstream shop_shop_web { zone shop_shop_web 64k; server shop-web:3000 resolve; keepalive 0; }
```

- `resolve`: nginx looks the name up in Docker's DNS again every 10 seconds,
  so it follows a recreated container to its new address without a reload
  ([ADR 0001](adr/0001-nginx-dynamic-upstream-resolution.md)).
- `keepalive 0`: one connection per request. nginx asks every app to close
  the connection (`Connection: close`). From 1.29.7 it keeps the connection
  anyway when the app's reply says `Connection: keep-alive`, which happens
  when an app relays a backend's headers. Node, told to close, then refuses
  the next request on that connection with a bare 400 (about 1 % of
  pages, fine on refresh). Reuse also races Node's
  5-second idle close, which gives 502s.
- The nginx check (`hostkit validate <server-folder> nginx`) fails any upstream
  without `keepalive 0`.

### Routes

- A route is a path prefix. `/api/` takes `/api/users`; `/files` also takes
  `/files-old`. The longest matching prefix wins, and `/` (required) takes
  the rest.
- A path is plain: letters, digits and `. _ ~ / -` only
  (`^/[A-Za-z0-9._~/-]*$`). The render refuses anything else.
- The port is the service's single `expose:` in `compose.yml`, or the
  route's `port:`.
- `methods: [GET, HEAD]` becomes `limit_except GET HEAD`: any other method
  gets 403. Allowing `GET` also allows `HEAD`.
- `headers:` adds response headers on that route only (for example
  `Cache-Control`).

## What apps receive

The request as the visitor sent it, over HTTP/1.1 on a new connection, with
these headers set by the edge (`includes/proxy.conf`; Caddy's part in
`caddy/Caddyfile`):

| Header | Value |
|---|---|
| `Host` | the hostname the visitor asked for |
| `X-Real-IP` | the visitor's address |
| `X-Forwarded-For` | the visitor's address, one value only |
| `X-Forwarded-Proto` | `https` |
| `X-Forwarded-Host` | the hostname, as in `Host` |
| `X-Forwarded-Port` | the port the visitor connected to, `443` (Caddy's `{http.request.local.port}`) |
| `X-Original-URI` | the path and query as the visitor sent them |
| `X-Request-ID` | the request's id, the same as `rid=` in nginx's log line |
| `Upgrade`, `Connection` | `Connection: upgrade` with the visitor's `Upgrade` for WebSockets; `Connection: close` otherwise |

- **The visitor's address.** Caddy passes it in `X-Forwarded-For`. nginx
  trusts that header only from Caddy's network (and localhost) and takes
  the last address in it that is not Caddy's, so an address the visitor
  adds in front is ignored. It sends apps that one address in both
  `X-Forwarded-For` and `X-Real-IP`: an app that trusts one proxy hop and
  an app that reads the first entry both get it.
- **Bodies.** nginx receives the whole request body before passing it on
  (a large one is buffered on disk under `/var/cache/nginx`), up to the
  [body size](#body-size).
- **Header names with an underscore** (`api_key`) are dropped by nginx (its
  default). Use hyphens.

An app behind the edge must be told to trust it, or it sees nginx's address
and plain HTTP:
- Express/Nest: `app.set('trust proxy', 1)` (one hop: nginx);
- ASP.NET Core: `ASPNETCORE_FORWARDEDHEADERS_ENABLED=true`;
- Laravel: `TrustProxies` (the apps network, `172.20.0.0/16` by default, or
  `*`).

## What the edge adds and removes

Added to every response of a site, error pages included
(`add_header … always`). The values come from `app.security` in
`defaults.yml`, as the app or the site changes them
([app-contract.md](app-contract.md#security)):

| Header | Default |
|---|---|
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` ([HSTS](#hsts)) |
| `Content-Security-Policy` | the base policy ([CSP](#csp)) |
| `Content-Security-Policy-Report-Only` | the stricter policy, reported only |
| `X-Frame-Options` | `DENY`, from `frame-ancestors 'none'` (`'self'` gives `SAMEORIGIN`; an origin gives none) |
| `X-Content-Type-Options` | `nosniff` |
| `Referrer-Policy` | `strict-origin-when-cross-origin` |
| `Cross-Origin-Opener-Policy` | `same-origin-allow-popups` |
| `X-Permitted-Cross-Domain-Policies` | `none` |
| `Permissions-Policy` | every listed feature denied (`camera=()`, …) unless the app grants it |
| `Retry-After` | `3600`, only while the app is paused |

Removed from the app's responses (`proxy_hide_header`):
- `Strict-Transport-Security`: the platform's applies. An app's own copy
  would come first, and browsers keep only the first.
- `X-Powered-By` and `Server`. nginx sends its own `Server: nginx`, without
  a version.

Not removed: an app's own `Content-Security-Policy` or `X-Frame-Options`
passes through next to the platform's. The browser applies both, so the
stricter wins. A header from the app cannot loosen the platform's policy;
`app.yml` can.

Redirects pass unchanged (`proxy_redirect off`): an absolute `Location`
must already say `https://` and the visitor's host, which an app that trusts
the proxy builds by itself.

nginx buffers responses (its default): a stream such as server-sent events
needs the app to send `X-Accel-Buffering: no`.

## Limits

### Request rate

Every route has a tier: `rate:` on the route, on the site, or for all the
app's sites (`site: {rate: …}` in `app.yml`). The default is `web`. The
values are server settings (`edge.nginx.rate_tiers`):

| Tier | Rate per visitor address | Burst | Concurrent requests |
|---|---|---|---|
| `web` | 30 per second | 60 | 30 |
| `api` | 15 per second | 30 | 20 |
| `auth` | 5 per minute | 5 | 10 |
| `none` | no limit | — | — |

- A tier counts a visitor's requests to every site that uses it.
- Concurrent requests are counted per visitor address across the whole
  server, against the limit of the route's tier.
- Requests above the rate but within the burst are delayed to the rate, not
  refused (no `nodelay`). Beyond the burst, nginx answers 429.
- Too many concurrent requests from one address: 429.
- Refusals are logged at `warn` in the app's error log
  (`limiting requests, excess: … by zone "web"`, `limiting connections by
  zone "perip_conn"`). Delays are not logged.

### Body size

| Where | Setting | Default |
|---|---|---|
| the server | `edge.nginx.client_max_body_size` (host_vars `hostkit:`) | `100M` |
| all of an app's sites | `site: {body_size: …}` in `app.yml` | the server's |
| one site | `body_size:` on the site | the app's |

A larger body gets 413. Set it to about twice the largest request in the site's
log (`rl=`).

### Timeouts

nginx waits up to 60 seconds to connect to an app, between two writes of the
request, and between two reads of the response
(`edge.nginx.proxy_timeouts`). They apply to the whole server; there is no
per-site setting. An app that takes longer gets the visitor a 504. A
WebSocket on which nothing comes back for 60 seconds is closed: send a ping
more often than that.

## Request filters

nginx refuses these before any route, on every site and on the default
server (`security.filters` in `defaults.yml`, files in
`includes/filters/`). A filter wins over the routes: a `/logs` route stays
unreachable while `ops-dirs` is on.

| Name | Refuses | Answer |
|---|---|---|
| `trace` | `TRACE` and `TRACK` requests | 405 |
| `hidden-files` | any path with a part starting with a dot (`/.git/config`, `/.env`, `/a/.htaccess`), except `.well-known` | 403, not logged |
| `ops-dirs` | `/backup`, `/backups`, `/bin`, `/log`, `/logs`, `/sql`, `/temp`, `/tmp` at the top, and anything under them | 403 |
| `secret-files` | a file at the root ending in `.bak`, `.backup`, `.env`, `.htaccess`, `.htpasswd`, `.ini`, `.log`, `.old`, `.sql` or `.tmp` (`/dump.sql`; not `/api/env` or `/x/dump.sql`) | 403 |

`ops-dirs` and `secret-files` ignore case. An app or a site turns one off by
name (`security: {filters: {ops-dirs: false}}`), for example for a real
`/logs` route. `hidden-files` is a guardrail and stays on.

## Logs

On the server:

| File | What |
|---|---|
| `/var/log/nginx/<app>.access.log` | every request to the app's sites |
| `/var/log/nginx/<app>.error.log` | `warn` and above: rate refusals, the app unreachable, timeouts, bodies too large |
| `/var/log/nginx/access.log` | requests no site claims (unknown hostnames: 444) |
| `/var/log/nginx/error.log` | nginx itself (`notice` and above) |
| `/var/log/nginx/csp-reports.log` | CSP reports, one JSON line each ([CSP](#csp)) |

An access line (`edge.logs.format`):

```
2026-10-29T09:12:03+00:00 shop.example.com 198.51.100.7 "GET / HTTP/1.1" 200 5123
  rl=612 rt=0.084 uct=0.001 urt=0.083 ua="172.20.0.9:3000" us=200 rid=6f1c… "https://…" "Mozilla/5.0 …"
```

(one line in the file)

| Field | Meaning |
|---|---|
| time | `$time_iso8601` |
| host | the site's hostname |
| address | the visitor's real address |
| `"request"` | method, path and query, protocol (HTTP/1.1 from Caddy) |
| status | what nginx answered |
| bytes | size of the response body |
| `rl=` | size of the request, headers and body |
| `rt=` | total time in nginx, in seconds |
| `uct=` | time to connect to the app |
| `urt=` | the app's response time |
| `ua=` | the container address that answered; `-` when nginx answered itself |
| `us=` | the app's status; `-` when no app was involved |
| `rid=` | the request's id, sent to the app as `X-Request-ID` |
| referrer, user agent | as the browser sent them |

`us=` says who answered: the same as the status is the app's answer; `-` is
nginx's own (a filter, a rate limit, a paused app, a body too large);
`502` or `504` means nginx could not reach the app or waited too long.

Logs rotate once a day, are compressed and kept 90 days
(`edge.logs.retention_days`; an app can set its own `log_retention_days`).
`edge.logs.rotate_size` (100 MB) is logrotate's `maxsize`, but it rotates
nothing sooner: Ubuntu runs logrotate only once a day. Files nothing writes
any more are deleted after 90 days. A copy goes off the server every hour with the other logs
([operations.md](operations.md#logs)).

## CSP

The base policy is `app.security.csp` in `defaults.yml`:
- scripts from the site itself, inline and `eval`;
- images and fonts from any HTTPS address, connections to any HTTPS or WSS
  address;
- no plugins (`object-src 'none'`), no framing (`frame-ancestors 'none'`),
  forms posted only to the site itself;
- `upgrade-insecure-requests` and `block-all-mixed-content`.

Six directives can be extended: `script-src`, `style-src`, `img-src`,
`font-src`, `connect-src` and `frame-src`. To each hostkit appends, in this
order, the app's `first_party` zones (`https://zone https://*.zone`), the
source sets it uses, and its `extra` sources. An app adds exactly the
origins it needs, for the app or one site; `csp.directives.<name>` replaces
a directive's list ([app-contract.md](app-contract.md#security)).

### Outside sources

Common outside services are named sets of sources (`csp.sources` in
`defaults.yml`). A site names none of them until its app or the
site lists the set in `security.csp.use`:

| Set | For | Adds |
|---|---|---|
| `google-tag-manager` | Tag Manager, Google Analytics (gtag.js) | `*.googletagmanager.com` (scripts), `www.googletagmanager.com` (frames) |
| `google-maps` | the Maps JavaScript API and embedded maps | `maps.googleapis.com`, `maps.gstatic.com` (scripts), `www.google.com` (frames: `/maps/embed`) |
| `google-apis` | Google sign-in, reCAPTCHA, Firebase's loaders | `www.gstatic.com`, `apis.google.com` (scripts), `www.google.com` (frames) |
| `google-fonts` | Google Fonts, Material Icons | `fonts.googleapis.com` (styles), `fonts.gstatic.com` (fonts) |

A source no set covers goes in `extra` (a chat widget, a CDN). An unknown name in `use` stops the render.

An example choice per site:

| Site | Sets | Why |
|---|---|---|
| `shop.example.com` | all four | Tag Manager, a map on `/contact`, Material Icons and Firebase on the admin pages |
| `login.example.com` | `google-apis` | Firebase sign-in |
| `blog.example.com` | `google-fonts` | its pages load Google Fonts |
| every other site | none | nothing from Google in its pages, its code or its CSP reports |

An embedded map or a script added later shows up as a `BLOCKED` report in the
weekly digest ([below](#the-report-only-policy)); add the set then.

This is origin-based control: it does not prove that inline or runtime-built
script is trusted. Removing `'unsafe-inline'` and `'unsafe-eval'` needs
nonce- or hash-based CSP in the applications themselves.

### The report-only policy

A stricter version goes out as `Content-Security-Policy-Report-Only`. The
directives in `csp.report_only` replace the base ones in it: scripts without
`'unsafe-eval'`, and images, fonts and connections from the site itself,
`data:` (and `blob:` for images) and the listed sources only, instead of any
HTTPS address. First-party sources, the used sets and extra sources are
appended as above. Browsers block nothing for it; they send what it would
block to the site's `/.well-known/csp-report`.

The enforced policy reports to the same address, marked `?enforced`, so a
source a site needs but does not list shows up instead of failing quietly.
The weekly digest marks those reports `BLOCKED`.

That address is nginx's own; no app is involved:
- `POST` only; any other method gets 403;
- 30 reports a minute per visitor address and host, burst 20; more get 429;
- 64 KB at most per report; larger gets 413;
- answered 204 and kept as one JSON line (time, host, address, user agent,
  report) in `/var/log/nginx/csp-reports.log`.

`report_only: null` sends no report-only header and drops the endpoint:
`/.well-known/csp-report` then goes to the app like any other path. The
weekly security digest (Mondays) sums the reports per site, directive and
blocked source.

## HSTS

Every site sends `Strict-Transport-Security: max-age=31536000;
includeSubDomains`: browsers use only HTTPS for the domain and all its
subdomains, for a year after their last visit.
- It is a guardrail: an app cannot turn it off. Only the server can relax
  it for one app (`hostkit.relax`).
- `security.hsts.include_subdomains: false` drops `includeSubDomains`, per
  app or site.
- `preload` is opt-in (`security.hsts.preload: true`), only when the
  domain's owner asks. It lets anyone submit the domain to the browsers'
  built-in list, which then binds every subdomain, also those hosted
  elsewhere, for months.
- An app's own `Strict-Transport-Security` is dropped, so the platform's is
  the only one.

## When the edge is recreated

A deploy recreates the edge's containers when their definition changes (a new
nginx or Caddy image, a mode switch, an upgrade that changes their labels).
Every site is unreachable while that happens: the old containers stop, the new
ones start, nginx first, then Caddy. Plain configuration changes do not
recreate them: nginx and Caddy reload in place, without a gap.

How long the gap lasts depends on the server: about 3 s on an idle server, and
about 12 s seen on a busy one with many sites (both measured with an HTTPS
probe every half second). Where the time goes on a given server can be read
from Docker's own timestamps while a deploy runs:

```bash
# on the server, before the deploy; Ctrl-C after it
docker events --filter label=com.docker.compose.project=edge \
  --filter event=kill --filter event=die --filter event=start --filter event=health_status \
  --format '{{.TimeNano}} {{.Actor.Attributes.name}} {{.Action}}'
```

The time between the old Caddy's `kill` and its `die` is its shutdown (Docker
waits up to 10 s for open connections to finish before it forces the stop);
between the new containers' `start` and the first answered request, their
start-up (Caddy loading its certificates, nginx resolving its upstreams).

## Status codes when debugging

Find the request in the app's access log (by time, path or `rid=`): `us=`
says whether the app answered.

| The visitor gets | `us=` | Comes from | Look at |
|---|---|---|---|
| a certificate error, no status | — (not in nginx's logs) | Caddy got no certificate: the name is not in the allowlist (not deployed, misspelt, app `down`), or Let's Encrypt cannot reach the server (DNS) | [a new domain](#a-new-domain) |
| 400, empty body | `400` | the app refused a request it could not read. Node does this before the app's code runs, so the app's own log has no trace of it. It was the symptom of reused connections before `keepalive 0` | the upstream still has `keepalive 0`; the app does not relay `Connection` headers |
| 400, nginx's page | `-` | nginx: a malformed request (for example a cookie too large) | — |
| 403 | `-` | a [filter](#request-filters) (`hidden-files` refusals are not logged), a route's `methods`, or a non-POST to `/.well-known/csp-report` | the path and method |
| 404 | `404` | the app: nginx passes every path of a served host to an app | the app's routes |
| 405 | `-` | `TRACE` or `TRACK` (filter `trace`) | — |
| 413 | `-` | a body over the site's [body size](#body-size) | error log: `client intended to send too large body` |
| 429 | `-` | over the route's [rate tier](#request-rate), or too many concurrent requests from one address | error log: `limiting requests`, `limiting connections` |
| 502, from Caddy | — (`444` in `access.log`) | a hostname nginx does not serve reached nginx, for example a `Host` other than the name the TLS connection was made for | the app's `hosts` |
| 502 | `502` | nginx could not reach the app: container stopped or restarting, not listening on `0.0.0.0`, or the connection was closed under it | `hostkit status`; error log (`connect() failed (111: Connection refused)`); [binding](#listen-on-0000) |
| 502, from Caddy | — (nothing logged) | nginx itself is down | `hostkit status` |
| 503 with `Retry-After: 3600` | `-` | the app is paused (`state: paused`) | its `app.yml` |
| 504 | `504` | the app took more than 60 seconds | error log: `upstream timed out` |

Any other status with `us=` equal to it is the app's own answer.

`hostkit validate <server-folder> edge` runs the rendered nginx locally with stub apps
and prints what each host answers per path and method, with the headers the
app would receive. Its expected output is
`<server-folder>/edge-responses.txt`.

### A new domain

1. Add the name to the site's `hosts` in `app.yml` and render. The diff
   shows it in the app's `server_name` and in `conf.d/allow.conf`.
2. `hostkit validate <server-folder> edge --update` records what nginx now answers;
   commit it with the change.
3. Deploy, then point DNS at the server. The first HTTPS visit gets the
   certificate.
4. Still a certificate error: check that `<root>/stacks/hosts.txt` on the
   server lists the name, that DNS answers the server's address, and what
   Caddy says:
   `docker logs $(docker ps -qf label=hostkit.role=tls-edge)`.

## Requirements on apps

### Listen on 0.0.0.0

Every container nginx proxies to **must listen on `0.0.0.0`**. Apps are on
several networks, and nginx reaches them over `apps_network`. Next.js
standalone images bind to `$HOSTNAME`, which Docker sets to the container
id. That resolves to one interface only, the wrong one about half the time,
which causes intermittent 502s. Every Next.js front-end therefore sets
`HOSTNAME=0.0.0.0` in its compose `environment`. See
[ADR 0001](adr/0001-nginx-dynamic-upstream-resolution.md).

### And also

- Declare the port nginx uses: one `expose:` in `compose.yml`, or the
  route's `port:`.
- Name routed services after the app (`shop-web`, not `web`). nginx finds a
  service by its name on `apps_network`, which every app's routed services
  share; two apps with the same name would split each other's traffic, and
  the render does not check it.
- Trust the edge's forwarded headers ([above](#what-apps-receive)).
- Do not pass hop-by-hop headers (`Connection`, `Keep-Alive`) from a backend
  on to its own replies.
- Answer within 60 seconds; keep a WebSocket busy more often than that.
- Leave HSTS, CSP and the other security headers to the edge; change them in
  `app.yml`.
- Log `X-Request-ID`, so a request can be followed from nginx's log into the
  app's.
- Write only where `app.yml` allows: an app's own files are read-only
  ([app-contract.md](app-contract.md#what-kityml-adds-to-every-service)).
