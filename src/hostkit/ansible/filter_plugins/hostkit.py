"""hostkit's model: merges the settings layers, checks every app, and works out
everything the server needs — nginx sites, the certificate allowlist, the
compose overlay of each app, the shared stacks, backups, logs, uptime checks.

Used from Ansible as `{{ platform | hostkit_model(server, apps, composes, root_dir) }}`
(ansible/render.yml). Templates only print what this returns.

Inputs
  platform  hostkit's defaults.yml
  server    the server's `hostkit:` settings (host_vars), merged over platform
  apps      {app name: app.yml} from <server-folder>/apps/<app>/app.yml
  composes  {app name: `docker compose config --format json` of the app}
  root_dir  where the server keeps apps/, infra/, config/, stacks/

Output: a dict; `errors` must be empty before anything is rendered or deployed.
"""
import copy
import ipaddress
import re

ENGINES = ("mssql", "mongo", "redis", "postgres", "minio")
# app.yml `state`: running; paused (containers stopped, sites answer 503, data
# kept); down (containers removed, data emptied, credentials and env files
# kept). An app deleted from the repository is destroyed (hostkit destroy).
STATES = ("running", "paused", "down")
WILDCARD = re.compile(r"^\*\.([a-z0-9-]+(\.[a-z0-9-]+)+)$")
HOSTNAME = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
PATH = re.compile(r"^/[A-Za-z0-9._~/-]*$")
CSP_REPORT_PATH = "/.well-known/csp-report"
SIZE = re.compile(r"^(\d+(?:\.\d+)?)\s*([bkmg])b?$", re.I)
# What terminates TLS in front of nginx (edge.tls).
TLS_MODES = ("caddy", "proxy", "certs")


def merge(base, over):
    """Recursive dict merge; `over` wins. Lists and scalars are replaced."""
    if not isinstance(base, dict) or not isinstance(over, dict):
        return copy.deepcopy(over)
    out = copy.deepcopy(base)
    for k, v in over.items():
        out[k] = merge(out[k], v) if k in out and isinstance(out[k], dict) and isinstance(v, dict) else copy.deepcopy(v)
    return out


def log_settings(lg):
    """Compose `logging:` for a service from a {driver, options} setting."""
    out = {"driver": lg["driver"]}
    if lg.get("options"):
        out["options"] = {k: str(v) for k, v in lg["options"].items()}
    return out


def megabytes(value):
    """A Compose memory size (512m, 1.5g, 64M, 2gb) in MiB; None if it is not one."""
    m = SIZE.match(str(value).strip())
    if not m:
        return None
    return float(m.group(1)) * {"b": 1 / 1048576, "k": 1 / 1024, "m": 1, "g": 1024}[m.group(2).lower()]


def mounted_images_var(service):
    """The variable `hostkit up` sets to the IDs of the images a service mounts
    (ops/hostkit.py computes the same name)."""
    return "HOSTKIT_IMAGES_" + re.sub(r"[^A-Z0-9]", "_", service.upper())


def project_name(name):
    """Compose's normalisation of a project name."""
    return re.sub(r"[^a-z0-9_-]", "", name.lower())


def fill(value, root):
    return value.replace("{root}", root) if isinstance(value, str) else value


class Model:
    def __init__(self, platform, server, apps, composes, root_dir):
        self.root = root_dir.rstrip("/")
        self.s = merge(platform, server or {})
        self.apps = apps or {}
        self.composes = composes or {}
        self.errors, self.warnings = [], []
        self.relax = self.s.get("relax", {})

    # -- helpers -------------------------------------------------------------
    def err(self, where, msg):
        self.errors.append(f"{where}: {msg}")

    def warn(self, where, msg):
        self.warnings.append(f"{where}: {msg}")

    def net(self, key):
        return self.s["networks"][key]["name"]

    def guarded(self, app, name):
        return name in self.s["guardrails"] and name not in self.relax.get(app, [])

    def engine(self, key):
        e = copy.deepcopy(self.s["services"]["engines"][key])
        proj = project_name(self.s["services"]["project"])
        e["volume"] = e.get("volume") or f"{proj}_{key}_data"
        e["env_file"] = fill(e.get("env_file") or f"{self.s['services']['env_dir']}/.env.{key}", self.root)
        return e

    # -- security headers ----------------------------------------------------
    def csp(self, sec, where, report_only=False):
        """The policy; report_only: the stricter csp.report_only version.
        Both report to the site's /.well-known/csp-report while it exists, the
        enforced one marked ?enforced: what it blocks, the other what it would."""
        c = sec["csp"]
        first = [x for zone in c.get("first_party", []) for x in (f"https://{zone}", f"https://*.{zone}")]
        # Outside sources only for the sets the app or site names (`use`).
        used = {}
        for name in c.get("use") or []:
            if name not in (c.get("sources") or {}):
                self.err(where, f"security.csp.use: no source set {name!r} "
                                f"(known: {', '.join(sorted(c.get('sources') or {}))})")
                continue
            for directive, srcs in c["sources"][name].items():
                used.setdefault(directive, [])
                used[directive] += [s for s in srcs if s not in used[directive]]
        directives = dict(c["directives"])
        if report_only:
            directives.update(c.get("report_only") or {})
        parts = []
        for directive, sources in directives.items():
            srcs = list(sources)
            if directive in c["extendable"]:
                srcs += first + used.get(directive, []) + list(c.get("extra", {}).get(directive, []))
            parts.append(" ".join([directive] + srcs))
        reports = [f"report-uri {CSP_REPORT_PATH}"] if c.get("report_only") else []
        if report_only:
            # Flags only act on an enforced policy (browsers warn otherwise).
            return "; ".join(parts + reports)
        return "; ".join(parts + list(c.get("flags", [])) + [r + "?enforced" for r in reports])

    @staticmethod
    def permissions(perms):
        def allow(v):
            return " ".join("self" if x == "self" else f'"{x}"' for x in v)
        return ", ".join(f"{k}=({allow(v)})" for k, v in perms.items())

    def headers(self, app, where, sec):
        h = []
        fa = sec["csp"]["directives"].get("frame-ancestors", [])
        if fa == ["'none'"]:
            h.append(("X-Frame-Options", "DENY"))
        elif fa == ["'self'"]:
            h.append(("X-Frame-Options", "SAMEORIGIN"))
        h += list(sec["headers"].items())
        h.append(("Permissions-Policy", self.permissions(sec["permissions"])))
        hsts = sec.get("hsts") or {}
        if hsts.get("max_age"):
            v = f"max-age={hsts['max_age']}"
            v += "; includeSubDomains" if hsts.get("include_subdomains") else ""
            v += "; preload" if hsts.get("preload") else ""
            h.append(("Strict-Transport-Security", v))
        elif self.guarded(app, "hsts"):
            self.err(where, "HSTS cannot be turned off by an app (guardrail hsts)")
        if sec["headers"].get("X-Content-Type-Options") != "nosniff" and self.guarded(app, "nosniff"):
            self.err(where, "X-Content-Type-Options must stay nosniff (guardrail nosniff)")
        h.append(("Content-Security-Policy", self.csp(sec, where)))
        if sec["csp"].get("report_only"):
            h.append(("Content-Security-Policy-Report-Only", self.csp(sec, where, report_only=True)))
        return h

    # -- one app -------------------------------------------------------------
    def check_compose(self, app, cfg, project):
        where = f"{app}/compose.yml"
        app_dir = f"{self.root}/apps/{app}"
        # The name the file itself declares (resolution would invent one from
        # the folder when it declares none).
        declared = cfg.get("x-hostkit-declared-name", cfg.get("name"))
        if declared and project_name(declared) != project:
            self.err(where, f"name: {declared} differs from the app's project {project}")
        own_networks = {k for k, v in (cfg.get("networks") or {}).items() if not v.get("external")}
        for k, v in (cfg.get("networks") or {}).items():
            if v.get("external"):
                self.err(where, f"network {k} is external: shared networks are added by hostkit from `needs` and routes")
        for name, svc in cfg.get("services", {}).items():
            w = f"{where} {name}"
            if svc.get("ports") and self.guarded(app, "no-published-ports"):
                self.err(w, "publishes ports; nginx reaches the app over the apps network (guardrail no-published-ports)")
            if self.guarded(app, "no-privileged"):
                if svc.get("privileged"):
                    self.err(w, "privileged (guardrail no-privileged)")
                if svc.get("network_mode") or svc.get("pid") == "host" or svc.get("ipc") == "host" or svc.get("devices"):
                    self.err(w, "host network/PID/IPC or devices (guardrail no-privileged)")
            for n in (svc.get("networks") or {}):
                if n not in own_networks:
                    self.err(w, f"joins network {n} that the app does not declare")
            for v in svc.get("volumes", []):
                src, kind = v.get("source", ""), v.get("type")
                if kind == "bind":
                    if "docker.sock" in src and self.guarded(app, "no-docker-socket"):
                        self.err(w, f"mounts the Docker socket {src} (guardrail no-docker-socket)")
                    elif not (src == app_dir or src.startswith(app_dir + "/")) and self.guarded(app, "mounts-in-app-dir"):
                        self.err(w, f"bind mount {src} is outside {app_dir} (guardrail mounts-in-app-dir)")
                    elif re.search(r"\.[A-Za-z0-9]{1,5}$", src) and not v.get("read_only"):
                        self.warn(w, f"single file {src} is mounted writable; mount it :ro unless the app writes it")
            if not svc.get("healthcheck") or svc["healthcheck"].get("disable"):
                self.warn(w, "no healthcheck: Netdata cannot tell when it stops working")
            for path in self.env_files_of(cfg, name, svc):
                if not path.startswith(app_dir + "/"):
                    self.err(w, f"env file {path} is outside {app_dir}")

    def app_model(self, app, raw):
        where = f"{app}/app.yml"
        a = merge(self.s["app"], {k: v for k, v in raw.items() if k in ("security", "site", "container")})
        project = project_name(raw.get("project") or app)
        cfg = self.composes.get(app)
        if not cfg:
            self.err(where, "no compose file")
            return None
        self.check_compose(app, cfg, project)
        services = cfg.get("services", {})
        routed, sites, upstreams = set(), [], {}
        for i, site in enumerate(raw.get("sites", [])):
            w = f"{where} sites[{i}]"
            hosts = site.get("hosts") or []
            if not hosts:
                self.err(w, "no hosts")
            for h in hosts:
                if not (HOSTNAME.match(h) or WILDCARD.match(h)):
                    self.err(w, f"{h!r} is not a hostname or *.domain")
            sec = merge(a["security"], site.get("security", {}))
            if not sec["filters"].get("hidden-files") and self.guarded(app, "hidden-files"):
                self.err(w, "the hidden-files filter cannot be turned off by an app (guardrail hidden-files)")
            rate = site.get("rate", a["site"]["rate"])
            routes = []
            if "/" not in (site.get("routes") or {}):
                self.err(w, "routes must include /")
            for path, r in (site.get("routes") or {}).items():
                rw = f"{w} route {path}"
                if not PATH.match(path):
                    self.err(rw, "not a plain path prefix")
                svc_name = r.get("service")
                if svc_name in services:
                    expose = [str(x).split("/")[0] for x in services[svc_name].get("expose", [])]
                    port = str(r.get("port") or (expose[0] if len(expose) == 1 else ""))
                    if not port:
                        self.err(rw, f"{svc_name} exposes {expose or 'no port'}; set `expose:` in compose (or `port:` here)")
                    elif expose and port not in expose:
                        self.err(rw, f"port {port} is not in {svc_name}'s expose {expose}")
                    routed.add(svc_name)
                elif svc_name in self.shared_services():
                    port = str(self.shared_services()[svc_name])
                else:
                    self.err(rw, f"service {svc_name!r} is neither in the app's compose nor a shared service")
                    continue
                up = re.sub(r"[^a-z0-9_]", "_", f"{app}_{svc_name}")
                upstreams[up] = f"{svc_name}:{port}"
                routes.append({
                    "path": path,
                    "upstream": up,
                    "rate": r.get("rate", rate),
                    "methods": r.get("methods", []),
                    "headers": list((r.get("headers") or {}).items()),
                })
            sites.append({
                "app": app,
                "hosts": hosts,
                "server_names": [self.server_name(h) for h in hosts],
                "body_size": site.get("body_size", a["site"]["body_size"]),
                "headers": self.headers(app, w, sec),
                "csp_report": CSP_REPORT_PATH if sec["csp"].get("report_only") else "",
                "filters": [k for k, on in sec["filters"].items() if on],
                "routes": routes,
                "uptime": [f"https://{h}{site['uptime']}" for h in (site.get("uptime_hosts") or hosts[:1])]
                if site.get("uptime") else [],
            })
        folders = {}
        for name, f in (raw.get("folders") or {}).items():
            fw = f"{where} folders.{name}"
            f = f or {}
            if not re.match(r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$", name) or ".." in name.split("/"):
                self.err(fw, "a path inside the app's folder (no .., no leading /)")
                continue
            if f.get("owner") and not re.match(r"^\d+(:\d+)?$", str(f["owner"])):
                self.err(fw, f"owner {f['owner']!r}: numeric uid or uid:gid (as the container runs)")
            if f.get("mode") and not re.match(r"^0?[0-7]{3,4}$", str(f["mode"])):
                self.err(fw, f"mode {f['mode']!r}: octal, e.g. 0750")
            folders[name] = {"path": f"{self.root}/apps/{app}/{name}", "owner": str(f.get("owner", "")),
                             "mode": str(f.get("mode", "")), "recursive": bool(f.get("recursive", False))}
        state = raw.get("state", "running")
        if state not in STATES:
            self.err(where, f"state {state!r}: one of {', '.join(STATES)}")
        if state == "down":
            # Not served at all: no site, no certificate, no uptime check.
            sites, upstreams = [], {}
        elif state == "paused":
            # Its sites answer 503 (temporarily unavailable): no app behind them.
            upstreams = {}
            for site in sites:
                site["routes"], site["uptime"] = [], []
        needs = raw.get("needs") or {}
        for engine, need in needs.items():
            if engine not in ENGINES:
                self.err(where, f"needs {engine}: not one of {', '.join(ENGINES)}")
                continue
            if engine not in self.s["services"]["enabled"]:
                self.err(where, f"needs {engine}, which this server does not run (hostkit.services.enabled)")
            for svc in need.get("services", []):
                if svc not in services:
                    self.err(where, f"needs.{engine}.services: {svc} is not in compose")
        return {
            "name": app,
            "project": project,
            "state": state,
            "dir": f"{self.root}/apps/{app}",
            "stack_dir": f"{self.root}/stacks/{app}",
            "sites": sites,
            "upstreams": upstreams,
            "needs": needs,
            "folders": folders,
            # What `hostkit provision` / `hostkit drift` read on the server (no secrets).
            "needs_json": {e: {**{k: v for k, v in n.items() if k != "services"},
                               "service": self.s["services"]["engines"][e]["service"],
                               "host": self.s["services"]["engines"][e]["service"],
                               "app_dir": f"{self.root}/apps/{app}"}
                           for e, n in needs.items() if e in self.s["services"]["engines"]},
            "overlay": self.overlay(app, a["container"], raw, cfg, routed, needs),
            "log_retention_days": raw.get("log_retention_days", self.s["edge"]["logs"]["retention_days"]),
            "backup_exclude": raw.get("backup", {}).get("exclude", []),
            "volumes": self.named_volumes(cfg, project),
            "env_files": sorted({p for n, s in services.items() for p in self.env_files_of(cfg, n, s)}),
        }

    @staticmethod
    def env_files_of(cfg, name, svc):
        declared = cfg.get("x-hostkit-env-files")
        if declared is not None:
            return declared.get(name, [])
        return [e["path"] if isinstance(e, dict) else e for e in svc.get("env_file", [])]

    def shared_services(self):
        out = {}
        for key in self.s["services"]["enabled"]:
            e = self.s["services"]["engines"][key]
            out[e["service"]] = e["port"]
        return out

    def server_name(self, host):
        m = WILDCARD.match(host)
        # One label deep, like a wildcard certificate: *.x.com matches a.x.com,
        # not x.com or a.b.x.com.
        return f"~^[^.]+\\.{re.escape(m.group(1))}$" if m else host

    @staticmethod
    def named_volumes(cfg, project):
        out = []
        for key, v in (cfg.get("volumes") or {}).items():
            out.append(v.get("name") or f"{project}_{key}")
        return out

    def overlay(self, app, container, raw, cfg, routed, needs):
        services = cfg.get("services", {})
        per = (raw.get("container") or {}).get("services", {})
        out_services, used_networks = {}, set()
        for name, svc in services.items():
            c = merge(container, per.get(name, {}))
            o = {"restart": c["restart"], "labels": {"hostkit.app": app}}
            o["logging"] = log_settings(c["logging"])
            hard = c.get("hardening")
            if hard:
                o["init"] = bool(hard.get("init"))
                if hard.get("cap_drop"):
                    o["cap_drop"] = list(hard["cap_drop"])
                if hard.get("cap_add"):
                    o["cap_add"] = list(hard["cap_add"])
                if hard.get("no_new_privileges"):
                    o["security_opt"] = ["no-new-privileges:true"]
                if hard.get("pids_limit"):
                    o["pids_limit"] = int(hard["pids_limit"])
            if c.get("mem_limit"):
                limit = megabytes(c["mem_limit"])
                if limit is None:
                    self.err(f"{app}/app.yml container {name}", f"mem_limit {c['mem_limit']!r} is not a size (512m, 1.5g)")
                else:
                    o["mem_limit"] = str(c["mem_limit"])
                    if not c.get("swap"):
                        o["memswap_limit"] = str(c["mem_limit"])
                    if c.get("node_heap"):
                        o["environment"] = {"NODE_OPTIONS": f"--max-old-space-size={int(limit * 0.75)}"}
            elif c.get("node_heap"):
                self.err(f"{app}/app.yml container {name}", "node_heap needs a mem_limit to size the heap from")
            if c.get("read_only"):
                o["read_only"] = True
                scratch = self.scratch(f"{app}/app.yml container {name}", svc, c)
                if scratch:
                    o["tmpfs"] = scratch
            else:
                self.warn(f"{app}/app.yml container {name}", "read_only: false: the service can change its own files")
            if any(v.get("type") == "image" for v in svc.get("volumes", [])):
                # Compose does not recreate a service when an image it mounts
                # changes; `hostkit up` puts the images' IDs here, so it does.
                o["labels"]["hostkit.mounted-images"] = "${" + mounted_images_var(name) + ":-}"
            nets = []
            if name in routed:
                nets.append(self.net("apps"))
            for engine, need in needs.items():
                if name in need.get("services", []) and engine in self.s["networks"]:
                    nets.append(self.net(engine))
            if nets:
                # Adding networks drops Compose's implicit default network; a
                # service that relied on it keeps it when it has siblings.
                if set(svc.get("networks") or {"default": None}) == {"default"} and len(services) > 1:
                    nets.insert(0, "default")
                o["networks"] = {n: {} for n in nets}
                used_networks.update(n for n in nets if n != "default")
            out_services[name] = o
        out = {"services": out_services}
        if used_networks:
            out["networks"] = {n: {"external": True, "name": n} for n in sorted(used_networks)}
        return out

    def scratch(self, where, svc, c):
        """/tmp and each `writable` path of a read-only service: in memory, at
        most the given size, and nothing in them can be run."""
        own = svc.get("tmpfs") or []
        own = {t.split(":", 1)[0] for t in ([own] if isinstance(own, str) else own)}
        mounted = {v.get("target") for v in svc.get("volumes", [])}
        paths = {"/tmp": c.get("tmp_size")}
        paths.update(c.get("writable") or {})
        out = []
        for path, size in paths.items():
            if not str(path).startswith("/"):
                self.err(where, f"writable path {path!r} is not absolute")
            elif megabytes(size) is None:
                self.err(where, f"writable {path}: {size!r} is not a size (16m, 256m)")
            elif path in mounted:
                self.err(where, f"writable {path} is already a volume in compose.yml (data to keep stays there)")
            elif path not in own:          # a tmpfs the compose file declares stays as it is
                out.append(f"{path}:size={size},noexec,nosuid,nodev")
        return out

    # -- server-wide ---------------------------------------------------------
    def build(self):
        enabled = self.s["services"]["enabled"]
        for key in enabled:
            if key not in self.s["services"]["engines"]:
                self.err("hostkit.services.enabled", f"unknown engine {key}")
        for key in ("nginx_image", "caddy_image"):
            if "@sha256:" not in self.s["edge"][key]:
                self.err(f"edge.{key}", "pin the image by digest (tag@sha256:…)")
        for key in enabled:
            image = self.s["services"]["engines"].get(key, {}).get("image", "@sha256:")
            if not image:
                self.err(f"hostkit.services.engines.{key}.image", "required: hostkit ships no default image for "
                         f"{key} (see docs/services.md for the options)")
            elif "@sha256:" not in image:
                self.err(f"services.engines.{key}.image", "pin the image by digest (tag@sha256:…)")
        tls = self.s["edge"].get("tls", "caddy")
        if tls not in TLS_MODES:
            self.err("hostkit.edge.tls", f"{tls!r}: one of {', '.join(TLS_MODES)}")
        if tls == "caddy" and not self.s["edge"].get("acme_email"):
            self.err("hostkit.edge.acme_email", "required")

        for app, names in sorted(self.relax.items()):
            for n in names:
                if n not in self.s["guardrails"]:
                    self.err(f"hostkit.relax.{app}", f"{n} is not a guardrail")
                else:
                    self.warn(f"hostkit.relax.{app}", f"guardrail {n} relaxed by this server")
        apps = {}
        for name in sorted(self.apps):
            m = self.app_model(name, self.apps[name])
            if m:
                apps[name] = m
        seen = {}
        for a in apps.values():
            for site in a["sites"]:
                for h in site["hosts"]:
                    if h in seen:
                        self.err(f"{a['name']}/app.yml", f"host {h} is already served by {seen[h]}")
                    seen[h] = a["name"]
        projects = {}
        for a in apps.values():
            if a["project"] in projects:
                self.err(f"{a['name']}/app.yml", f"project {a['project']} is also {projects[a['project']]}'s")
            projects[a["project"]] = a["name"]
        edge_tls = self.edge_tls(apps)
        exact = sorted(h for h in seen if not WILDCARD.match(h))
        wild = sorted(self.server_name(h) for h in seen if WILDCARD.match(h))
        edge_proj = project_name(self.s["edge"]["project"])
        services_proj = project_name(self.s["services"]["project"])
        engines = {k: self.engine(k) for k in enabled}
        return {
            "root_dir": self.root,
            "settings": self.s,
            "apps": apps,
            "sites": [s for a in apps.values() for s in a["sites"]],
            "default_headers": self.headers("-", "default server", self.s["app"]["security"]),
            "default_filters": [k for k, on in self.s["app"]["security"]["filters"].items() if on],
            "allow": {"exact": exact, "regex": wild},
            "edge": {
                "project": edge_proj,
                "stack_dir": f"{self.root}/stacks/edge",
                "caddy_data_volume": self.s["edge"]["caddy_data_volume"] or f"{edge_proj}_caddy_data",
                "caddy_config_volume": self.s["edge"]["caddy_config_volume"] or f"{edge_proj}_caddy_config",
                "networks": [self.net("edge"), self.net("apps")] + ([self.net("minio")] if "minio" in enabled else []),
                **edge_tls,
            },
            "services": {"project": services_proj, "stack_dir": f"{self.root}/stacks/services", "engines": engines,
                         "env_dir": fill(self.s["services"]["env_dir"], self.root),
                         "env_files": sorted({e["env_file"] for e in engines.values()})},
            "networks": self.s["networks"],
            "backup": {
                "engines": {k: engines[k]["service"] for k in ("mssql", "mongo", "postgres", "redis") if k in engines},
                # Caddy's certificates and state only when Caddy runs.
                "volumes": sorted(({engines["minio"]["volume"]} if "minio" in engines else set())
                                  | ({self.s["edge"]["caddy_data_volume"] or f"{edge_proj}_caddy_data"}
                                     if edge_tls["tls"] == "caddy" else set())
                                  | {v for a in apps.values() for v in a["volumes"] if v not in a["backup_exclude"]}),
            },
            "uptime": [u for s in (s for a in apps.values() for s in a["sites"]) for u in s["uptime"]],
            "logs": [{"app": a["name"], "retention_days": a["log_retention_days"]} for a in apps.values()],
            "stacks": ["services"] + sorted(apps) + ["edge"],
            "summary": {a["name"]: {"project": a["project"], "state": a["state"],
                                    "hosts": [h for s in a["sites"] for h in s["hosts"]],
                                    "services": sorted(a["overlay"]["services"]),
                                    "needs": sorted(a["needs"])} for a in apps.values()},
            "compose": {"services": self.services_compose(engines), "edge": self.edge_compose(edge_proj, edge_tls)},
            "errors": self.errors,
            "warnings": self.warnings,
        }


    # -- the edge's TLS ----------------------------------------------------------
    def edge_tls(self, apps):
        """edge.tls, edge.trusted_proxies and (certs mode) which certificate
        each site uses; sets site["cert"]."""
        e = self.s["edge"]
        tls = e.get("tls", "caddy") if e.get("tls", "caddy") in TLS_MODES else "caddy"
        proxies = []
        for c in e.get("trusted_proxies") or []:
            try:
                proxies.append(str(ipaddress.ip_network(str(c), strict=False)))
            except ValueError:
                self.err("hostkit.edge.trusted_proxies", f"{c!r} is not an address or CIDR range")
        if tls != "caddy" and e.get("ipv6"):
            self.err("hostkit.edge.ipv6", f"not supported with tls: {tls} yet (nginx listens on IPv4 there)")
        tunnel = self.edge_tunnel(tls)
        if tunnel and f"{tunnel['address']}/32" not in proxies:
            proxies.append(f"{tunnel['address']}/32")     # the tunnel is the proxy nginx trusts
        if tls == "proxy" and not tunnel and not (e.get("trusted_proxies") or []):
            self.err("hostkit.edge.trusted_proxies", "required with tls: proxy (the addresses the proxy connects from), "
                     "unless edge.tunnel is on")
        publish = e.get("publish", True)
        if not isinstance(publish, bool):
            self.err("hostkit.edge.publish", f"{publish!r}: true or false")
            publish = True
        if not publish and tls != "proxy":
            self.err("hostkit.edge.publish", f"false only with tls: proxy (a proxy on this host's edge network); "
                     f"tls: {tls} must publish its ports")
        certs = []
        if tls == "certs":
            names = {}
            for i, c in enumerate(e.get("certs") or []):
                w = f"hostkit.edge.certs[{i}]"
                hosts = [str(h) for h in c.get("hosts") or []]
                if not hosts:
                    self.err(w, "hosts: the names this certificate covers")
                    continue
                for h in hosts:
                    if not (HOSTNAME.match(h) or WILDCARD.match(h)):
                        self.err(w, f"{h!r} is not a hostname or *.domain")
                for key in ("cert", "key"):
                    f = str(c.get(key) or "")
                    if not f or f.startswith("/") or ".." in f.split("/"):
                        self.err(w, f"{key}: a file under <root_dir>/infra/certs/ (relative, no ..)")
                name = re.sub(r"[^a-z0-9.-]", "_", hosts[0])
                if name in names:
                    self.err(w, f"its first host names the same files as hostkit.edge.certs[{names[name]}]")
                names[name] = i
                certs.append({"name": name, "hosts": hosts, "cert": str(c.get("cert") or ""),
                              "key": str(c.get("key") or "")})
            if not certs:
                self.err("hostkit.edge.certs", "required with tls: certs (each site's certificate and key files)")
            for a in apps.values():
                for site in a["sites"]:
                    covering = [c for c in certs if all(self.covers(c["hosts"], h) for h in site["hosts"])]
                    if not covering:
                        self.err(f"{a['name']}/app.yml", f"no hostkit.edge.certs entry covers all of {', '.join(site['hosts'])}"
                                 " (one certificate per site)")
                    else:
                        site["cert"] = covering[0]["name"]
        return {"tls": tls, "trusted_proxies": proxies, "certs": certs, "publish": publish, "tunnel": tunnel,
                "certs_dir": f"{self.root}/config/edge/certs", "certs_source": f"{self.root}/infra/certs"}

    def edge_tunnel(self, tls):
        """edge.tunnel resolved ({image, address, env_file}), or None when off."""
        t, w = self.s["edge"].get("tunnel") or {}, "hostkit.edge.tunnel"
        enabled = t.get("enabled", False)
        if not isinstance(enabled, bool):
            self.err(f"{w}.enabled", f"{enabled!r}: true or false")
            return None
        if not enabled:
            return None
        if tls != "proxy":
            self.err(w, f"only with tls: proxy (Cloudflare terminates TLS); tls: {tls} has its own front")
        image = str(t.get("image") or "")
        if "@sha256:" not in image:
            self.err(f"{w}.image", "pin the image by digest (tag@sha256:…)")
        subnet = ipaddress.ip_network(self.s["networks"]["edge"]["subnet"], strict=False)
        address = str(t.get("address") or "")
        try:
            ip = ipaddress.ip_address(address)
            if ip.version != 4 or ip not in subnet or ip in (subnet.network_address, subnet.broadcast_address):
                raise ValueError
        except ValueError:
            self.err(f"{w}.address", f"{address!r}: an IPv4 address inside networks.edge ({subnet})")
        env_file = fill(str(t.get("env_file") or ""), self.root)
        if not env_file.startswith("/"):
            self.err(f"{w}.env_file", f"{env_file!r}: an absolute path on the server ({{root}} allowed)")
        return {"image": image, "address": address, "env_file": env_file}

    @staticmethod
    def covers(names, host):
        """Whether a certificate for `names` is valid for `host`."""
        if host in names:
            return True
        m = WILDCARD.match(host)
        if m:
            return False                  # a wildcard site needs the same wildcard
        return "*." + host.split(".", 1)[1] in names

    # -- platform stacks -------------------------------------------------------
    def logging(self):
        return log_settings(self.s["app"]["container"]["logging"])

    def resources(self, where, ceiling, minimum, priority):
        """Compose keys for a core container: its memory ceiling (if any), the
        memory the kernel keeps for it, and its OOM/CPU priority."""
        out, res = {}, {}
        for kind, v in (("limits", ceiling), ("reservations", minimum)):
            if v:
                if megabytes(v) is None:
                    self.err(where, f"memory {v!r} is not a size (512m, 1.5g)")
                else:
                    res[kind] = {"memory": str(v)}
        if ceiling and minimum and megabytes(ceiling) and megabytes(minimum) and megabytes(minimum) > megabytes(ceiling):
            self.err(where, f"memory_min {minimum} is above its memory {ceiling}")
        if res:
            out["deploy"] = {"resources": res}
        if priority.get("oom_score_adj") is not None:
            out["oom_score_adj"] = int(priority["oom_score_adj"])
        if priority.get("cpu_shares"):
            out["cpu_shares"] = int(priority["cpu_shares"])
        return out

    def services_compose(self, engines):
        svcs, vols, nets = {}, {}, set()
        for key, e in engines.items():
            svc = {"image": e["image"], "restart": "unless-stopped"}
            if e.get("clean_stop"):
                # stop-cleanly.sh waits for the database's own shutdown (see the script).
                svc["init"] = True
                svc["entrypoint"] = ["/usr/local/bin/stop-cleanly"] + list(e["clean_stop"])
                svc["stop_grace_period"] = "60s"
            if e.get("command"):
                svc["command"] = list(e["command"])
            if e.get("read_only"):
                # As for apps: its own files read-only, scratch in memory, no exec.
                svc["read_only"] = True
                svc["tmpfs"] = [f"{p}:size={s},noexec,nosuid,nodev" for p, s in (e.get("writable") or {}).items()]
            svc["env_file"] = [e["env_file"]]
            svc["volumes"] = [f"{key}_data:{e['data_path']}"]
            if e.get("clean_stop"):
                svc["volumes"].append(f"{self.root}/config/services/stop-cleanly.sh:/usr/local/bin/stop-cleanly:ro")
            # Host-local only: administrators reach engines through an SSH tunnel.
            svc["ports"] = [f"127.0.0.1:{e['port']}:{e['port']}"]
            if e.get("console_port"):
                svc["ports"].append(f"127.0.0.1:{e['console_port']}:{e['console_port']}")
            svc["healthcheck"] = copy.deepcopy(e["healthcheck"])
            svc.update(self.resources(f"services.engines.{key}", e.get("memory"), e.get("memory_min"),
                                      merge(self.s["services"].get("priority") or {}, e.get("priority") or {})))
            svc["networks"] = [self.net(key)]
            svc["logging"] = self.logging()
            svc["labels"] = {"hostkit.role": "service"}
            svcs[e["service"]] = svc
            vols[f"{key}_data"] = {"external": True, "name": e["volume"]}
            nets.add(self.net(key))
        return {"name": project_name(self.s["services"]["project"]), "services": svcs,
                "volumes": vols, "networks": {n: {"external": True, "name": n} for n in sorted(nets)}}

    def edge_compose(self, proj, tls):
        e, root, names = self.s["edge"], self.root, self.s["edge"].get("container_names") or {}
        hc = {"interval": e["healthcheck_interval"], "timeout": "5s", "retries": 3}
        ports = ["0.0.0.0:80:80", "0.0.0.0:443:443"] + (["[::]:80:80", "[::]:443:443"] if e.get("ipv6") else [])
        caddy = {"image": e["caddy_image"], "restart": "unless-stopped", "ports": ports,
                 # Certificates and its state are on the two volumes; the rest is read-only.
                 "read_only": True, "tmpfs": ["/tmp:size=64m,noexec,nosuid,nodev"],
                 "volumes": [f"{root}/config/edge/caddy:/etc/caddy:ro", "caddy_data:/data", "caddy_config:/config"],
                 "networks": [self.net("edge")], "depends_on": ["nginx"],
                 "healthcheck": {"test": ["CMD-SHELL", "wget -q -O /dev/null http://127.0.0.1:2019/config/ || exit 1"], **hc},
                 "logging": self.logging(), "labels": {"hostkit.role": "tls-edge"}}
        nets = [self.net("edge"), self.net("apps")] + ([self.net("minio")] if "minio" in self.s["services"]["enabled"] else [])
        nginx = {"image": e["nginx_image"], "restart": "unless-stopped",
                 # Unprivileged image: runs as 101, needs no capability.
                 "user": "101:1001", "group_add": [1001], "read_only": True,
                 "security_opt": ["no-new-privileges:true"], "cap_drop": ["ALL"],
                 "command": ["nginx", "-c", "/etc/nginx/hostkit/nginx.conf", "-g", "daemon off;"],
                 "expose": ["8080"], "tmpfs": ["/tmp"],
                 "volumes": [f"{root}/config/edge/nginx:/etc/nginx/hostkit:ro",
                             "/var/cache/nginx:/var/cache/nginx", "/var/log/nginx:/var/log/nginx"],
                 "networks": nets,
                 "healthcheck": {"test": ["CMD", "curl", "-fs", "http://localhost:8080/health"], **hc},
                 "logging": self.logging(), "labels": {"hostkit.role": "router"}}
        if tls["tls"] != "caddy":
            # nginx faces the visitors (or the proxy) itself: unprivileged, it
            # listens on 8080/8443 and Docker publishes 80/443 to them.
            # With publish: false (proxy mode only) the proxy runs on this host's
            # edge network and reaches nginx:8080 there: no host port at all.
            published = [("80", "8080")] + ([("443", "8443")] if tls["tls"] == "certs" else [])
            if tls.get("publish", True):
                nginx["ports"] = [f"0.0.0.0:{h}:{c}" for h, c in published] + (
                    [f"[::]:{h}:{c}" for h, c in published] if e.get("ipv6") else [])
            if tls["tls"] == "certs":
                nginx["volumes"].append(f"{tls['certs_dir']}:/etc/nginx/certs:ro")
        services = {"caddy": caddy, "nginx": nginx} if tls["tls"] == "caddy" else {"nginx": nginx}
        if tls.get("tunnel"):
            t = tls["tunnel"]
            # cloudflared connects out to Cloudflare and forwards to nginx:8080
            # (the routes are the tunnel's public hostnames, set in Cloudflare).
            # No healthcheck: the image has no shell; a tunnel that cannot start
            # (a wrong token) restarts and `hostkit up` reports it not healthy.
            services["tunnel"] = {
                "image": t["image"], "restart": "unless-stopped",
                "command": ["tunnel", "--no-autoupdate", "run"], "env_file": [t["env_file"]],
                "read_only": True, "security_opt": ["no-new-privileges:true"], "cap_drop": ["ALL"],
                "networks": {self.net("edge"): {"ipv4_address": t["address"]}}, "depends_on": ["nginx"],
                "logging": self.logging(), "labels": {"hostkit.role": "tunnel"}}
        for key, svc in services.items():
            if names.get(key):
                svc["container_name"] = names[key]
            svc.update(self.resources(f"edge.{key}", None, (e.get("memory_min") or {}).get(key), e.get("priority") or {}))
        edge_vols = {"caddy_data": e["caddy_data_volume"] or f"{proj}_caddy_data",
                     "caddy_config": e["caddy_config_volume"] or f"{proj}_caddy_config"}
        out = {"name": proj, "services": services}
        if tls["tls"] == "caddy":
            out["volumes"] = {k: {"external": True, "name": v} for k, v in edge_vols.items()}
        out["networks"] = {n: {"external": True, "name": n} for n in nets}
        return out


def plain(value):
    """The same data in builtin types. Ansible passes tagged values (str and
    dict subclasses carrying their origin); deep-copying those drags in
    Ansible's plugin loaders, which ansible-core 2.21 warns about."""
    if isinstance(value, dict):
        return {plain(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    for t in (bool, int, float, str):
        if isinstance(value, t):
            return t(value)
    return value


def hostkit_model(platform, server, apps, composes, root_dir):
    return Model(plain(platform), plain(server), plain(apps), plain(composes), str(root_dir)).build()


def hostkit_merge(base, over):
    return merge(base, over)


def hostkit_env_files(service, app_dir):
    """The env files a compose service (as written) names, with ${APP_DIR} filled in."""
    files = service.get("env_file") or []
    files = [files] if isinstance(files, (str, dict)) else files
    out = []
    for e in files:
        path = e.get("path") if isinstance(e, dict) else e
        out.append(re.sub(r"\$\{APP_DIR(:?-[^}]*)?\}|\$APP_DIR\b", app_dir, path))
    return out


def hostkit_scratch_env_files(app, sources, scratch):
    """Empty stand-ins for an app's env files, under its scratch APP_DIR (only
    those under APP_DIR: anything else is the policy's to refuse)."""
    import yaml  # Ansible depends on PyYAML
    with open(f"{sources[app]}/compose.yml") as f:
        raw = yaml.safe_load(f) or {}
    app_dir = f"{scratch}/{app}"
    return [p for svc in (raw.get("services") or {}).values()
            for p in hostkit_env_files(svc, app_dir) if p.startswith(app_dir + "/")]


def hostkit_stack_env(app):
    """The .env of an app's stack: project, files, and where its folder is."""
    return {"name": app["name"], "project": app["project"], "files": ["compose.yml", "hostkit.yml"],
            "vars": {"APP_DIR": app["dir"], "HOSTKIT_STATE": app["state"]}}


class FilterModule:
    def filters(self):
        return {"hostkit_model": hostkit_model, "hostkit_merge": hostkit_merge, "hostkit_stack_env": hostkit_stack_env, "hostkit_env_files": hostkit_env_files,
                "hostkit_scratch_env_files": hostkit_scratch_env_files}
