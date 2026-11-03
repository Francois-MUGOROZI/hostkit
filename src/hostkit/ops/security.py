#!/usr/bin/env python3
"""The server's security checks, run by systemd timers (Ansible role `security`).

  hostkit-security watch    hourly: programs and files an attacker leaves behind,
                        containers hostkit did not start or that can reach the
                        host, new listening ports, SSH logins from a new
                        network, changed login and start-up files
  hostkit-security files    daily: package files changed on disk (debsums)
  hostkit-security images   weekly: known flaws that have a fix, in every image in
                        use, by app (Grype)
  hostkit-security digest   weekly: what was tried against the server
  hostkit-security apps     daily: apps whose server errors or slowness lasted
                        (visitors the edge refused left out)
  hostkit-security certs    daily (edge.tls: certs): certificates nginx serves that
                        expire within CERT_WARN_DAYS
  hostkit-security run-start / run-end  around a hostkit host or deploy run:
                        the watched files that changed during the run (and were
                        as learnt when it started) become the baseline; run-end
                        prints them (nothing is sent)

  --show                print the report only: nothing sent, nothing remembered

Each run writes its report to REPORT_DIR/<UTC day>/<check>-<HHMM>.txt (copied
off the server every hour with the logs, roles/backup). Findings are lines that
start with "! ". Email goes through hostkit-alert: a finding when it first appears,
then once every REMIND_HOURS while it lasts; a one-off event (a login, a port, a
changed file) once. The images check also sends everything it found on its
first run of each month.

Config: /etc/hostkit-security/security.conf (KEY="value" lines).
"""

import argparse
import collections
import datetime as dt
import fnmatch
import glob
import gzip
import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
import time

CONF = os.environ.get("HOSTKIT_SECURITY_CONF", "/etc/hostkit-security/security.conf")
DEFAULTS = {
    "REPORT_DIR": "/var/log/hostkit/security",
    "STATE_DIR": "/var/lib/hostkit-security",
    "STACKS_DIR": "/root/stacks",
    "TEMP_DIRS": "/tmp /var/tmp /dev/shm",
    "REMIND_HOURS": "24",
    "WATCH_FILES": "",
    "GRYPE": "/usr/local/bin/grype",
    "GRYPE_DB_DIR": "/var/cache/hostkit-security/grype",
    "SEVERITIES": "Critical High",
    "DEBSUMS_IGNORE": "",
    "NGINX_LOG_DIR": "/var/log/nginx",
    "DIGEST_DAYS": "7",
    "APPS_HOURS": "24",
    "APPS_MIN_REQUESTS": "10",
    "APPS_MIN_ERRORS": "5",
    "APPS_ERROR_PERCENT": "10",
    "APPS_SLOW_MS": "2000",
    "APPS_MIN_SLOW": "5",
    "APPS_SLOW_PERCENT": "20",
    "APPS_MIN_MINUTES": "30",
    "ALERT": "hostkit-alert",
    "CERT_WARN_DAYS": "21",
    "RUN_MARK": "/run/hostkit-run-start",
    "RUN_MARK_HOURS": "1",
}

# Names from the Aug-Oct 2026 compromise (infra-security-sweep skill) and
# tools that have no business running on this server.
ATTACK_TOOLS = {"xmrig", "kinsing", "kdevtmpfsi", "kworkerd", "ssl_client", "nc", "ncat", "netcat", "socat"}
INCIDENT_NAMES = {".kworkerd", ".n", ".hi_mongo", ".npm-cache", ".redis-server.pid"}
MARKER = re.compile(r"^XX[A-Za-z0-9]{6,10}$")
INTERPRETER = re.compile(r"^(node|nodejs|python[0-9.]*|perl|php[0-9.]*|ruby|sh|bash|dash|ash|busybox)$")
SYSTEM_DIRS = ("/usr/", "/bin/", "/sbin/", "/lib/", "/lib64/", "/opt/", "/snap/")
CONTAINER_ID = re.compile(r"(?:docker-|/docker/)([0-9a-f]{64})")
ACCEPTED = re.compile(r"^Accepted (\S+) for (\S+) from (\S+) port \d+ [^\s:]+(?:: (\S+) (\S+))?")
FAILED = re.compile(r"(?:Failed \S+ for (?:invalid user )?\S+|Invalid user \S+|authenticating user \S+) from (\S+)")
EGRESS = re.compile(r"hostkit-egress\[([a-z]+)\].* SRC=(\S+) DST=(\S+).* PROTO=(\S+)(?:.* DPT=(\d+))?")
# hostkit's defaults.yml edge.logs.format: time host address "request" status ...
ACCESS = re.compile(r'^(\S+) (\S+) (\S+) "([^"]*)" (\d{3}) ')
WALK_LIMIT = 5000


# --- plumbing ----------------------------------------------------------------

def load_conf(path=CONF):
    conf = dict(DEFAULTS)
    if os.path.exists(path):
        for line in open(path):
            m = re.match(r'^([A-Z_]+)=["\']?(.*?)["\']?\s*$', line)
            if m:
                conf[m.group(1)] = m.group(2)
    return conf


def run(cmd, check=True, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {r.stderr.strip()[:300]}")
    return r.stdout


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def in_dirs(path, dirs):
    return any(path == d or path.startswith(d.rstrip("/") + "/") for d in dirs)


def network(address):
    """The network an address belongs to for "seen before": /24 (IPv4), /64 (IPv6)."""
    ip = ipaddress.ip_address(address)
    return str(ipaddress.ip_network(f"{address}/{24 if ip.version == 4 else 64}", strict=False))


class State:
    """What a check found and sent before: STATE_DIR/<check>.json."""

    def __init__(self, conf, check):
        self.path = os.path.join(conf["STATE_DIR"], f"{check}.json")
        try:
            self.data = json.load(open(self.path))
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("findings", {})
        self.data.setdefault("learned", {})
        self.fresh = not os.path.exists(self.path)

    def save(self):
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        tmp = self.path + ".tmp"
        json.dump(self.data, open(tmp, "w"), indent=1, sort_keys=True)
        os.replace(tmp, self.path)


def due(findings, previous, now, remind_s):
    """Which findings to email: new ones, and lasting ones not sent for remind_s.
    Returns (new, reminders, next state). findings: {key: text}."""
    new, again, state = [], [], {}
    for key, text in findings.items():
        before = previous.get(key)
        if before is None:
            new.append(text)
            state[key] = {"first": now, "sent": now}
        elif now - before.get("sent", 0) >= remind_s:
            again.append(text)
            state[key] = {"first": before.get("first", now), "sent": now}
        else:
            state[key] = before
    return new, again, state


class Report:
    def __init__(self, conf, check, show):
        self.conf, self.check, self.show = conf, check, show
        self.lines = []

    def add(self, line=""):
        self.lines.append(line)

    def finding(self, text):
        self.lines.append(f"! {text}")

    def write(self):
        text = "\n".join(self.lines).rstrip() + "\n"
        if self.show:
            sys.stdout.write(text)
            return
        now = utcnow()
        d = os.path.join(self.conf["REPORT_DIR"], now.strftime("%Y-%m-%d"))
        os.makedirs(d, mode=0o700, exist_ok=True)
        with open(os.path.join(d, f"{self.check}-{now.strftime('%H%M')}.txt"), "a") as f:
            f.write(text)


def send(conf, subject, body, show):
    if show:
        print(f"--- would email: {subject}\n{body}")
        return
    subprocess.run([conf["ALERT"], subject], input=body, text=True, check=True)


def notify(conf, state, findings, events, title, advice, show, word="new"):
    """Email new findings and events (and reminders of lasting findings)."""
    now = int(time.time())
    new, again, state.data["findings"] = due(findings, state.data["findings"], now,
                                             int(conf["REMIND_HOURS"]) * 3600)
    if not (new or again or events):
        return
    parts = []
    if new or events:
        parts.append("New:\n" + "\n".join(f"  {t}" for t in new + events))
    if again:
        parts.append(f"Still there (reminder every {conf['REMIND_HOURS']} h):\n" + "\n".join(f"  {t}" for t in again))
    n = len(new) + len(events)
    count = f"{n} {word}".strip()
    subject = f"security: {title}" + (f" ({count})" if n else " (still there)")
    send(conf, subject, "\n\n".join(parts + [advice]) + "\n", show)


# --- what is running ---------------------------------------------------------

def containers():
    ids = run(["docker", "ps", "-q", "--no-trunc"]).split()
    if not ids:
        return []
    out = []
    for c in json.loads(run(["docker", "inspect", *ids])):
        hc, cfg = c.get("HostConfig") or {}, c.get("Config") or {}
        out.append({
            "id": c["Id"], "name": c["Name"].lstrip("/"), "pid": (c.get("State") or {}).get("Pid", 0),
            "image": cfg.get("Image", ""), "image_id": c.get("Image", ""),
            "labels": cfg.get("Labels") or {},
            "privileged": bool(hc.get("Privileged")), "network": hc.get("NetworkMode", ""),
            "pid_mode": hc.get("PidMode", ""),
            "mounts": [m.get("Source", "") for m in c.get("Mounts") or []],
            "ips": [n.get("IPAddress") for n in ((c.get("NetworkSettings") or {}).get("Networks") or {}).values()
                    if n.get("IPAddress")],
        })
    return out


def processes():
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            exe = os.readlink(f"/proc/{pid}/exe")
            argv = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
            comm = open(f"/proc/{pid}/comm").read().strip()
            cgroup = open(f"/proc/{pid}/cgroup").read()
        except OSError:
            continue                      # a kernel thread, or gone already
        m = CONTAINER_ID.search(cgroup)
        yield {"pid": int(pid), "exe": exe, "comm": comm, "container": m.group(1) if m else None,
               "argv": [a.decode(errors="replace") for a in argv if a]}


def process_findings(p, temp_dirs):
    """Why a process looks like an intruder's, or [] (pure; see the tests)."""
    exe, why = p["exe"], []
    path = exe[:-len(" (deleted)")] if exe.endswith(" (deleted)") else exe
    name = os.path.basename(path)
    if in_dirs(path, temp_dirs):
        why.append("runs a program from a temporary folder")
    elif name.startswith("."):
        why.append("runs a program with a hidden name")
    elif exe.endswith(" (deleted)") and not path.startswith(SYSTEM_DIRS):
        why.append("runs a program whose file was deleted")
    if INTERPRETER.match(name) and any(in_dirs(a, temp_dirs) for a in p["argv"][1:]):
        why.append("runs a script from a temporary folder")
    if name in ATTACK_TOOLS or p["comm"] in ATTACK_TOOLS:
        why.append(f"runs {p['comm'] if p['comm'] in ATTACK_TOOLS else name}, a tool attackers use")
    return why


def file_findings(path, st, head):
    """Why a file in a temporary folder looks dropped by an intruder, or []."""
    name, why = os.path.basename(path), []
    if name in INCIDENT_NAMES:
        why.append("named like the 2026 intrusion's files")
    if MARKER.match(name):
        why.append("named like the 2026 intrusion's marker files (XX + random)")
    if stat.S_ISREG(st.st_mode):
        if head.startswith(b"\x7fELF"):
            why.append("a program (ELF)")
        elif name.startswith(".") and st.st_mode & 0o111:
            why.append("a hidden executable")
    return why


def walk(top, limit=WALK_LIMIT):
    """(path, lstat) under top, not following links, at most `limit` entries."""
    n, stack = 0, [top]
    while stack and n < limit:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            n += 1
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            yield e.path, st
            if e.is_dir(follow_symlinks=False):
                stack.append(e.path)


def read_head(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return b""
    try:
        return os.read(fd, 4)
    finally:
        os.close(fd)


def listening():
    """{"tcp 0.0.0.0:80": "users:((...))"} for the host's listening sockets."""
    lo, hi = (int(x) for x in open("/proc/sys/net/ipv4/ip_local_port_range").read().split())
    out = {}
    for line in run(["ss", "-Hltnup"]).splitlines():
        f = line.split()
        if len(f) < 5:
            continue
        port = f[4].rsplit(":", 1)[-1]
        # A client's UDP socket can show as listening on a random port.
        if f[0] == "udp" and port.isdigit() and lo <= int(port) <= hi:
            continue
        out[f"{f[0]} {f[4]}"] = " ".join(f[6:])[:120]
    return out


def file_digests(paths):
    """{path: sha256 or "-> target"} for the files (and folders' files) given."""
    out = {}
    for top in paths:
        if os.path.isdir(top) and not os.path.islink(top):
            items = [p for p, st in walk(top) if not os.path.isdir(p) or os.path.islink(p)]
        elif os.path.lexists(top):
            items = [top]
        else:
            continue
        for p in items:
            try:
                if os.path.islink(p):
                    out[p] = "-> " + os.readlink(p)
                else:
                    out[p] = hashlib.sha256(open(p, "rb").read()).hexdigest()
            except OSError:
                pass
    return out


def changes(before, after):
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(p for p in set(before) & set(after) if before[p] != after[p])
    return [f"new file {p}" for p in added] + [f"removed {p}" for p in removed] + [f"changed {p}" for p in changed]


def journal(args):
    out = []
    for line in run(["journalctl", "-q", "-o", "json", *args], check=False).splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def message(entry):
    m = entry.get("MESSAGE", "")
    return bytes(m).decode(errors="replace") if isinstance(m, list) else m or ""


# --- checks --------------------------------------------------------------------

def watched_file_events(conf, state, report, digests, learn_only):
    """Changes to the login and start-up files since the last watch, as events;
    left for later (baseline kept) while a hostkit run is writing its own."""
    before = state.data["learned"].get("files")
    if before is not None and run_in_progress(conf):
        report.add("login and start-up files: a hostkit run is in progress; compared when it ends")
        return []
    state.data["learned"]["files"] = digests
    # What a run saw differ at its start and then put back (run-end).
    pending = state.data.pop("pending", [])
    if before is None or learn_only:
        return pending
    return pending + [f"host: {change}" for change in changes(before, digests)]


def cmd_watch(conf, show):
    state, report = State(conf, "watch"), Report(conf, "watch", show)
    temp = conf["TEMP_DIRS"].split()
    learn_only = state.fresh
    report.add(f"hostkit-security watch, {utcnow():%Y-%m-%d %H:%M} UTC")
    findings, events = {}, []
    cs = containers()
    by_id = {c["id"]: c for c in cs}

    for p in processes():
        where = by_id[p["container"]]["name"] if p["container"] in by_id else "host"
        for why in process_findings(p, temp):
            findings[f"proc|{where}|{p['exe']}|{why}"] = \
                f"{where}: {why}: pid {p['pid']} {p['exe']} ({' '.join(p['argv'])[:120]})"

    roots = [("host", "")] + [(c["name"], f"/proc/{c['pid']}/root") for c in cs if c["pid"]]
    for where, root in roots:
        for t in temp:
            for path, st in walk(root + t):
                why = file_findings(path, st, read_head(path) if not os.path.isdir(path) else b"")
                if why:
                    shown = path[len(root):] if root else path
                    when = dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc)
                    findings[f"file|{where}|{shown}"] = \
                        f"{where}: {shown}: {', '.join(why)} ({st.st_size} bytes, uid {st.st_uid}, written {when:%Y-%m-%d %H:%M} UTC)"

    stacks = conf["STACKS_DIR"].rstrip("/") + "/"
    for c in cs:
        wd = c["labels"].get("com.docker.compose.project.working_dir", "")
        if not wd.startswith(stacks):
            findings[f"container|{c['name']}|not-hostkit"] = \
                f"{c['name']}: a container hostkit did not start ({c['image']})"
        reach = [x for x, bad in (("privileged", c["privileged"]), ("host network", c["network"] == "host"),
                                  ("host processes", c["pid_mode"] == "host"),
                                  ("the Docker socket", any(m.endswith("docker.sock") for m in c["mounts"])))
                 if bad]
        if reach:
            findings[f"container|{c['name']}|reach"] = f"{c['name']}: can reach the host: {', '.join(reach)}"

    if os.path.exists("/etc/ld.so.preload"):
        findings["preload"] = "host: /etc/ld.so.preload exists: a library is forced into every program (rootkits do this)"
    for line in open("/etc/passwd"):
        f = line.strip().split(":")
        if len(f) > 3 and f[2] == "0" and f[0] != "root":
            findings[f"uid0|{f[0]}"] = f"host: account {f[0]} has root's id (uid 0)"

    ports = listening()
    known = state.data["learned"].setdefault("ports", [])
    for k, proc in sorted(ports.items()):
        if k not in known:
            if not learn_only:
                events.append(f"host: something new listens on {k} {proc}")
            known.append(k)

    nets = state.data["learned"].setdefault("ssh_networks", [])
    cursor = os.path.join(conf["STATE_DIR"], "ssh-cursor")
    args = ["-t", "sshd", "-t", "sshd-session", "--since", "-90d"]
    if show:
        c = open(cursor).read().strip() if os.path.exists(cursor) else ""
        args += [f"--after-cursor={c}"] if c else []
    else:
        os.makedirs(conf["STATE_DIR"], mode=0o700, exist_ok=True)
        args += [f"--cursor-file={cursor}"]
    for e in journal(args):
        m = ACCEPTED.match(message(e))
        if not m:
            continue
        how, user, address, kind, key = m.groups()
        try:
            net = network(address)
        except ValueError:
            continue
        if net not in nets:
            if not learn_only:
                when = dt.datetime.fromtimestamp(int(e["__REALTIME_TIMESTAMP"]) / 1e6, dt.timezone.utc)
                events.append(f"host: SSH login as {user} from {address} (network {net}, not seen before) "
                              f"at {when:%Y-%m-%d %H:%M} UTC, {how} {kind or ''} {key or ''}".rstrip())
            nets.append(net)

    digests = file_digests(conf["WATCH_FILES"].split())
    events += watched_file_events(conf, state, report, digests, learn_only)

    for text in sorted(findings.values()) + events:
        report.finding(text)
    if learn_only:
        report.add(f"first run: learnt {len(known)} listening ports, {len(nets)} SSH networks, "
                   f"{len(digests)} login and start-up files")
    if not findings and not events:
        report.add("nothing found")
    report.write()
    notify(conf, state, findings, events, "suspicious activity on the server",
           "Programs from temporary folders, dropped programs, unknown containers or a\n"
           "preload library mean someone may be inside: keep the evidence before anything\n"
           "else (infra-security-sweep skill, Containment). A login, port or file you\n"
           "expected (you logged in from a new place, ran host.yml or deploy.yml) needs\n"
           "nothing: it is remembered and not reported again.", show)
    if not show:
        state.save()


def cmd_files(conf, show):
    state, report = State(conf, "files"), Report(conf, "files", show)
    report.add(f"hostkit-security files (debsums), {utcnow():%Y-%m-%d %H:%M} UTC")
    ignore = conf["DEBSUMS_IGNORE"].split()
    r = subprocess.run(["debsums", "-c"], capture_output=True, text=True)
    findings = {}
    for path in r.stdout.split():
        if any(fnmatch.fnmatch(path, g) for g in ignore):
            continue
        owner = run(["dpkg", "-S", path], check=False).split(":")[0] or "?"
        findings[f"pkgfile|{path}"] = f"host: {path} (package {owner}) differs from what the package installed"
    for text in sorted(findings.values()):
        report.finding(text)
    if not findings:
        report.add("every package file is as installed")
    report.write()
    notify(conf, state, findings, [], "system files changed on disk",
           "A program or library of the system differs from its package: replaced by\n"
           "hand, or by an intruder. Reinstalling the package (apt install --reinstall\n"
           "<package>) puts it back; first check who changed it and when (stat <file>).\n"
           "An expected difference goes into security_debsums_ignore (host_vars).", show)
    if not show:
        state.save()


def owner_of(ref):
    """Who publishes an image: "ghcr.io/acme" for ghcr.io/acme/x:main."""
    name = ref.split("@")[0]
    parts = name.split("/")
    if len(parts) == 1 or ("." not in parts[0] and ":" not in parts[0] and parts[0] != "localhost"):
        return "Docker Hub" + (f" ({parts[0]})" if len(parts) > 1 else "")
    return "/".join(parts[:2]) if len(parts) > 2 else parts[0]


def repository(ref):
    name = ref.split("@")[0]
    return name.rsplit(":", 1)[0] if ":" in name.rsplit("/", 1)[-1] else name


def fixable(matches, severities):
    """(severity, id, package, installed, fixed in) for the flaws worth an email."""
    out = set()
    for m in matches:
        v, a = m.get("vulnerability") or {}, m.get("artifact") or {}
        fix = v.get("fix") or {}
        if v.get("severity") in severities and fix.get("state") == "fixed":
            out.add((v["severity"], v.get("id", "?"), a.get("name", "?"), a.get("version", "?"),
                     ", ".join(fix.get("versions") or [])))
    order = {s: i for i, s in enumerate(severities)}
    return sorted(out, key=lambda x: (order.get(x[0], 9), x[2], x[1]))


def cmd_images(conf, show):
    state, report = State(conf, "images"), Report(conf, "images", show)
    severities = conf["SEVERITIES"].split()
    env = dict(os.environ, GRYPE_DB_CACHE_DIR=conf["GRYPE_DB_DIR"], GRYPE_CHECK_FOR_APP_UPDATE="false",
               GRYPE_DB_AUTO_UPDATE="false")
    report.add(f"hostkit-security images (Grype, fixable {'/'.join(severities)}), {utcnow():%Y-%m-%d %H:%M} UTC")
    run([conf["GRYPE"], "db", "update"], env=env)
    images = collections.OrderedDict()
    for c in sorted(containers(), key=lambda c: c["name"]):
        app = c["labels"].get("hostkit.app") or "platform (" + c["labels"].get("hostkit.role", "core") + ")"
        i = images.setdefault(c["image_id"], {"ref": c["image"], "apps": set()})
        i["apps"].add(app)
    rows, by_app = [], collections.defaultdict(list)
    for image_id, i in images.items():
        out = run([conf["GRYPE"], f"docker:{image_id}", "-o", "json", "--only-fixed", "-q"], env=env)
        flaws = fixable(json.loads(out).get("matches") or [], severities)
        app = ", ".join(sorted(i["apps"]))
        by_app[app].append((i["ref"], flaws))
        for f in flaws:
            rows.append({"key": f"vuln|{repository(i['ref'])}|{f[2]}|{f[1]}", "app": app, "ref": i["ref"], "flaw": f})
    for app in sorted(by_app):
        report.add("")
        report.add(app)
        for ref, flaws in by_app[app]:
            report.add(f"  {ref} (from {owner_of(ref)}): {len(flaws) or 'nothing'} to fix")
            for sev, vid, pkg, have, fixed in flaws:
                report.finding(f"  {sev} {vid} in {pkg} {have}, fixed in {fixed}")
    report.write()

    month, now = utcnow().strftime("%Y-%m"), int(time.time())
    monthly = state.data.get("summary_month") != month
    before = {} if monthly else state.data["findings"]
    new = [r for r in rows if r["key"] not in before]
    state.data["findings"] = {r["key"]: before.get(r["key"], {"first": now}) for r in rows}
    state.data["summary_month"] = month
    if new:
        send(conf, images_subject(new, monthly), images_body(conf, by_app, new, monthly), show)
    if not show:
        state.save()


def images_subject(new, monthly):
    n = collections.Counter(r["flaw"][0] for r in new)
    counts = ", ".join(f"{v} {k}" for k, v in n.items())
    return f"security: {'monthly list of' if monthly else 'new'} image flaws that have a fix ({counts})"


def images_body(conf, by_app, new, monthly, per_image=10):
    """Per app the totals, then the new flaws (Critical first), a few per image."""
    lines = ["Fixable now, per app (Critical / High):"]
    for app in sorted(by_app):
        for ref, flaws in by_app[app]:
            c = collections.Counter(f[0] for f in flaws)
            lines.append(f"  {app}: {ref} (from {owner_of(ref)}): {c.get('Critical', 0)} / {c.get('High', 0)}")
    lines += ["", "All of them:" if monthly else "New since the last scan:"]
    shown = collections.Counter()
    for r in new:
        shown[r["ref"]] += 1
        if shown[r["ref"]] <= per_image:
            sev, vid, pkg, have, fixed = r["flaw"]
            lines.append(f"  {r['app']}: {r['ref']}: {sev} {vid} in {pkg} {have}, fixed in {fixed}")
    for ref, n in shown.items():
        if n > per_image:
            lines.append(f"  … and {n - per_image} more in {ref}")
    lines += ["",
              "Each line: severity, flaw, package, the version in the image, the version that fixes it.",
              "An app's flaws are for its team: rebuilding the image on a current base image and",
              "dependencies fixes most. Platform images (hostkit's defaults.yml) are ours.",
              "Every line: " + os.path.join(conf["REPORT_DIR"], f"{utcnow():%Y-%m-%d}", "images-*.txt")
              + " (fetch-logs.sh security/)."]
    return "\n".join(lines) + "\n"


def nginx_lines(log_dir, since):
    """Parsed access-log lines newer than `since` (aware datetime), any rotation."""
    files = [f for f in glob.glob(os.path.join(log_dir, "*access.log*"))
             if os.path.getmtime(f) >= since.timestamp()]
    for f in sorted(files):
        app = os.path.basename(f).split(".access.log")[0] if ".access.log" in os.path.basename(f) else "(no site)"
        opener = gzip.open if f.endswith(".gz") else open
        try:
            with opener(f, "rt", errors="replace") as fh:
                for line in fh:
                    m = ACCESS.match(line)
                    if not m:
                        continue
                    try:
                        t = dt.datetime.fromisoformat(m.group(1))
                    except ValueError:
                        continue          # the format from before Phase 2
                    if t >= since:
                        yield app, m.group(3), m.group(4), int(m.group(5))
        except (OSError, EOFError):
            continue


def csp_reports(log_dir, since):
    """(host, directive, what was blocked, visitor, enforced) for each CSP
    report newer than `since`, from nginx's csp-reports.log (any rotation).
    enforced: the enforced policy blocked it (it reports to ?enforced); else
    only the report-only policy would have."""
    for f in sorted(glob.glob(os.path.join(log_dir, "csp-reports.log*"))):
        if os.path.getmtime(f) < since.timestamp():
            continue
        opener = gzip.open if f.endswith(".gz") else open
        try:
            with opener(f, "rt", errors="replace") as fh:
                for line in fh:
                    try:
                        entry = json.loads(line)
                        # Refused requests (not POST, over the rate) are logged with no body.
                        if not entry.get("report") or dt.datetime.fromisoformat(entry["time"]) < since:
                            continue
                        r = json.loads(entry["report"])
                    except (ValueError, KeyError, TypeError):
                        continue
                    r = r.get("csp-report", r) if isinstance(r, dict) else {}
                    directive = (r.get("effective-directive") or r.get("violated-directive") or "?").split()[0]
                    blocked = str(r.get("blocked-uri") or "?")
                    m = re.match(r"^(https?|wss?)://[^/?#]+", blocked)
                    yield (entry.get("host", "?"), directive, m.group(0) if m else blocked[:40], entry.get("ip", "?"),
                           "enforced" in str(entry.get("args", "")).split("&"))
        except (OSError, EOFError):
            continue


REFUSED = {403: "refused by a filter (403)", 444: "unknown host name, closed (444)",
           429: "over the rate limit (429)", 405: "method refused (405)"}


def top(counter, n=10):
    return [f"    {v:>7}  {k}" for k, v in counter.most_common(n)]


def cmd_digest(conf, show):
    days = int(conf["DIGEST_DAYS"])
    since = utcnow() - dt.timedelta(days=days)
    report = Report(conf, "digest", show)
    report.add(f"What was tried against the server in the last {days} days "
               f"({since:%Y-%m-%d %H:%M} to {utcnow():%Y-%m-%d %H:%M} UTC)")

    total, refused, errors = collections.Counter(), collections.Counter(), collections.Counter()
    ips, paths = collections.Counter(), collections.Counter()
    for app, ip, request, status in nginx_lines(conf["NGINX_LOG_DIR"], since):
        total[app] += 1
        if status in REFUSED:
            refused[status] += 1
            ips[ip] += 1
            parts = request.split()
            paths[(parts[1] if len(parts) > 1 else request).split("?")[0][:80]] += 1
        elif status >= 500:
            errors[app] += 1
    report.add("")
    report.add(f"Web: {sum(total.values())} requests, {sum(refused.values())} refused at the edge")
    for status, label in REFUSED.items():
        report.add(f"  {refused[status]:>7}  {label}")
    if errors:
        report.add("  Server errors (5xx) per app (the app's own logs say why):")
        for line in top(errors):
            report.add(line)
    if ips:
        report.add("  Addresses refused most:")
        for line in top(ips):
            report.add(line)
        report.add("  Paths refused most:")
        for line in top(paths):
            report.add(line)

    csp, visitors = collections.Counter(), set()
    for host, directive, blocked, ip, enforced in csp_reports(conf["NGINX_LOG_DIR"], since):
        csp[f"{'BLOCKED  ' if enforced else ''}{host}  {directive}  {blocked}"] += 1
        visitors.add(ip)
    report.add("")
    report.add(f"CSP: {sum(csp.values())} reports from {len(visitors)} visitors. BLOCKED: the enforced "
               f"policy blocked it (a source the site may need); the rest only the stricter report-only one")
    for line in top(csp, 20):
        report.add(line)

    window = ["--since", f"-{days}d"]
    failed, logins = collections.Counter(), collections.Counter()
    for e in journal(["-t", "sshd", "-t", "sshd-session", *window]):
        msg = message(e)
        m = ACCEPTED.match(msg)
        if m:
            logins[f"{m.group(2)} from {m.group(3)}"] += 1
            continue
        m = FAILED.search(msg)
        if m:
            failed[m.group(1)] += 1
    bans = sum(1 for e in journal(["-u", "fail2ban", *window]) if " Ban " in message(e))
    report.add("")
    report.add(f"SSH: {sum(failed.values())} failed attempts, {bans} addresses banned (fail2ban)")
    for line in top(failed, 5):
        report.add(line)
    report.add("  Logins:")
    for line in top(logins):
        report.add(line)

    names = {ip: c["name"] for c in containers() for ip in c["ips"]}
    egress = collections.Counter()
    for e in journal(["-k", *window]):
        m = EGRESS.search(message(e))
        msg = message(e)
        if m and (m.group(4) != "TCP" or (" SYN " in msg and " ACK " not in msg)):
            egress[f"{names.get(m.group(2), m.group(2))} -> {m.group(3)}:{m.group(5) or '?'} ({m.group(1)})"] += 1
    report.add("")
    report.add(f"Outbound connections the allowlist refused: {sum(egress.values())}")
    for line in top(egress):
        report.add(line)

    found = collections.Counter()
    for d in range(days + 1):
        day = (utcnow() - dt.timedelta(days=d)).strftime("%Y-%m-%d")
        for f in glob.glob(os.path.join(conf["REPORT_DIR"], day, "*.txt")):
            check = os.path.basename(f).rsplit("-", 1)[0]
            if check != "digest":
                found[check] += sum(1 for line in open(f, errors="replace") if line.startswith("! "))
    report.add("")
    report.add("Security checks: " + (", ".join(f"{k} {v} finding lines" for k, v in sorted(found.items()))
                                      or "nothing found all week"))
    report.write()
    send(conf, f"security: weekly digest ({sum(refused.values())} refused, {sum(failed.values())} SSH failures)",
         "\n".join(report.lines) + "\n\nNothing to do unless something above looks new or large; the\n"
         "reports and logs are in " + conf["REPORT_DIR"] + " and fetch-logs.sh.\n", show)



# -- the apps' own errors and slowness (daily) ----------------------------------

TIMED = re.compile(r'^(\S+) (\S+) (\S+) "([^"]*)" (\d{3}) \d+ rl=\d+ rt=([\d.]+) ')


def access_entries(log_dir, since):
    """(time, app, address, request, status, seconds) for every request in the
    apps' and the edge's access logs newer than `since`, any rotation."""
    files = [f for f in glob.glob(os.path.join(log_dir, "*access.log*"))
             if os.path.getmtime(f) >= since.timestamp()]
    for f in sorted(files):
        base = os.path.basename(f)
        app = base.split(".access.log")[0] if ".access.log" in base else "(no site)"
        opener = gzip.open if f.endswith(".gz") else open
        try:
            with opener(f, "rt", errors="replace") as fh:
                for line in fh:
                    m = TIMED.match(line)
                    if not m:
                        continue
                    try:
                        t = dt.datetime.fromisoformat(m.group(1))
                    except ValueError:
                        continue
                    if t >= since:
                        yield t, app, m.group(3), m.group(4), int(m.group(5)), float(m.group(6))
        except (OSError, EOFError):
            continue


def app_problems(entries, th, slot_min=10):
    """Per app, the 10-minute slots where its server errors or slowness passed
    the thresholds, counting only visitors the edge never refused (an address
    that hit a filter, an unknown host name or a rate limit is probing, not
    using the site). Long-lived connections (101) are left out. Returns
    ({app: {"slots": [...], "errors": Counter, "slow": Counter}}, ignored)."""
    entries = list(entries)
    probing = {ip for _, _, ip, _, status, _ in entries if status in REFUSED}
    slots = collections.defaultdict(lambda: collections.defaultdict(lambda: [0, 0, 0]))
    err_paths = collections.defaultdict(collections.Counter)
    slow_paths = collections.defaultdict(collections.Counter)
    ignored = 0
    for t, app, ip, request, status, secs in entries:
        if app == "(no site)" or status == 101:
            continue
        if ip in probing:
            ignored += 1
            continue
        key = t.replace(minute=t.minute - t.minute % slot_min, second=0, microsecond=0)
        s = slots[app][key]
        s[0] += 1
        parts = request.split()
        path = (parts[1] if len(parts) > 1 else request).split("?")[0][:60]
        if status >= 500:
            s[1] += 1
            err_paths[app][f"{status} {path}"] += 1
        if secs * 1000 > th["slow_ms"]:
            s[2] += 1
            slow_paths[app][path] += 1
    out = {}
    for app, by in slots.items():
        bad = []
        for key in sorted(by):
            n, e, slow = by[key]
            errors = n >= th["min_requests"] and e >= th["min_errors"] and e * 100 >= th["error_percent"] * n
            slowly = n >= th["min_requests"] and slow >= th["min_slow"] and slow * 100 >= th["slow_percent"] * n
            if errors or slowly:
                bad.append((key, n, e, slow, errors, slowly))
        if len(bad) * slot_min >= th["min_minutes"]:
            out[app] = {"slots": bad, "errors": err_paths[app], "slow": slow_paths[app]}
    return out, ignored


def periods(slots, slot_min=10):
    """Consecutive bad slots as 'HH:MM-HH:MM' ranges (UTC)."""
    out, start, end = [], None, None
    for key, *_ in slots:
        if end is not None and key == end:
            end = key + dt.timedelta(minutes=slot_min)
            continue
        if start is not None:
            out.append(f"{start:%d %H:%M}-{end:%H:%M}")
        start, end = key, key + dt.timedelta(minutes=slot_min)
    if start is not None:
        out.append(f"{start:%d %H:%M}-{end:%H:%M}")
    return out


def cmd_apps(conf, show):
    hours = int(conf["APPS_HOURS"])
    th = {k: int(conf["APPS_" + k.upper()]) for k in
          ("min_requests", "min_errors", "error_percent", "slow_ms", "min_slow", "slow_percent", "min_minutes")}
    since = utcnow() - dt.timedelta(hours=hours)
    found, ignored = app_problems(access_entries(conf["NGINX_LOG_DIR"], since), th)
    report = Report(conf, "apps", show)
    report.add(f"The apps' own errors and slowness, last {hours} h (to {utcnow():%Y-%m-%d %H:%M} UTC); "
               f"{ignored} requests from addresses the edge refused left out")
    for app in sorted(found):
        f = found[app]
        n = sum(s[1] for s in f["slots"])
        e = sum(s[2] for s in f["slots"])
        slow = sum(s[3] for s in f["slots"])
        report.add("")
        report.finding(f"{app}: {len(f['slots']) * 10} min with problems: {', '.join(periods(f['slots']))} UTC")
        report.add(f"  in those periods: {n} requests, {e} server errors (5xx), {slow} slower than "
                   f"{th['slow_ms'] / 1000:g} s")
        if f["errors"]:
            report.add("  server errors, most frequent: " + "; ".join(f"{k} ×{v}" for k, v in f["errors"].most_common(5)))
        if f["slow"]:
            report.add("  slow, most frequent: " + "; ".join(f"{k} ×{v}" for k, v in f["slow"].most_common(5)))
    if not found:
        report.add("nothing to report")
    report.write()
    if found:
        send(conf, f"apps: errors or slowness lasting {th['min_minutes']} min or more ({', '.join(sorted(found))})",
             "\n".join(report.lines) + "\n\nA period counts when, in 10 minutes and with at least "
             f"{th['min_requests']} requests, at least {th['min_errors']} and {th['error_percent']} % were server "
             f"errors, or at least {th['min_slow']} and {th['slow_percent']} % took longer than "
             f"{th['slow_ms'] / 1000:g} s. The app's own logs say why (journalctl CONTAINER_NAME=<container>).\n",
             show)


# --- certificates (edge.tls: certs) --------------------------------------------

def cert_expiry(path):
    """When a PEM certificate file expires (UTC), or None if openssl cannot read it."""
    out = run(["openssl", "x509", "-enddate", "-noout", "-in", path], check=False).strip()
    if not out.startswith("notAfter="):
        return None
    return dt.datetime.strptime(out.split("=", 1)[1].replace("  ", " "), "%b %d %H:%M:%S %Y %Z").replace(
        tzinfo=dt.timezone.utc)


def cert_findings(certs_dir, now, warn_days):
    findings = {}
    for path in sorted(glob.glob(os.path.join(certs_dir, "*.crt"))):
        end = cert_expiry(path)
        name = os.path.basename(path)
        if end is None:
            findings[f"cert|{name}|unreadable"] = f"edge: {name} is not a certificate openssl can read"
            continue
        days = (end - now).total_seconds() / 86400
        if days <= warn_days:
            when = "expired" if days < 0 else f"expires in {int(days)} days"
            findings[f"cert|{name}|{end:%Y-%m-%d}"] = f"edge: {name} {when} ({end:%Y-%m-%d %H:%M} UTC)"
    return findings


def cmd_certs(conf, show):
    state, report = State(conf, "certs"), Report(conf, "certs", show)
    certs_dir = os.path.join(os.path.dirname(conf["STACKS_DIR"].rstrip("/")), "config", "edge", "certs")
    report.add(f"hostkit-security certs ({certs_dir}), {utcnow():%Y-%m-%d %H:%M} UTC")
    findings = cert_findings(certs_dir, utcnow(), int(conf["CERT_WARN_DAYS"]))
    for text in sorted(findings.values()):
        report.finding(text)
    if not findings:
        report.add(f"no certificate expires within {conf['CERT_WARN_DAYS']} days")
    report.write()
    notify(conf, state, findings, [], "certificates expire soon",
           "Replace the files in <root_dir>/infra/certs/ (renew, or get new ones from\n"
           "the provider), then run `hostkit deploy <server-folder>`: the deploy\n"
           "checks them with nginx before they replace the ones it serves.", show)
    if not show:
        state.save()


# --- hostkit's own runs (host, deploy) ----------------------------------------
# At its start a run records the watched files' digests with the time
# (run-start, in RUN_MARK). While that mark is fresh the watch leaves the files
# for later. At the end (run-end) the baseline takes only the files that were
# as in the baseline at the start and differ now: what changed during the run.
# A file that already differed at the start (changed or removed before the
# run) keeps its old entry, so the next watch reports it. A change someone
# else makes during the run is accepted with the run's own, and listed in the
# run's output. A run that stops early leaves its mark: the watch compares as
# usual once the mark is RUN_MARK_HOURS old.

def run_mark(conf, now=None):
    """{"start": epoch, "files": {...}} of a run in progress, or None (no
    mark, an unreadable one, or one older than RUN_MARK_HOURS)."""
    try:
        with open(conf["RUN_MARK"]) as f:
            mark = json.load(f)
        start = float(mark["start"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    now = time.time() if now is None else now
    return mark if 0 <= now - start < int(conf["RUN_MARK_HOURS"]) * 3600 else None


def run_in_progress(conf, now=None):
    return run_mark(conf, now) is not None


def accept_run_changes(baseline, at_start, at_end):
    """The baseline after a run: files as in `baseline` at the start that
    differ at the end take their new state (or go, if removed). Returns
    (baseline, accepted)."""
    out, accepted = dict(baseline), []
    for p in sorted(set(baseline) | set(at_start) | set(at_end)):
        if at_end.get(p) == baseline.get(p) or at_start.get(p) != baseline.get(p):
            continue
        if p in at_end:
            out[p] = at_end[p]
        else:
            out.pop(p, None)
        accepted.append(p)
    return out, accepted


def put_back_by_run(baseline, at_start, at_end):
    """Files that differed from the baseline when the run started and are as
    learnt again at its end: the run put them back, so no later comparison
    would see that they had changed."""
    return [p for p in sorted(set(baseline) | set(at_start))
            if at_start.get(p) != baseline.get(p) and at_end.get(p) == baseline.get(p)]


def cmd_run_start(conf, show):
    mark = {"start": int(time.time()), "files": file_digests(conf["WATCH_FILES"].split())}
    if show:
        print(f"hostkit run start: {len(mark['files'])} watched file(s) recorded (not saved: --show)")
        return
    tmp = conf["RUN_MARK"] + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(mark, f)
    os.replace(tmp, conf["RUN_MARK"])


def cmd_run_end(conf, show):
    mark = run_mark(conf)
    state, report = State(conf, "watch"), Report(conf, "run-end", show)
    if mark is None:
        report.add("hostkit run end: no run in progress (or its mark is too old); nothing learnt")
    elif "files" in state.data["learned"]:
        at_end = file_digests(conf["WATCH_FILES"].split())
        baseline, at_start = state.data["learned"]["files"], mark.get("files", {})
        put_back = put_back_by_run(baseline, at_start, at_end)
        state.data["learned"]["files"], accepted = accept_run_changes(baseline, at_start, at_end)
        for p in put_back:
            state.data.setdefault("pending", []).append(
                f"host: {'removed' if p not in at_start else 'changed' if p in baseline else 'new file'} {p} "
                f"before a hostkit run, which put it back as learnt")
        report.add(f"hostkit run end: {len(accepted)} watched file(s) changed during the run, learnt"
                   + (" (a change made by anything else meanwhile is learnt too: check the list)" if accepted else ""))
        for p in accepted:
            report.add(f"  {p}")
        if put_back:
            report.add(f"{len(put_back)} watched file(s) differed when the run started and the run put them back; "
                       f"the next watch reports them:")
            for p in put_back:
                report.add(f"  {p}")
        if not show:
            state.save()
    if not show:
        try:
            os.remove(conf["RUN_MARK"])
        except OSError:
            pass
        sys.stdout.write("\n".join(report.lines) + "\n")     # shown in the run's output too
    report.write()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="hostkit-security", description=__doc__.split("\n")[0])
    ap.add_argument("check", choices=["watch", "files", "images", "digest", "apps", "certs", "run-start", "run-end"])
    ap.add_argument("--show", action="store_true", help="print the report; send and remember nothing")
    a = ap.parse_args(argv)
    conf = load_conf()
    os.umask(0o077)
    {"watch": cmd_watch, "files": cmd_files, "images": cmd_images, "digest": cmd_digest,
     "apps": cmd_apps, "certs": cmd_certs, "run-start": cmd_run_start,
     "run-end": cmd_run_end}[a.check](conf, a.show)


if __name__ == "__main__":
    main()
