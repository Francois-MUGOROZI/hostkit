#!/usr/bin/env python3
"""Records how an nginx edge configuration answers, without any real app.

Every upstream named in the configuration is replaced by a stub container
(hostname = the upstream's name) that echoes the request it received. nginx
runs as in production (same image, read-only, unprivileged), and one probe
client — on the network Caddy would be on — sends a fixed set of requests to
every hostname: pages, API paths, blocked paths, methods, and the Caddy
certificate check. One line per probe: status, response headers, and what the
upstream saw (Host, X-Forwarded-*, X-Real-IP, …). Two runs diff cleanly.

The configuration's edge.tls mode is read from it:
  caddy   the probe client sends what Caddy sends, on Caddy's network
  proxy   the probe client (a fixed address) stands in as the trusted proxy;
          a second client, untrusted, must be refused; and plain HTTP that
          reached the proxy (X-Forwarded-Proto: http) must be redirected
  certs   probes over TLS to 8443 with each site's name (SNI), as a visitor
          connects; plain HTTP on 8080 must redirect (needs --certs)

  edge-test.py --config <dir> --image <nginx image> [--certs <dir>]
               [--subnet <test subnet>|auto] [--extra-host <name>]... > responses.txt

  --config  a rendered config directory, mounted whole at /etc/nginx/hostkit and
            started with -c /etc/nginx/hostkit/nginx.conf
  --certs   certificate files for /etc/nginx/certs (certs mode; stand-ins)

Needs Docker. Images: the nginx image and python:3.13-alpine.
"""
import argparse
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
STUB_IMAGE = "python:3.13-alpine"
# What Caddy sends with every request it passes on (docker/…/Caddyfile).
CADDY_HEADERS = {"X-Forwarded-For": "198.51.100.7", "X-Real-IP": "198.51.100.7",
                 "X-Forwarded-Proto": "https", "X-Forwarded-Host": "{host}", "X-Forwarded-Port": "443"}
PROBES = [
    ("GET", "/", None, {}),
    ("GET", "/api/probe?x=1", None, {}),
    ("GET", "/storage/probe.txt", None, {}),
    ("GET", "/storage", None, {}),
    ("HEAD", "/", None, {}),
    ("POST", "/", "a=1", {"Content-Type": "application/x-www-form-urlencoded"}),
    ("PUT", "/object", "x", {}),
    ("OPTIONS", "/", None, {}),
    ("TRACE", "/", None, {}),
    ("GET", "/.env", None, {}),
    ("GET", "/.git/config", None, {}),
    ("GET", "/.well-known/acme-challenge/probe", None, {}),
    ("GET", "/backup/db.tar", None, {}),
    ("GET", "/logs/app", None, {}),
    ("GET", "/dump.sql", None, {}),
    ("GET", "/api/env", None, {}),
    ("GET", "/socket", None, {"Upgrade": "websocket", "Connection": "Upgrade"}),
    # A browser's CSP report is kept by nginx (204); nothing else is accepted there.
    ("POST", "/.well-known/csp-report", '{"csp-report":{"blocked-uri":"https://x.example"}}',
     {"Content-Type": "application/csp-report"}),
    ("GET", "/.well-known/csp-report", None, {}),
    ("GET", "/", None, {"X-Forwarded-For": "203.0.113.50, 198.51.100.7"}),
]


def sh(*args, check=True, capture=True):
    r = subprocess.run(args, capture_output=capture, text=True)
    if check and r.returncode != 0:
        sys.exit(f"edge-test: {' '.join(args[:4])}… failed:\n{r.stderr.strip()}")
    return r.stdout


def scan(config):
    """Upstream name -> ports, and the plain hostnames nginx serves."""
    upstreams, names = {}, set()
    for root, _, files in os.walk(config):
        for f in files:
            if not f.endswith(".conf"):
                continue
            text = re.sub(r"#[^\n]*", "", open(os.path.join(root, f)).read())
            for host, port in re.findall(r"\bserver\s+([a-z0-9][a-z0-9_.-]*):(\d+)", text):
                upstreams.setdefault(host, set()).add(port)
            for host, port in re.findall(r"proxy_pass\s+https?://([a-z0-9][a-z0-9_.-]*):(\d+)", text):
                upstreams.setdefault(host, set()).add(port)
            for group in re.findall(r"\bserver_name\s+([^;]+);", text):
                names.update(n for n in group.split() if n not in ("_", "localhost") and not n.startswith("~"))
    return upstreams, sorted(names)


def mode_of(config):
    """The edge.tls mode a rendered configuration was made for."""
    text = ""
    for root, _, files in os.walk(config):
        text += "".join(open(os.path.join(root, f)).read() for f in files if f.endswith(".conf"))
    if "listen 8443 ssl" in text:
        return "certs"
    if "$hostkit_trusted_proxy = 0" in text:
        return "proxy"
    return "caddy"


def trust(config, address):
    """Adds `address` to the trusted proxies of a configuration (a copy)."""
    path = os.path.join(config, "nginx.conf")
    text = open(path).read()
    text = text.replace("    real_ip_header X-Forwarded-For;",
                        f"    set_real_ip_from {address};\n    real_ip_header X-Forwarded-For;", 1)
    text = text.replace("        default 0;\n", f"        default 0;\n        {address} 1;\n", 1)
    open(path, "w").write(text)


def free_subnet(preferred):
    """The preferred subnet if no Docker network on this machine overlaps it,
    else the first free /16 from 172.24-31 and 10.200-209."""
    ids = sh("docker", "network", "ls", "-q").split()
    taken = [ipaddress.ip_network(s) for s in
             sh("docker", "network", "inspect", "-f", "{{range .IPAM.Config}}{{.Subnet}} {{end}}", *ids).split()
             if ":" not in s] if ids else []
    candidates = [preferred] + [f"172.{i}.0.0/16" for i in range(24, 32)] + [f"10.{i}.0.0/16" for i in range(200, 210)]
    for c in candidates:
        if not any(ipaddress.ip_network(c).overlaps(t) for t in taken):
            return c
    sys.exit("edge-test: no free subnet; pass --subnet")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--image", required=True)
    ap.add_argument("--subnet", default="auto",
                    help="subnet of the test network; the probe client on it stands in for Caddy. "
                         "auto: --edge-subnet when free on this machine, else a free one")
    ap.add_argument("--edge-subnet", default="172.23.0.0/16",
                    help="the edge network's subnet the configuration trusts; when it differs from "
                         "--subnet, a copy of the configuration trusts --subnet instead")
    ap.add_argument("--real", action="append", default=[], metavar="COMPOSE:SERVICE",
                    help="run this service from an app's compose file instead of a stub; its ${APP_DIR} "
                         "is a scratch folder holding storage/probe.txt")
    ap.add_argument("--extra-host", action="append", default=[],
                    help="also probe the certificate check for this name (e.g. one that must be refused)")
    ap.add_argument("--certs", help="certificate files mounted at /etc/nginx/certs (certs mode)")
    a = ap.parse_args()
    config = os.path.abspath(a.config)
    mode = mode_of(config)
    if mode == "certs" and not a.certs:
        sys.exit("edge-test: a certs-mode configuration needs --certs <dir>")
    if a.subnet == "auto":
        a.subnet = free_subnet(a.edge_subnet)
    # Outside caddy mode the clients have fixed addresses: the trusted one, and
    # one that is not.
    net = ipaddress.ip_network(a.subnet)
    client_ip, outsider_ip = str(net.network_address + 250), str(net.network_address + 251)
    if mode == "proxy":
        copy = tempfile.mkdtemp(prefix="edgetest-config-")
        shutil.copytree(config, copy, dirs_exist_ok=True)
        trust(copy, f"{client_ip}/32")
        config = copy
    elif a.subnet != a.edge_subnet:
        copy = tempfile.mkdtemp(prefix="edgetest-config-")
        shutil.copytree(config, copy, dirs_exist_ok=True)
        for root, _, files in os.walk(copy):
            for f in files:
                if not f.endswith(".conf"):
                    continue
                path = os.path.join(root, f)
                text = open(path).read()
                if f"set_real_ip_from {a.edge_subnet};" in text:
                    open(path, "w").write(text.replace(f"set_real_ip_from {a.edge_subnet};",
                                                       f"set_real_ip_from {a.subnet};"))
        config = copy
    image = a.image
    upstreams, names = scan(config)
    run = f"hostkit-edgetest-{uuid.uuid4().hex[:8]}"
    containers, projects = [], []
    real = dict(r.rsplit(":", 1)[::-1] for r in a.real)       # service -> compose file
    sh("docker", "network", "create", "--subnet", a.subnet, run)
    try:
        for i, (service, compose) in enumerate(sorted(real.items())):
            app_dir = tempfile.mkdtemp(prefix="edgetest-app-")
            os.makedirs(os.path.join(app_dir, "storage"))
            open(os.path.join(app_dir, "storage", "probe.txt"), "w").write("stored file\n")
            for d, _, fs in os.walk(app_dir):
                os.chmod(d, 0o755)
                for f in fs:
                    os.chmod(os.path.join(d, f), 0o644)
            attach = os.path.join(app_dir, "attach.yml")
            with open(attach, "w") as f:
                json.dump({"services": {service: {"networks": {"edgetest": {"aliases": [service]}}}},
                           "networks": {"edgetest": {"external": True, "name": run}}}, f)
            proj = f"{run}-real{i}"
            env = {**os.environ, "APP_DIR": app_dir}
            r = subprocess.run(["docker", "compose", "-p", proj, "-f", os.path.abspath(compose), "-f", attach,
                                "up", "-d", "--wait", "--no-deps", service], capture_output=True, text=True, env=env)
            projects.append((proj, os.path.abspath(compose), attach, env))
            if r.returncode != 0:
                sys.exit(f"edge-test: {service} from {compose} did not start:\n{r.stderr.strip()}")
        for host, ports in sorted(upstreams.items()):
            if host in ("127.0.0.1", "localhost") or host in real:
                continue
            c = f"{run}-{host}"
            sh("docker", "run", "-d", "--rm", "--name", c, "--hostname", host, "--network", run,
               "--network-alias", host, "-v", f"{HERE}/stub.py:/stub.py:ro", STUB_IMAGE,
               "python", "/stub.py", "serve", *sorted(ports))
            containers.append(c)
        nginx = f"{run}-nginx"
        mounts = ["-v", f"{config}:/etc/nginx/hostkit:ro"]
        if a.certs:
            mounts += ["-v", f"{os.path.abspath(a.certs)}:/etc/nginx/certs:ro"]
        cmd = ["nginx", "-c", "/etc/nginx/hostkit/nginx.conf", "-g", "daemon off;"]
        sh("docker", "run", "-d", "--rm", "--name", nginx, "--network", run, "--network-alias", "nginx",
           "--read-only", "--tmpfs", "/var/cache/nginx:uid=101,gid=101", "--tmpfs", "/var/log/nginx:uid=101,gid=101",
           "--tmpfs", "/tmp", "--user", "101:1001", *mounts, image, *cmd)
        containers.append(nginx)
        for _ in range(50):
            if "running" in sh("docker", "inspect", "-f", "{{.State.Status}}", nginx, check=False):
                if sh("docker", "exec", nginx, "sh", "-c", "nc -z 127.0.0.1 8080 && echo up", check=False).strip() == "up":
                    break
            else:
                sys.exit("edge-test: nginx did not start:\n" + sh("docker", "logs", nginx, check=False))
            time.sleep(0.2)
        probes = []
        for host in names:
            for method, path, body, extra in PROBES:
                # A visitor talks to nginx directly in certs mode: no proxy headers.
                hdrs = {} if mode == "certs" else {k: v.replace("{host}", host) for k, v in CADDY_HEADERS.items()}
                hdrs.update(extra)
                probe = {"host": host, "method": method, "path": path, "body": body, "headers": hdrs}
                if mode == "certs":
                    probe.update(tls=True, port=8443, label="https")
                probes.append(probe)
            if mode == "proxy":
                probes.append({"host": host, "method": "GET", "path": "/", "label": "plain-http-at-proxy",
                               "headers": {**{k: v.replace("{host}", host) for k, v in CADDY_HEADERS.items()},
                                           "X-Forwarded-Proto": "http"}})
            if mode == "certs":
                probes.append({"host": host, "method": "GET", "path": "/", "label": "http", "headers": {}})
        if mode == "caddy":
            for name in names + a.extra_host:
                probes.append({"host": "localhost-check", "method": "GET", "path": f"/caddy/ask?domain={name}",
                               "label": "", "headers": {"Host": "nginx"}})
        probes.append({"host": "unknown.example", "method": "GET", "path": "/", "headers": {}})
        if mode == "certs":
            probes.append({"host": "unknown.example", "method": "GET", "path": "/", "label": "https",
                           "tls": True, "port": 8443, "headers": {}})

        def client(name, ip, plan_probes, policies=True):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
                json.dump({"target": "nginx", "port": 8080, "probes": plan_probes, "policies": policies}, f)
            os.chmod(f.name, 0o644)
            where = ["--ip", ip] if ip else []
            return sh("docker", "run", "--rm", "--name", f"{run}-{name}", "--network", run, *where,
                      "--network-alias", "caddy" if name == "client" else name,
                      "-v", f"{HERE}/stub.py:/stub.py:ro", "-v", f"{f.name}:/plan.json:ro",
                      STUB_IMAGE, "python", "/stub.py", "probe", "/plan.json")

        out = client("client", None if mode == "caddy" else client_ip, probes)
        if mode == "proxy":
            # Docker publishes the port past the firewall: nginx itself refuses
            # anyone but the proxy.
            outsider = [{"host": h, "method": m, "path": path, "body": body, "label": "untrusted",
                         "headers": {**{k: v.replace("{host}", h) for k, v in CADDY_HEADERS.items()}, **extra}}
                        for h in names
                        for m, path, body, extra in (
                            ("GET", "/", None, {}),
                            ("POST", "/", "a=1", {"Content-Type": "application/x-www-form-urlencoded"}),
                            ("POST", "/.well-known/csp-report", '{"csp-report":{}}',
                             {"Content-Type": "application/csp-report"}))]
            body, _, policies = out.partition("## policies\n")
            out = body + client("outsider", outsider_ip, outsider, policies=False) + "## policies\n" + policies
        if mode != "caddy":
            # The clients' addresses depend on the subnet this machine had free.
            out = out.replace(f"'{client_ip}'", "'<probe client>'").replace(f"'{outsider_ip}'", "'<outsider>'")
        sys.stdout.write(out)
    finally:
        for c in containers:
            subprocess.run(["docker", "rm", "-f", c], capture_output=True)
        for proj, compose, attach, env in projects:
            subprocess.run(["docker", "compose", "-p", proj, "-f", compose, "-f", attach, "down", "-v"],
                           capture_output=True, env=env)
        subprocess.run(["docker", "network", "rm", run], capture_output=True)


if __name__ == "__main__":
    main()
