"""The updates role: checks that install nothing, and installs only when asked.

  uv run pytest
"""
import bz2
import importlib.util
import json
import shutil
import subprocess
import types

import pytest
import yaml

from hostkit import HOME

ROLE = HOME / "ansible" / "roles" / "updates"
FIX = HOME.parent.parent / "tests" / "fixtures" / "updates"
_spec = importlib.util.spec_from_file_location("update_check", ROLE / "files" / "hostkit-update-check.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


@pytest.fixture
def critical(tmp_path, monkeypatch):
    """The critical check against the OVAL excerpt and oscap's answer; mails collected."""
    mails, served = [], {"oval": bz2.compress((FIX / "usn-oval-excerpt.xml").read_bytes()),
                         "oscap": (FIX / "oscap-1.3.9-eval.txt").read_text()}
    monkeypatch.setattr(check, "STATE", str(tmp_path))

    def urlopen(url, timeout):
        if isinstance(served["oval"], Exception):
            raise served["oval"]
        return types.SimpleNamespace(read=lambda: served["oval"], __enter__=None)
    monkeypatch.setattr(check.urllib.request, "urlopen", lambda url, timeout: _Ctx(urlopen(url, timeout)))
    real_run = subprocess.run

    def run(args, **kw):
        if args[0] == "oscap":
            return types.SimpleNamespace(returncode=0, stdout=served["oscap"], stderr="")
        if args[0] == "hostkit-alert":
            mails.append((args[1], kw["input"]))
            return types.SimpleNamespace(returncode=0)
        if args[:2] == ["sh", "-c"]:
            return types.SimpleNamespace(returncode=0)                # hostkit-alert is there
        return real_run(args, **kw)
    monkeypatch.setattr(check.subprocess, "run", run)
    return types.SimpleNamespace(mails=mails, served=served, state=tmp_path,
                                 conf={"PRIORITIES": "critical", "OVAL_URL": "https://example.invalid/usn.oval.xml.bz2"})


class _Ctx:
    def __init__(self, r):
        self.r = r

    def __enter__(self):
        return self.r

    def __exit__(self, *a):
        return False


def test_the_critical_check_emails_only_critical_fixes_not_in_effect(critical):
    check.cmd_critical(critical.conf)
    (subject, body), = critical.mails
    # USN-9045-1: not in effect, critical. USN-9001-1: not in effect, only high.
    # USN-9002-1: critical, but already in effect here (oscap: false).
    assert subject == "security fix pending (critical): USN-9045-1"
    assert "CVE-2026-1111 (priority critical)" in body and "CVE-2026-1112" not in body
    assert "USN-9001-1" not in body and "USN-9002-1" not in body
    assert "hostkit-update now --reboot" in body and "kernel fix takes effect only after a reboot" in body


def test_the_same_finding_is_emailed_once_and_a_new_one_again(critical):
    check.cmd_critical(critical.conf)
    check.cmd_critical(critical.conf)
    assert len(critical.mails) == 1                                  # next month, same finding: quiet
    critical.served["oscap"] += "Definition oval:com.ubuntu.noble:def:900020000000: true\n"
    check.cmd_critical(critical.conf)
    assert len(critical.mails) == 2
    subject, body = critical.mails[1]
    assert subject == "security fix pending (critical): USN-9002-1"
    assert "Already reported and still pending: USN-9045-1" in body


def test_high_is_included_when_asked(critical):
    check.cmd_critical({**critical.conf, "PRIORITIES": "critical high"})
    (subject, _), = critical.mails
    assert subject == "security fix pending (critical/high): USN-9001-1, USN-9045-1"


@pytest.mark.parametrize("trouble", ["download", "not bz2", "not xml", "oscap"])
def test_a_check_that_cannot_run_says_so_and_never_stays_silent(critical, trouble):
    if trouble == "download":
        critical.served["oval"] = OSError("Temporary failure in name resolution")
    elif trouble == "not bz2":
        critical.served["oval"] = b"<html>maintenance</html>"
    elif trouble == "not xml":
        critical.served["oval"] = bz2.compress(b"<oval_definitions><defin")
    with pytest.raises(SystemExit) as e:
        if trouble == "oscap":
            orig = check.subprocess.run
            check.subprocess.run = lambda args, **kw: types.SimpleNamespace(returncode=1, stdout="", stderr="OpenSCAP Error") \
                if args[0] == "oscap" else orig(args, **kw)
        check.cmd_critical(critical.conf)
    assert str(e.value).startswith("hostkit-update: the critical check could not run: ")
    assert not (critical.state / "critical-reported.json").exists()     # nothing learnt


def test_the_report_lists_every_pending_update_and_the_reboot_it_implies():
    listed = (FIX / "noble-apt-list-upgradable.txt").read_text()
    items = check.pending(listed, held={"docker-ce", "docker-ce-cli", "containerd.io"})
    names = {i[0]: i for i in items}
    assert len(items) == 77
    assert names["git"][4] is True and names["docker-ce"][4] is False and names["docker-ce"][5] is True
    assert names["bsdutils"][2:4] == ("1:2.39.3-9ubuntu6.7", "1:2.39.3-9ubuntu6.6")
    body = check.report_body(items, reboot_required_now=False)
    assert "Security updates (53):" in body and "Other updates (24):" in body
    assert "docker-ce 5:28.4.0-1~ubuntu.24.04~noble -> 5:29.10.1-1~ubuntu.24.04~noble  (held" in body
    assert "A reboot would be needed after installing them: " in body and "linux-image-6.8.0-200-generic" in body
    assert "Nothing was installed." in body
    no_kernel = [i for i in items if not i[0].startswith(("linux-", "libc6", "systemd", "libsystemd", "dbus"))]
    assert "reboot would be needed" not in check.report_body(no_kernel, False)


def role_tasks():
    return {t.get("name"): t for t in yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())}


def test_by_default_no_timer_installs_and_the_checks_are_scheduled():
    d = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert d["updates_mode"] == "check" and d["updates_critical_priorities"] == ["critical"]
    assert d["updates_critical_schedule"] == "Sun *-*-01..07 04:00:00"
    assert d["updates_report_schedule"] == "Sun *-01,04,07,10-01..07 05:00:00"
    t = role_tasks()
    window = t["Monthly install window (updates_mode install only)"]["ansible.builtin.systemd_service"]
    assert window["enabled"] == "{{ updates_enabled and updates_mode == 'install' }}"
    checks = t["Monthly critical check and quarterly report"]
    assert checks["loop"] == ["hostkit-update-critical.timer", "hostkit-update-report.timer"]
    for k in ("critical", "report"):
        timer = (ROLE / "templates" / f"hostkit-update-{k}.timer.j2").read_text()
        assert f"OnCalendar={{{{ updates_{k}_schedule }}}}" in timer and "Persistent=true" in timer
        svc = (ROLE / "templates" / f"hostkit-update-{k}.service.j2").read_text()
        assert f"ExecStart=/usr/local/sbin/hostkit-update {k}" in svc and "OnFailure=hostkit-alert@%n.service" in svc


SANDBOX = r"""
set -e
mkdir -p /stub /var/run /usr/local/sbin
for c in apt-get unattended-upgrade hostkit-alert systemctl; do
  printf '#!/bin/sh\necho "%s $*" >> /calls\n[ "%s" = hostkit-alert ] && cat >> /calls\nexit 0\n' "$c" "$c" > /stub/$c
done
printf '#!/bin/sh\necho "check $*" >> /calls\n' > /usr/local/sbin/hostkit-update-check
chmod +x /stub/* /usr/local/sbin/hostkit-update-check; export PATH=/stub:$PATH
cp /role/files/hostkit-update.sh /usr/local/sbin/hostkit-update
for case in "now|false" "now --reboot|false" "window|true" "window|false" "critical|true" "report|true"; do
  args="${case%|*}"; echo "MODE=check" > /etc/hostkit-update.conf; echo "REBOOT=${case#*|}" >> /etc/hostkit-update.conf
  : > /calls; touch /var/run/reboot-required
  # shellcheck disable=SC2086
  bash /usr/local/sbin/hostkit-update $args > /out 2>&1 || echo "rc=$?" >> /out
  echo "== $args REBOOT=${case#*|}: reboot=$(grep -cx 'systemctl reboot' /calls || true) check=$(grep '^check' /calls | xargs)"
  grep -h 'reboot is needed\|hostkit-alert' /out /calls | head -2
done
bash /usr/local/sbin/hostkit-update now --later > /out 2>&1 || echo "bad flag rc=$?"
"""


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs Docker")
def test_now_installs_and_reboots_only_with_reboot(tmp_path):
    script = tmp_path / "sandbox.sh"
    script.write_text(SANDBOX)
    r = subprocess.run(["docker", "run", "--rm", "-v", f"{ROLE}:/role:ro", "-v", f"{script}:/sandbox.sh:ro",
                        "ubuntu:24.04", "bash", "/sandbox.sh"], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-2000:]
    out = r.stdout
    assert "== now REBOOT=false: reboot=0" in out                     # never without --reboot
    assert "hostkit-update: a reboot is needed: systemctl reboot (or hostkit-update now --reboot)" in out
    assert "== now --reboot REBOOT=false: reboot=1" in out             # asked: reboots (an update needs it)
    assert "== window REBOOT=true: reboot=1" in out and "== window REBOOT=false: reboot=0" in out   # install mode as in 0.3
    assert "== critical REBOOT=true: reboot=0 check=check critical" in out
    assert "== report REBOOT=true: reboot=0 check=check report" in out
    assert "bad flag rc=2" in out
