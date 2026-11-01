"""Checks on the host roles that need no server.

  uv run pytest
"""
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
