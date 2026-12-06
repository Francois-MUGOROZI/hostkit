"""Checks on the host roles that need no server.

  uv run pytest
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from hostkit import HOME


def tasks(role):
    return yaml.safe_load((HOME / "ansible" / "roles" / role / "tasks" / "main.yml").read_text())


def test_host_setup_gives_the_edge_its_folders_before_anything_starts_it():
    # rebuild runs host.yml (docker role included) before hostkit-restore starts the edge.
    task = next(t for t in tasks("docker") if t.get("name") == "Folders the edge writes to")
    f = task["ansible.builtin.file"]
    assert task["loop"] == ["/var/cache/nginx", "/var/log/nginx"]
    assert (f["state"], f["owner"], str(f["group"]), str(f["mode"])) == ("directory", "root", "1001", "2775")
    rebuild = (HOME / "ops" / "rebuild.sh").read_text()
    assert rebuild.index('"$PB/host.yml" > "$OUT/host.log"') < rebuild.index("hostkit-restore start")


def test_the_certificate_check_is_removed_outside_certs_mode():
    names = [t.get("name") for t in tasks("security")]
    for n in ("Certificate check left from certs mode", "Stop it", "Remove it"):
        assert n in names
    remove = next(t for t in tasks("security") if t.get("name") == "Remove it")
    assert remove["ansible.builtin.file"] == {"path": "/etc/systemd/system/hostkit-security-certs.timer", "state": "absent"}
    assert "'certs' not in security_timers" in remove["when"]


def test_host_and_deploy_rename_first_whatever_the_tags():
    for pb in ("host.yml", "deploy.yml"):
        plays = yaml.safe_load((HOME / "ansible" / pb).read_text())
        assert plays[0].get("ansible.builtin.import_playbook") == "rename.yml", pb
    rename = yaml.safe_load((HOME / "ansible" / "rename.yml").read_text())
    assert rename[0]["tags"] == ["always"]


SANDBOX = r"""
set -e
mkdir -p /stub /etc/kit-backup /var/lib/kit-backup /var/log/kit/journal /usr/local/sbin /etc/logrotate.d \
  /etc/systemd/system/timers.target.wants /etc/systemd/system/netdata.service.d /srv/p/.kit-staging /srv/p/stacks/app
cat > /stub/systemctl <<'S'
#!/bin/sh
echo "systemctl $*" >> /calls
case "$1" in list-unit-files) case "$*" in *kit-*) [ -e /etc/systemd/system/kit-backup.timer ] && echo "kit-backup.timer enabled";; esac ;; is-enabled) exit 1 ;; esac
exit 0
S
cat > /stub/iptables <<'S'
#!/bin/sh
# Chains are files /chain-<name>: -L tells whether one exists, -X deletes it.
echo "iptables $*" >> /calls
case "$1 $2" in "-n -L") [ -e "/chain-$3" ]; exit $? ;; esac
[ "$1" = -X ] && rm -f "/chain-$2"
[ "$1" = -D ] && exit 1        # no (more) such rule, as iptables answers
exit 0
S
printf '#!/bin/sh\necho "default via 10.0.0.1 dev eth0"\n' > /stub/ip
chmod +x /stub/*; export PATH=/stub:$PATH
echo ROOT_DIR=/srv/p > /etc/kit.conf; echo conf > /etc/kit-backup/backup.conf
echo 2026-10-31 > /var/lib/kit-backup/last-success; echo log > /var/log/kit/journal/x
echo old > /usr/local/sbin/kit; echo old > /usr/local/sbin/kit-backup
echo unit > /etc/systemd/system/kit-backup.timer
ln -s /etc/systemd/system/kit-backup.timer /etc/systemd/system/timers.target.wants/kit-backup.timer
echo dropin > /etc/systemd/system/netdata.service.d/kit-core.conf; echo rot > /etc/logrotate.d/kit-nginx
touch /srv/p/stacks/app/.kit-wiped
S=/ops/rename-names.sh
echo "check1=$(bash $S check /srv/p)"
bash $S forward /srv/p > /out1
echo "check2=$(bash $S check /srv/p)"
bash $S forward /srv/p > /out2
echo "reset-failed=$(grep -c 'systemctl reset-failed kit-\*' /calls)"
find /etc /var/lib /var/log /usr/local/sbin /srv/p -name '*kit*' -not -path '/var/lib/dpkg/*' 2>/dev/null | sort
echo "last=$(cat /var/lib/hostkit-backup/last-success) marker=$(cat /etc/hostkit.conf)"
cat /out2
bash $S back /srv/p > /out3
echo "check3=$(bash $S check /srv/p)"
echo "back-last=$(cat /var/lib/kit-backup/last-success)"
# The way back once 0.2.0's host setup and deploy are done: KIT-EGRESS rebuilt,
# the stack's .env names kit.yml again, hostkit.yml is left over.
touch /chain-HOSTKIT-EGRESS /chain-KIT-EGRESS
echo "COMPOSE_FILE=compose.yml:kit.yml" > /srv/p/stacks/app/.env
echo s > /srv/p/stacks/app/kit.yml; echo s > /srv/p/stacks/app/hostkit.yml
echo "check4=$(bash $S check /srv/p)"
bash $S back /srv/p | grep -E "EGRESS|removed"
echo "chains: $(ls / | grep chain- | tr '\n' ' ')"
echo "overlays: $(ls /srv/p/stacks/app/ | grep yml | tr '\n' ' ')"
"""


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs Docker")
def test_rename_script_moves_everything_once_and_back(tmp_path):
    script = tmp_path / "sandbox.sh"
    script.write_text(SANDBOX)
    r = subprocess.run(["docker", "run", "--rm", "-v", f"{HOME / 'ops'}:/ops:ro", "-v", f"{script}:/sandbox.sh:ro",
                        "ubuntu:24.04", "bash", "/sandbox.sh"], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-2000:]
    out = r.stdout
    assert "check1=old" in out and "check2=none" in out and "check3=old" in out
    after = [ln for ln in out.splitlines() if ln.startswith("/")]
    # Every kit name gone (units, drop-in, wants link, commands, staging), the
    # rest moved under its hostkit name with its content.
    assert sorted(after) == ["/etc/hostkit-backup", "/etc/hostkit.conf", "/etc/logrotate.d/hostkit-nginx",
                             "/srv/p/stacks/app/.hostkit-wiped", "/var/lib/hostkit-backup", "/var/log/hostkit"], after
    assert "last=2026-10-31 marker=ROOT_DIR=/srv/p" in out
    assert "rename: nothing to rename (kit -> hostkit)" in out          # the second run
    assert "reset-failed=1" in out                                      # old units' failed records cleared
    assert "back-last=2026-10-31" in out
    assert "rename: HOSTKIT-EGRESS removed (KIT-EGRESS in place)" in out
    assert "chains: chain-KIT-EGRESS" in out
    assert "/srv/p/stacks/app/hostkit.yml removed (its stack runs on kit.yml)" in out
    assert "overlays: kit.yml" in out


LOCKDOWN = r"""
set -e
mkdir -p /stub /enabled /usr/local/sbin /etc/systemd/system /var/lib/kit
cat > /stub/systemctl <<'S'
#!/bin/bash
# Units are files; "enabled" is a file in /enabled.
echo "systemctl $*" >> /calls
case "$1" in
  list-unit-files) for f in /etc/systemd/system/${!#}; do [ -f "$f" ] && echo "$(basename "$f") enabled"; done ;;
  is-enabled) [ -e "/enabled/${!#}" ]; exit $? ;;
  enable) for a in "$@"; do case "$a" in *.service) touch "/enabled/$a" ;; esac; done ;;
  disable) for a in "$@"; do case "$a" in *.service) rm -f "/enabled/$a" ;; esac; done ;;
esac
exit 0
S
cat > /stub/iptables <<'S'
#!/bin/bash
# Rules are lines of /rules as `iptables -S` prints them.
echo "iptables $*" >> /calls
touch /rules
case "$1" in
  -S) cat /rules ;;
  -n) [ -e "/chain-$3" ]; exit $? ;;
  -N) touch "/chain-$2" ;;
  -X) rm -f "/chain-$2" ;;
  -I|-A) shift; echo "-A $*" >> /rules ;;
  -C) shift; grep -qxF -- "-A $*" /rules; exit $? ;;
  -D) shift; grep -qxF -- "-A $*" /rules || exit 1; grep -vxF -- "-A $*" /rules > /rules.n || true; mv /rules.n /rules ;;
esac
exit 0
S
printf '#!/bin/sh\necho "default via 10.0.0.1 dev ens3"\n' > /stub/ip
chmod +x /stub/*; export PATH=/stub:$PATH
# A rehearsal copy locked down by 0.2.0's script (its tag), on ens3, at boot.
sed 's/hostkit-egress-lockdown/kit-egress-lockdown/g' /ops/egress-lockdown.sh > /usr/local/sbin/kit-egress-lockdown
chmod 700 /usr/local/sbin/kit-egress-lockdown
kit-egress-lockdown on ens3 >/dev/null; kit-egress-lockdown persist ens3 >/dev/null
echo ROOT_DIR=/srv/p > /etc/kit.conf
cp /ops/egress-lockdown.sh /usr/local/sbin/hostkit-egress-lockdown; chmod 700 /usr/local/sbin/hostkit-egress-lockdown
# Cut short: a move that fails (the new name is taken by a file).
touch /var/lib/hostkit
if bash /ops/rename-names.sh forward /srv/p > /out1 2>&1; then echo "first=ok"; else echo "first=failed"; fi
rm /var/lib/hostkit
bash /ops/rename-names.sh forward /srv/p > /out2
echo "boot-new=$(ls /enabled | tr '\n' ' ')"
echo "rules-new=$(grep -c 'comment hostkit-egress-lockdown' /rules) rules-old=$(grep -c 'comment kit-egress-lockdown' /rules)"
echo "iface=$(grep -o -- '-o [a-z0-9]*' /rules | sort -u | tr '\n' ' ')"
echo "unit=$(grep ExecStart /etc/systemd/system/hostkit-egress-lockdown.service)"
bash /ops/rename-names.sh back /srv/p > /out3
echo "boot-back=$(ls /enabled | tr '\n' ' ')"
echo "rules-back-old=$(grep -c 'comment kit-egress-lockdown' /rules) rules-back-new=$(grep -c 'comment hostkit-egress-lockdown' /rules)"
echo "status-back=$(/usr/local/sbin/kit-egress-lockdown status)"
"""


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs Docker")
def test_a_cut_short_rename_keeps_the_boot_lockdown_on_its_interface(tmp_path):
    script = tmp_path / "lockdown.sh"
    script.write_text(LOCKDOWN)
    r = subprocess.run(["docker", "run", "--rm", "-v", f"{HOME / 'ops'}:/ops:ro", "-v", f"{script}:/l.sh:ro",
                        "ubuntu:24.04", "bash", "/l.sh"], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    out = r.stdout
    assert "first=failed" in out
    assert "boot-new=hostkit-egress-lockdown.service" in out
    assert "rules-new=4 rules-old=0" in out and "iface=-o ens3" in out
    assert "hostkit-egress-lockdown on ens3" in out
    assert "boot-back=kit-egress-lockdown.service" in out          # back keeps it too
    assert "rules-back-old=4 rules-back-new=0" in out and "status-back=on" in out


def test_deploy_refuses_old_names_and_only_host_renames():
    deploy = yaml.safe_load((HOME / "ansible" / "deploy.yml").read_text())
    assert deploy[0]["vars"] == {"hostkit_rename_by": "deploy"}
    tasks = {t["name"]: t for t in yaml.safe_load((HOME / "ansible" / "rename.yml").read_text())[0]["tasks"]}
    refuse = tasks["Host setup first on a server still on the old names"]
    assert "`hostkit host <server-folder>` first" in refuse["ansible.builtin.fail"]["msg"]
    assert "== 'deploy'" in refuse["when"] and "not ansible_check_mode" in refuse["when"]
    assert "== 'host'" in tasks["Rename"]["when"]


def test_the_drift_timer_is_not_asked_for_in_check_mode_before_it_exists():
    tasks = yaml.safe_load((HOME / "ansible" / "roles" / "hostkit" / "tasks" / "deploy.yml").read_text())
    timer = next(t for t in tasks if t.get("name") == "Daily drift check timer")
    assert timer["when"] == "not (ansible_check_mode and hostkit_drift_units.changed)"
    units = next(t for t in tasks if t.get("name") == "Daily drift check units")
    assert units["register"] == "hostkit_drift_units"



LOCKDOWN_MORE = r"""
set -e
mkdir -p /stub /enabled /usr/local/sbin /etc/systemd/system /var/lib/kit
cat > /stub/systemctl <<'S'
#!/bin/bash
# Units are files; "enabled" is a file in /enabled.
echo "systemctl $*" >> /calls
case "$1" in
  list-unit-files) for f in /etc/systemd/system/${!#}; do [ -f "$f" ] && echo "$(basename "$f") enabled"; done ;;
  is-enabled) [ -e "/enabled/${!#}" ]; exit $? ;;
  enable) for a in "$@"; do case "$a" in *.service) touch "/enabled/$a" ;; esac; done ;;
  daemon-reload) [ ! -e /fail-reload ]; exit $? ;;
  disable) for a in "$@"; do case "$a" in *.service) rm -f "/enabled/$a" ;; esac; done ;;
esac
exit 0
S
cat > /stub/iptables <<'S'
#!/bin/bash
# Rules are lines of /rules as `iptables -S` prints them.
echo "iptables $*" >> /calls
touch /rules
case "$1" in
  -S) cat /rules ;;
  -n) [ -e "/chain-$3" ]; exit $? ;;
  -N) touch "/chain-$2" ;;
  -X) rm -f "/chain-$2" ;;
  -I|-A) shift; echo "-A $*" >> /rules ;;
  -C) shift; grep -qxF -- "-A $*" /rules; exit $? ;;
  -D) shift; grep -qxF -- "-A $*" /rules || exit 1; grep -vxF -- "-A $*" /rules > /rules.n || true; mv /rules.n /rules ;;
esac
exit 0
S
printf '#!/bin/sh\necho "default via 10.0.0.1 dev ens3"\n' > /stub/ip
chmod +x /stub/*; export PATH=/stub:$PATH

sed 's/hostkit-egress-lockdown/kit-egress-lockdown/g' /ops/egress-lockdown.sh > /usr/local/sbin/kit-egress-lockdown
cp /ops/egress-lockdown.sh /usr/local/sbin/hostkit-egress-lockdown
chmod 700 /usr/local/sbin/*-egress-lockdown
echo ROOT_DIR=/srv/p > /etc/kit.conf
# R29: enabled at boot on ens3, lifted for now (0 rules).
kit-egress-lockdown on ens3 >/dev/null; kit-egress-lockdown persist ens3 >/dev/null; kit-egress-lockdown off >/dev/null
bash /ops/rename-names.sh forward /srv/p | grep lockdown
echo "r29 boot=$(ls /enabled | xargs) rules=$(grep -c egress-lockdown /rules) unit=$(grep -o 'on [a-z0-9]*' /etc/systemd/system/hostkit-egress-lockdown.service)"
bash /ops/rename-names.sh back /srv/p | grep lockdown
echo "r29-back boot=$(ls /enabled | xargs)"
# R32: a partial lockdown (one rule left) is not "on"; on completes it to four.
iptables -A OUTPUT -o ens3 -m comment --comment kit-egress-lockdown -j DROP
echo "r32 status=$(kit-egress-lockdown status)"
kit-egress-lockdown on ens3 >/dev/null; echo "r32 after-on=$(grep -c 'comment kit-egress-lockdown' /rules) status=$(kit-egress-lockdown status)"
kit-egress-lockdown off >/dev/null; echo "r32 after-off=$(grep -c 'comment kit-egress-lockdown' /rules)"
touch /fail-reload
if kit-egress-lockdown persist ens3 > /out-p 2>&1; then echo "r32 persist=ok"; else echo "r32 persist=failed $(cat /out-p)"; fi
rm /fail-reload
# R30: only a stack's old wiped marker left (a rebuild from an older backup).
rm -f /usr/local/sbin/kit-egress-lockdown /etc/systemd/system/kit-* /etc/kit.conf; rm -rf /enabled/*
mkdir -p /srv/p/stacks/app; touch /srv/p/stacks/app/.kit-wiped
echo "r30 check=$(bash /ops/rename-names.sh check /srv/p)"
bash /ops/rename-names.sh forward /srv/p >/dev/null; echo "r30 markers=$(ls -A /srv/p/stacks/app | xargs)"
"""


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs Docker")
def test_lifted_lockdowns_partial_rules_and_old_wiped_markers(tmp_path):
    script = tmp_path / "more.sh"
    script.write_text(LOCKDOWN_MORE)
    r = subprocess.run(["docker", "run", "--rm", "-v", f"{HOME / 'ops'}:/ops:ro", "-v", f"{script}:/m.sh:ro",
                        "ubuntu:24.04", "bash", "/m.sh"], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    out = r.stdout
    assert "now: off, at boot: true" in out                        # R29: carried although lifted
    assert "r29 boot=hostkit-egress-lockdown.service rules=0 unit=on ens3" in out
    assert "r29-back boot=kit-egress-lockdown.service" in out
    assert "r32 status=partial (1 of 4 rules" in out
    assert "r32 after-on=4 status=on" in out and "r32 after-off=0" in out
    assert "r32 persist=failed" in out and "will be applied" not in out
    assert "r30 check=old" in out and "r30 markers=.hostkit-wiped" in out


RESTIC_OUTPUTS = Path(__file__).parent / "fixtures" / "restic-cat-config"
# Real `restic cat config` output (0.16.4, Ubuntu 24.04's; 0.18.1): only these
# say the repository is not there.
RESTIC_MISSING = {"local-missing", "local-empty-dir", "s3-missing-prefix"}


@pytest.mark.parametrize("fixture", sorted(p.name for p in RESTIC_OUTPUTS.glob("*.txt")) + ["exists"])
def test_the_backup_repository_is_created_only_when_restic_says_it_does_not_exist(tmp_path, fixture):
    task = next(t for t in tasks("backup") if t.get("name") == "Initialise the repository if it does not exist yet")
    env = tmp_path / "backup.env"
    env.write_text("RESTIC_REPOSITORY=s3:x\n")
    script = task["ansible.builtin.shell"].replace("{{ backup_env_file | quote }}", str(env))
    stub = tmp_path / "bin"
    stub.mkdir()
    if fixture == "exists":
        cat = "exit 0"
    else:
        lines = (RESTIC_OUTPUTS / fixture).read_text().splitlines()
        (tmp_path / "stderr").write_text("\n".join(lines[2:]) + "\n")
        cat = f"cat {tmp_path / 'stderr'} >&2; exit {int(lines[1])}"
    (stub / "restic").write_text(f'#!/bin/sh\ncase "$1" in\n  init) echo "created restic repository x"; exit 0 ;;\n'
                                 f'  cat) {cat} ;;\nesac\n')
    (stub / "restic").chmod(0o755)
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                       env={"PATH": f"{stub}:/usr/bin:/bin"})
    case = fixture.split("-", 1)[-1].removesuffix(".txt")
    if fixture == "exists":
        assert r.returncode == 0 and r.stdout.strip() == "repository exists"
    elif case in RESTIC_MISSING:
        assert r.returncode == 0 and "created restic repository" in r.stdout, fixture
    else:
        assert r.returncode == 1 and "created" not in r.stdout, fixture
        assert "could not be read, so it was not created" in r.stderr, fixture


def test_the_lockdown_counts_only_its_own_rules_by_their_whole_comment(tmp_path):
    rules = [
        '-A DOCKER-USER -o eth0 -m comment --comment hostkit-egress-lockdown -j DROP',
        '-A OUTPUT -o eth0 -m comment --comment "hostkit-egress-lockdown" -j DROP',
        '-A OUTPUT -o eth0 -m comment --comment hostkit-egress-lockdown-old -j DROP',     # another name
        '-A OUTPUT -o eth0 -m comment --comment "hostkit-egress-lockdown -j DROP',        # unbalanced quote
        '-A OUTPUT -o eth0 -m comment --comment kit-egress-lockdown -j DROP',             # 0.2.0's tag
    ]
    stub = tmp_path / "bin"
    stub.mkdir()
    (tmp_path / "rules").write_text("\n".join(rules) + "\n")
    (stub / "iptables").write_text(f'#!/bin/sh\n[ "$1" = -S ] && cat {tmp_path / "rules"}\nexit 0\n')
    (stub / "iptables").chmod(0o755)
    r = subprocess.run(["bash", str(HOME / "ops" / "egress-lockdown.sh"), "status"], capture_output=True, text=True,
                       env={"PATH": f"{stub}:/usr/bin:/bin"})
    assert r.returncode == 0 and r.stdout.strip() == "partial (2 of 4 rules: run on again)"



HOST_OPEN = r"""
set -e
mkdir -p /stub /enabled /usr/local/sbin /etc/systemd/system /var/lib/kit
cat > /stub/systemctl <<'S'
#!/bin/bash
# Units are files; "enabled" is a file in /enabled.
echo "systemctl $*" >> /calls
case "$1" in
  list-unit-files) for f in /etc/systemd/system/${!#}; do [ -f "$f" ] && echo "$(basename "$f") enabled"; done ;;
  is-enabled) [ -e "/enabled/${!#}" ]; exit $? ;;
  enable) for a in "$@"; do case "$a" in *.service) touch "/enabled/$a" ;; esac; done ;;
  disable) for a in "$@"; do case "$a" in *.service) rm -f "/enabled/$a" ;; esac; done ;;
esac
exit 0
S
cat > /stub/iptables <<'S'
#!/bin/bash
# Rules are lines of /rules as `iptables -S` prints them.
echo "iptables $*" >> /calls
touch /rules
case "$1" in
  -S) cat /rules ;;
  -n) [ -e "/chain-$3" ]; exit $? ;;
  -N) touch "/chain-$2" ;;
  -X) rm -f "/chain-$2" ;;
  -I|-A) shift; echo "-A $*" >> /rules ;;
  -C) shift; grep -qxF -- "-A $*" /rules; exit $? ;;
  -D) shift; grep -qxF -- "-A $*" /rules || exit 1; grep -vxF -- "-A $*" /rules > /rules.n || true; mv /rules.n /rules ;;
esac
exit 0
S
printf '#!/bin/sh\necho "default via 10.0.0.1 dev ens3"\n' > /stub/ip
chmod +x /stub/*; export PATH=/stub:$PATH

cp /ops/egress-lockdown.sh /usr/local/sbin/hostkit-egress; chmod 700 /usr/local/sbin/hostkit-egress
echo "refused=$(hostkit-egress host-open >/dev/null 2>&1 && echo no || echo yes)"   # not locked down yet
echo "close-refused=$(hostkit-egress host-close >/dev/null 2>&1 && echo no || echo yes) rules=$(grep -c . /rules || true)"
hostkit-egress on ens3 >/dev/null
hostkit-egress host-open >/dev/null
echo "open: status=$(hostkit-egress status | cut -c1-15) containers=$(grep -c '^-A DOCKER-USER .*hostkit-egress-lockdown' /rules) host=$(grep -c '^-A OUTPUT .*hostkit-egress-lockdown' /rules)"
echo "drop=$(grep -c '^-A DOCKER-USER -o ens3 -m comment --comment hostkit-egress-lockdown -j DROP' /rules)"
hostkit-egress host-close >/dev/null
echo "closed: status=$(hostkit-egress status) host=$(grep -c '^-A OUTPUT -o ens3 .*hostkit-egress-lockdown' /rules)"
hostkit-egress host-open >/dev/null; : > /calls
hostkit-egress on ens3 >/dev/null
echo "on-after-open: status=$(hostkit-egress status) container-deletes=$(grep -c -- '-D DOCKER-USER' /calls || true) rules=$(grep -c hostkit-egress-lockdown /rules)"
"""


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs Docker")
def test_host_open_lets_the_host_out_and_keeps_the_containers_cut_off(tmp_path):
    script = tmp_path / "host-open.sh"
    script.write_text(HOST_OPEN)
    r = subprocess.run(["docker", "run", "--rm", "-v", f"{HOME / 'ops'}:/ops:ro", "-v", f"{script}:/h.sh:ro",
                        "ubuntu:24.04", "bash", "/h.sh"], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    out = r.stdout
    assert "refused=yes" in out
    assert "open: status=containers only containers=2 host=0" in out and "drop=1" in out
    assert "closed: status=on host=2" in out                                  # back on ens3
    assert "close-refused=yes rules=0" in out                                 # nothing to close: says so
    assert "on-after-open: status=on container-deletes=0 rules=4" in out      # containers' rules never lapse


def test_host_and_deploy_bracket_their_run_for_the_security_watch(tmp_path):
    """The start (rename.yml, first) and end (last play) of host and deploy
    call run-start/run-end only when the server's command knows them: 0.3.0's
    is skipped (R41), whatever the run's tags."""
    rename = yaml.safe_load((HOME / "ansible" / "rename.yml").read_text())[0]
    assert rename["tags"] == ["always"]
    start = rename["tasks"][0]["ansible.builtin.shell"]
    ends = []
    for pb in ("host.yml", "deploy.yml"):
        last = yaml.safe_load((HOME / "ansible" / pb).read_text())[-1]
        assert last["tags"] == ["always"], pb
        ends.append(last["tasks"][0]["ansible.builtin.shell"])
        assert last["tasks"][1]["ansible.builtin.debug"]["msg"] == "{{ hostkit_run_end.stdout_lines }}", pb
    assert ends[0] == ends[1]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cmd = bin_dir / "hostkit-security"
    calls = tmp_path / "calls"

    def run(script):
        script = script.replace("/usr/local/sbin/hostkit-security", str(cmd))
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                              env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"})

    for version, choices, expected in (
            ("0.3.0", '["watch", "files", "images", "digest", "apps", "certs"]', ""),
            ("0.3.1", '["watch", "files", "images", "digest", "apps", "certs", "run-start", "run-end"]',
             "run-start\nrun-end\n")):
        calls.write_text("")
        cmd.write_text(f"#!/bin/sh\n# choices={choices}\necho \"$1\" >> {calls}\n"
                       f"[ \"$1\" = run-end ] && echo 'hostkit run end: 1 watched file(s) changed during the run, learnt'\n"
                       "exit 0\n")
        cmd.chmod(0o755)
        r1, r2 = run(start), run(ends[0])
        assert (r1.returncode, r2.returncode) == (0, 0), (version, r1.stderr, r2.stderr)
        assert calls.read_text() == expected, version
        assert ("predates run-end" in r2.stdout) == (version == "0.3.0"), version
    cmd.unlink()                                                    # no command at all (before the first host run)
    assert run(start).returncode == 0 and run(ends[0]).returncode == 0


def postrotate_scripts(text):
    return [m.strip() for m in text.split("postrotate")[1:] for m in [m.split("endscript")[0]]]


def test_log_rotation_reopens_nginx_logs_without_a_docker_kill(tmp_path):
    # Docker records any `docker kill` (a signal included) as a manual stop:
    # restart: unless-stopped then leaves the router down after a reboot.
    rendered = (HOME / "examples" / "hello-server" / "rendered" / "logrotate" / "hostkit-nginx").read_text()
    scripts = postrotate_scripts(rendered)
    assert len(scripts) == 2
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "docker").write_text('#!/bin/sh\necho "$*" >> "$CALLS"\n[ "$1" = ps ] && echo abc123\nexit 0\n')
    (stub / "docker").chmod(0o755)
    for script in scripts:
        calls = tmp_path / "calls"
        calls.unlink(missing_ok=True)
        subprocess.run(["sh", "-ec", script], check=True,
                       env={"PATH": f"{stub}:/usr/bin:/bin", "CALLS": str(calls)})
        lines = calls.read_text().splitlines()
        assert lines == ["ps -q --filter label=hostkit.role=router",
                         "exec abc123 nginx -s reopen -c /etc/nginx/hostkit/nginx.conf"], lines
    template = (HOME / "ansible" / "roles" / "hostkit" / "templates" / "logrotate.j2").read_text()
    for script in postrotate_scripts(template):
        code = [ln for ln in script.splitlines() if not ln.strip().startswith("#")]
        assert not [ln for ln in code if "docker kill" in ln or "docker stop" in ln], code


def test_boot_recovery_runs_once_per_boot_after_docker_and_its_failure_is_alerted():
    unit = (HOME / "ansible" / "roles" / "hostkit" / "templates" / "systemd" / "hostkit-boot.service.j2").read_text()
    lines = {ln.split("=", 1)[0]: ln.split("=", 1)[1] for ln in unit.splitlines() if "=" in ln and not ln.startswith("#")}
    assert lines["ExecStart"] == "/usr/local/sbin/hostkit boot"
    assert lines["Type"] == "oneshot"
    assert "docker.service" in lines["After"] and "docker.service" in lines["Wants"]
    assert "network-online.target" in lines["After"]
    assert lines["OnFailure"] == "hostkit-alert@%n.service"
    assert lines["TimeoutStartSec"] == "30min"
    assert lines["WantedBy"] == "multi-user.target"
    deploy = {t.get("name"): t for t in yaml.safe_load(
        (HOME / "ansible" / "roles" / "hostkit" / "tasks" / "deploy.yml").read_text())}
    enable = deploy["Boot recovery at every boot"]["ansible.builtin.systemd_service"]
    assert enable["name"] == "hostkit-boot.service" and enable["enabled"] == "{{ hostkit_boot_recovery }}"
    assert "state" not in enable                                      # enabled for the next boot, not run now


def test_the_update_reboot_report_is_part_of_the_boot_report():
    names = {t.get("name"): t for t in tasks("updates")}
    loop = names["Units"]["loop"]
    assert not [u for u in loop if "after-boot" in u]
    gone = names["Its old units gone"]
    assert gone["ansible.builtin.file"]["state"] == "absent"
    assert sorted(gone["loop"]) == ["hostkit-update-after-boot.service", "hostkit-update-after-boot.timer"]
    script = (HOME / "ansible" / "roles" / "updates" / "files" / "hostkit-update.sh").read_text()
    assert "after-boot)" not in script and "rebooted-for-update" in script
