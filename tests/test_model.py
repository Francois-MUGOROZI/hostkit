"""Unit tests for filter_plugins/hostkit.py (the model behind every rendered file).

  uv run pytest
"""
import copy
import importlib.util
import os
import sys

import pytest
import yaml

HERE = os.path.dirname(__file__)
# The filter plugin, by path: its module name (hostkit) is also the package's.
_spec = importlib.util.spec_from_file_location(
    "hostkit_filters", os.path.join(HERE, "..", "src", "hostkit", "ansible", "filter_plugins", "hostkit.py"))
hostkit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hostkit)

PLATFORM = yaml.safe_load(open(os.path.join(HERE, "..", "src", "hostkit", "defaults.yml")))
MINIO_IMAGE = "example/minio:1@sha256:" + "0" * 64
SERVER = {"edge": {"acme_email": "ops@example.com"},
          "services": {"enabled": ["postgres", "minio"], "engines": {"minio": {"image": MINIO_IMAGE}}}}
ROOT = "/srv/platform"


def svc(**kw):
    """A resolved compose service, as `docker compose config --format json` prints it."""
    base = {"image": "example/app:1", "expose": ["3000"], "networks": {"default": None},
            "healthcheck": {"test": ["CMD", "true"]}}
    base.update(kw)
    return base


def compose(name="shop", services=None, **kw):
    return {"name": name, "services": services or {"web": svc()},
            "networks": {"default": {"name": f"{name}_default"}}, **kw}


def build(apps, composes, server=None):
    return hostkit.hostkit_model(PLATFORM, server or SERVER, apps, composes, ROOT)


def one_site(**site):
    return {"shop": {"sites": [{"hosts": ["shop.example.com"], "routes": {"/": {"service": "web"}}, **site}]}}


def headers(model, i=0):
    return dict(model["sites"][i]["headers"])


def test_defaults_render_without_errors():
    m = build(one_site(), {"shop": compose()})
    assert m["errors"] == []
    assert m["allow"]["exact"] == ["shop.example.com"]
    assert m["apps"]["shop"]["sites"][0]["routes"][0]["upstream"] == "shop_web"
    assert m["apps"]["shop"]["upstreams"] == {"shop_web": "web:3000"}


def test_csp_appends_first_party_then_used_sets_then_extra():
    apps = one_site()
    apps["shop"]["security"] = {"csp": {"first_party": ["example.com"], "use": ["google-fonts", "google-tag-manager"],
                                        "extra": {"script-src": ["https://cdn.example.org"]}}}
    csp = headers(build(apps, {"shop": compose()}))["Content-Security-Policy"]
    script = next(p for p in csp.split("; ") if p.startswith("script-src"))
    assert script.split() == ["script-src", "'self'", "'unsafe-inline'", "'unsafe-eval'",
                              "https://example.com", "https://*.example.com",
                              "https://*.googletagmanager.com",
                              "https://cdn.example.org"]
    style = next(p for p in csp.split("; ") if p.startswith("style-src"))
    assert style.endswith("https://*.example.com https://fonts.googleapis.com")
    # Directives not marked extendable never get the zones.
    assert "default-src 'self';" in csp
    assert csp.endswith("upgrade-insecure-requests; block-all-mixed-content; report-uri /.well-known/csp-report?enforced")


def test_csp_names_no_outside_source_unless_a_set_is_used():
    csp = headers(build(one_site(), {"shop": compose()}))["Content-Security-Policy"]
    assert "google" not in csp and "gstatic" not in csp
    apps = one_site(security={"csp": {"use": ["google-font"]}})
    errors = " ".join(build(apps, {"shop": compose()})["errors"])
    assert "no source set 'google-font'" in errors and "google-fonts" in errors


def test_site_permissions_override_only_named_features():
    apps = one_site(security={"permissions": {"camera": ["self"], "payment": ["https://pay.example.org"]}})
    pp = headers(build(apps, {"shop": compose()}))["Permissions-Policy"]
    assert pp.startswith("accelerometer=(), autoplay=(), camera=(self),")
    assert 'payment=("https://pay.example.org")' in pp


@pytest.mark.parametrize("ancestors, xfo", [(["'none'"], "DENY"), (["'self'"], "SAMEORIGIN"),
                                            (["https://partner.example.org"], None)])
def test_frame_ancestors_drives_x_frame_options(ancestors, xfo):
    apps = one_site(security={"csp": {"directives": {"frame-ancestors": ancestors}}})
    assert headers(build(apps, {"shop": compose()})).get("X-Frame-Options") == xfo


def test_hsts_and_nosniff_and_hidden_files_are_guardrails():
    apps = one_site(security={"hsts": {"max_age": 0}, "headers": {"X-Content-Type-Options": ""},
                              "filters": {"hidden-files": False}})
    errors = " ".join(build(apps, {"shop": compose()})["errors"])
    assert "guardrail hsts" in errors and "guardrail nosniff" in errors and "guardrail hidden-files" in errors


def test_server_can_relax_a_guardrail_for_one_app():
    apps = one_site(security={"filters": {"hidden-files": False}})
    server = hostkit.merge(SERVER, {"relax": {"shop": ["hidden-files"]}})
    m = build(apps, {"shop": compose()}, server)
    assert m["errors"] == [] and "hidden-files" not in m["sites"][0]["filters"]
    assert any("relaxed by this server" in w for w in m["warnings"])


def test_policy_rejects_dangerous_compose():
    bad = svc(ports=[{"target": 3000, "published": "3000"}], privileged=True, network_mode="host",
              volumes=[{"type": "bind", "source": "/var/run/docker.sock", "target": "/s"},
                       {"type": "bind", "source": "/etc", "target": "/h"},
                       {"type": "bind", "source": f"{ROOT}/apps/shop/key.json", "target": "/k.json"}])
    m = build(one_site(), {"shop": compose(services={"web": bad})})
    errors = " ".join(m["errors"])
    for g in ("no-published-ports", "no-privileged", "no-docker-socket", "mounts-in-app-dir"):
        assert f"guardrail {g}" in errors
    assert any("mounted writable" in w for w in m["warnings"])


def test_external_networks_belong_to_the_kit():
    c = compose(services={"web": svc(networks={"apps_network": None})},
                networks={"apps_network": {"external": True, "name": "apps_network"}})
    errors = " ".join(build(one_site(), {"shop": c})["errors"])
    assert "is external" in errors and "does not declare" in errors


def test_port_comes_from_expose_and_is_checked():
    c = compose(services={"web": svc(expose=["3000", "9229"])})
    m = build(one_site(), {"shop": c})
    assert any("set `expose:`" in e for e in m["errors"])
    apps = one_site(routes={"/": {"service": "web", "port": 9229}})
    assert build(apps, {"shop": c})["apps"]["shop"]["upstreams"]["shop_web"] == "web:9229"
    apps = one_site(routes={"/": {"service": "web", "port": 8000}})
    assert any("not in web's expose" in e for e in build(apps, {"shop": c})["errors"])


def test_routes_may_target_a_shared_service():
    apps = one_site(routes={"/": {"service": "minio", "methods": ["GET", "OPTIONS"]}})
    m = build(apps, {"shop": compose()})
    assert m["errors"] == [] and m["apps"]["shop"]["upstreams"]["shop_minio"] == "minio:9000"


def test_unknown_service_and_missing_root_route():
    apps = one_site(routes={"/api/": {"service": "nope"}})
    errors = " ".join(build(apps, {"shop": compose()})["errors"])
    assert "must include /" in errors and "'nope'" in errors


def test_wildcard_is_one_label_deep():
    m = build(one_site(hosts=["*.shop.example.com"]), {"shop": compose()})
    assert m["sites"][0]["server_names"] == [r"~^[^.]+\.shop\.example\.com$"]
    assert m["allow"] == {"exact": [], "regex": [r"~^[^.]+\.shop\.example\.com$"]}


def test_a_host_is_served_by_one_app_only():
    apps = {**one_site(), "blog": {"sites": [{"hosts": ["shop.example.com"], "routes": {"/": {"service": "web"}}}]}}
    m = build(apps, {"shop": compose(), "blog": compose("blog")})
    assert any("already served by" in e for e in m["errors"])


def test_networks_routed_services_get_apps_and_needs_get_engines():
    c = compose(services={"web": svc(), "worker": svc(expose=[])})
    apps = one_site()
    apps["shop"]["needs"] = {"postgres": {"services": ["worker"], "database": "shop", "user": "shop_app"}}
    o = build(apps, {"shop": c})["apps"]["shop"]["overlay"]
    # Both rely on the default network and have a sibling, so they keep it.
    assert list(o["services"]["web"]["networks"]) == ["default", "apps_network"]
    assert list(o["services"]["worker"]["networks"]) == ["default", "postgres_network"]
    assert o["networks"] == {"apps_network": {"external": True, "name": "apps_network"},
                             "postgres_network": {"external": True, "name": "postgres_network"}}


def test_single_service_app_does_not_gain_a_default_network():
    o = build(one_site(), {"shop": compose()})["apps"]["shop"]["overlay"]
    assert list(o["services"]["web"]["networks"]) == ["apps_network"]


def test_needs_must_be_enabled_on_the_server():
    apps = one_site()
    apps["shop"]["needs"] = {"mssql": {"services": ["web"], "database": "Shop", "user": "shop_app"}}
    assert any("does not run" in e for e in build(apps, {"shop": compose()})["errors"])


def test_hardening_defaults_and_per_service_opt_out():
    c = compose(services={"web": svc(), "legacy": svc(expose=[])})
    apps = one_site()
    apps["shop"]["container"] = {"services": {"legacy": {"hardening": False, "mem_limit": "256m"}}}
    o = build(apps, {"shop": c})["apps"]["shop"]["overlay"]["services"]
    assert o["web"]["cap_drop"] == ["ALL"] and o["web"]["security_opt"] == ["no-new-privileges:true"]
    assert o["web"]["init"] is True and o["web"]["pids_limit"] == 1024
    assert "cap_drop" not in o["legacy"] and o["legacy"]["mem_limit"] == "256m"
    assert o["web"]["logging"] == {"driver": "journald"}
    apps["shop"]["container"]["logging"] = {"driver": "local", "options": {"max-size": "20m", "max-file": 5}}
    o = build(apps, {"shop": c})["apps"]["shop"]["overlay"]["services"]
    assert o["web"]["logging"] == {"driver": "local", "options": {"max-size": "20m", "max-file": "5"}}


def test_platform_images_must_be_pinned_by_digest():
    server = hostkit.merge(SERVER, {"edge": {"nginx_image": "nginx:latest"}})
    assert any("edge.nginx_image" in e for e in build(one_site(), {"shop": compose()}, server)["errors"])


def test_minio_needs_an_image_named_by_the_server():
    server = hostkit.merge(SERVER, {"services": {"engines": {"minio": {"image": ""}}}})
    errors = build(one_site(), {"shop": compose()}, server)["errors"]
    assert any(e.startswith("hostkit.services.engines.minio.image: required") for e in errors)
    unpinned = hostkit.merge(SERVER, {"services": {"engines": {"minio": {"image": "example/minio:1"}}}})
    assert any("minio.image" in e and "digest" in e for e in build(one_site(), {"shop": compose()}, unpinned)["errors"])
    without = hostkit.merge(SERVER, {"services": {"enabled": ["postgres"]}})
    assert not any("minio" in e for e in build(one_site(), {"shop": compose()}, without)["errors"])


def test_backup_lists_engines_and_volumes():
    vols = {"uploads": {"name": "shop_uploads"}, "cache": {"name": "shop_cache"}}
    apps = one_site()
    apps["shop"]["backup"] = {"exclude": ["shop_cache"]}
    m = build(apps, {"shop": compose(volumes=vols)})
    assert m["backup"]["engines"] == {"postgres": "data-postgres"}
    assert m["backup"]["volumes"] == ["edge_caddy_data", "services_minio_data", "shop_uploads"]


def test_merge_replaces_lists_and_keeps_siblings():
    a = {"x": {"a": [1, 2], "b": 1}, "y": 1}
    out = hostkit.merge(a, {"x": {"a": [3]}})
    assert out == {"x": {"a": [3], "b": 1}, "y": 1} and a["x"]["a"] == [1, 2]


def test_project_name_is_normalised_like_compose():
    assert hostkit.project_name("Infrastructure Stack") == "infrastructurestack"
    assert build({"s": {"project": "Shop_1", **one_site()["shop"]}}, {"s": compose("shop_1")})["errors"] == []


def test_inputs_are_not_mutated():
    apps, comps = one_site(), {"shop": compose()}
    before = copy.deepcopy((apps, comps, PLATFORM))
    build(apps, comps)
    assert (apps, comps, PLATFORM) == before


def test_env_files_come_from_the_file_as_written():
    c = compose(services={"web": svc()})
    c["x-hostkit-env-files"] = {"web": [f"{ROOT}/apps/shop/.env.web"]}
    m = build(one_site(), {"shop": c})
    assert m["apps"]["shop"]["env_files"] == [f"{ROOT}/apps/shop/.env.web"]
    c["x-hostkit-env-files"] = {"web": ["/etc/secret.env"]}
    assert any("outside" in e for e in build(one_site(), {"shop": c})["errors"])
    assert hostkit.hostkit_env_files({"env_file": ["${APP_DIR}/.env", {"path": "$APP_DIR/.env.x"}]}, "/a") == ["/a/.env", "/a/.env.x"]
    assert hostkit.hostkit_env_files({"env_file": "${APP_DIR}/.env"}, "/a") == ["/a/.env"]


def test_folders_are_inside_the_app_and_owner_is_numeric():
    apps = one_site()
    apps["shop"]["folders"] = {"uploads": {"owner": "999:999", "mode": "0750"}}
    m = build(apps, {"shop": compose()})
    assert m["errors"] == []
    assert m["apps"]["shop"]["folders"]["uploads"] == {
        "path": f"{ROOT}/apps/shop/uploads", "owner": "999:999", "mode": "0750", "recursive": False}
    apps["shop"]["folders"] = {"../etc": {}, "data": {"owner": "appuser"}, "x": {"mode": "rwx"}}
    errors = " ".join(build(apps, {"shop": compose()})["errors"])
    assert "inside the app's folder" in errors and "numeric uid" in errors and "octal" in errors


def test_every_app_service_gets_a_ceiling_without_swap():
    c = compose(services={"web": svc(), "worker": svc(expose=[])})
    apps = one_site()
    apps["shop"]["container"] = {"services": {"worker": {"mem_limit": "1.5g"}}}
    o = build(apps, {"shop": c})["apps"]["shop"]["overlay"]["services"]
    assert (o["web"]["mem_limit"], o["web"]["memswap_limit"]) == ("512m", "512m")
    assert (o["worker"]["mem_limit"], o["worker"]["memswap_limit"]) == ("1.5g", "1.5g")
    assert "environment" not in o["web"]
    apps["shop"]["container"] = {"swap": True, "services": {"web": {"mem_limit": ""}}}
    o = build(apps, {"shop": c})["apps"]["shop"]["overlay"]["services"]
    assert "mem_limit" not in o["web"] and o["worker"]["mem_limit"] == "512m" and "memswap_limit" not in o["worker"]


def test_node_heap_is_three_quarters_of_the_ceiling():
    apps = one_site()
    apps["shop"]["container"] = {"services": {"web": {"node_heap": True, "mem_limit": "1g"}}}
    o = build(apps, {"shop": compose()})["apps"]["shop"]["overlay"]["services"]
    assert o["web"]["environment"] == {"NODE_OPTIONS": "--max-old-space-size=768"}
    apps["shop"]["container"] = {"services": {"web": {"node_heap": True}}}
    o = build(apps, {"shop": compose()})["apps"]["shop"]["overlay"]["services"]
    assert o["web"]["environment"] == {"NODE_OPTIONS": "--max-old-space-size=384"}
    apps["shop"]["container"] = {"services": {"web": {"node_heap": True, "mem_limit": ""}}}
    assert any("node_heap needs a mem_limit" in e for e in build(apps, {"shop": compose()})["errors"])
    apps["shop"]["container"] = {"services": {"web": {"mem_limit": "lots"}}}
    assert any("not a size" in e for e in build(apps, {"shop": compose()})["errors"])


def test_core_gets_minimums_and_priority_not_new_ceilings():
    m = build(one_site(), {"shop": compose()})
    pg = m["compose"]["services"]["services"]["data-postgres"]
    assert pg["deploy"]["resources"] == {"limits": {"memory": "512m"}, "reservations": {"memory": "128m"}}
    assert (pg["oom_score_adj"], pg["cpu_shares"]) == (-900, 4096)
    minio = m["compose"]["services"]["services"]["minio"]
    assert minio["deploy"]["resources"] == {"reservations": {"memory": "256m"}}
    for name in ("caddy", "nginx"):
        e = m["compose"]["edge"]["services"][name]
        assert e["deploy"]["resources"] == {"reservations": {"memory": "64m"}} and e["oom_score_adj"] == -900
    server = hostkit.merge(SERVER, {"services": {"engines": {"postgres": {"memory_min": "1g"}}}})
    assert any("above its memory" in e for e in build(one_site(), {"shop": compose()}, server)["errors"])


def test_megabytes_reads_compose_sizes():
    assert [hostkit.megabytes(v) for v in ("512m", "1.5g", "64M", "2gb", "1024k")] == [512, 1536, 64, 2048, 1]
    assert hostkit.megabytes("lots") is None and hostkit.megabytes("") is None


def test_services_are_read_only_with_scratch_in_memory_and_no_exec():
    c = compose(services={"web": svc(), "files": svc(tmpfs=["/tmp", "/var/cache/nginx"]), "legacy": svc(expose=[]),
                          "store": svc(expose=[], volumes=[{"type": "volume", "source": "data", "target": "/data"}])})
    apps = one_site()
    apps["shop"]["container"] = {"services": {"web": {"writable": {"/app/.next/cache": "256m"}},
                                              "legacy": {"read_only": False}}}
    m = build(apps, {"shop": c})
    o = m["apps"]["shop"]["overlay"]["services"]
    assert o["web"]["read_only"] is True
    assert o["web"]["tmpfs"] == ["/tmp:size=64m,noexec,nosuid,nodev", "/app/.next/cache:size=256m,noexec,nosuid,nodev"]
    assert o["files"]["read_only"] is True and "tmpfs" not in o["files"]     # its own /tmp stays
    assert "read_only" not in o["legacy"] and "tmpfs" not in o["legacy"]
    assert any("legacy" in w and "read_only: false" in w for w in m["warnings"])
    apps["shop"]["container"] = {"services": {"store": {"writable": {"/data": "1g", "rel": "1m", "/x": "big"}}}}
    errors = build(apps, {"shop": c})["errors"]
    assert any("/data is already a volume" in e for e in errors)
    assert any("'rel' is not absolute" in e for e in errors)
    assert any("'big' is not a size" in e for e in errors)


def test_a_service_that_mounts_an_image_is_labelled_with_its_ids():
    mount = {"type": "image", "source": "example/dashboard:main", "target": "/srv", "image": {"subpath": "app/build"}}
    c = compose(services={"web": svc(), "bazaar-dashboard": svc(volumes=[mount])})
    o = build(one_site(), {"shop": c})["apps"]["shop"]["overlay"]["services"]
    assert o["bazaar-dashboard"]["labels"]["hostkit.mounted-images"] == "${HOSTKIT_IMAGES_BAZAAR_DASHBOARD:-}"
    assert "hostkit.mounted-images" not in o["web"]["labels"]


def test_internet_facing_core_is_read_only():
    m = build(one_site(), {"shop": compose()})
    services = m["compose"]["services"]["services"]
    assert services["minio"]["read_only"] is True
    assert "/root/.minio:size=1m,noexec,nosuid,nodev" in services["minio"]["tmpfs"]
    assert "read_only" not in services["data-postgres"]
    caddy = m["compose"]["edge"]["services"]["caddy"]
    assert caddy["read_only"] is True and caddy["tmpfs"] == ["/tmp:size=64m,noexec,nosuid,nodev"]


def test_a_stricter_csp_is_reported_on_but_not_enforced():
    site = build(one_site(), {"shop": compose()})["apps"]["shop"]["sites"][0]
    h = dict(site["headers"])
    ro = h["Content-Security-Policy-Report-Only"]
    assert "'unsafe-eval'" in h["Content-Security-Policy"] and "'unsafe-eval'" not in ro
    assert "connect-src 'self';" in ro or "connect-src 'self' " in ro
    assert " https:;" not in ro and ro.endswith("report-uri /.well-known/csp-report")
    assert "upgrade-insecure-requests" not in ro
    assert site["csp_report"] == "/.well-known/csp-report"
    apps = one_site()
    apps["shop"]["security"] = {"csp": {"report_only": None}}
    site = build(apps, {"shop": compose()})["apps"]["shop"]["sites"][0]
    assert "Content-Security-Policy-Report-Only" not in dict(site["headers"]) and site["csp_report"] == ""
    # No endpoint, so the enforced policy reports nowhere either.
    assert "report-uri" not in dict(site["headers"])["Content-Security-Policy"]


def test_hsts_preload_only_when_a_site_asks():
    site = build(one_site(), {"shop": compose()})["apps"]["shop"]["sites"][0]
    assert dict(site["headers"])["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"
    site = build(one_site(security={"hsts": {"preload": True}}), {"shop": compose()})["apps"]["shop"]["sites"][0]
    assert dict(site["headers"])["Strict-Transport-Security"].endswith("; preload")


def test_app_state_paused_answers_503_and_down_is_not_served():
    apps = one_site()
    apps["shop"]["state"] = "paused"
    m = build(apps, {"shop": compose()})
    shop = m["apps"]["shop"]
    assert shop["state"] == "paused" and shop["upstreams"] == {}
    assert shop["sites"][0]["routes"] == [] and shop["sites"][0]["uptime"] == []
    assert m["allow"]["exact"]                     # still served (the 503), so still certified
    apps["shop"]["state"] = "down"
    m = build(apps, {"shop": compose()})
    assert m["apps"]["shop"]["sites"] == [] and m["allow"]["exact"] == [] and m["uptime"] == []
    assert hostkit.hostkit_stack_env(m["apps"]["shop"])["vars"]["HOSTKIT_STATE"] == "down"
    apps["shop"]["state"] = "stopped"
    assert any("state 'stopped'" in e for e in build(apps, {"shop": compose()})["errors"])


def test_model_inputs_become_builtin_types():
    class Tagged(str):
        pass

    class TaggedDict(dict):
        pass

    out = hostkit.plain(TaggedDict({Tagged("a"): [Tagged("b"), 1, True, 1.5, None, (Tagged("c"),)]}))
    assert out == {"a": ["b", 1, True, 1.5, None, ["c"]]}
    assert type(out) is dict and type(next(iter(out))) is str and type(out["a"][0]) is str
    assert type(out["a"][2]) is bool


# -- edge.tls ------------------------------------------------------------------

def tls(mode, **edge):
    return hostkit.merge(SERVER, {"edge": {"tls": mode, **edge}})


CERT = {"hosts": ["shop.example.com"], "cert": "shop/fullchain.pem", "key": "shop/privkey.pem"}


def test_caddy_is_the_default_with_its_service_and_backup_volume():
    m = build(one_site(), {"shop": compose()})
    assert m["errors"] == [] and m["edge"]["tls"] == "caddy"
    assert set(m["compose"]["edge"]["services"]) == {"caddy", "nginx"}
    assert "ports" not in m["compose"]["edge"]["services"]["nginx"]
    assert "edge_caddy_data" in m["backup"]["volumes"]


def test_caddy_trusted_proxies_are_normalised():
    m = build(one_site(), {"shop": compose()}, tls("caddy", trusted_proxies=["173.245.48.0/20", "2400:cb00::/32", "10.1.2.3"]))
    assert m["errors"] == []
    assert m["edge"]["trusted_proxies"] == ["173.245.48.0/20", "2400:cb00::/32", "10.1.2.3/32"]


def test_unknown_mode_and_bad_proxy_ranges_are_refused():
    assert any(e.startswith("hostkit.edge.tls") for e in build(one_site(), {"shop": compose()}, tls("nginx"))["errors"])
    errors = build(one_site(), {"shop": compose()}, tls("caddy", trusted_proxies=["cdn.example.com"]))["errors"]
    assert any(e.startswith("hostkit.edge.trusted_proxies") for e in errors)


def test_proxy_needs_trusted_proxies():
    errors = build(one_site(), {"shop": compose()}, tls("proxy"))["errors"]
    assert any(e.startswith("hostkit.edge.trusted_proxies: required") for e in errors)


def test_proxy_runs_nginx_alone_on_port_80_without_caddy_backup():
    server = hostkit.merge(tls("proxy", trusted_proxies=["203.0.113.0/24"]), {"edge": {"acme_email": ""}})
    m = build(one_site(), {"shop": compose()}, server)
    assert m["errors"] == []                        # no ACME contact needed
    edge = m["compose"]["edge"]
    assert set(edge["services"]) == {"nginx"} and "volumes" not in edge
    assert edge["services"]["nginx"]["ports"] == ["0.0.0.0:80:8080"]
    assert "edge_caddy_data" not in m["backup"]["volumes"]


def test_proxy_with_publish_false_publishes_no_port():
    server = hostkit.merge(tls("proxy", trusted_proxies=["172.23.0.250/32"], publish=False), {"edge": {"acme_email": ""}})
    m = build(one_site(), {"shop": compose()}, server)
    assert m["errors"] == []
    nginx = m["compose"]["edge"]["services"]["nginx"]
    assert "ports" not in nginx and nginx["expose"] == ["8080"]


def test_publish_false_is_refused_outside_proxy_mode():
    for mode, extra in (("caddy", {}), ("certs", {"certs": [CERT]})):
        errors = build(one_site(), {"shop": compose()}, tls(mode, publish=False, **extra))["errors"]
        assert any(e.startswith("hostkit.edge.publish: false only with tls: proxy") for e in errors), mode


def test_publish_must_be_a_boolean():
    errors = build(one_site(), {"shop": compose()}, tls("proxy", trusted_proxies=["203.0.113.0/24"], publish="no"))["errors"]
    assert any(e.startswith("hostkit.edge.publish: 'no': true or false") for e in errors)


def tunnel(**t):
    return hostkit.merge(tls("proxy", publish=False, tunnel={"enabled": True, **t}), {"edge": {"acme_email": ""}})


def test_tunnel_is_off_by_default_and_adds_nothing():
    server = hostkit.merge(tls("proxy", trusted_proxies=["203.0.113.0/24"]), {"edge": {"acme_email": ""}})
    m = build(one_site(), {"shop": compose()}, server)
    assert m["errors"] == [] and m["edge"]["tunnel"] is None
    assert set(m["compose"]["edge"]["services"]) == {"nginx"}


def test_tunnel_runs_cloudflared_in_the_edge_stack_at_its_address():
    m = build(one_site(), {"shop": compose()}, tunnel())
    assert m["errors"] == []
    edge = m["compose"]["edge"]
    assert set(edge["services"]) == {"nginx", "tunnel"}
    t = edge["services"]["tunnel"]
    assert t["image"] == PLATFORM["edge"]["tunnel"]["image"] and "@sha256:" in t["image"]
    assert t["command"] == ["tunnel", "--no-autoupdate", "run"]
    assert t["env_file"] == [f"{ROOT}/infra/tunnel.env"]
    assert t["networks"] == {"edge_network": {"ipv4_address": "172.23.0.250"}}
    assert t["read_only"] is True and t["cap_drop"] == ["ALL"] and "ports" not in t
    assert t["labels"] == {"hostkit.role": "tunnel"} and t["depends_on"] == ["nginx"]
    assert t["oom_score_adj"] == -900                 # core, like nginx
    assert "edge_network" in edge["networks"]
    assert "ports" not in edge["services"]["nginx"]


def test_tunnel_address_is_trusted_without_a_trusted_proxies_entry():
    m = build(one_site(), {"shop": compose()}, tunnel(address="172.23.0.251"))
    assert m["errors"] == [] and m["edge"]["trusted_proxies"] == ["172.23.0.251/32"]
    both = hostkit.merge(tunnel(), {"edge": {"trusted_proxies": ["172.23.0.250/32", "10.0.0.0/8"]}})
    assert build(one_site(), {"shop": compose()}, both)["edge"]["trusted_proxies"] == ["172.23.0.250/32", "10.0.0.0/8"]


def test_tunnel_is_refused_outside_proxy_mode():
    errors = build(one_site(), {"shop": compose()}, tls("caddy", tunnel={"enabled": True}))["errors"]
    assert any(e.startswith("hostkit.edge.tunnel: only with tls: proxy") for e in errors)


@pytest.mark.parametrize("setting, where", [
    ({"enabled": "yes"}, "hostkit.edge.tunnel.enabled"),
    ({"image": "cloudflare/cloudflared:latest"}, "hostkit.edge.tunnel.image"),
    ({"address": "10.0.0.5"}, "hostkit.edge.tunnel.address"),        # outside networks.edge
    ({"address": "172.23.0.0"}, "hostkit.edge.tunnel.address"),      # the network's own address
    ({"address": "tunnel"}, "hostkit.edge.tunnel.address"),
    ({"env_file": "infra/tunnel.env"}, "hostkit.edge.tunnel.env_file"),
])
def test_tunnel_settings_are_checked(setting, where):
    errors = build(one_site(), {"shop": compose()}, tunnel(**setting))["errors"]
    assert any(e.startswith(where) for e in errors), errors


def test_certs_needs_entries_that_cover_every_site():
    assert any(e.startswith("hostkit.edge.certs: required") for e in build(one_site(), {"shop": compose()}, tls("certs"))["errors"])
    other = dict(CERT, hosts=["blog.example.com"])
    errors = build(one_site(), {"shop": compose()}, tls("certs", certs=[other]))["errors"]
    assert any("no hostkit.edge.certs entry covers all of shop.example.com" in e for e in errors)


def test_certs_files_stay_inside_the_certificate_folder():
    for bad in ("/etc/ssl/key.pem", "../../etc/shadow", ""):
        errors = build(one_site(), {"shop": compose()}, tls("certs", certs=[dict(CERT, key=bad)]))["errors"]
        assert any(e.startswith("hostkit.edge.certs[0]: key") for e in errors), bad


def test_certs_wildcard_covers_one_level_and_wildcard_sites_need_the_same_wildcard():
    wild = dict(CERT, hosts=["*.example.com"])
    m = build(one_site(hosts=["shop.example.com", "www.example.com"]), {"shop": compose()}, tls("certs", certs=[wild]))
    assert m["errors"] == [] and m["sites"][0]["cert"] == "_.example.com"
    deep = build(one_site(hosts=["a.shop.example.com"]), {"shop": compose()}, tls("certs", certs=[wild]))
    assert any("no hostkit.edge.certs entry covers" in e for e in deep["errors"])
    site_wild = build(one_site(hosts=["*.example.com"]), {"shop": compose()}, tls("certs", certs=[dict(CERT)]))
    assert any("no hostkit.edge.certs entry covers" in e for e in site_wild["errors"])


def test_certs_mode_publishes_80_and_443_and_mounts_the_certificates_read_only():
    m = build(one_site(), {"shop": compose()}, tls("certs", certs=[CERT]))
    assert m["errors"] == [] and m["sites"][0]["cert"] == "shop.example.com"
    nginx = m["compose"]["edge"]["services"]["nginx"]
    assert set(m["compose"]["edge"]["services"]) == {"nginx"}
    assert nginx["ports"] == ["0.0.0.0:80:8080", "0.0.0.0:443:8443"]
    assert f"{ROOT}/config/edge/certs:/etc/nginx/certs:ro" in nginx["volumes"]
    assert m["edge"]["certs"] == [dict(CERT, name="shop.example.com")]
    assert "edge_caddy_data" not in m["backup"]["volumes"]


def test_ipv6_is_refused_outside_caddy_mode():
    for mode, extra in (("proxy", {"trusted_proxies": ["203.0.113.0/24"]}), ("certs", {"certs": [CERT]})):
        errors = build(one_site(), {"shop": compose()}, tls(mode, ipv6=True, **extra))["errors"]
        assert any(e.startswith("hostkit.edge.ipv6") for e in errors), mode
    assert build(one_site(), {"shop": compose()}, tls("caddy", ipv6=True))["errors"] == []
