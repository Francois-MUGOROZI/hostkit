#!/usr/bin/env python3
"""Update checks that install nothing. Managed by Ansible (roles/updates);
run through hostkit-update (critical | report).

  hostkit-update-check critical   emails when a published Ubuntu security fix
                                  of a priority in PRIORITIES is not in effect
                                  here yet; once per new finding
  hostkit-update-check report     emails every pending update, security or
                                  not, and whether a reboot would be needed

Source of the priorities: Canonical's USN OVAL for this release
(security-metadata.canonical.com, OVAL_URL in /etc/hostkit-update.conf). Each
Ubuntu Security Notice there is a fix published in the security pocket, with
its CVEs and their Ubuntu priority (negligible … critical) and the fixed
versions; OpenSCAP (`oscap oval eval`, the evaluator Canonical documents)
says which notices this server's installed packages and running kernel do not
satisfy yet. A notice counts when one of its CVEs has a priority in
PRIORITIES. Anything that stops the check (download, decompression, oscap, an
unreadable file) exits non-zero with the reason: the unit's OnFailure= emails
it, so a check that cannot run is never silent. Python 3 standard library only.
"""
import bz2
import json
import os
import re
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET

CONF = "/etc/hostkit-update.conf"
STATE = "/var/lib/hostkit-update"
OVAL_NS = "http://oval.mitre.org/XMLSchema/oval-definitions-5"
# Packages whose update needs a reboot to take effect (Ubuntu's own
# notify-reboot-required list: the kernel, its modules and firmware, CPU
# microcode, the C library, D-Bus, systemd).
REBOOT_PACKAGES = re.compile(r"^(linux-(image|modules|generic|virtual|headers-generic|firmware|base)|"
                             r"(intel|amd64)-microcode$|libc6$|dbus$|dbus-|systemd$|libsystemd)")


def conf(path=CONF):
    out = {}
    try:
        for line in open(path):
            k, _, v = line.strip().partition("=")
            if k and not k.startswith("#"):
                out[k] = v.strip().strip('"')
    except FileNotFoundError:
        pass
    return out


def log(msg):
    print(f"hostkit-update: {msg}", flush=True)


def alert(subject, body):
    """One email through hostkit-alert (roles/monitoring); printed as well."""
    print(f"{subject}\n\n{body}", flush=True)
    if subprocess.run(["sh", "-c", "command -v hostkit-alert"], capture_output=True).returncode == 0:
        subprocess.run(["hostkit-alert", subject], input=body, text=True, check=True)


# -- critical: the USN OVAL ----------------------------------------------------

def notices(oval_root):
    """{definition id: {"usn", "title", "cves": [(cve, priority)]}} for every
    patch definition of the OVAL file."""
    out = {}
    for d in oval_root.iter(f"{{{OVAL_NS}}}definition"):
        if d.get("class") != "patch":
            continue
        md = d.find(f"{{{OVAL_NS}}}metadata")
        usn = next((r.get("ref_id") for r in md.findall(f"{{{OVAL_NS}}}reference") if r.get("source") == "USN"), None)
        adv = md.find(f"{{{OVAL_NS}}}advisory")
        cves = [(c.text, (c.get("priority") or "").lower()) for c in adv.findall(f"{{{OVAL_NS}}}cve")] \
            if adv is not None else []
        out[d.get("id")] = {"usn": usn or d.get("id"), "title": md.findtext(f"{{{OVAL_NS}}}title", ""), "cves": cves}
    return out


def true_definitions(oscap_stdout):
    """The definition IDs `oscap oval eval` found true (here: not fixed yet)."""
    return {m.group(1) for m in re.finditer(r"^Definition (\S+): true$", oscap_stdout, re.M)}


def findings(oval_root, oscap_stdout, priorities):
    """[(usn, title, [(cve, priority)])] of the notices not in effect here
    whose CVEs include one of the given priorities; sorted by USN."""
    defs, true = notices(oval_root), true_definitions(oscap_stdout)
    out = []
    for i in sorted(true & set(defs)):
        n = defs[i]
        hit = [(c, p) for c, p in n["cves"] if p in priorities]
        if hit:
            out.append((n["usn"], n["title"], hit))
    return sorted(out)


def fetch_oval(url, folder):
    """Downloads and decompresses the OVAL file; returns its path."""
    os.makedirs(folder, exist_ok=True)
    xml_path = os.path.join(folder, "usn.oval.xml")
    with urllib.request.urlopen(url, timeout=120) as r:
        data = r.read()
    with open(xml_path + ".tmp", "wb") as f:
        f.write(bz2.decompress(data))
    os.replace(xml_path + ".tmp", xml_path)
    return xml_path


def critical_body(new, still, reboot_hint):
    lines = []
    for usn, title, cves in new:
        lines.append(f"{title}")
        lines += [f"  {c} (priority {p}) https://ubuntu.com/security/{c}" for c, p in cves]
        lines.append(f"  https://ubuntu.com/security/notices/{usn}")
    if still:
        lines += ["", "Already reported and still pending: " + ", ".join(still)]
    lines += ["", "Install them at a time you pick, on the server:", "  hostkit-update now            installs the security updates, never reboots",
              "  hostkit-update now --reboot   the same, then reboots if an update needs it"]
    if reboot_hint:
        lines.append("A kernel fix takes effect only after a reboot (--reboot, or `systemctl reboot` later).")
    return "\n".join(lines) + "\n"


def cmd_critical(c):
    priorities = [p.lower() for p in c.get("PRIORITIES", "critical").split()]
    url = c.get("OVAL_URL", "")
    if not url:
        sys.exit("hostkit-update: the critical check could not run: no OVAL_URL in " + CONF)
    try:
        log(f"fetching {url}")
        path = fetch_oval(url, os.path.join(STATE, "oval"))
        root = ET.parse(path).getroot()
        log("evaluating it with oscap")
        r = subprocess.run(["oscap", "oval", "eval", path], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"oscap exited {r.returncode}: {(r.stderr or r.stdout).strip()[-400:]}")
    except Exception as e:  # noqa: BLE001 - any reason is reported, never silence
        sys.exit(f"hostkit-update: the critical check could not run: {type(e).__name__}: {e}")
    found = findings(root, r.stdout, priorities)
    seen_path = os.path.join(STATE, "critical-reported.json")
    try:
        seen = set(json.load(open(seen_path)))
    except (FileNotFoundError, ValueError):
        seen = set()
    new = [f for f in found if f[0] not in seen]
    log(f"{len(found)} notice(s) of priority {'/'.join(priorities)} not in effect here, {len(new)} new")
    if new:
        kernel = any("kernel" in t.lower() for _, t, _ in new)
        alert(f"security fix pending ({'/'.join(priorities)}): " + ", ".join(u for u, _, _ in new),
              critical_body(new, sorted(seen & {u for u, _, _ in found}), kernel))
    # Kept: what is still pending (a notice once installed drops out).
    with open(seen_path + ".tmp", "w") as f:
        json.dump(sorted({u for u, _, _ in found}), f)
    os.replace(seen_path + ".tmp", seen_path)


# -- report: every pending update ------------------------------------------------

UPGRADABLE = re.compile(r"^(\S+?)/(\S+) (\S+) \S+ \[upgradable from: ([^\]]+)\]")


def pending(apt_list_stdout, held=()):
    """[(package, suites, new, old, security, held)] from `apt list --upgradable`."""
    out = []
    for line in apt_list_stdout.splitlines():
        m = UPGRADABLE.match(line.strip())
        if m:
            name, suites, new, old = m.groups()
            out.append((name, suites, new, old, any(s.endswith("-security") for s in suites.split(",")), name in held))
    return sorted(out)


def report_body(items, reboot_required_now):
    sec = [i for i in items if i[4]]
    other = [i for i in items if not i[4]]
    lines = []
    for title, group in (("Security updates", sec), ("Other updates", other)):
        lines.append(f"{title} ({len(group)}):")
        lines += [f"  {n} {o} -> {v}{'  (held: hostkit-update leaves it)' if h else ''}" for n, s, v, o, _, h in group] or ["  none"]
        lines.append("")
    needs = sorted({i[0] for i in items if REBOOT_PACKAGES.match(i[0])})
    if needs:
        lines.append("A reboot would be needed after installing them: " + ", ".join(needs))
    if reboot_required_now:
        lines.append("A reboot is already pending from an earlier install.")
    lines += ["", "Nothing was installed. On the server, at a time you pick:",
              "  hostkit-update now [--reboot]   the security updates (reboots only with --reboot)",
              "  apt-get upgrade                 the others, by hand"]
    return "\n".join(lines) + "\n"


def cmd_report(_):
    try:
        subprocess.run(["apt-get", "update", "-qq"], check=True, capture_output=True, text=True)
        listed = subprocess.run(["apt", "list", "--upgradable"], check=True, capture_output=True, text=True).stdout
        held = set(subprocess.run(["apt-mark", "showhold"], check=True, capture_output=True, text=True).stdout.split())
    except subprocess.CalledProcessError as e:
        sys.exit(f"hostkit-update: the update report could not run: {' '.join(e.cmd)}: {(e.stderr or '').strip()[-400:]}")
    items = pending(listed, held)
    sec = sum(1 for i in items if i[4])
    subject = f"pending updates: {len(items)} ({sec} security)" if items else "pending updates: none"
    alert(subject, report_body(items, os.path.exists("/var/run/reboot-required")))


def main():
    cmds = {"critical": cmd_critical, "report": cmd_report}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit("usage: hostkit-update-check critical|report")
    os.makedirs(STATE, exist_ok=True)
    cmds[sys.argv[1]](conf())


if __name__ == "__main__":
    main()
