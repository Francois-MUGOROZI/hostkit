"""Tests for the `hostkit` command (src/hostkit/cli.py) and the parts of the
scripts it guards: the operation mapping, the version pin, the dev-build rule,
secrets and Terraform state kept out of git, and the install folder never
written to.

  uv run pytest
"""
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from hostkit import HOME, __version__, cli

EXAMPLE = HOME / "examples" / "hello-server"


def server(tmp_path, pin=None, extra=""):
    """A minimal server folder, pinned to `pin` when given."""
    folder = tmp_path / "srv"
    (folder / "host_vars").mkdir(parents=True)
    (folder / "hosts.yml").write_text("all:\n  hosts:\n    one:\n      ansible_host: 203.0.113.10\n")
    body = (f'hostkit_version: "{pin}"\n' if pin else "") + extra
    (folder / "host_vars" / "one.yml").write_text(body)
    return folder


# ---------------------------------------------------------------- mapping

@pytest.mark.parametrize("op,playbook", sorted(cli.PLAYBOOKS.items()))
def test_playbook_operations_pass_extra_arguments_through(op, playbook):
    extra = ["--check", "--diff", "-e", "hostkit_stacks=shop,edge", "--tags", "backup"]
    assert cli.command(op, ["srv", *extra]) == [
        "ansible-playbook", "-i", "srv", str(HOME / "ansible" / playbook), *extra]


def test_folder_scripts_get_the_folder_as_i():
    assert cli.command("rebuild", ["srv", "--fresh", "--address", "203.0.113.10"]) == [
        "bash", str(HOME / "ops" / "rebuild.sh"), "-i", "srv", "--fresh", "--address", "203.0.113.10"]
    assert cli.command("operator-check", ["srv"]) == ["bash", str(HOME / "ops" / "operator-check.sh"), "-i", "srv"]


def test_other_scripts_get_their_arguments_unchanged():
    for op, path in cli.SCRIPTS.items():
        assert cli.command(op, ["a", "--b", "c"]) == ["bash", str(HOME / path), "a", "--b", "c"]
    assert cli.command("validate", ["x", "y", "edge", "--update"]) == [
        "bash", str(HOME / "ci" / "validate.sh"), "x", "y", "edge", "--update"]


def test_every_mapped_file_is_shipped():
    paths = [HOME / "ansible" / p for p in cli.PLAYBOOKS.values()]
    paths += [HOME / p for p in [*cli.FOLDER_SCRIPTS.values(), *cli.SCRIPTS.values()]]
    paths += [HOME / "ci" / "validate.sh", HOME / "ansible" / "ansible.cfg", HOME / "VERSION"]
    assert [p for p in paths if not p.is_file()] == []


def test_scripts_never_reach_siblings_through_the_old_layout_or_the_current_folder():
    for f in [*(HOME / "ops").glob("*.sh"), HOME / "ci" / "validate.sh"]:
        code = [ln for ln in f.read_text().splitlines() if not ln.lstrip().startswith("#")]
        assert not [ln for ln in code if "platform/" in ln or "$REPO" in ln], f


def test_validate_folders_are_the_arguments_that_are_not_checks():
    assert cli.validate_folders(["a/b", "render", "edge", "--update", "c"]) == ["a/b", "c"]


def test_unknown_operation_and_missing_folder_stop():
    with pytest.raises(cli.Stop, match="unknown operation"):
        cli.run(["frobnicate"])
    with pytest.raises(cli.Stop, match="usage: hostkit deploy <server-folder>"):
        cli.run(["deploy"])
    with pytest.raises(cli.Stop, match="no such server folder"):
        cli.run(["deploy", "/nonexistent/folder"])


def test_child_environment_uses_hostkits_own_tools():
    env = cli.child_env("0.1.0")
    assert env["PATH"].split(os.pathsep)[0] == os.path.dirname(sys.executable)
    assert env["ANSIBLE_CONFIG"] == str(HOME / "ansible" / "ansible.cfg")
    assert Path(env["ANSIBLE_COLLECTIONS_PATH"], "ansible_collections", "community", "general").is_dir()
    assert env["HOSTKIT_HOME"] == str(HOME) and env["HOSTKIT_BUILD"] == "0.1.0"


# ------------------------------------------------------------ version pin

def test_pin_is_read_from_host_vars(tmp_path):
    assert cli.folder_pin(server(tmp_path, "0.1.0")) == "0.1.0"
    assert cli.folder_pin(server(tmp_path / "b")) is None


def test_pin_read_ignores_vault_tags(tmp_path):
    folder = server(tmp_path, "0.1.0", extra="secret: !vault |\n  $ANSIBLE_VAULT;1.1;AES256\n  6162\n")
    assert cli.folder_pin(folder) == "0.1.0"


def test_several_pins_are_refused(tmp_path):
    folder = server(tmp_path, "0.1.0")
    (folder / "host_vars" / "two.yml").write_text('hostkit_version: "0.2.0"\n')
    with pytest.raises(cli.Stop, match="several hostkit_version"):
        cli.folder_pin(folder)


@pytest.mark.parametrize("op", sorted(cli.GUARDED))
def test_mismatch_stops_operations_that_change_a_server(tmp_path, monkeypatch, op):
    monkeypatch.delenv("HOSTKIT_ALLOW_VERSION_MISMATCH", raising=False)
    monkeypatch.delenv("HOSTKIT_SOURCE", raising=False)
    folder = server(tmp_path, "9.9.9")
    argv = [op, str(folder), "--check"]
    with pytest.raises(cli.Stop) as e:
        cli.check_folder(op, str(folder), argv)
    msg = str(e.value)
    assert "9.9.9" in msg and __version__ in msg
    assert f"uvx --from git+https://github.com/Francois-MUGOROZI/hostkit@v9.9.9 hostkit {op} {folder} --check" in msg


@pytest.mark.parametrize("op", ["render", "validate"])
def test_mismatch_only_warns_for_render_and_validate(tmp_path, capsys, op):
    folder = server(tmp_path, "9.9.9")
    cli.check_folder(op, str(folder), [op, str(folder)])
    assert "warning" in capsys.readouterr().err


def test_mismatch_override_warns(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOSTKIT_ALLOW_VERSION_MISMATCH", "1")
    folder = server(tmp_path, "9.9.9")
    cli.check_folder("deploy", str(folder), ["deploy", str(folder)])
    assert "HOSTKIT_ALLOW_VERSION_MISMATCH=1" in capsys.readouterr().err


def test_matching_or_missing_pin_goes_ahead(tmp_path, capsys):
    for folder in (server(tmp_path / "a", __version__), server(tmp_path / "b")):
        cli.check_folder("deploy", str(folder), ["deploy", str(folder)])
    assert capsys.readouterr().err == ""


# -------------------------------------------------------------- dev build

@pytest.mark.parametrize("record,dev", [
    ({"url": "file:///src/hostkit", "dir_info": {"editable": True}}, True),
    ({"url": "file:///src/hostkit", "dir_info": {}}, True),                       # local folder, not editable
    ({"url": "file:///tmp/hostkit-0.1.0-py3-none-any.whl", "archive_info": {}}, False),  # a wheel file
    ({"url": "ssh://git@github.com/x/hostkit", "vcs_info": {"vcs": "git", "requested_revision": "v0.1.0",
                                                             "commit_id": "abc"}}, False),
    (None, False),                                                                # from an index
])
def test_only_a_local_folder_counts_as_a_dev_build(record, dev):
    assert (cli.dev_source(record) is not None) == dev


def test_dev_version_names_the_source_commit(tmp_path, monkeypatch):
    src = tmp_path / "checkout"
    src.mkdir()
    git = ["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    (src / "f").write_text("x")
    subprocess.run([*git, "add", "f"], check=True)
    subprocess.run([*git, "commit", "-qm", "c"], check=True)
    sha = subprocess.run([*git, "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(cli, "install_record", lambda: {"url": src.as_uri(), "dir_info": {}})
    assert cli.build_version() == f"{__version__}+dev.{sha}"
    (src / "f").write_text("y")
    assert cli.build_version() == f"{__version__}+dev.{sha}.dirty"
    monkeypatch.setattr(cli, "install_record", lambda: {"url": "file:///w.whl", "archive_info": {}})
    assert cli.build_version() == __version__


@pytest.mark.parametrize("op", sorted(cli.GUARDED))
def test_dev_build_stops_operations_that_change_a_server(monkeypatch, op):
    monkeypatch.delenv("HOSTKIT_ALLOW_DEV", raising=False)
    with pytest.raises(cli.Stop, match="dev build"):
        cli.check_dev(op, "0.1.0+dev.abc1234")
    cli.check_dev("render", "0.1.0+dev.abc1234")
    cli.check_dev(op, "0.1.0")


def test_dev_build_override_warns(monkeypatch, capsys):
    monkeypatch.setenv("HOSTKIT_ALLOW_DEV", "1")
    cli.check_dev("deploy", "0.1.0+dev.abc1234.dirty")
    assert "HOSTKIT_ALLOW_DEV=1" in capsys.readouterr().err


# ---------------------------------------------------------------- secrets

def git_repo_with(tmp_path, name):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    f = repo / name
    f.write_text("X_BACKUP_KEY='k'\n")
    return repo, f


def test_a_secrets_file_tracked_by_git_is_refused(tmp_path, monkeypatch):
    repo, f = git_repo_with(tmp_path, "secrets.env")
    monkeypatch.setenv("HOSTKIT_SECRETS", str(f))
    cli.check_secrets()  # present but untracked: fine
    subprocess.run(["git", "-C", str(repo), "add", "secrets.env"], check=True)
    with pytest.raises(cli.Stop, match="tracked by git"):
        cli.run(["fetch-logs", "one", "2026-10-30"])


def test_a_missing_secrets_file_is_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("HOSTKIT_SECRETS", str(tmp_path / "absent.env"))
    cli.check_secrets()


# ------------------------------------------- rebuild --create and its state

STUBS = {
    # doctl: the account holds the test key.
    "doctl": 'echo "$STUB_FP"\n',
    # terraform: logs its arguments; `state list` shows a machine when the
    # stub state says so; a real apply "fails" so the run stops right there.
    "terraform": textwrap.dedent('''\
        echo "$*" >> "$STUB_LOG"
        case "$*" in
          *"state list"*) [ -f "$STUB_DIR/has-machine" ] && echo digitalocean_droplet.server; exit 0 ;;
          *"output -raw ip"*) if [ -f "$STUB_DIR/no-address-yet" ]; then rm "$STUB_DIR/no-address-yet"; else echo 203.0.113.9; fi; exit 0 ;;
          *"output -raw user"*) echo root; exit 0 ;;
          *"output -raw port"*) echo 22; exit 0 ;;
          *"state show"*) printf '    name                 = "%s"\n' "$(cat "$STUB_DIR/machine-name" 2>/dev/null || echo srv)"; exit 0 ;;
          *-refresh-only*) [ -f "$STUB_DIR/deleted-elsewhere" ] && rm -f "$STUB_DIR/has-machine"; exit 0 ;;
          *" apply "*) echo applied >> "$STUB_LOG"; [ -f "$STUB_DIR/apply-works" ] && exit 0; exit 1 ;;
        esac
        exit 0
        '''),
}


@pytest.fixture
def rebuild_env(tmp_path):
    """A server folder inside a git repo and stubbed doctl/terraform; returns
    (folder, run, log)."""
    stub = tmp_path / "stub"
    stub.mkdir()
    for name, body in STUBS.items():
        (stub / name).write_text("#!/bin/sh\n" + body)
        (stub / name).chmod(0o755)
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(home / ".ssh" / "id")], check=True)
    fp = subprocess.run(["ssh-keygen", "-lf", str(home / ".ssh" / "id.pub"), "-E", "md5"],
                        capture_output=True, text=True).stdout.split()[1].removeprefix("MD5:")
    repo = tmp_path / "ws"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    folder = server(repo)
    log = tmp_path / "terraform.log"
    env = dict(os.environ, PATH=f"{stub}{os.pathsep}{os.environ['PATH']}", HOME=str(home), STUB_FP=fp,
               STUB_LOG=str(log), STUB_DIR=str(stub), HOSTKIT_DO_CONTEXT="test", DIGITALOCEAN_TOKEN="t",
               HOSTKIT_HOME=str(HOME))

    def run(*args, env_extra=None, at=None):
        return subprocess.run(["bash", str(HOME / "ops" / "rebuild.sh"), "-i", str(at or folder), "--create",
                               "digitalocean", "--fresh", *args], env={**env, **(env_extra or {})},
                              capture_output=True, text=True)
    return folder, run, log, stub


def test_state_folder_must_be_ignored_by_git(rebuild_env):
    folder, run, log, _ = rebuild_env
    r = run()
    assert r.returncode == 2 and ".hostkit/ is not ignored by git" in r.stderr
    assert not log.exists()


def test_a_new_server_gets_its_own_state_beside_the_folder(rebuild_env):
    folder, run, log, _ = rebuild_env
    (folder.parent / ".gitignore").write_text(".hostkit/\n")
    r = run()
    calls = log.read_text()
    assert (folder / ".hostkit" / "terraform" / "main.tf").is_file()
    assert "workspace" not in calls and "-refresh-only" not in calls and "applied" in calls
    assert "already exists" not in r.stderr


def test_an_existing_machine_is_refused(rebuild_env):
    folder, run, log, stub = rebuild_env
    (folder.parent / ".gitignore").write_text(".hostkit/\n")
    (folder / ".hostkit" / "terraform").mkdir(parents=True)
    (folder / ".hostkit" / "terraform" / "terraform.tfstate").write_text("{}")
    (folder / ".hostkit" / "terraform" / "folder").write_text(f"{folder.resolve()}\n")
    (stub / "has-machine").write_text("")
    r = run()
    assert r.returncode == 2 and "droplet srv already exists" in r.stderr and "203.0.113.9" in r.stderr
    calls = log.read_text()
    assert "-refresh-only" in calls and "applied" not in calls


def test_a_machine_deleted_elsewhere_is_forgotten(rebuild_env):
    folder, run, log, stub = rebuild_env
    (folder.parent / ".gitignore").write_text(".hostkit/\n")
    (folder / ".hostkit" / "terraform").mkdir(parents=True)
    (folder / ".hostkit" / "terraform" / "terraform.tfstate").write_text("{}")
    (stub / "has-machine").write_text("")
    (stub / "deleted-elsewhere").write_text("")
    r = run()
    calls = log.read_text()
    assert "-refresh-only" in calls and "applied" in calls and "already exists" not in r.stderr


def test_replace_rebuilds_an_existing_machine_on_purpose(rebuild_env):
    folder, run, log, stub = rebuild_env
    (folder.parent / ".gitignore").write_text(".hostkit/\n")
    (folder / ".hostkit" / "terraform").mkdir(parents=True)
    (folder / ".hostkit" / "terraform" / "terraform.tfstate").write_text("{}")
    (folder / ".hostkit" / "terraform" / "folder").write_text(f"{folder.resolve()}\n")
    (stub / "has-machine").write_text("")
    run("--replace")
    assert "-replace=digitalocean_droplet.server" in log.read_text()


# ------------------------------------------------ read-only install folder

def snapshot(root):
    return {str(p): p.stat().st_mtime_ns for p in Path(root).rglob("*")}


@pytest.mark.skipif(shutil.which("docker") is None, reason="render needs Docker")
def test_render_writes_nothing_inside_a_read_only_install(tmp_path):
    pkg = tmp_path / "install"
    shutil.copytree(HOME, pkg / "hostkit", ignore=shutil.ignore_patterns("__pycache__"))
    for p in [pkg, *pkg.rglob("*")]:
        p.chmod(p.stat().st_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    before = snapshot(pkg)
    work = tmp_path / "work"
    shutil.copytree(EXAMPLE, work / "hello")
    env = dict(os.environ, PYTHONPATH=str(pkg))
    try:
        for op in (["render", "hello"], ["validate", "hello", "render", "keepalive"]):
            r = subprocess.run([sys.executable, "-c", "from hostkit.cli import main; main()", *op],
                               cwd=work, env=env, capture_output=True, text=True)
            assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
            assert "DEPRECATION" not in r.stdout + r.stderr, "Ansible deprecation warning during " + op[0]
        assert snapshot(pkg) == before
    finally:
        for p in [pkg, *pkg.rglob("*")]:
            p.chmod(p.stat().st_mode | stat.S_IWUSR)


@pytest.mark.skipif(shutil.which("docker") is None, reason="the edge test needs Docker")
def test_edge_test_args_paths_are_relative_to_the_server_folder(tmp_path):
    folder = tmp_path / "hello"
    shutil.copytree(EXAMPLE, folder)
    compose = folder / "apps" / "hello" / "compose.yml"
    # The real container gets no env files from the edge test: drop them.
    compose.write_text(compose.read_text().replace("    env_file:\n      - ${APP_DIR}/.env\n", ""))
    (folder / "edge-test.args").write_text("--real apps/hello/compose.yml:hello-web\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    r = subprocess.run(["bash", str(HOME / "ci" / "validate.sh"), str(folder), "edge", "--update"],
                       cwd=elsewhere, env=cli.child_env(__version__), capture_output=True, text=True)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    assert "did not run" not in r.stdout


def test_the_child_replaces_the_command(tmp_path, monkeypatch):
    folder = server(tmp_path, __version__)
    seen = {}
    monkeypatch.setattr(cli, "build_version", lambda: __version__)
    monkeypatch.setattr(cli.os, "execvpe", lambda f, argv, env: seen.update(f=f, argv=argv, env=env))
    cli.run(["render", str(folder), "--check"])
    assert seen["argv"] == cli.command("render", [str(folder), "--check"]) and seen["f"] == "ansible-playbook"
    assert seen["env"]["HOSTKIT_BUILD"] == __version__


def test_ctrl_c_reaches_the_child_and_its_status_is_kept(tmp_path):
    script = tmp_path / "slow.sh"
    script.write_text("trap 'echo interrupted; exit 7' INT\necho ready\nsleep 30 >/dev/null & wait\n")
    code = ("import sys; from hostkit import cli; "
            f"cli.SCRIPTS['test-server'] = {str(script)!r}; sys.argv = ['hostkit', 'test-server']; cli.main()")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "ready"
    p.send_signal(signal.SIGINT)
    out, _ = p.communicate(timeout=10)
    assert "interrupted" in out and p.returncode == 7


@pytest.mark.parametrize("op", sorted(cli.GUARDED))
def test_run_refuses_a_dev_build_for_operations_that_change_a_server(tmp_path, monkeypatch, op):
    monkeypatch.delenv("HOSTKIT_ALLOW_DEV", raising=False)
    monkeypatch.setenv("HOSTKIT_SECRETS", str(tmp_path / "absent.env"))
    monkeypatch.setattr(cli, "install_record", lambda: {"url": tmp_path.as_uri(), "dir_info": {"editable": True}})
    monkeypatch.setattr(cli.os, "execvpe", lambda *a: pytest.fail(f"{op} ran a dev build"))
    folder = server(tmp_path, __version__)
    with pytest.raises(cli.Stop, match="dev build"):
        cli.run([op, str(folder)])


def manifest_version(tmp_path, env):
    """Evaluates the deploy role's `hostkit manifest` version argument the way the
    deploy does, with playbook_dir beside a VERSION file."""
    import yaml
    tasks = yaml.safe_load((HOME / "ansible" / "roles" / "hostkit" / "tasks" / "deploy.yml").read_text())
    task = next(t for t in tasks if t.get("name", "").startswith("Record what was deployed"))
    expr = task["ansible.builtin.command"]["argv"][2]
    (tmp_path / "ansible").mkdir(exist_ok=True)
    (tmp_path / "VERSION").write_text((HOME / "VERSION").read_text())
    pb = tmp_path / "ansible" / "v.yml"
    pb.write_text(yaml.safe_dump([{"hosts": "localhost", "gather_facts": False,
                                   "tasks": [{"ansible.builtin.debug": {"msg": "V=" + expr}}]}]))
    r = subprocess.run([os.path.join(os.path.dirname(sys.executable), "ansible-playbook"), str(pb)],
                       env={**cli.child_env("unused"), **env}, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout[-1500:]
    return next(ln.split('"V=')[1].rstrip('"') for ln in r.stdout.splitlines() if '"V=' in ln)


def test_manifest_records_the_build_or_the_shipped_version(tmp_path):
    assert manifest_version(tmp_path, {"HOSTKIT_BUILD": ""}) == __version__
    assert manifest_version(tmp_path, {"HOSTKIT_BUILD": "0.1.0+dev.abc1234.dirty"}) == "0.1.0+dev.abc1234.dirty"


def test_state_copied_from_another_server_is_never_touched(rebuild_env):
    folder, run, log, stub = rebuild_env
    (folder.parent / ".gitignore").write_text(".hostkit/\n")
    (folder / ".hostkit" / "terraform").mkdir(parents=True)
    (folder / ".hostkit" / "terraform" / "terraform.tfstate").write_text("{}")
    (stub / "has-machine").write_text("")
    (stub / "machine-name").write_text("original-server")
    for extra in ([], ["--replace"]):
        r = run(*extra)
        assert r.returncode == 2 and "holds droplet original-server" in r.stderr and "another server folder" in r.stderr
    assert "applied" not in log.read_text() and "-replace=" not in log.read_text()


def test_a_read_only_install_does_not_break_a_second_create(rebuild_env, tmp_path):
    folder, run, log, _ = rebuild_env
    (folder.parent / ".gitignore").write_text(".hostkit/\n")
    ro = tmp_path / "ro-install"
    shutil.copytree(HOME / "terraform", ro / "terraform")
    shutil.copytree(HOME / "ops", ro / "ops")
    for p in [ro, *ro.rglob("*")]:
        p.chmod(p.stat().st_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    try:
        for _ in range(2):
            r = run(env_extra={"HOSTKIT_HOME": str(ro)})
            assert "Permission denied" not in r.stderr, r.stderr
        assert log.read_text().count("applied") == 2
        assert (folder / ".hostkit" / "terraform" / "main.tf").stat().st_mode & 0o777 == 0o644
    finally:
        for p in [ro, *ro.rglob("*")]:
            p.chmod(p.stat().st_mode | stat.S_IWUSR)


def test_check_backup_access_runs_under_the_systems_bash(tmp_path):
    """The laptop side runs under /bin/bash (3.2 on macOS); the comparison
    script it sends (with its associative array) runs on the server's bash."""
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "ssh").write_text('#!/bin/sh\ncat > "$STUB_IN"; for a; do last=$a; done; printf "%s" "$last" > "$STUB_CMD"\n')
    (stub / "ssh").chmod(0o755)
    secrets = tmp_path / "secrets.env"
    secrets.write_text("".join(f"MY_SERVER_BACKUP_{k}='{v}'\n" for k, v in
                               [("REPOSITORY", "s3:x"), ("REGION", "r"), ("KEY_ID", "i"), ("KEY", "k"),
                                ("RESTIC_PASSWORD", "p")]))
    env = dict(os.environ, PATH=f"{stub}{os.pathsep}{os.environ['PATH']}", HOSTKIT_SECRETS=str(secrets),
               STUB_IN=str(tmp_path / "in"), STUB_CMD=str(tmp_path / "cmd"))
    r = subprocess.run(["/bin/bash", str(HOME / "ops" / "check-backup-access.sh"), "203.0.113.10", "22",
                        "--env", "my-server"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "in").read_text() == "s3:x\nr\ni\nk\np\n"
    assert (tmp_path / "cmd").read_text().startswith("bash -c ")


MODES = {
    "proxy": "    tls: proxy\n    trusted_proxies: [203.0.113.0/24]\n",
    "certs": "    tls: certs\n    certs:\n      - {hosts: [hello.example.com], cert: hello/fullchain.pem, key: hello/privkey.pem}\n",
}


@pytest.mark.skipif(shutil.which("docker") is None, reason="render and the edge test need Docker")
@pytest.mark.parametrize("mode", sorted(MODES))
def test_example_in_each_tls_mode_renders_validates_and_answers(tmp_path, mode):
    folder = tmp_path / "hello"
    shutil.copytree(EXAMPLE, folder)
    settings = folder / "host_vars" / "my-server.yml"
    text = settings.read_text()
    assert "    acme_email: ops@example.com\n" in text
    settings.write_text(text.replace("    acme_email: ops@example.com\n", "    acme_email: ops@example.com\n" + MODES[mode]))
    (folder / "edge-responses.txt").write_text("")
    env = cli.child_env(__version__)

    def run(*args, subnet):
        return subprocess.run([sys.executable, "-c", "from hostkit.cli import main; main()", *args],
                              env={**env, "HOSTKIT_EDGE_TEST_SUBNET": subnet}, capture_output=True, text=True)

    r = run("render", str(folder), subnet="auto")
    assert r.returncode == 0, r.stdout[-2000:]
    assert not (folder / "rendered" / "config" / "edge" / "caddy").exists()
    r = run("validate", str(folder), "edge", "--update", subnet="10.201.0.0/16")
    assert "updated" in r.stdout, r.stdout[-2000:]
    # Recorded on one subnet, checked on another: the answers do not depend on it.
    r = run("validate", str(folder), subnet="10.202.0.0/16")
    assert r.returncode == 0, r.stdout[-3000:]
    answers = (folder / "edge-responses.txt").read_text()
    assert "/caddy/ask" not in answers
    if mode == "proxy":
        assert "hello.example.com GET / untrusted -> 403" in answers
        assert "hello.example.com POST / untrusted -> 403" in answers
        assert "hello.example.com POST /.well-known/csp-report untrusted -> 403" in answers
        assert "hello.example.com GET / plain-http-at-proxy -> 301" in answers
        assert "x-real-ip='198.51.100.7'" in answers           # the visitor, from the trusted proxy
    else:
        assert "hello.example.com GET / http -> 301" in answers
        assert "hello.example.com GET / https -> 200" in answers
        assert "unknown.example GET / https -> error SSLError" in answers
        assert "x-real-ip='<probe client>'" in answers         # forwarded headers from a visitor ignored
        assert "x-real-ip='203.0.113.50'" not in answers


def test_a_same_name_copy_never_acts_on_the_originals_machine(rebuild_env, tmp_path):
    folder, run, log, stub = rebuild_env
    (folder.parent / ".gitignore").write_text(".hostkit/\n")
    run()                                                    # first create records the folder
    assert (folder / ".hostkit" / "terraform" / "folder").read_text().strip() == str(folder.resolve())
    (folder / ".hostkit" / "terraform" / "terraform.tfstate").write_text("{}")
    (stub / "has-machine").write_text("")
    copy_parent = folder.parent / "copy"
    copy_parent.mkdir()
    copy = copy_parent / folder.name                         # same basename: the name check passes
    shutil.copytree(folder, copy)
    log.write_text("")
    for extra in ([], ["--replace"]):
        r = run(*extra, at=copy)
        assert r.returncode == 2 and f"belongs to {folder.resolve()}" in r.stderr and "delete" in r.stderr
        assert "echo '" in r.stderr                          # how to re-own a moved folder
    assert "apply" not in log.read_text()


def test_state_from_before_the_folder_record_is_adopted(rebuild_env):
    folder, run, log, _ = rebuild_env
    (folder.parent / ".gitignore").write_text(".hostkit/\n")
    (folder / ".hostkit" / "terraform").mkdir(parents=True)
    (folder / ".hostkit" / "terraform" / "terraform.tfstate").write_text("{}")
    r = run()
    assert "belongs to" not in r.stderr
    assert (folder / ".hostkit" / "terraform" / "folder").read_text().strip() == str(folder.resolve())


def test_state_left_by_a_failed_create_is_not_refreshed(rebuild_env):
    folder, run, log, _ = rebuild_env
    (folder.parent / ".gitignore").write_text(".hostkit/\n")
    (folder / ".hostkit" / "terraform").mkdir(parents=True)
    (folder / ".hostkit" / "terraform" / "terraform.tfstate").write_text("{}")   # no machine in it
    r = run()
    calls = log.read_text()
    assert "-refresh-only" not in calls and "applied" in calls and "already exists" not in r.stderr


def test_state_from_before_the_folder_record_with_a_machine_must_be_adopted_explicitly(rebuild_env):
    folder, run, log, stub = rebuild_env
    (folder.parent / ".gitignore").write_text(".hostkit/\n")
    (folder / ".hostkit" / "terraform").mkdir(parents=True)
    (folder / ".hostkit" / "terraform" / "terraform.tfstate").write_text("{}")
    (stub / "has-machine").write_text("")
    for extra in ([], ["--replace"]):
        r = run(*extra)
        assert r.returncode == 2 and "records no server folder" in r.stderr and "echo '" in r.stderr
    assert not (folder / ".hostkit" / "terraform" / "folder").exists()
    assert "-replace=" not in log.read_text() and "applied" not in log.read_text()
    (folder / ".hostkit" / "terraform" / "folder").write_text(f"{folder.resolve()}\n")   # adopted
    run("--replace")
    assert "-replace=digitalocean_droplet.server" in log.read_text()


def test_an_old_kit_settings_key_is_refused_with_the_rename_to_make(tmp_path):
    folder = tmp_path / "hello"
    shutil.copytree(EXAMPLE, folder)
    settings = folder / "host_vars" / "my-server.yml"
    settings.write_text(settings.read_text().replace("\nhostkit:\n", "\nkit:\n"))
    r = subprocess.run([sys.executable, "-c", "from hostkit.cli import main; main()", "render", str(folder)],
                       env=cli.child_env(__version__), capture_output=True, text=True)
    assert r.returncode != 0
    assert "still use the key `kit:`: rename it to `hostkit:`" in r.stdout


RESTIC_STUB = r"""#!/bin/sh
# A repository of counts per tag (STUB_DIR/<tag>); `tag` moves them, losing
# one when STUB_DIR/lose exists.
for a; do last=$a; done
case "$1" in
  snapshots) t=""; prev=""; for a; do [ "$prev" = --tag ] && t=$a; prev=$a; done
             n=$(cat "$STUB_DIR/$t" 2>/dev/null || echo 0); python3 -c "import json; print(json.dumps([{}]*$n))" ;;
  tag) old=""; new=""; prev=""; for a; do [ "$prev" = --tag ] && old=$a; [ "$prev" = --add ] && new=$a; prev=$a; done
       o=$(cat "$STUB_DIR/$old" 2>/dev/null || echo 0); n=$(cat "$STUB_DIR/$new" 2>/dev/null || echo 0)
       [ -e "$STUB_DIR/lose" ] && o=$((o - 1)); echo $((n + o)) > "$STUB_DIR/$new"; echo 0 > "$STUB_DIR/$old" ;;
esac
"""


def retag_env(tmp_path, counts, lose=False):
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "restic").write_text(RESTIC_STUB)
    (stub / "restic").chmod(0o755)
    for tag, n in counts.items():
        (stub / tag).write_text(str(n))
    if lose:
        (stub / "lose").write_text("")
    return dict(os.environ, PATH=f"{stub}{os.pathsep}{os.environ['PATH']}", STUB_DIR=str(stub))


def test_backup_retag_moves_every_tag_and_adds_up(tmp_path):
    env = retag_env(tmp_path, {"kit-backup": 3, "hostkit-backup": 1, "kit-final": 1, "kit-logs": 2})
    r = subprocess.run(["bash", str(HOME / "ops" / "backup-retag.sh"), "--here", "--host", "h"],
                       env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "after:  kit-backup=0 hostkit-backup=4" in r.stdout and "after:  kit-logs=0 hostkit-logs=2" in r.stdout


def test_backup_retag_stops_when_counts_do_not_add_up(tmp_path):
    env = retag_env(tmp_path, {"kit-backup": 3, "kit-final": 1}, lose=True)
    r = subprocess.run(["bash", str(HOME / "ops" / "backup-retag.sh"), "--here", "--host", "h"],
                       env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "counts do not add up" in r.stderr
    assert "final" not in r.stdout                         # stopped at the first tag


def test_create_waits_for_the_machines_address(rebuild_env):
    folder, run, log, stub = rebuild_env
    (folder.parent / ".gitignore").write_text(".hostkit/\n")
    (stub / "apply-works").write_text("")
    (stub / "no-address-yet").write_text("")                     # the first answer has no address
    (stub / "ssh").write_text("#!/bin/sh\nexit 0\n")
    (stub / "ansible-playbook").write_text("#!/bin/sh\nexit 1\n")    # stop right after the machine step
    for name in ("ssh", "ansible-playbook"):
        (stub / name).chmod(0o755)
    r = run(env_extra={"HOSTKIT_REBUILD_OUT": str(folder.parent / "out")})
    assert "machine: root@203.0.113.9 port 22" in r.stdout, r.stdout + r.stderr
    assert log.read_text().count("-refresh-only") == 1


# -- restoring backups made before 0.3.0 (R19) --------------------------------

def restore_env(tmp_path, staging):
    """restore-server.sh fetch with restic/docker/hostkit stubbed: the restored
    snapshot holds <root>/stacks/ORDER and, if given, dumps under `staging`."""
    root, work, stub = tmp_path / "root", tmp_path / "work", tmp_path / "stub"
    (root / "infra").mkdir(parents=True)
    (root / "infra" / "backup.env").write_text("RESTIC_REPOSITORY=/nowhere\n")
    stub.mkdir()
    (stub / "restic").write_text(textwrap.dedent(f'''\
        #!/bin/sh
        echo "restic $*" >> "{tmp_path}/calls"
        t=""; prev=""; for a; do [ "$prev" = --target ] && t=$a; prev=$a; done
        mkdir -p "$t{root}/stacks" && echo services > "$t{root}/stacks/ORDER" && echo kept > "$t{root}/infra-marker"
        {f'mkdir -p "$t/{staging}/postgres" && echo d > "$t/{staging}/postgres/shop.dump"' if staging else ':'}
        '''))
    for name in ("docker", "hostkit"):
        (stub / name).write_text("#!/bin/sh\nexit 0\n")
    for p in stub.iterdir():
        p.chmod(0o755)
    env = dict(os.environ, PATH=f"{stub}{os.pathsep}{os.environ['PATH']}", HOSTKIT_ROOT_DIR=str(root),
               HOSTKIT_RESTORE_WORK=str(work))
    return root, env


@pytest.mark.parametrize("staging", ["var/lib/kit-backup/staging", "var/lib/hostkit-backup/staging"])
def test_restore_reads_dumps_of_snapshots_made_before_and_after_0_3_0(tmp_path, staging):
    root, env = restore_env(tmp_path, staging)
    r = subprocess.run(["bash", str(HOME / "ops" / "restore-server.sh"), "fetch", "--host", "h"],
                       env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"dumps from /{staging}" in r.stdout
    calls = (tmp_path / "calls").read_text()
    assert "--tag hostkit-backup --tag kit-backup" in calls        # either tag: the newest nightly
    assert (root / "infra-marker").exists()


def test_restore_stops_when_the_snapshot_holds_no_dumps(tmp_path):
    root, env = restore_env(tmp_path, None)
    r = subprocess.run(["bash", str(HOME / "ops" / "restore-server.sh"), "fetch", "--host", "h", "--snapshot", "abc"],
                       env=env, capture_output=True, text=True)
    assert r.returncode == 1 and "holds no database dumps" in r.stdout
    assert not (root / "infra-marker").exists()                   # nothing placed


def test_fetch_logs_reads_log_copies_made_before_0_3_0(tmp_path):
    stub, out = tmp_path / "stub", tmp_path / "out"
    stub.mkdir()
    (stub / "docker").write_text(textwrap.dedent(f'''\
        #!/bin/sh
        # restic in Docker: snapshots lists one copy; restore writes the old layout under /out.
        echo "docker $*" >> "{tmp_path}/calls"
        o=""; prev=""; for a; do [ "$prev" = -v ] && case "$a" in *:/out) o=${{a%:/out}};; esac; prev=$a; done
        case "$*" in
          *" snapshots "*) echo '[{{"short_id":"s1","time":"2026-10-28T00:40:00Z"}}]' ;;
          *" restore "*) mkdir -p "$o/.restore/var/log/kit/journal/2026-10-27" && echo x > "$o/.restore/var/log/kit/journal/2026-10-27/00.gz" ;;
        esac
        '''))
    (stub / "docker").chmod(0o755)
    secrets = tmp_path / "secrets.env"
    secrets.write_text("".join(f"H_BACKUP_{k}='v'\n" for k in ("REPOSITORY", "REGION", "KEY_ID", "KEY", "RESTIC_PASSWORD")))
    env = dict(os.environ, PATH=f"{stub}{os.pathsep}{os.environ['PATH']}", HOSTKIT_SECRETS=str(secrets),
               XDG_CACHE_HOME=str(tmp_path / "cache"))
    r = subprocess.run(["bash", str(HOME / "ops" / "fetch-logs.sh"), "h", "2026-10-27", "--out", str(out)],
                       env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = (tmp_path / "calls").read_text()
    assert "--tag hostkit-logs --tag kit-logs" in calls and "--include /var/log/kit/journal/2026-10-27" in calls
    assert (out / "journal" / "2026-10-27" / "00.gz").exists()


def test_old_kit_variables_are_refused_with_the_rename_to_make(tmp_path):
    folder = tmp_path / "hello"
    shutil.copytree(EXAMPLE, folder)
    settings = folder / "host_vars" / "my-server.yml"
    settings.write_text(settings.read_text() + "\nkit_images_keep_previous: 2\n")
    r = subprocess.run([sys.executable, "-c", "from hostkit.cli import main; main()", "render", str(folder)],
                       env=cli.child_env(__version__), capture_output=True, text=True)
    assert r.returncode != 0 and "still name kit_images_keep_previous: rename each to hostkit_" in r.stdout


def test_backup_retag_shows_restics_error(tmp_path):
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "restic").write_text("#!/bin/sh\necho 'Fatal: wrong password or no key found' >&2\nexit 1\n")
    (stub / "restic").chmod(0o755)
    env = dict(os.environ, PATH=f"{stub}{os.pathsep}{os.environ['PATH']}")
    r = subprocess.run(["bash", str(HOME / "ops" / "backup-retag.sh"), "--here", "--host", "h"],
                       env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "restic snapshots failed: Fatal: wrong password" in r.stderr
    assert "Traceback" not in r.stderr


def start_env(tmp_path, fail_networks=False):
    """restore-server.sh start with hostkit/docker stubbed, after a fetch."""
    root, work, stub = tmp_path / "root", tmp_path / "work", tmp_path / "stub"
    (root / "stacks").mkdir(parents=True)
    (root / "stacks" / "ORDER").write_text("services app edge\n")
    (work / "var" / "lib" / "hostkit-backup" / "staging").mkdir(parents=True)
    (work / "srv" / "app.env").parent.mkdir(parents=True)
    (work / "srv" / "app.env").write_text("SECRET=x\n")
    stub.mkdir()
    (stub / "hostkit").write_text(f'#!/bin/sh\n[ "$1" = networks ] && {"exit 1" if fail_networks else ":"}\nexit 0\n')
    (stub / "docker").write_text("#!/bin/sh\nexit 0\n")
    for p in stub.iterdir():
        p.chmod(0o755)
    env = dict(os.environ, PATH=f"{stub}{os.pathsep}{os.environ['PATH']}", HOSTKIT_ROOT_DIR=str(root),
               HOSTKIT_RESTORE_WORK=str(work))
    return work, env


def test_a_finished_restore_removes_its_work_copy(tmp_path):
    work, env = start_env(tmp_path)
    r = subprocess.run(["bash", str(HOME / "ops" / "restore-server.sh"), "start"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not work.exists() and "work copy" in r.stdout and "removed" in r.stdout


def test_a_failed_restore_keeps_its_work_copy_for_another_start(tmp_path):
    work, env = start_env(tmp_path, fail_networks=True)
    r = subprocess.run(["bash", str(HOME / "ops" / "restore-server.sh"), "start"], env=env, capture_output=True, text=True)
    assert r.returncode != 0 and (work / "srv" / "app.env").exists()


def mongo_harness(tmp_path, docker_body):
    """The restore's Mongo functions (from restore-server.sh) with docker stubbed."""
    stub = tmp_path / "stub"
    stub.mkdir(exist_ok=True)
    (stub / "docker").write_text("#!/bin/sh\necho \"$*\" >> \"$CALLS\"\ncat >/dev/null\n" + docker_body)
    (stub / "docker").chmod(0o755)
    (tmp_path / "stg" / "mongo").mkdir(parents=True, exist_ok=True)
    (tmp_path / "stg" / "mongo" / "all.archive").write_text("archive")
    text = (HOME / "ops" / "restore-server.sh").read_text()
    funcs = "\n".join(re.findall(r"(?ms)^(?:log\(\).*?$|(?:retry|mongo_pass|mongo_restore_once)\(\) \{.*?^\})", text))
    script = (f"set -Eeuo pipefail\nSTAGING={tmp_path}/stg WORK={tmp_path} RETRY_SLEEP=0\n{funcs}\n"
              "retry mongo_restore_once c1\n")
    env = dict(os.environ, PATH=f"{stub}{os.pathsep}{os.environ['PATH']}", CALLS=str(tmp_path / "calls"))
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)


def test_mongo_restores_data_first_then_users_and_roles_in_one_attempt(tmp_path):
    r = mongo_harness(tmp_path, 'echo "5 document(s) restored successfully. 0 document(s) failed to restore." >&2\n')
    assert r.returncode == 0, r.stdout + r.stderr
    assert "attempt" not in r.stdout and "mongo: 5 document(s) restored successfully" in r.stdout
    calls = (tmp_path / "calls").read_text().split("exec -i c1 ")[1:]
    assert len(calls) == 2
    assert "--nsExclude admin.system.users --nsExclude admin.system.roles" in calls[0]
    assert "--nsInclude admin.system.users --nsInclude admin.system.roles --nsInclude admin.system.version" in calls[1]


def test_a_real_mongo_failure_still_fails_with_its_own_error(tmp_path):
    r = mongo_harness(tmp_path, 'printf "x\\tFailed: shop.items: error creating indexes: boom\\n" >&2\n'
                                'printf "x\\t5 document(s) restored successfully. 0 document(s) failed to restore.\\n" >&2\n'
                                'exit 1\n')
    assert r.returncode != 0
    assert "mongo (data): Failed: shop.items: error creating indexes: boom" in r.stdout
    assert "document(s) restored" not in r.stdout                       # the summary is not the error
    assert r.stdout.count("attempt") == 4                               # retried, then failed


def test_the_wheel_check_allows_a_slow_package_index():
    text = (HOME.parents[1] / "scripts" / "wheel-check.sh").read_text()
    assert 'export UV_HTTP_TIMEOUT="${UV_HTTP_TIMEOUT:-300}"' in text
    assert text.index("UV_HTTP_TIMEOUT") < text.index("\"$UV\" tool install")


def test_the_example_says_its_acme_contact_must_be_replaced():
    settings = (EXAMPLE / "host_vars" / "my-server.yml").read_text()
    assert "Let's Encrypt refuses example.com" in settings
    assert "acme_email must be a real address" in (HOME.parents[1] / "README.md").read_text()


def test_the_upgrade_note_says_the_old_caches_can_go():
    note = (HOME.parents[1] / "docs" / "upgrade-0.3.md").read_text()
    assert "~/.cache/kit-fetch-logs" in note and "delete them" in note


def test_a_docker_error_during_a_mongo_restore_is_reported_whatever_its_case(tmp_path):
    r = mongo_harness(tmp_path, 'echo "Error response from daemon: No such container: c1" >&2\nexit 1\n')
    assert r.returncode != 0
    assert "mongo (data): Error response from daemon: No such container: c1" in r.stdout


def test_the_docs_say_what_the_watch_learns_and_where_restic_016_needs_a_hand():
    ops_doc = (HOME.parents[1] / "docs" / "operations.md").read_text()
    section = ops_doc[ops_doc.index("#### hostkit's own runs and the watch"):]
    assert "newly added to\n`security_watch_files` is learnt by the next `hostkit host` run" in section
    assert "That last case holds only when\nthe run reaches its end" in section
    assert "provided that run reaches its\n  end" in (HOME.parents[1] / "CHANGELOG.md").read_text()
    table = ops_doc[:ops_doc.index("#### hostkit's own runs and the watch")]
    assert table.rstrip().splitlines()[-1].startswith("|")                     # the section follows the table
    rows = table[table.index("| `security: …` from `watch`"):].rstrip().split("\n")
    assert all(r.startswith("|") for r in rows)                                 # no gap splits the table
    rebuild = (HOME.parents[1] / "docs" / "rebuild-server.md").read_text()
    assert "`rest:`, `b2:` or\n`sftp:` a new repository stops the host setup" in rebuild and "restic init" in rebuild


def test_the_changelog_heads_with_this_version_and_how_to_upgrade_to_it():
    version = (HOME / "VERSION").read_text().strip()
    changelog = (HOME.parent.parent / "CHANGELOG.md").read_text()
    top = changelog.split("\n## ")[1]
    assert top.startswith(f"{version} — ")
    assert "\n### Upgrade\n" in top                    # a minor release changes a default
    assert version == "0.4.0" and "updates_mode: install" in top
    example = (HOME / "examples" / "hello-server" / "host_vars" / "my-server.yml").read_text()
    assert f'hostkit_version: "{version}"' in example
