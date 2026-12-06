"""Unit tests for ops/hostkit.py, the server-side `hostkit` command (the
parts that need no Docker).

  uv run pytest
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(__file__)
spec = importlib.util.spec_from_file_location("ops_hostkit", os.path.join(HERE, "..", "src", "hostkit", "ops", "hostkit.py"))
ops = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ops)
_spec = importlib.util.spec_from_file_location(
    "hostkit_filters", os.path.join(HERE, "..", "src", "hostkit", "ansible", "filter_plugins", "hostkit.py"))
render = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render)


def test_both_sides_name_the_mounted_images_variable_alike():
    for name in ("bazaar-dashboard", "web", "a.b-c_d"):
        assert ops.mounted_images_var(name) == render.mounted_images_var(name)


def test_repository_drops_the_tag_but_not_a_registry_port():
    assert ops.repository("ghcr.io/x/app:main") == "ghcr.io/x/app"
    assert ops.repository("registry:5000/app") == "registry:5000/app"
    assert ops.repository("registry:5000/app:v1") == "registry:5000/app"


def test_history_is_newest_build_first_without_duplicates():
    h = {}
    ops.remember(h, "x/app:main", "sha256:b", "2026-10-02T00:00:00Z")
    ops.remember(h, "x/app:main", "sha256:a", "2026-10-01T00:00:00Z")   # an older build, seen later
    ops.remember(h, "x/app:main", "sha256:b", "2026-10-02T00:00:00Z")
    assert [e[0] for e in h["x/app:main"]] == ["sha256:b", "sha256:a"]
    assert [e[0] for e in ops.older_builds(h, "x/app:main", "2026-10-02T00:00:00Z")] == ["sha256:a"]
    assert ops.older_builds(h, "x/app:main", "2026-10-01T00:00:00Z") == []


def test_kept_builds_are_the_newest_per_reference():
    h = {"x/app:main": [["c", "3"], ["b", "2"], ["a", "1"]], "x/app:staging": [["s", "1"]]}
    assert ops.keep_ids(h, 1) == {"c", "b", "s"}
    assert ops.keep_ids(h, 0) == {"c", "s"}


def test_postgres_password_quotes_are_doubled():
    sql = ops.postgres_create_sql({"user": "shop", "database": "shop"}, "it's")
    assert "PASSWORD 'it''s'" in sql and "it's" not in sql


def test_stacks_the_deploy_no_longer_lists_are_strays(tmp_path, monkeypatch):
    for d in ("services", "bazaar", "oldapp", ".retired", "edge"):
        (tmp_path / d).mkdir()
    for d in ("services", "bazaar", "oldapp", "edge"):
        (tmp_path / d / ".env").write_text("COMPOSE_PROJECT_NAME=x\n")
    (tmp_path / "notastack").mkdir()
    (tmp_path / "ORDER").write_text("services bazaar edge\n")
    monkeypatch.setattr(ops, "STACKS", str(tmp_path))
    assert ops.order() == ["services", "bazaar", "edge"]
    assert ops.stray_stacks(ops.order()) == ["oldapp"]


def test_drift_reads_what_composes_dry_run_would_do():
    # Compose 2.39.4's output on prod (bazaar without hostkit's mounted-image variables).
    text = """ DRY-RUN MODE -  Container bazaar-bazaar-files-1  Running
 DRY-RUN MODE -  Container bazaar-bazaar-dashboard-1  Recreate
 DRY-RUN MODE -  Container bazaar-bazaar-website-1  Running
 DRY-RUN MODE -  Container bazaar-bazaar-dashboard-1  Recreated
 DRY-RUN MODE -  Container 2c5509ef582b_bazaar-bazaar-dashboard-1  Starting
 DRY-RUN MODE -  Container 2c5509ef582b_bazaar-bazaar-dashboard-1  Started
 DRY-RUN MODE -  Container bazaar-bazaar-new-1  Create"""
    assert ops.dry_run_states(text) == {"bazaar-bazaar-files-1": "Running", "bazaar-bazaar-dashboard-1": "Recreate",
                                        "bazaar-bazaar-website-1": "Running", "bazaar-bazaar-new-1": "Create"}
    assert ops.dry_run_states("something else entirely") == {}


def test_lifecycle_plan_and_what_needs_confirmation(tmp_path, monkeypatch):
    stacks, bundle = tmp_path / "stacks", tmp_path / "bundle" / "stacks"
    for d in ("web", "shop", "old", "blog"):
        (stacks / d).mkdir(parents=True)
        (stacks / d / ".env").write_text("COMPOSE_PROJECT_NAME=x\nKIT_STATE=running\n")
    (stacks / "ORDER").write_text("web shop old blog\n")
    (bundle / "web").mkdir(parents=True)
    (bundle / "web" / ".env").write_text("HOSTKIT_STATE=paused\n")
    (bundle / "shop").mkdir()
    (bundle / "shop" / ".env").write_text("HOSTKIT_STATE=down\n")
    (bundle / "blog").mkdir()
    (bundle / "blog" / ".env").write_text("HOSTKIT_STATE=running\n")
    (bundle / "ORDER").write_text("web shop blog\n")              # old: removed from the repository
    monkeypatch.setattr(ops, "STACKS", str(stacks))
    monkeypatch.setattr(ops, "running_containers", lambda s: ["c"])
    plan = ops.lifecycle_plan(str(tmp_path / "bundle"))
    assert plan == [("pause", "web"), ("down", "shop"), ("destroy", "old")]
    assert ops.unconfirmed(plan, "shop") == [("destroy", "old")]
    assert ops.unconfirmed(plan, "shop, old") == []
    (stacks / "shop" / ops.WIPED).write_text("")                 # already emptied: nothing to confirm again
    monkeypatch.setattr(ops, "running_containers", lambda s: [])  # already paused
    assert ops.lifecycle_plan(str(tmp_path / "bundle")) == [("destroy", "old")]


def test_a_server_with_nothing_deployed_yet(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "STACKS", str(tmp_path / "stacks"))
    assert ops.order() == [] and ops.stray_stacks([]) == []


# -- edge.tls certs: staging, swap, rollback (residual warning 2) ---------------

import json  # noqa: E402
import types  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture
def certs(tmp_path, monkeypatch):
    """A server root with infra/certs/ sources and a bundle naming them."""
    root = tmp_path / "root"
    src = root / "infra" / "certs" / "shop"
    src.mkdir(parents=True)
    (src / "fullchain.pem").write_text("CERT-1")
    (src / "privkey.pem").write_text("KEY-1")
    (root / "infra" / "certs" / "live").mkdir()
    os.symlink(src / "fullchain.pem", root / "infra" / "certs" / "live" / "cert.pem")
    bundle = tmp_path / "bundle"
    (bundle / "stacks" / "edge").mkdir(parents=True)
    (bundle / "stacks" / "edge" / "certs.json").write_text(json.dumps(
        {"source": str(root / "infra" / "certs"),
         "files": {"shop.crt": "live/cert.pem", "shop.key": "shop/privkey.pem"}}))
    monkeypatch.setattr(ops, "CERTS_LIVE", str(root / "config" / "edge" / "certs"))
    monkeypatch.setattr(ops, "NGINX_UID", os.getuid())
    monkeypatch.setattr(ops, "NGINX_GID", os.getgid())
    monkeypatch.setattr(ops, "CERTS_UID", os.getuid())
    return types.SimpleNamespace(root=root, src=src, bundle=bundle, live=root / "config" / "edge" / "certs")


def test_certs_plan_follows_the_bundle_and_reports_missing_files(certs):
    plan = ops.certs_plan(str(certs.bundle))
    assert plan == {"shop.crt": str(certs.root / "infra/certs/live/cert.pem"),
                    "shop.key": str(certs.root / "infra/certs/shop/privkey.pem")}
    assert ops.missing_certs(plan) == []
    (certs.src / "privkey.pem").unlink()
    assert ops.missing_certs(plan) == [f"{plan['shop.key']} (for shop.key)"]
    assert ops.certs_plan(str(certs.bundle / "nowhere")) is None


def test_staged_certificates_are_copies_with_nginx_modes(certs):
    staged = ops.stage_certs(ops.certs_plan(str(certs.bundle)))
    crt, key = os.path.join(staged, "shop.crt"), os.path.join(staged, "shop.key")
    assert not os.path.islink(crt) and open(crt).read() == "CERT-1"      # symlink followed
    assert os.stat(key).st_mode & 0o777 == 0o640 and os.stat(crt).st_mode & 0o777 == 0o644
    assert staged.endswith("certs.staged") and not certs.live.exists()   # live untouched


def test_swap_keeps_the_previous_set_and_the_folder_itself(certs):
    plan = ops.certs_plan(str(certs.bundle))
    ops.swap_certs(ops.stage_certs(plan))
    inode = os.stat(certs.live).st_ino
    assert ops.certs_changed(plan) == []
    (certs.src / "fullchain.pem").write_text("CERT-2")
    (certs.live / "old.crt").write_text("stale")
    assert ops.certs_changed(plan) == ["shop.crt"]
    ops.swap_certs(ops.stage_certs(plan))
    assert (certs.live / "shop.crt").read_text() == "CERT-2" and not (certs.live / "old.crt").exists()
    assert os.stat(certs.live).st_ino == inode                          # bind mount keeps working
    assert (certs.live.parent / "certs.previous" / "shop.crt").read_text() == "CERT-1"
    assert not (certs.live.parent / "certs.staged").exists()


def nginx_env(monkeypatch, tmp_path, staged_rc, live_rc, mounts=("/etc/nginx/hostkit", "/etc/nginx/certs")):
    """cmd_nginx with Docker stubbed: the staged test and the live test answer
    staged_rc / live_rc; returns the calls made."""
    calls = []
    monkeypatch.setattr(ops, "ROOT", str(tmp_path / "root"))
    monkeypatch.setattr(ops, "compose", lambda *a, **k: types.SimpleNamespace(
        stdout=json.dumps({"services": {"nginx": {"image": "nginx:test"}}})))
    monkeypatch.setattr(ops, "edge_containers", lambda: {"nginx": {
        "Name": "/edge-nginx-1", "State": {"Status": "running"}, "Mounts": [{"Destination": d} for d in mounts]}})

    def run(args, check=True, **kw):
        calls.append(args)
        rc = staged_rc if args[:3] == ["docker", "run", "--rm"] else live_rc if "-t" in args else 0
        return types.SimpleNamespace(returncode=rc, stdout="", stderr="nginx: [emerg] key values mismatch")
    monkeypatch.setattr(ops, "run", run)
    return calls


def staged_config(tmp_path, text):
    d = tmp_path / "staged-nginx"
    d.mkdir(exist_ok=True)
    (d / "nginx.conf").write_text(text)
    return str(d)


def live_config(tmp_path, text):
    live = tmp_path / "root" / "config" / "edge" / "nginx"
    live.mkdir(parents=True, exist_ok=True)
    (live / "nginx.conf").write_text(text)
    return live


def test_a_failing_staged_test_leaves_the_live_edge_untouched(certs, monkeypatch, tmp_path):
    plan = ops.certs_plan(str(certs.bundle))
    ops.swap_certs(ops.stage_certs(plan))
    live = live_config(tmp_path, "OLD")
    (certs.src / "privkey.pem").write_text("KEY-THAT-DOES-NOT-MATCH")
    calls = nginx_env(monkeypatch, tmp_path, staged_rc=1, live_rc=0)
    with pytest.raises(SystemExit) as e:
        ops.cmd_nginx(types.SimpleNamespace(staged=staged_config(tmp_path, "NEW"), certs=plan, image="nginx:test"))
    assert "the live edge is untouched" in str(e.value) and "key values mismatch" in str(e.value)
    assert (live / "nginx.conf").read_text() == "OLD" and (certs.live / "shop.key").read_text() == "KEY-1"
    assert not (certs.live.parent / "certs.staged").exists()
    staged_test = calls[0]
    assert "--user" in staged_test and staged_test[staged_test.index("--user") + 1] == f"{ops.NGINX_UID}:{ops.NGINX_GID}"
    assert any(m.endswith("certs.staged:/etc/nginx/certs:ro") for m in staged_test)
    assert not any("reload" in c for c in calls)


def test_a_live_refusal_puts_back_the_previous_config_and_certificates(certs, monkeypatch, tmp_path):
    plan = ops.certs_plan(str(certs.bundle))
    ops.swap_certs(ops.stage_certs(plan))
    live = live_config(tmp_path, "OLD")
    (certs.src / "fullchain.pem").write_text("CERT-2")
    nginx_env(monkeypatch, tmp_path, staged_rc=0, live_rc=1)
    with pytest.raises(SystemExit) as e:
        ops.cmd_nginx(types.SimpleNamespace(staged=staged_config(tmp_path, "NEW"), certs=plan, image="nginx:test"))
    assert "previous config put back" in str(e.value)
    assert (live / "nginx.conf").read_text() == "OLD" and (certs.live / "shop.crt").read_text() == "CERT-1"


def test_new_certificates_are_installed_then_nginx_reloads(certs, monkeypatch, tmp_path):
    plan = ops.certs_plan(str(certs.bundle))
    live_config(tmp_path, "OLD")
    calls = nginx_env(monkeypatch, tmp_path, staged_rc=0, live_rc=0)
    ops.cmd_nginx(types.SimpleNamespace(staged=staged_config(tmp_path, "NEW"), certs=plan, image="nginx:test"))
    assert (certs.live / "shop.crt").read_text() == "CERT-1" and (certs.live / "shop.key").read_text() == "KEY-1"
    assert any("reload" in c for c in calls)


def test_a_running_nginx_without_the_certificate_folder_waits_for_the_recreate(certs, monkeypatch, tmp_path, capsys):
    plan = ops.certs_plan(str(certs.bundle))
    live_config(tmp_path, "OLD")
    calls = nginx_env(monkeypatch, tmp_path, staged_rc=0, live_rc=1, mounts=("/etc/nginx/hostkit",))
    ops.cmd_nginx(types.SimpleNamespace(staged=staged_config(tmp_path, "NEW"), certs=plan, image="nginx:test"))
    assert "no certificate folder yet" in capsys.readouterr().out
    assert not any(c[:2] == ["docker", "exec"] for c in calls)


def test_install_refuses_a_missing_certificate_before_copying_anything(certs, monkeypatch, tmp_path):
    monkeypatch.setattr(ops, "ROOT", str(certs.root))
    monkeypatch.setattr(ops, "lifecycle_plan", lambda src=None: [])
    (certs.bundle / "stacks" / "edge" / "compose.yml").write_text("services: {}\n")
    (certs.src / "privkey.pem").unlink()
    with pytest.raises(SystemExit) as e:
        ops.cmd_install(types.SimpleNamespace(bundle=str(certs.bundle), confirm_remove="", dry_run=False))
    assert "nothing installed: certificate files missing" in str(e.value) and "privkey.pem" in str(e.value)
    assert not (certs.root / "stacks").exists()



def test_certificate_files_belong_to_root_and_nginx_reads_them_through_its_group(certs):
    plan = ops.certs_plan(str(certs.bundle))
    ops.swap_certs(ops.stage_certs(plan))
    for p in (certs.live, certs.live / "shop.crt", certs.live / "shop.key"):
        st = os.stat(p)
        assert (st.st_uid, st.st_gid) == (ops.CERTS_UID, ops.NGINX_GID)
    assert os.stat(certs.live).st_mode & 0o777 == 0o750


def test_a_symlink_planted_in_the_certificate_folder_is_refused(certs, tmp_path):
    plan = ops.certs_plan(str(certs.bundle))
    ops.swap_certs(ops.stage_certs(plan))
    victim = tmp_path / "victim"
    victim.write_text("root's file")
    os.symlink(victim, certs.live / "evil.crt")
    with pytest.raises(SystemExit) as e:
        ops.swap_certs(ops.stage_certs(plan))
    assert "symlinks in" in str(e.value) and victim.read_text() == "root's file"


def test_a_link_at_the_temporary_name_is_never_followed(certs, tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("root's file")
    certs.live.mkdir(parents=True)
    os.symlink(victim, certs.live / "shop.crt.hostkit-new")
    ops.place_file(str(certs.src / "fullchain.pem"), str(certs.live / "shop.crt"), 0o644)
    assert victim.read_text() == "root's file" and (certs.live / "shop.crt").read_text() == "CERT-1"
    assert not (certs.live / "shop.crt").is_symlink()


CADDY_EDGE = "services:\n  caddy:\n    labels:\n      hostkit.role: tls-edge\n  nginx: {}\n"
PROXY_EDGE = "services:\n  nginx:\n    ports:\n    - 0.0.0.0:80:8080\n"
CERTS_EDGE = "services:\n  nginx:\n    ports:\n    - 0.0.0.0:80:8080\n    - 0.0.0.0:443:8443\n"


def test_edge_mode_is_read_from_the_rendered_compose():
    assert [ops.edge_mode(t) for t in (CADDY_EDGE, PROXY_EDGE, CERTS_EDGE)] == ["caddy", "proxy", "certs"]


@pytest.fixture
def switch(tmp_path, monkeypatch):
    """A server with a caddy-mode edge running, and a bundle for proxy mode."""
    root = tmp_path / "root"
    stacks = root / "stacks"
    (stacks / "edge").mkdir(parents=True)
    (stacks / "edge" / "compose.yml").write_text(CADDY_EDGE)
    (root / "config" / "edge" / "nginx").mkdir(parents=True)
    (root / "config" / "edge" / "nginx" / "nginx.conf").write_text("CADDY MODE")
    bundle = tmp_path / "bundle"
    (bundle / "stacks" / "edge").mkdir(parents=True)
    (bundle / "stacks" / "edge" / "compose.yml").write_text(PROXY_EDGE)
    (bundle / "config" / "edge" / "nginx").mkdir(parents=True)
    (bundle / "config" / "edge" / "nginx" / "nginx.conf").write_text("PROXY MODE")
    events = []
    monkeypatch.setattr(ops, "ROOT", str(root))
    monkeypatch.setattr(ops, "STACKS", str(stacks))
    monkeypatch.setattr(ops, "CERTS_LIVE", str(root / "config" / "edge" / "certs"))
    monkeypatch.setattr(ops, "EDGE_BEFORE", str(tmp_path / "edge-before-recreate"))
    monkeypatch.setattr(ops, "lifecycle_plan", lambda src=None: [])
    monkeypatch.setattr(ops, "nginx_image", lambda d: "nginx:test")
    monkeypatch.setattr(ops, "edge_containers", lambda: {"nginx": {
        "Name": "/edge-nginx-1", "State": {"Status": "running"}, "Mounts": [{"Destination": "/etc/nginx/hostkit"}]}})
    monkeypatch.setattr(ops, "cmd_volumes", lambda _: events.append("volumes"))
    monkeypatch.setattr(ops, "wait_healthy", lambda s, t: True)

    def compose(stack, *args, **kw):
        events.append(("compose", stack, args[0], (stacks / "edge" / "compose.yml").read_text()))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(ops, "compose", compose)
    return types.SimpleNamespace(root=root, stacks=stacks, bundle=bundle, events=events)


def docker_stub(monkeypatch, events, staged_rc=0):
    def run(args, check=True, **kw):
        events.append(("run", tuple(args[:3]) if args[:2] != ["docker", "exec"] else tuple(args)))
        return types.SimpleNamespace(returncode=staged_rc if args[:3] == ["docker", "run", "--rm"] else 0,
                                     stdout="", stderr="nginx: [emerg] bad")
    monkeypatch.setattr(ops, "run", run)


def test_a_mode_switch_recreates_the_edge_instead_of_reloading_it(switch, monkeypatch):
    docker_stub(monkeypatch, switch.events)
    ops.cmd_install(types.SimpleNamespace(bundle=str(switch.bundle), confirm_remove="", dry_run=False))
    assert not any(e[0] == "run" and "reload" in e[1] for e in switch.events if isinstance(e, tuple))
    ups = [e for e in switch.events if isinstance(e, tuple) and e[0] == "compose" and e[2] == "up"]
    assert len(ups) == 1 and ups[0][1] == "edge" and ups[0][3] == PROXY_EDGE    # new compose in place first
    assert (switch.root / "config" / "edge" / "nginx" / "nginx.conf").read_text() == "PROXY MODE"


def test_without_a_mode_switch_the_running_nginx_reloads(switch, monkeypatch):
    (switch.bundle / "stacks" / "edge" / "compose.yml").write_text(CADDY_EDGE)
    docker_stub(monkeypatch, switch.events)
    ops.cmd_install(types.SimpleNamespace(bundle=str(switch.bundle), confirm_remove="", dry_run=False))
    assert any(e[0] == "run" and "reload" in e[1] for e in switch.events if isinstance(e, tuple))
    assert not any(isinstance(e, tuple) and e[0] == "compose" for e in switch.events)


def test_a_failing_staged_test_installs_nothing_not_even_the_edge_compose(switch, monkeypatch):
    docker_stub(monkeypatch, switch.events, staged_rc=1)
    with pytest.raises(SystemExit) as e:
        ops.cmd_install(types.SimpleNamespace(bundle=str(switch.bundle), confirm_remove="", dry_run=False))
    assert "nothing installed" in str(e.value)
    assert (switch.stacks / "edge" / "compose.yml").read_text() == CADDY_EDGE
    assert (switch.root / "config" / "edge" / "nginx" / "nginx.conf").read_text() == "CADDY MODE"



def test_a_stacks_old_overlay_goes_once_the_new_one_is_installed(switch, monkeypatch):
    (switch.bundle / "stacks" / "edge" / "compose.yml").write_text(CADDY_EDGE)
    (switch.bundle / "stacks" / "shop").mkdir()
    (switch.bundle / "stacks" / "shop" / "hostkit.yml").write_text("services: {}\n")
    (switch.stacks / "shop").mkdir()
    (switch.stacks / "shop" / "kit.yml").write_text("services: {}\n")
    (switch.stacks / "other").mkdir()
    (switch.stacks / "other" / "kit.yml").write_text("services: {}\n")      # no hostkit.yml: kept
    docker_stub(monkeypatch, switch.events)
    ops.cmd_install(types.SimpleNamespace(bundle=str(switch.bundle), confirm_remove="", dry_run=False))
    assert not (switch.stacks / "shop" / "kit.yml").exists() and (switch.stacks / "shop" / "hostkit.yml").exists()
    assert (switch.stacks / "other" / "kit.yml").exists()


def test_an_edge_from_before_0_3_0_is_recreated_not_reloaded(switch, monkeypatch):
    old = "services:\n  caddy:\n    labels:\n      kit.role: tls-edge\n  nginx:\n    volumes:\n    - /srv/p/config/edge/nginx:/etc/nginx/kit:ro\n"
    new = ("services:\n  caddy:\n    labels:\n      hostkit.role: tls-edge\n  nginx:\n    volumes:\n"
           "    - /srv/p/config/edge/nginx:/etc/nginx/hostkit:ro\n")
    (switch.stacks / "edge" / "compose.yml").write_text(old)
    (switch.bundle / "stacks" / "edge" / "compose.yml").write_text(new)
    docker_stub(monkeypatch, switch.events)
    ops.cmd_install(types.SimpleNamespace(bundle=str(switch.bundle), confirm_remove="", dry_run=False))
    assert not any(e[0] == "run" and "reload" in e[1] for e in switch.events if isinstance(e, tuple))
    ups = [e for e in switch.events if isinstance(e, tuple) and e[0] == "compose" and e[2] == "up"]
    assert len(ups) == 1 and ups[0][3] == new


def test_a_paused_app_is_brought_to_the_new_config_without_starting(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ops, "STACKS", str(tmp_path))
    for s in ("shop", "blog", "old"):
        (tmp_path / s).mkdir()
    monkeypatch.setattr(ops, "state", lambda s: {"shop": "paused", "blog": "running", "old": "down"}[s])
    monkeypatch.setattr(ops, "compose", lambda s, *a, **k: calls.append((s, a)) or types.SimpleNamespace(returncode=0, stderr=""))
    monkeypatch.setattr(ops, "wait_healthy", lambda s, t: True)
    monkeypatch.setattr(ops, "record_images", lambda s: {})
    monkeypatch.setattr(ops, "prune_images", lambda *a, **k: None)
    monkeypatch.setattr(ops, "moving_refs", lambda s: {})
    with pytest.raises(SystemExit) as e:
        ops.cmd_up(types.SimpleNamespace(stacks=["shop", "blog", "old"], pull="missing", timeout=5))
    assert e.value.code == 0
    assert ("shop", ("up", "--no-start", "--remove-orphans", "--pull", "never")) in calls
    assert [c for c in calls if c[0] == "old"] == []                       # down: nothing created
    assert any(c[0] == "blog" and c[1][:2] == ("up", "-d") for c in calls)


def test_a_stack_installed_before_0_3_0_keeps_its_state(tmp_path):
    (tmp_path / "old").mkdir()
    (tmp_path / "old" / ".env").write_text("COMPOSE_FILE=compose.yml:kit.yml\nKIT_STATE=down\n")
    (tmp_path / "new").mkdir()
    (tmp_path / "new" / ".env").write_text("HOSTKIT_STATE=paused\n")
    assert ops.state("old", base=str(tmp_path)) == "down"      # not read as running (no data deletion asked)
    assert ops.state("new", base=str(tmp_path)) == "paused"


def test_a_down_app_emptied_before_0_3_0_is_not_planned_again(tmp_path, monkeypatch):
    stacks = tmp_path / "stacks"
    for s in ("old", "new", "fresh"):
        (stacks / s).mkdir(parents=True)
        (stacks / s / ".env").write_text("HOSTKIT_STATE=down\n")
    (stacks / "ORDER").write_text("old new fresh\n")
    (stacks / "old" / ".kit-wiped").write_text("")         # brought back by a rebuild from an older backup
    (stacks / "new" / ".hostkit-wiped").write_text("")
    monkeypatch.setattr(ops, "STACKS", str(stacks))
    monkeypatch.setattr(ops, "stray_stacks", lambda listed: [])
    assert ops.lifecycle_plan() == [("down", "fresh")]



def failing_compose(switch, monkeypatch, fail_up=1, healthy=(True,)):
    """compose stub whose first `fail_up` ups fail; wait_healthy answers `healthy` in turn."""
    ups, answers = [], list(healthy)

    def compose(stack, *args, **kw):
        if args[0] == "up":
            ups.append((switch.stacks / "edge" / "compose.yml").read_text())
            rc = 1 if len(ups) <= fail_up else 0
            return types.SimpleNamespace(returncode=rc, stdout="", stderr="no such image" if rc else "")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(ops, "compose", compose)
    monkeypatch.setattr(ops, "wait_healthy", lambda s, t: answers.pop(0) if answers else True)
    return ups


def test_a_failed_edge_recreate_brings_the_previous_edge_back(switch, monkeypatch):
    docker_stub(monkeypatch, switch.events)
    ups = failing_compose(switch, monkeypatch, fail_up=1)
    with pytest.raises(SystemExit) as e:
        ops.cmd_install(types.SimpleNamespace(bundle=str(switch.bundle), confirm_remove="", dry_run=False))
    assert "compose up failed: no such image" in str(e.value) and "the previous edge is back and healthy" in str(e.value)
    assert ups == [PROXY_EDGE, CADDY_EDGE]                           # new tried, previous started again
    assert (switch.stacks / "edge" / "compose.yml").read_text() == CADDY_EDGE
    assert (switch.root / "config" / "edge" / "nginx" / "nginx.conf").read_text() == "CADDY MODE"
    assert not os.path.exists(ops.EDGE_BEFORE)                      # back and healthy: no copy of the keys left


def test_an_unhealthy_new_edge_is_replaced_by_the_previous_one(switch, monkeypatch):
    docker_stub(monkeypatch, switch.events)
    ups = failing_compose(switch, monkeypatch, fail_up=0, healthy=(False, True))
    with pytest.raises(SystemExit) as e:
        ops.cmd_install(types.SimpleNamespace(bundle=str(switch.bundle), confirm_remove="", dry_run=False))
    assert "the new edge is not healthy" in str(e.value) and "previous edge is back" in str(e.value)
    assert ups == [PROXY_EDGE, CADDY_EDGE]


def test_a_healthy_recreate_leaves_no_snapshot(switch, monkeypatch, tmp_path):
    docker_stub(monkeypatch, switch.events)
    failing_compose(switch, monkeypatch, fail_up=0)
    ops.cmd_install(types.SimpleNamespace(bundle=str(switch.bundle), confirm_remove="", dry_run=False))
    assert not (tmp_path / "edge-before-recreate").exists()


def test_drift_ignore_covers_paths_and_containers_no_stack_started():
    lines = ["container tunnel: not from any deployed stack (project none)",
             "container stray-1: not from any deployed stack (project none)",
             "/srv/p/stacks/shop/compose.yml.rollback: not in the deployment",
             "/srv/p/config/edge/nginx/nginx.conf: changed since deploy"]
    kept = ops.drift_not_ignored(lines, ["container tunnel", "*.rollback"])
    assert kept == [lines[1], lines[3]]


def test_no_minio_client_alias_keeps_the_old_name():
    import re
    text = open(os.path.join(HERE, "..", "src", "hostkit", "ops", "hostkit.py")).read()
    assert re.findall(r"\bkit(root|check)\b", text) == []
    assert "mc alias set hostkitroot" in text and "mc alias set hostkitcheck" in text


def install_switch(switch):
    ops.cmd_install(types.SimpleNamespace(bundle=str(switch.bundle), confirm_remove="", dry_run=False))


def test_a_failure_before_the_new_edge_starts_still_brings_the_previous_one_back(switch, monkeypatch):
    docker_stub(monkeypatch, switch.events)
    ups = failing_compose(switch, monkeypatch, fail_up=0)
    monkeypatch.setattr(ops, "cmd_volumes", lambda _: sys.exit("hostkit: volume edge_caddy_data: docker failed"))
    with pytest.raises(SystemExit) as e:
        install_switch(switch)
    assert "stopped before the new edge was up: hostkit: volume edge_caddy_data" in str(e.value)
    assert "the previous edge is back and healthy" in str(e.value)
    assert ups == [CADDY_EDGE]                                      # only the previous edge was started
    assert (switch.stacks / "edge" / "compose.yml").read_text() == CADDY_EDGE
    assert not os.path.exists(ops.EDGE_BEFORE)


def test_a_failure_while_installing_brings_the_previous_edge_back(switch, monkeypatch):
    docker_stub(monkeypatch, switch.events)
    ups = failing_compose(switch, monkeypatch, fail_up=0)
    monkeypatch.setattr(ops, "nginx_apply", lambda *a, **k: sys.exit("hostkit: nginx config could not be placed"))
    with pytest.raises(SystemExit) as e:
        install_switch(switch)
    assert "the install stopped: hostkit: nginx config could not be placed" in str(e.value)
    assert (switch.stacks / "edge" / "compose.yml").read_text() == CADDY_EDGE
    assert (switch.root / "config" / "edge" / "nginx" / "nginx.conf").read_text() == "CADDY MODE"
    assert ups == [CADDY_EDGE] and not os.path.exists(ops.EDGE_BEFORE)


def test_a_failed_rollback_keeps_the_copy_and_says_so(switch, monkeypatch):
    docker_stub(monkeypatch, switch.events)
    ups = failing_compose(switch, monkeypatch, fail_up=2)           # the new edge and the previous one fail
    with pytest.raises(SystemExit) as e:
        install_switch(switch)
    assert "the previous edge did not come back healthy either" in str(e.value)
    assert ups == [PROXY_EDGE, CADDY_EDGE]
    assert os.path.isfile(os.path.join(ops.EDGE_BEFORE, "compose.yml"))


def test_the_rollback_puts_the_previous_certificates_back(switch, monkeypatch):
    monkeypatch.setattr(ops, "NGINX_GID", os.getgid())
    monkeypatch.setattr(ops, "CERTS_UID", os.getuid())
    live = switch.root / "config" / "edge" / "certs"
    live.mkdir(parents=True)
    (live / "shop.pem").write_text("OLD CERT")
    (live / "shop.key").write_text("OLD KEY")
    ops.snapshot_edge()
    (live / "shop.pem").write_text("NEW CERT")                      # what the failed install placed
    (live / "new.pem").write_text("NEW ONLY")
    failing_compose(switch, monkeypatch, fail_up=0)
    with pytest.raises(SystemExit) as e:
        ops.edge_rollback("edge.tls caddy -> certs", "compose up failed: x")
    assert "previous edge is back and healthy" in str(e.value)
    assert sorted(p.name for p in live.iterdir()) == ["shop.key", "shop.pem"]
    assert (live / "shop.pem").read_text() == "OLD CERT" and (live / "shop.key").read_text() == "OLD KEY"
    assert not os.path.exists(ops.EDGE_BEFORE)


@pytest.mark.parametrize("failure", [SystemExit("hostkit: docker ps failed:\nCannot connect to the Docker daemon"),
                                     ValueError("Expecting value: line 1 column 1 (char 0)")])
def test_any_failure_while_the_new_edge_comes_up_brings_the_previous_one_back(switch, monkeypatch, failure):
    docker_stub(monkeypatch, switch.events)
    ups = failing_compose(switch, monkeypatch, fail_up=0)
    waits = []

    def wait(stack, timeout):
        waits.append(stack)
        if len(waits) == 1:                                         # the new edge's health wait fails
            raise failure
        return True
    monkeypatch.setattr(ops, "wait_healthy", wait)
    with pytest.raises(SystemExit) as e:
        install_switch(switch)
    assert "stopped before the new edge was up:" in str(e.value) and "previous edge is back and healthy" in str(e.value)
    assert ups == [PROXY_EDGE, CADDY_EDGE]
    assert (switch.stacks / "edge" / "compose.yml").read_text() == CADDY_EDGE
    assert not os.path.exists(ops.EDGE_BEFORE)


FIXTURES = os.path.join(HERE, "fixtures", "image-mount")


def image_mount_env(monkeypatch, tmp_path, first_output, others=()):
    """One stack `static` whose web container (from a real Docker 29.9.3
    inspect, its image mount gone as after a reboot) fails to start; compose
    up answers first_output once, then succeeds."""
    import json as _json
    broken = _json.load(open(os.path.join(FIXTURES, "29.9.3-inspect.json")))[0]
    events, ups = [], []
    monkeypatch.setattr(ops, "STACKS", str(tmp_path))
    (tmp_path / "static").mkdir()
    monkeypatch.setattr(ops, "state", lambda s: "running")
    monkeypatch.setattr(ops, "project", lambda s: s)
    monkeypatch.setattr(ops, "containers", lambda p: [broken, *others])

    def compose(s, *a, **k):
        events.append(("compose", a[:2], k.get("pull")))
        if a[:2] == ("up", "-d"):
            ups.append(a)
            if len(ups) == 1:
                return types.SimpleNamespace(returncode=1, stdout=first_output, stderr=first_output)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(ops, "compose", compose)
    monkeypatch.setattr(ops, "run", lambda args, check=True, **kw: events.append(("run", tuple(args)))
                        or types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(ops, "wait_healthy", lambda s, t: events.append(("healthy", s)) or True)
    monkeypatch.setattr(ops, "record_images", lambda s: {})
    monkeypatch.setattr(ops, "prune_images", lambda *a, **k: None)
    monkeypatch.setattr(ops, "moving_refs", lambda s: {})
    return events


def test_a_container_whose_image_mount_is_gone_is_recreated_through_compose(monkeypatch, tmp_path):
    # Docker 29.9.3's own words when an image mount's overlay is gone (as after a reboot).
    said = open(os.path.join(FIXTURES, "29.9.3-compose-up.txt")).read()
    running_other = {"Name": "/static-other-1", "State": {"Status": "running", "Error": ""},
                     "Mounts": [{"Type": "image", "Source": "/var/lib/docker/overlay2/x/merged"}]}
    events = image_mount_env(monkeypatch, tmp_path, said, others=[running_other])
    with pytest.raises(SystemExit) as e:
        ops.cmd_up(types.SimpleNamespace(stacks=["static"], pull="missing", timeout=5))
    assert e.value.code == 0
    assert ("run", ("docker", "rm", "-f", "imgtest-web-1")) in events
    assert not [ev for ev in events if ev[0] == "run" and "static-other-1" in ev[1]]
    rm = events.index(("run", ("docker", "rm", "-f", "imgtest-web-1")))
    ups = [i for i, ev in enumerate(events) if ev[:2] == ("compose", ("up", "-d"))]
    assert len(ups) == 2 and ups[0] < rm < ups[1]
    assert events[ups[1]][2] == "missing"           # same compose path: mounted images' IDs set
    assert events[-1] == ("healthy", "static")


def test_the_daemons_record_alone_names_the_image_mount_failure(monkeypatch, tmp_path):
    events = image_mount_env(monkeypatch, tmp_path, "some compose output without the container's line")
    with pytest.raises(SystemExit) as e:
        ops.cmd_up(types.SimpleNamespace(stacks=["static"], pull="missing", timeout=5))
    assert e.value.code == 0
    assert ("run", ("docker", "rm", "-f", "imgtest-web-1")) in events


def test_any_other_start_failure_still_stops_with_its_error(monkeypatch, tmp_path):
    import json as _json
    other = " Container imgtest-web-1 Error response from daemon: driver failed programming external connectivity\n"
    events = image_mount_env(monkeypatch, tmp_path, other)
    healthy = _json.load(open(os.path.join(FIXTURES, "29.9.3-inspect.json")))[0]
    healthy["State"] = {"Status": "exited", "Error": "driver failed programming external connectivity"}
    monkeypatch.setattr(ops, "containers", lambda p: [healthy])
    with pytest.raises(SystemExit) as e:
        ops.cmd_up(types.SimpleNamespace(stacks=["static"], pull="missing", timeout=5))
    assert "compose up failed" in str(e.value) and "external connectivity" in str(e.value)
    assert not [ev for ev in events if ev[0] == "run"]
    assert len([ev for ev in events if ev[:2] == ("compose", ("up", "-d"))]) == 1


def test_a_container_without_an_image_mount_is_never_removed(monkeypatch, tmp_path):
    said = open(os.path.join(FIXTURES, "29.9.3-compose-up.txt")).read()
    events = image_mount_env(monkeypatch, tmp_path, said)
    plain = {"Name": "/imgtest-web-1", "State": {"Status": "exited", "Error": said.splitlines()[-1]},
             "Mounts": [{"Type": "bind", "Source": "/srv"}]}
    monkeypatch.setattr(ops, "containers", lambda p: [plain])
    with pytest.raises(SystemExit) as e:
        ops.cmd_up(types.SimpleNamespace(stacks=["static"], pull="missing", timeout=5))
    assert "compose up failed" in str(e.value)
    assert not [ev for ev in events if ev[0] == "run"]


def boot_env(monkeypatch, tmp_path, states, health_by_stack, compose_fail=None):
    """hostkit boot over stacks with the given app.yml states; containers()
    answers health_by_stack[stack] (list of (name, status, health, error))."""
    events, mails = [], []
    stacks = tmp_path / "stacks"
    stacks.mkdir()
    for s in states:
        (stacks / s).mkdir()
    (stacks / "ORDER").write_text(" ".join(states))
    monkeypatch.setattr(ops, "STACKS", str(stacks))
    monkeypatch.setattr(ops, "BOOT_REPORT", str(tmp_path / "last-boot.txt"))
    monkeypatch.setattr(ops, "UPDATE_REBOOT", str(tmp_path / "rebooted-for-update"))
    monkeypatch.setattr(ops, "state", lambda s: states[s])
    monkeypatch.setattr(ops, "project", lambda s: s)

    def containers(p):
        out = []
        for name, status, hl, err in health_by_stack.get(p, []):
            st = {"Status": status, "Error": err, "ExitCode": 255 if err else 0}
            if hl:
                st["Health"] = {"Status": hl, "Log": [{"Output": "curl: (7) Failed to connect"}]}
            out.append({"Name": "/" + name, "State": st, "Mounts": []})
        return out
    monkeypatch.setattr(ops, "containers", containers)

    def compose(s, *a, **k):
        events.append((s, a[:2], k.get("pull")))
        if compose_fail and s == compose_fail[0] and a[:2] == ("up", "-d"):
            return types.SimpleNamespace(returncode=1, stdout="", stderr=compose_fail[1])
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(ops, "compose", compose)
    monkeypatch.setattr(ops, "wait_healthy", lambda s, t: all(
        h in ("healthy", "running", None) and st == "running" for _, st, h, _ in health_by_stack.get(s, [])))
    monkeypatch.setattr(ops, "record_images", lambda s: {})
    monkeypatch.setattr(ops, "prune_images", lambda *a, **k: None)
    monkeypatch.setattr(ops, "moving_refs", lambda s: {})
    monkeypatch.setattr(ops.shutil, "which", lambda n: "/usr/local/sbin/hostkit-alert" if n == "hostkit-alert" else None)
    monkeypatch.setattr(ops.subprocess, "run", lambda args, **kw: mails.append((args, kw.get("input"))))
    return events, mails


def test_boot_brings_every_stack_back_and_sends_one_email(monkeypatch, tmp_path):
    states = {"services": "running", "blog": "running", "shop": "paused", "old": "down", "edge": "running"}
    events, mails = boot_env(monkeypatch, tmp_path, states, {
        "services": [("services-postgres-1", "running", "healthy", "")],
        "blog": [("blog-web-1", "running", "healthy", "")],
        "edge": [("edge-nginx-1", "running", "healthy", "")]})
    (tmp_path / "rebooted-for-update").write_text("2026-12-06T02:23:00Z\n")
    ops.cmd_boot(types.SimpleNamespace(timeout=240, deadline=1200))
    assert [e[0] for e in events if e[1] == ("up", "-d")] == ["services", "blog", "edge"]   # in order
    assert ("shop", ("up", "--no-start"), None) in events                                   # paused: not started
    assert not [e for e in events if e[0] == "old"]                                          # down: left alone
    assert all(e[2] == "never" for e in events if e[1] == ("up", "-d"))                     # images as they are
    assert len(mails) == 1
    (args, body), = mails
    assert args == ["hostkit-alert", "back after reboot: all 3 stacks healthy"]
    assert "This boot followed the update reboot of 2026-12-06T02:23:00Z." in body
    assert "shop: paused (app.yml), kept stopped" in body and "old: down (app.yml), left alone" in body
    assert not (tmp_path / "rebooted-for-update").exists()                                   # one report per update reboot
    assert "all 3 stacks healthy" in (tmp_path / "last-boot.txt").read_text()


def test_boot_says_which_container_is_not_healthy_and_why(monkeypatch, tmp_path):
    states = {"services": "running", "blog": "running", "edge": "running"}
    events, mails = boot_env(monkeypatch, tmp_path, states, {
        "services": [("services-postgres-1", "running", "healthy", "")],
        "blog": [("blog-web-1", "running", "unhealthy", "")],
        "edge": [("edge-nginx-1", "running", "healthy", "")]},
        compose_fail=("edge", "Error response from daemon: port is already allocated"))
    ops.cmd_boot(types.SimpleNamespace(timeout=240, deadline=1200))
    (args, body), = mails
    assert args == ["hostkit-alert", "back after reboot: 2 of 3 stacks NOT healthy"]
    assert "blog: not healthy\n  blog-web-1: running, health unhealthy, last check: curl: (7) Failed to connect" in body
    assert "edge: could not start: Error response from daemon: port is already allocated" in body
    assert "services: healthy" in body
