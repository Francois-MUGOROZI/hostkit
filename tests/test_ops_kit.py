"""Unit tests for platform/ops/kit.py, the server-side `kit` command (the
parts that need no Docker).

  uvx --with pyyaml pytest platform/ansible/tests
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(__file__)
spec = importlib.util.spec_from_file_location("ops_kit", os.path.join(HERE, "..", "..", "ops", "kit.py"))
ops = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ops)
sys.path.insert(0, os.path.join(HERE, "..", "filter_plugins"))
import kit as render  # noqa: E402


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
    # Compose 2.39.4's output on prod (bazaar without the kit's mounted-image variables).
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
    (bundle / "web" / ".env").write_text("KIT_STATE=paused\n")
    (bundle / "shop").mkdir()
    (bundle / "shop" / ".env").write_text("KIT_STATE=down\n")
    (bundle / "blog").mkdir()
    (bundle / "blog" / ".env").write_text("KIT_STATE=running\n")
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
