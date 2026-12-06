#!/usr/bin/env python3
"""hostkit — the server side of the platform hostkit (installed as /usr/local/sbin/hostkit).

Works on what the deploy playbook puts under <root>/stacks/ and <root>/config/
(see <server-folder>/rendered/README.md). Every stack folder holds a .env
naming its project and files, so plain `docker compose` works there too.

  hostkit status                      every stack: containers, state, health
  hostkit networks                    create the shared networks (fixed subnets)
  hostkit volumes                     create the external volumes the stacks use
  hostkit up [stack…] [--pull P]      start stacks in order (all by default) and
                                  wait until healthy; P = missing (default) |
                                  always | never
  hostkit boot                        after a reboot (hostkit-boot.service): `hostkit up`
                                  over every stack (images as they are), then
                                  one email: all healthy, or what is not and why;
                                  also in /var/lib/hostkit/last-boot.txt
  hostkit pull [stack…] [--always]    fetch every image the stacks run: each
                                  service's own and the ones it mounts
                                  (missing ones; --always: newer ones too)
  hostkit lifecycle [--confirm-remove A,B] [--plan]
                                  apply each app's state (app.yml): paused
                                  (containers stopped), down (data emptied,
                                  credentials kept); and destroy apps removed
                                  from the repository (everything deleted).
                                  Deleting data needs the app's name in
                                  --confirm-remove; a final backup comes first
  hostkit nginx <staged dir>          validate a new nginx config in a throwaway
                                  container, install it, reload nginx
  hostkit caddy-reload                reload Caddy's configuration
  hostkit provision [app…] [--check]  create what apps need on the shared engines
                                  (database, user, bucket) when missing, and
                                  check each app's credentials log in
  hostkit folders [--check]           create the apps' declared folders and give
                                  them the owner/mode the containers need
  hostkit drift                       report what no longer matches the deployed
                                  configuration; exit 1 if anything does
  hostkit manifest <commit>           record checksums of the deployed files
  hostkit install <bundle> [--dry-run] put an unpacked deploy bundle in place
                                  (stacks, config, log rotation; nginx through
                                  `hostkit nginx`); prints each changed file
  hostkit images [--prune [--dry-run]] the builds each moving image reference (:main)
                                  has run here, newest first; --prune deletes
                                  older ones beyond IMAGES_KEEP_PREVIOUS
  hostkit rollback <stack> <service>  run the build before the current one again
                                  (still on the server); `hostkit up <stack> --pull
                                  always` returns to the newest

Settings in /etc/hostkit.conf: ROOT_DIR (default /root), IMAGES_KEEP_PREVIOUS
(builds kept per reference besides the current one, default 1). Python 3
standard library only.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
import time
import urllib.parse


def conf():
    out = {"ROOT_DIR": "/root"}
    try:
        for line in open("/etc/hostkit.conf"):
            k, _, v = line.strip().partition("=")
            if k and not k.startswith("#"):
                out[k] = v
    except FileNotFoundError:
        pass
    return out


ROOT = conf()["ROOT_DIR"]
STACKS = os.path.join(ROOT, "stacks")
KEEP_PREVIOUS = int(conf().get("IMAGES_KEEP_PREVIOUS", "1"))
IMAGES_STATE = "/var/lib/hostkit/images.json"


def log(msg):
    print(f"hostkit: {msg}", flush=True)


def run(args, check=True, **kw):
    r = subprocess.run(args, capture_output=True, text=True, **kw)
    if check and r.returncode != 0:
        sys.exit(f"hostkit: {' '.join(args)} failed:\n{(r.stderr or r.stdout).strip()}")
    return r


def order():
    """Stack folders in start order: services, apps, edge."""
    path = os.path.join(STACKS, "ORDER")
    if os.path.exists(path):
        return [s for s in open(path).read().split() if os.path.isdir(os.path.join(STACKS, s))]
    if not os.path.isdir(STACKS):
        return []                                   # nothing deployed yet
    names = sorted(d for d in os.listdir(STACKS) if os.path.isfile(os.path.join(STACKS, d, ".env")))
    return ([n for n in names if n == "services"] + [n for n in names if n not in ("services", "edge")]
            + [n for n in names if n == "edge"])


def mounted_images_var(service):
    # The same name as filter_plugins/hostkit.py mounted_images_var.
    return "HOSTKIT_IMAGES_" + re.sub(r"[^A-Z0-9]", "_", service.upper())


def mounted_images(stack, pull):
    """Compose variables carrying the IDs of the images each service mounts
    (volumes of type image) into its hostkit.mounted-images label: Compose does
    not recreate a service when such an image changes, a changed label does.
    The images are pulled as `pull` says (missing | always | never)."""
    r = run(["docker", "compose", "config", "--format", "json", "--no-env-resolution"],
            check=False, cwd=os.path.join(STACKS, stack))
    if r.returncode != 0:
        return {}
    env = {}
    for name, svc in json.loads(r.stdout).get("services", {}).items():
        ids = []
        for v in svc.get("volumes") or []:
            if v.get("type") != "image":
                continue
            have = run(["docker", "image", "inspect", "-f", "{{.Id}}", v["source"]], check=False)
            if pull == "always" or (pull == "missing" and have.returncode != 0):
                run(["docker", "pull", "-q", v["source"]])
                have = run(["docker", "image", "inspect", "-f", "{{.Id}}", v["source"]], check=False)
            ids.append(have.stdout.strip().split(":")[-1][:12] if have.returncode == 0 else "missing")
        if ids:
            env[mounted_images_var(name)] = ",".join(ids)
    return env


_mounted = {}


def compose(stack, *args, check=True, pull="never"):
    if stack not in _mounted or pull != "never":
        _mounted[stack] = mounted_images(stack, pull)
    return run(["docker", "compose", *args], check=check, cwd=os.path.join(STACKS, stack),
               env={**os.environ, **_mounted[stack]})


def stack_var(stack, name):
    """A value from the stack's .env (APP_DIR, COMPOSE_PROJECT_NAME…), or ""."""
    path = os.path.join(STACKS, stack, ".env")
    for line in open(path) if os.path.exists(path) else []:
        if line.startswith(name + "="):
            return line.split("=", 1)[1].strip()
    return ""


def project(stack):
    for line in open(os.path.join(STACKS, stack, ".env")):
        if line.startswith("COMPOSE_PROJECT_NAME="):
            return line.split("=", 1)[1].strip()
    sys.exit(f"hostkit: {stack}/.env has no COMPOSE_PROJECT_NAME")


def containers(proj):
    ids = run(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={proj}"]).stdout.split()
    if not ids:
        return []
    return json.loads(run(["docker", "inspect", *ids]).stdout)


def health(c):
    st = c["State"]
    return st.get("Health", {}).get("Status") or st["Status"]


def cmd_status(_):
    for s in order():
        if state(s) != "running":
            print(f"{s:12} state {state(s)} (app.yml)")
        for c in sorted(containers(project(s)), key=lambda c: c["Name"]):
            print(f"{s:12} {c['Name'].lstrip('/'):45} {c['State']['Status']:8} {health(c):10} "
                  f"restarts={c['RestartCount']}")
    history = load_images()
    for ref in sorted(history):
        now = image_of(ref)
        if now and history[ref] and now[0] != history[ref][0][0]:
            print(f"rolled back: {ref} runs the build of {now[1][:16]}, not the newest "
                  f"({history[ref][0][1][:16]}); `hostkit up <stack> --pull always` returns to it")


def cmd_networks(_):
    path = os.path.join(STACKS, "networks.txt")
    for line in open(path):
        if not line.strip() or line.startswith("#"):
            continue
        name, subnet = line.split()
        r = run(["docker", "network", "inspect", name], check=False)
        if r.returncode == 0:
            have = [c.get("Subnet") for c in json.loads(r.stdout)[0]["IPAM"]["Config"] or []]
            if subnet not in have:
                sys.exit(f"hostkit: network {name} has subnet {have}, the settings say {subnet}. "
                         "Not changed: recreating a network detaches every container on it.")
        else:
            run(["docker", "network", "create", "--driver", "bridge", "--subnet", subnet, name])
            log(f"created network {name} {subnet}")


def cmd_volumes(_):
    for s in order():
        cfg = json.loads(compose(s, "config", "--format", "json", "--no-env-resolution").stdout)
        for v in (cfg.get("volumes") or {}).values():
            if v.get("external"):
                if run(["docker", "volume", "inspect", v["name"]], check=False).returncode != 0:
                    run(["docker", "volume", "create", v["name"]])
                    log(f"created volume {v['name']}")


def wait_healthy(stack, timeout):
    proj, deadline = project(stack), time.time() + timeout
    while True:
        cs = containers(proj)
        bad = [(c["Name"].lstrip("/"), health(c)) for c in cs if health(c) not in ("healthy", "running")]
        if not bad:
            return True
        if time.time() > deadline:
            log(f"{stack}: not healthy after {timeout}s: " + ", ".join(f"{n} {h}" for n, h in bad))
            return False
        time.sleep(3)


# The daemon's error for a container whose image mount (type: image volume)
# is gone, as after a reboot: Docker 29 starts it with the mount's old overlay
# path ("cannot access path <overlay>/merged/<subpath>: lstat …"), or reports
# at its own restart "failed to prepare mount points … mount does not exist".
IMAGE_MOUNT_ERRORS = (re.compile(r"cannot access path (/\S+/merged)(?:/\S*)?: "),
                      re.compile(r"failed to prepare mount points.*mount does not exist"))


def broken_image_mounts(stack, output):
    """The stack's stopped containers that cannot start because Docker cannot
    prepare an image they mount: their own error (from compose's output or
    the daemon's record) names that failure, and they do mount an image."""
    out = []
    for c in containers(project(stack)):
        sources = {m.get("Source") for m in c.get("Mounts") or [] if m.get("Type") == "image"}
        if c["State"]["Status"] == "running" or not sources:
            continue
        name = c["Name"].lstrip("/")
        said = [line for line in output.splitlines() if re.search(rf"\bContainer {re.escape(name)}\s", line)]
        for text in said + [c["State"].get("Error") or ""]:
            m = IMAGE_MOUNT_ERRORS[0].search(text)
            if (m and m.group(1) in sources) or IMAGE_MOUNT_ERRORS[1].search(text):
                out.append(name)
                break
    return out


def up_stack(s, pull, timeout):
    """Brings one stack to its app.yml state: running (started, healthy within
    timeout), paused (containers at the current config, not started) or down
    (left alone). Returns (state, healthy, compose error or None)."""
    st = state(s)
    if st == "paused":
        # Kept stopped, but brought to the current config (labels and
        # all), so nothing on the server keeps an old definition.
        r = compose(s, "up", "--no-start", "--remove-orphans", "--pull", "never", check=False)
        log(f"{s}: state paused (app.yml), containers {'updated, ' if r.returncode == 0 else ''}not started")
        return st, True, None
    if st != "running":
        log(f"{s}: state {st} (app.yml), not started")
        return st, True, None
    log(f"up {s}")
    r = compose(s, "up", "-d", "--remove-orphans", "--pull", pull, check=False, pull=pull)
    broken = broken_image_mounts(s, r.stdout + r.stderr) if r.returncode != 0 else []
    if broken:
        # After a reboot Docker cannot prepare the image a container mounts
        # (type: image volume); starting it again fails the same way. A new
        # container, through the same compose path (labels, HOSTKIT_IMAGES_*), starts.
        for name in broken:
            log(f"{s}: {name} cannot mount its image (Docker lost it at the restart): recreating it")
            run(["docker", "rm", "-f", name])
        r = compose(s, "up", "-d", "--remove-orphans", "--pull", pull, check=False, pull=pull)
    if r.returncode != 0:
        return st, False, r.stderr.strip()
    healthy = wait_healthy(s, timeout)
    if healthy and wiped(s):
        for m in WIPED_MARKERS:                      # running again after state down
            if os.path.exists(os.path.join(STACKS, s, m)):
                os.remove(os.path.join(STACKS, s, m))
    history = record_images(s)
    if healthy:
        prune_images(history, refs=[r for refs in moving_refs(s).values() for r in refs])
    return st, healthy, None


def cmd_up(a):
    stacks = a.stacks or order()
    ok = True
    for s in stacks:
        if not os.path.isdir(os.path.join(STACKS, s)):
            sys.exit(f"hostkit: no stack {s} in {STACKS}")
        _, healthy, failed = up_stack(s, a.pull, a.timeout)
        if failed is not None:
            sys.exit(f"hostkit: {s}: compose up failed:\n{failed}")
        ok = healthy and ok
    sys.exit(0 if ok else 1)


# -- after a reboot ------------------------------------------------------------
#
# hostkit-boot.service runs `hostkit boot` once per boot, after Docker: every
# stack is brought to its app.yml state as `hostkit up` does (running ones
# started and waited for, a container whose image mount Docker lost recreated,
# paused ones kept stopped, down ones left alone), then one email says the
# server is back and whether everything is healthy. Docker's own restart
# policy is not enough: it skips a container it counts as stopped by hand and
# one whose image mount it cannot prepare.

BOOT_REPORT = "/var/lib/hostkit/last-boot.txt"
UPDATE_REBOOT = "/var/lib/hostkit-update/rebooted-for-update"   # written by hostkit-update


def why_not_healthy(c):
    st = c["State"]
    why = [f"{c['Name'].lstrip('/')}: {st['Status']}"]
    if st.get("Health", {}).get("Status"):
        why.append(f"health {st['Health']['Status']}")
        log_ = st["Health"].get("Log") or []
        if log_ and (log_[-1].get("Output") or "").strip():
            why.append(f"last check: {log_[-1]['Output'].strip()[-200:]}")
    if st["Status"] != "running" and st.get("ExitCode"):
        why.append(f"exit {st['ExitCode']}")
    if st.get("Error"):
        why.append(st["Error"][:300])
    return ", ".join(why)


def boot_report(results, update_reboot):
    """(subject, body) of the one email sent after a boot. results: [(stack,
    state, healthy, compose error or None, [problem lines])]."""
    running = [r for r in results if r[1] == "running"]
    bad = [r for r in running if not r[2] or r[3] is not None or r[4]]
    if bad:
        subject = f"back after reboot: {len(bad)} of {len(running)} stacks NOT healthy"
    else:
        subject = f"back after reboot: all {len(running)} stacks healthy"
    body = []
    if update_reboot:
        body += [f"This boot followed the update reboot of {update_reboot}.", ""]
    for s, st, healthy, failed, problems in results:
        if st != "running":
            body.append(f"{s}: {st} (app.yml), {'kept stopped' if st == 'paused' else 'left alone'}")
        elif failed is not None:
            body.append(f"{s}: could not start: {failed[-600:]}")
        elif not healthy or problems:
            body.append(f"{s}: not healthy")
            body += [f"  {p}" for p in problems]
        else:
            body.append(f"{s}: healthy")
    return subject, "\n".join(body) + "\n"


def cmd_boot(a):
    deadline = time.time() + a.deadline
    results = []
    for s in order():
        # The stacks after a slow one still start; they get what is left of the deadline to be healthy.
        try:
            st, healthy, failed = up_stack(s, "never", max(10, min(a.timeout, int(deadline - time.time()))))
        except SystemExit as e:                       # a docker command that failed outright
            st, healthy, failed = state(s), False, str(e.code)
        problems = [] if st != "running" or failed is not None else \
            [why_not_healthy(c) for c in containers(project(s)) if health(c) not in ("healthy", "running")]
        results.append((s, st, healthy, failed, problems))
    update_reboot = open(UPDATE_REBOOT).read().strip() if os.path.exists(UPDATE_REBOOT) else ""
    subject, body = boot_report(results, update_reboot)
    os.makedirs(os.path.dirname(BOOT_REPORT), exist_ok=True)
    with open(BOOT_REPORT, "w") as f:
        f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {subject}\n\n{body}")
    print(f"{subject}\n\n{body}", end="", flush=True)
    if shutil.which("hostkit-alert"):
        # A failed email fails the unit, and its OnFailure= tries once more.
        subprocess.run(["hostkit-alert", subject], input=body, text=True, check=True)
    if update_reboot:
        os.remove(UPDATE_REBOOT)


def cmd_pull(a):
    pull = "always" if a.always else "missing"
    failed = []
    for s in a.stacks or order():
        if not os.path.isdir(os.path.join(STACKS, s)):
            sys.exit(f"hostkit: no stack {s} in {STACKS}")
        log(f"pull {s}")
        # compose() fetches the mounted images (`docker compose pull` skips them).
        r = compose(s, "pull", "--quiet", "--ignore-pull-failures", *([] if a.always else ["--policy", "missing"]),
                    check=False, pull=pull)
        if r.returncode != 0 or "missing" in ",".join(_mounted.get(s, {}).values()):
            failed.append(s)
            log(f"{s}: some images could not be fetched:\n{(r.stderr or r.stdout).strip()[-400:]}")
    sys.exit(1 if failed else 0)


DRY_RUN = re.compile(r"Container (?:[0-9a-f]{12}_)?(\S+)\s+(Recreate|Create|Starting|Running)\b")


def dry_run_states(text):
    """{container: Recreate | Create | Starting | Running} from `docker compose
    --dry-run up` (Compose 2.39 prints "DRY-RUN MODE -  Container <name>  <verb>").
    The first verb per container counts; a recreated container's later lines
    carry its old id as a prefix."""
    out = {}
    for line in text.splitlines():
        m = DRY_RUN.search(line)
        if m and m.group(1) not in out:
            out[m.group(1)] = m.group(2)
    return out


def stray_stacks(deployed):
    """Stack folders the last deploy did not list (their app was removed)."""
    if not os.path.isdir(STACKS):
        return []
    return sorted(d for d in os.listdir(STACKS) if not d.startswith(".") and d not in deployed
                  and os.path.isfile(os.path.join(STACKS, d, ".env")))


# -- app lifecycle: paused, down (emptied), destroyed ---------------------------
#
# app.yml `state` is rendered into each stack's .env as HOSTKIT_STATE. An app
# deleted from the repository leaves a stack folder the deploy no longer lists:
# it is destroyed. Deleting data needs the app's name in --confirm-remove, and
# a final backup (hostkit-backup --final, tag hostkit-final) is taken first.

WIPED = ".hostkit-wiped"   # in a stack folder: its data was emptied for state down
# The same marker as written before hostkit 0.3.0 (a rebuild from an older
# backup brings it back): either one means already emptied.
WIPED_MARKERS = (WIPED, ".kit-wiped")


def wiped(stack):
    return any(os.path.exists(os.path.join(STACKS, stack, m)) for m in WIPED_MARKERS)


def state(stack, base=None):
    env = env_file(os.path.join(base or STACKS, stack, ".env"))
    # KIT_STATE: a stack installed before hostkit 0.3.0 (the deploy that
    # renames it compares the old state with the new).
    return env.get("HOSTKIT_STATE") or env.get("KIT_STATE") or "running"


def running_containers(stack):
    return [c for c in containers(project(stack)) if c["State"]["Status"] == "running"]


def lifecycle_plan(bundle=None):
    """[(action, stack)] for pause | down | destroy. bundle: the stacks a deploy
    is about to install (its stacks/ORDER and .env files) instead of the
    installed ones."""
    base = os.path.join(bundle, "stacks") if bundle else STACKS
    listed = open(os.path.join(base, "ORDER")).read().split() if os.path.exists(os.path.join(base, "ORDER")) \
        else order()
    plan = []
    for s in listed:
        here = os.path.isfile(os.path.join(STACKS, s, ".env"))
        st = state(s, base)
        if st == "paused" and here and running_containers(s):
            plan.append(("pause", s))
        elif st == "down" and here and not wiped(s):
            plan.append(("down", s))
    plan += [("destroy", s) for s in stray_stacks(listed)]
    return plan


def unconfirmed(plan, confirm):
    ok = {c.strip() for c in confirm.split(",") if c.strip()}
    return [(act, s) for act, s in plan if act in ("down", "destroy") and s not in ok]


def app_storage(stack):
    """(writable folders under the app's folder, named volumes) its services use."""
    r = compose(stack, "config", "--format", "json", check=False)
    if r.returncode != 0:
        sys.exit(f"hostkit: {stack}: compose config failed:\n{r.stderr.strip()}")
    cfg, app_dir = json.loads(r.stdout), stack_var(stack, "APP_DIR")
    names = {k: (v or {}).get("name") or f"{project(stack)}_{k}" for k, v in (cfg.get("volumes") or {}).items()}
    dirs, vols = set(), set()
    for svc in (cfg.get("services") or {}).values():
        for v in svc.get("volumes") or []:
            src = v.get("source", "")
            if v.get("type") == "bind" and not v.get("read_only") and app_dir and src.startswith(app_dir + "/") \
                    and os.path.isdir(src):
                dirs.add(src)
            elif v.get("type") == "volume" and src in names:
                vols.add(names[src])
    return sorted(dirs), sorted(vols)


def final_backup(stack, paths):
    """A last snapshot of the app's data (and every database dump), kept apart
    from the nightly retention (hostkit-backup --final)."""
    if not shutil.which("hostkit-backup"):
        sys.exit(f"hostkit: {stack}: no hostkit-backup on this server (roles/backup): refusing to delete data without "
                 "a final backup")
    r = subprocess.run(["hostkit-backup", "--final", stack, *paths], text=True)
    if r.returncode != 0:
        sys.exit(f"hostkit: {stack}: the final backup failed: nothing deleted")


def empty_folder(path):
    for name in os.listdir(path):
        p = os.path.join(path, name)
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p)
        else:
            os.remove(p)


def engine_sql(engine, svc, script):
    if engine == "mssql":
        return in_engine(svc, f"IFS= read -r Q; {ENGINE['mssql']['sql']} \"$Q\"", stdin=script + "\n")
    if engine == "postgres":
        return in_engine(svc, 'psql -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres -f - >/dev/null',
                         stdin=script)
    return in_engine(svc, "mongosh --quiet -u \"$MONGODB_INITDB_ROOT_USERNAME\" -p \"$MONGODB_INITDB_ROOT_PASSWORD\" "
                          f"--authenticationDatabase admin --eval \"{script}\" >/dev/null")


def minio(svc, script):
    return in_engine(svc, 'mc alias set hostkitroot http://localhost:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" '
                          f">/dev/null && {script}; r=$?; mc alias remove hostkitroot >/dev/null 2>&1; exit $r")


def drop_data(app, ns, keep_credentials):
    """Each database the app needs, dropped; with keep_credentials (state
    down) recreated empty for the same user and password, and buckets emptied."""
    problems = []
    for engine, n in ns.items():
        svc, db, user = n["service"], n.get("database", ""), n.get("user", "")
        if engine == "redis":
            log(f"{app}: Redis is shared by every app in one database (issue #10): its keys are left")
            continue
        if engine == "minio":
            if keep_credentials:
                r = minio(svc, f"mc rm --recursive --force hostkitroot/{n['bucket']} >/dev/null 2>&1; "
                               f"mc stat hostkitroot/{n['bucket']} >/dev/null")
            else:
                # The app's access key, from its env file (the MinIO image has no
                # text tools to look it up there); read before the file goes.
                keys = [c[0] for spec in n.get("env", []) for c in
                        [creds_from(engine, spec, env_file(os.path.join(n["app_dir"], spec["file"])))] if c]
                r = in_engine(svc, 'mc alias set hostkitroot http://localhost:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" '
                              f">/dev/null && mc rb --force hostkitroot/{n['bucket']} >/dev/null 2>&1; "
                              'while IFS= read -r K; do [ -n "$K" ] && mc admin user remove hostkitroot "$K" >/dev/null; done; '
                              f"mc admin policy remove hostkitroot {app}-rw >/dev/null 2>&1; "
                              f"mc stat hostkitroot/{n['bucket']} >/dev/null 2>&1 && r=1 || r=0; "
                              "mc alias remove hostkitroot >/dev/null 2>&1; exit $r",
                              stdin="".join(k + "\n" for k in keys))
            what = "emptied" if keep_credentials else "deleted with its user"
        else:
            if engine == "mssql":
                script = (f"IF DB_ID(N'{db}') IS NOT NULL BEGIN ALTER DATABASE [{db}] SET SINGLE_USER WITH ROLLBACK "
                          f"IMMEDIATE; DROP DATABASE [{db}]; END"
                          + ("" if keep_credentials else f"; IF SUSER_ID(N'{user}') IS NOT NULL DROP LOGIN [{user}]"))
            elif engine == "postgres":
                script = (f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE);\n'
                          + ("" if keep_credentials else f'DROP ROLE IF EXISTS "{user}";\n'))
            else:
                # Users live in admin.system.users: dropping the database keeps them.
                script = (f"db.getSiblingDB('{db}').dropDatabase()"
                          + ("" if keep_credentials else f"; db.getSiblingDB('{db}').dropAllUsers()"))
            r = engine_sql(engine, svc, script)
            what = "emptied" if keep_credentials else "deleted with its user"
            # MSSQL and Postgres: the database comes back, for the login or
            # role that was kept. Mongo's user survives on its own.
            if r.returncode == 0 and keep_credentials and engine in ("mssql", "postgres"):
                problems += create(app, engine, n)
        if r.returncode != 0:
            problems.append(f"{engine} {db or n.get('bucket')}: {r.stderr.strip()[:200]}")
        else:
            log(f"{app}: {engine} {db or n.get('bucket')} {what}")
    return problems


def wipe(stack, destroy):
    """down (destroy=False): containers removed, data emptied, credentials and
    env files kept. destroy: everything of the app deleted from the server."""
    dirs, vols = app_storage(stack)
    app_dir = stack_var(stack, "APP_DIR")
    mounts = [run(["docker", "volume", "inspect", "-f", "{{.Mountpoint}}", v]).stdout.strip()
              for v in vols if run(["docker", "volume", "inspect", v], check=False).returncode == 0]
    final_backup(stack, [p for p in [app_dir, *dirs, *mounts] if p and os.path.exists(p)])
    log(f"{stack}: removing its containers")
    compose(stack, "down", "--remove-orphans")
    for v in vols:
        if run(["docker", "volume", "rm", v], check=False).returncode == 0:
            log(f"{stack}: volume {v} deleted")
    ns = json.load(open(os.path.join(STACKS, stack, "needs.json"))) \
        if os.path.exists(os.path.join(STACKS, stack, "needs.json")) else {}
    problems = drop_data(stack, ns, keep_credentials=not destroy)
    if destroy:
        if app_dir and os.path.isdir(app_dir) and os.path.dirname(app_dir.rstrip("/")) == os.path.join(ROOT, "apps"):
            shutil.rmtree(app_dir)
            log(f"{stack}: {app_dir} deleted (env files included)")
        shutil.rmtree(os.path.join(STACKS, stack))
        log(f"{stack}: destroyed")
    else:
        for d in dirs:
            empty_folder(d)
            log(f"{stack}: {d} emptied")
        open(os.path.join(STACKS, stack, WIPED), "w").write(time.strftime("%Y-%m-%dT%H:%M:%S\n"))
        log(f"{stack}: down; `state: running` and a deploy start it again, empty, with the same credentials")
    return problems


def cmd_lifecycle(a):
    plan = lifecycle_plan()
    for act, s in plan:
        print(f"{'would ' if a.plan else ''}{act}: {s}")
    if a.plan:
        return
    blocked = unconfirmed(plan, a.confirm_remove)
    problems = []
    for act, s in plan:
        if (act, s) in blocked:
            print(f"hostkit: {act} {s} deletes its data: deploy with -e hostkit_confirm_remove={s} to go ahead")
        elif act == "pause":
            compose(s, "stop")
            log(f"{s}: paused (containers stopped, data kept)")
        else:
            problems += [f"{s}: {p}" for p in wipe(s, destroy=act == "destroy")]
    for p in problems:
        print(f"hostkit: {p}")
    sys.exit(1 if problems or blocked else 0)


# -- images: the builds each moving reference ran, rollback, clean-up ---------
#
# Apps use moving references (ghcr.io/x/app:main): a deploy pulls whatever is
# newest. After each `hostkit up`, the build each reference points to is added to
# IMAGES_STATE ({ref: [[image id, created], ...]}, newest build first), so the
# previous one is known; references pinned by digest never change and are
# left out. A reference's repository may serve several tags (app:main and
# app:staging): its untracked old images are deleted only once every
# reference to it has a known previous build.

def load_images():
    try:
        return json.load(open(IMAGES_STATE))
    except (FileNotFoundError, ValueError):
        return {}


def save_images(history):
    os.makedirs(os.path.dirname(IMAGES_STATE), exist_ok=True)
    tmp = IMAGES_STATE + ".new"
    with open(tmp, "w") as f:
        json.dump(history, f, indent=1, sort_keys=True)
    os.replace(tmp, IMAGES_STATE)


def repository(ref):
    """ghcr.io/x/app:main -> ghcr.io/x/app (a registry port is not a tag)."""
    head, _, tail = ref.rpartition(":")
    return head if head and "/" not in tail else ref


def remember(history, ref, image_id, created):
    """Adds a build to a reference's history, kept newest first by build time."""
    entries = [e for e in history.get(ref, []) if e[0] != image_id] + [[image_id, created]]
    history[ref] = sorted(entries, key=lambda e: e[1], reverse=True)
    return history


def older_builds(history, ref, created):
    return [e for e in history.get(ref, []) if e[1] < created]


def keep_ids(history, keep_previous):
    return {e[0] for entries in history.values() for e in entries[:1 + keep_previous]}


def image_of(ref):
    r = run(["docker", "image", "inspect", "-f", "{{.Id}} {{.Created}}", ref], check=False)
    return tuple(r.stdout.split()) if r.returncode == 0 else None


_refs = {}


def moving_refs(stack):
    """{service: [references]}: its own image and the images it mounts, when
    they are not pinned by digest."""
    if stack in _refs:
        return _refs[stack]
    r = run(["docker", "compose", "config", "--format", "json", "--no-env-resolution"],
            check=False, cwd=os.path.join(STACKS, stack))
    out = {}
    if r.returncode != 0:
        return out
    for name, svc in json.loads(r.stdout).get("services", {}).items():
        refs = [svc.get("image", "")] + [v["source"] for v in svc.get("volumes") or [] if v.get("type") == "image"]
        refs = [x for x in refs if x and "@sha256:" not in x]
        if refs:
            out[name] = refs
    _refs[stack] = out
    return out


def local_images(repo):
    """[[id, created]] of every image of a repository on this server."""
    ids = run(["docker", "image", "ls", "-q", "--no-trunc", repo], check=False).stdout.split()
    out = []
    for i in dict.fromkeys(ids):
        found = image_of(i)
        if found:
            out.append(list(found))
    return out


def record_images(stack):
    history = load_images()
    all_refs = [x for s in order() for refs in moving_refs(s).values() for x in refs]
    for refs in moving_refs(stack).values():
        for ref in refs:
            now = image_of(ref)
            if not now:
                continue
            remember(history, ref, *now)
            # First time here, and the only reference to its repository: the
            # newest older image of it on the server is its previous build.
            if len(history[ref]) == 1 and sum(repository(x) == repository(ref) for x in all_refs) == 1:
                older = [e for e in local_images(repository(ref)) if e[1] < now[1]]
                if older:
                    remember(history, ref, *max(older, key=lambda e: e[1]))
    save_images(history)
    return history


def prune_images(history, refs=None, dry_run=False):
    """Deletes images of the tracked repositories that are neither among each
    reference's newest 1 + KEEP_PREVIOUS builds nor used by a container. Only
    `refs` (default: all) and their repositories are considered."""
    refs = list(history) if refs is None else [r for r in refs if r in history]
    ids = run(["docker", "ps", "-aq"]).stdout.split()
    used = {c["Image"] for c in json.loads(run(["docker", "inspect", *ids]).stdout)} if ids else set()
    keep = keep_ids(history, KEEP_PREVIOUS) | used
    by_repo = {}
    for ref in history:
        by_repo.setdefault(repository(ref), []).append(ref)
    removed, freed = 0, 0
    for repo in sorted({repository(r) for r in refs}):
        if any(len(history[x]) < 1 + KEEP_PREVIOUS for x in by_repo[repo]) and len(by_repo[repo]) > 1:
            continue                      # a shared repository without a known previous build
        for image_id, _ in local_images(repo):
            if image_id in keep:
                continue
            size = run(["docker", "image", "inspect", "-f", "{{.Size}}", image_id], check=False).stdout.strip()
            if dry_run:
                print(f"would remove {repo} {image_id.split(':')[-1][:12]} ({int(size or 0) / 1e9:.2f} GB)")
                removed, freed = removed + 1, freed + int(size or 0)
            elif run(["docker", "image", "rm", image_id], check=False).returncode == 0:
                removed, freed = removed + 1, freed + int(size or 0)
    if dry_run:
        log(f"images: would remove {removed} older builds ({freed / 1e9:.1f} GB)")
        return
    for ref in refs:
        history[ref] = history[ref][:1 + KEEP_PREVIOUS]
    save_images(history)
    if removed:
        log(f"images: removed {removed} older builds ({freed / 1e9:.1f} GB)")


def cmd_images(a):
    history = load_images()
    if a.prune:
        for s in order():
            history = record_images(s)
        prune_images(history, dry_run=a.dry_run)
        history = load_images()
    for ref in sorted(history):
        now = image_of(ref)
        print(ref)
        for image_id, created in history[ref]:
            mark = "  <- running" if now and now[0] == image_id else ""
            print(f"  {image_id.split(':')[-1][:12]}  built {created[:16]}{mark}")


def cmd_rollback(a):
    refs = moving_refs(a.stack).get(a.service)
    if not refs:
        sys.exit(f"hostkit: {a.stack}/{a.service} has no moving image reference to roll back")
    history = load_images()
    for ref in refs:
        now = image_of(ref)
        older = older_builds(history, ref, now[1]) if now else []
        if not older:
            sys.exit(f"hostkit: no build of {ref} older than the current one is recorded (hostkit images)")
        if not image_of(older[0][0]):
            sys.exit(f"hostkit: the previous build of {ref} is no longer on this server")
        run(["docker", "tag", older[0][0], ref])
        log(f"{ref}: back to the build of {older[0][1][:16]}")
    _mounted.pop(a.stack, None)
    r = compose(a.stack, "up", "-d", "--no-deps", "--pull", "never", a.service, check=False)
    if r.returncode != 0:
        sys.exit(f"hostkit: {a.stack}: compose up failed:\n{r.stderr.strip()}")
    sys.exit(0 if wait_healthy(a.stack, a.timeout) else 1)


def edge_containers():
    cs = {}
    for c in containers(project("edge")):
        cs[c["Config"]["Labels"].get("com.docker.compose.service")] = c
    return cs


# edge.tls certs: the certificate files nginx serves, copied by each deploy
# from <root>/infra/certs/ into their own folder (outside config/edge/nginx,
# which a deploy replaces). Owned by root, readable by nginx through its group
# (1001); nothing in them is writable by nginx's user.
CERTS_LIVE = os.path.join(ROOT, "config", "edge", "certs")
NGINX_UID, NGINX_GID = 101, 1001
CERTS_UID = 0


def certs_plan(bundle):
    """{file in the certificate folder: its source} from a bundle's
    stacks/edge/certs.json, or None outside certs mode."""
    path = os.path.join(bundle, "stacks", "edge", "certs.json")
    if not os.path.exists(path):
        return None
    spec = json.load(open(path))
    return {name: os.path.join(spec["source"], rel) for name, rel in sorted(spec["files"].items())}


def missing_certs(plan):
    return [f"{src} (for {name})" for name, src in plan.items() if not os.path.isfile(src)]


def certs_changed(plan):
    """Certificate files whose source differs from the live copy."""
    return [name for name, src in plan.items() if not same(src, os.path.join(CERTS_LIVE, name))]


def refuse_links(folder):
    """A certificate folder must hold plain files only: a symlink there would
    make root write or serve whatever it points at."""
    if os.path.islink(folder):
        sys.exit(f"hostkit: nothing installed: {folder} is a symlink; remove it")
    if os.path.isdir(folder):
        links = [e.path for e in os.scandir(folder) if e.is_symlink()]
        if links:
            sys.exit(f"hostkit: nothing installed: symlinks in {folder}: {', '.join(links)}; remove them")


def place_file(src, dst, mode):
    """Copies src (the operator's file; symlinks followed there) to dst
    atomically, root:1001. The temporary file is always created anew
    (O_EXCL|O_NOFOLLOW) and owned and moded through its descriptor, so no
    link planted in the folder is ever followed."""
    tmp = dst + ".hostkit-new"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    data = open(src, "rb").read()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fchown(fd, CERTS_UID, NGINX_GID)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)
    os.replace(tmp, dst)


def cert_mode(name):
    return 0o640 if name.endswith(".key") else 0o644


def certs_folder(path):
    """Creates (or takes back) a certificate folder: root:1001, 0750."""
    if not os.path.isdir(path):
        os.makedirs(path, mode=0o750)
    os.chown(path, CERTS_UID, NGINX_GID, follow_symlinks=False)
    os.chmod(path, 0o750)


def stage_certs(plan):
    """A fresh folder beside the live one holding the new certificate set,
    owned and moded as nginx will read it."""
    staged = CERTS_LIVE + ".staged"
    shutil.rmtree(staged, ignore_errors=True)
    certs_folder(staged)
    for name, src in plan.items():
        place_file(src, os.path.join(staged, name), cert_mode(name))
    return staged


def fill_certs(source):
    """The live folder's files replaced by source's (the folder itself is
    bind-mounted: it stays), stale ones removed."""
    certs_folder(CERTS_LIVE)
    names = set(os.listdir(source))
    for name in names:
        place_file(os.path.join(source, name), os.path.join(CERTS_LIVE, name), cert_mode(name))
    for name in set(os.listdir(CERTS_LIVE)) - names:
        os.remove(os.path.join(CERTS_LIVE, name))


def swap_certs(staged):
    """The staged set into the live folder, the previous set kept in
    certs.previous."""
    previous = CERTS_LIVE + ".previous"
    refuse_links(CERTS_LIVE)
    if os.path.isdir(CERTS_LIVE):
        shutil.rmtree(previous, ignore_errors=True)
        shutil.copytree(CERTS_LIVE, previous, symlinks=True)
        certs_folder(previous)
    fill_certs(staged)
    shutil.rmtree(staged, ignore_errors=True)


def restore_certs():
    previous = CERTS_LIVE + ".previous"
    if os.path.isdir(previous):
        refuse_links(previous)
        fill_certs(previous)


def edge_mode(compose_text):
    """The edge.tls mode a rendered edge compose file was made for."""
    # kit.role: a compose file rendered before hostkit 0.3.0 (still on the
    # server while the deploy that renames it runs).
    if "hostkit.role: tls-edge" in compose_text or "kit.role: tls-edge" in compose_text:
        return "caddy"
    return "certs" if ":8443" in compose_text else "proxy"


def nginx_image(stack_dir):
    """The nginx image an edge compose file (the live one, or a bundle's) runs."""
    cfg = json.loads(run(["docker", "compose", "-f", os.path.join(stack_dir, "compose.yml"), "config",
                          "--format", "json", "--no-env-resolution"], cwd=stack_dir).stdout)
    return cfg["services"]["nginx"]["image"]


def nginx_test(staged, plan, image):
    """The new config (and certificate set) in a throwaway container, as
    nginx's user: it must parse, and every certificate be readable and match
    its key, before anything is installed. Returns the staged certificates."""
    refuse_links(CERTS_LIVE)
    staged_certs = stage_certs(plan) if plan else None
    mounts = ["-v", f"{staged}:/etc/nginx/hostkit:ro"] + (["-v", f"{staged_certs}:/etc/nginx/certs:ro"] if plan else [])
    t = run(["docker", "run", "--rm", "--network", "none", "--read-only", "--user", f"{NGINX_UID}:{NGINX_GID}",
             "--tmpfs", "/tmp", "--tmpfs", "/var/cache/nginx:uid=101,gid=1001",
             "--tmpfs", "/var/log/nginx:uid=101,gid=1001", *mounts,
             image, "nginx", "-t", "-q", "-c", "/etc/nginx/hostkit/nginx.conf"], check=False)
    if t.returncode != 0:
        if staged_certs:
            shutil.rmtree(staged_certs, ignore_errors=True)
        sys.exit(f"hostkit: nothing installed, the live edge is untouched: the new nginx config"
                 f"{' or certificates' if plan else ''} failed nginx -t:\n{(t.stderr or t.stdout).strip()}")
    return staged_certs


def nginx_apply(staged, plan, staged_certs, reload=True):
    """Installs a tested config (and certificate set) and reloads the running
    nginx; reload=False when the edge is about to be recreated (edge.tls
    changes: the running nginx belongs to the old mode)."""
    live = os.path.join(ROOT, "config", "edge", "nginx")
    backup = live + ".previous"
    if os.path.isdir(live):
        shutil.rmtree(backup, ignore_errors=True)
        shutil.copytree(live, backup, symlinks=True)
    os.makedirs(live, exist_ok=True)
    # Copy into the live folder (it is bind-mounted; replacing the folder itself
    # would leave the container on the old one), then drop stale files.
    staged_files = set()
    for d, _, fs in os.walk(staged):
        rel = os.path.relpath(d, staged)
        os.makedirs(os.path.join(live, rel), exist_ok=True)
        for f in fs:
            staged_files.add(os.path.normpath(os.path.join(rel, f)))
            shutil.copy2(os.path.join(d, f), os.path.join(live, rel, f))
    for d, _, fs in os.walk(live):
        for f in fs:
            rel = os.path.normpath(os.path.relpath(os.path.join(d, f), live))
            if rel not in staged_files:
                os.remove(os.path.join(d, f))
    if staged_certs:
        swap_certs(staged_certs)
    if not reload:
        log("installed, not loaded into the running edge (it is recreated next)")
        return
    nginx = edge_containers().get("nginx")
    if not nginx or nginx["State"]["Status"] != "running":
        log("nginx not running: installed, takes effect when it starts")
        return
    mounted = {m.get("Destination") for m in nginx.get("Mounts", [])}
    if "/etc/nginx/hostkit" not in mounted:
        log("the running nginx predates hostkit layout: installed, takes effect when the edge is recreated")
        return
    if plan and "/etc/nginx/certs" not in mounted:
        log("the running nginx has no certificate folder yet: installed, takes effect when the edge is recreated")
        return
    name = nginx["Name"].lstrip("/")
    t = run(["docker", "exec", name, "nginx", "-t", "-q", "-c", "/etc/nginx/hostkit/nginx.conf"], check=False)
    if t.returncode != 0:
        shutil.rmtree(live)
        shutil.copytree(backup, live, symlinks=True)
        if plan:
            restore_certs()
        sys.exit(f"hostkit: the live nginx refused the new config; previous config put back:\n{t.stderr.strip()}")
    run(["docker", "exec", name, "nginx", "-s", "reload", "-c", "/etc/nginx/hostkit/nginx.conf"])
    log("nginx reloaded")


# The edge as it ran before a recreate (compose file, stack .env, nginx config,
# certificates), kept outside what drift tracks until the new one is healthy.
EDGE_BEFORE = os.path.join(os.path.dirname(IMAGES_STATE), "edge-before-recreate")


def mirror(src, dst):
    """dst's files replaced by src's (dst itself kept: it may be bind-mounted)."""
    os.makedirs(dst, exist_ok=True)
    keep = set()
    for d, _, fs in os.walk(src):
        rel = os.path.relpath(d, src)
        os.makedirs(os.path.join(dst, rel), exist_ok=True)
        for f in fs:
            keep.add(os.path.normpath(os.path.join(rel, f)))
            shutil.copy2(os.path.join(d, f), os.path.join(dst, rel, f))
    for d, _, fs in os.walk(dst):
        for f in fs:
            if os.path.normpath(os.path.relpath(os.path.join(d, f), dst)) not in keep:
                os.remove(os.path.join(d, f))


def snapshot_edge():
    """Keeps the running edge's definition before an install that recreates it."""
    shutil.rmtree(EDGE_BEFORE, ignore_errors=True)
    os.makedirs(EDGE_BEFORE, mode=0o700)
    for f in ("compose.yml", ".env"):
        if os.path.exists(os.path.join(STACKS, "edge", f)):
            shutil.copy2(os.path.join(STACKS, "edge", f), os.path.join(EDGE_BEFORE, f))
    for name in ("nginx", "certs"):
        live = os.path.join(ROOT, "config", "edge", name)
        if os.path.isdir(live):
            shutil.copytree(live, os.path.join(EDGE_BEFORE, name), symlinks=True)


def restore_edge(start=True):
    """Puts the snapshot back and starts the previous edge again (when it was
    running: `start`)."""
    for f in ("compose.yml", ".env"):
        if os.path.exists(os.path.join(EDGE_BEFORE, f)):
            shutil.copy2(os.path.join(EDGE_BEFORE, f), os.path.join(STACKS, "edge", f))
    mirror(os.path.join(EDGE_BEFORE, "nginx"), os.path.join(ROOT, "config", "edge", "nginx"))
    if os.path.isdir(os.path.join(EDGE_BEFORE, "certs")):
        fill_certs(os.path.join(EDGE_BEFORE, "certs"))
    if not start:
        return True
    r = compose("edge", "up", "-d", "--remove-orphans", "--pull", "missing", check=False, pull="missing")
    return r.returncode == 0 and wait_healthy("edge", 240)


def edge_rollback(why, problem):
    """The previous edge back from the snapshot after anything went wrong once
    the new edge's files were installed; then the deploy stops."""
    if not os.path.isdir(EDGE_BEFORE):
        sys.exit(f"hostkit: edge ({why}): {problem}")
    log(f"{why}: {problem}: putting the previous edge back")
    back = restore_edge(start=bool(edge_containers()))
    if back:
        # The snapshot holds certificate keys: kept only while it is needed.
        shutil.rmtree(EDGE_BEFORE, ignore_errors=True)
    sys.exit(f"hostkit: edge ({why}): {problem}\nhostkit: "
             + ("the previous edge is back and healthy; nothing else was started"
                if back else f"the previous edge did not come back healthy either: see `hostkit status`; "
                             f"its definition is in {EDGE_BEFORE}"))


def recreate_edge(why):
    """The running edge cannot take the new config (edge.tls changed, or it
    mounts the layout from before hostkit 0.3.0): it is recreated at once,
    before any other stack starts, so the old edge never runs with the new
    config and a deploy that stops early leaves no edge that cannot restart.
    If the new edge does not come up healthy, the previous one is put back
    (snapshot_edge, taken before the install) and the deploy stops."""
    if not edge_containers():
        log(f"{why}: the edge is not running; it starts with the deploy")
        shutil.rmtree(EDGE_BEFORE, ignore_errors=True)
        return
    log(f"{why}: recreating the edge now")
    try:
        cmd_volumes(None)
        r = compose("edge", "up", "-d", "--remove-orphans", "--pull", "missing", check=False, pull="missing")
        problem = (f"compose up failed: {r.stderr.strip()}" if r.returncode != 0
                   else None if wait_healthy("edge", 240) else "the new edge is not healthy (see `hostkit status`)")
    except BaseException as e:
        # Anything at all (a failing docker call, bad output, Ctrl-C): the
        # previous edge comes back, then the deploy stops with the error.
        cause = e.code if isinstance(e, SystemExit) else repr(e)
        edge_rollback(why, f"stopped before the new edge was up: {cause}")
    if problem is None:
        shutil.rmtree(EDGE_BEFORE, ignore_errors=True)
        return
    edge_rollback(why, problem)


def cmd_nginx(a):
    staged = os.path.abspath(a.staged)
    plan = getattr(a, "certs", None)
    image = getattr(a, "image", None) or nginx_image(os.path.join(STACKS, "edge"))
    nginx_apply(staged, plan, nginx_test(staged, plan, image))


def cmd_caddy_reload(_):
    caddy = edge_containers().get("caddy")
    if caddy and caddy["State"]["Status"] == "running":
        run(["docker", "exec", caddy["Name"].lstrip("/"), "caddy", "reload",
             "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"])
        log("caddy reloaded")


# -- provisioning ---------------------------------------------------------------
# Secrets never appear in arguments or output: they go to the engine container
# on stdin and are only compared there.

NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def env_file(path):
    """KEY -> value of a Compose env file (quotes stripped as Compose does)."""
    out = {}
    if not os.path.exists(path):
        return out
    for line in open(path):
        line = line.rstrip("\n")
        if not line or line.lstrip().startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().removeprefix("export ").strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        out[k] = v
    return out


def append_env(path, key, value):
    """Adds KEY=value to an env file that does not have KEY yet. Never rewrites a line."""
    if key in env_file(path):
        return False
    new = not os.path.exists(path)
    with open(path, "a") as f:
        if not new and open(path).read()[-1:] not in ("", "\n"):
            f.write("\n")
        f.write(f"{key}={value}\n")
    if new:
        os.chmod(path, 0o600)
    return True


def password():
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))


def service_container(service):
    ids = run(["docker", "ps", "-q", "--filter", f"label=com.docker.compose.service={service}"]).stdout.split()
    if not ids:
        sys.exit(f"hostkit: {service} is not running")
    return ids[0]


def in_engine(service, script, stdin=""):
    """Runs a shell script in an engine container, secrets on stdin."""
    return run(["docker", "exec", "-i", service_container(service), "sh", "-c", script],
               check=False, input=stdin)


def creds_from(engine, spec, values):
    """(user, password, database) from the env variable(s) a need points at."""
    if "url" in spec:
        raw = values.get(spec["url"])
        if not raw:
            return None
        u = urllib.parse.urlsplit(raw)
        q = urllib.parse.parse_qs(u.query)
        return (urllib.parse.unquote(u.username or ""), urllib.parse.unquote(u.password or ""),
                (q.get("authSource") or [u.path.lstrip("/")])[0])
    if "connection_string" in spec:
        raw = values.get(spec["connection_string"])
        if not raw:
            return None
        kv = {k.strip().lower(): v.strip() for k, _, v in (p.partition("=") for p in raw.split(";")) if k.strip()}
        return (kv.get("user id") or kv.get("uid") or kv.get("user"), kv.get("password") or kv.get("pwd"),
                kv.get("database") or kv.get("initial catalog"))
    if "password" in spec:
        raw = values.get(spec["password"])
        return None if raw is None else ("", raw, "")
    if "access_key" in spec:
        a, b = values.get(spec["access_key"]), values.get(spec["secret_key"])
        return None if not (a and b) else (a, b, "")
    return None


ENGINE = {
    "mssql": {
        "sql": 'SQLCMDPASSWORD="$MSSQL_SA_PASSWORD" /opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -C -b -h -1 -W -Q',
        "exists": lambda n: (f"SET NOCOUNT ON; SELECT CASE WHEN SUSER_ID(N'{n['user']}') IS NOT NULL "
                             f"AND DB_ID(N'{n['database']}') IS NOT NULL THEN 'yes' ELSE 'no' END"),
        "create": lambda n: (f"IF SUSER_ID(N'{n['user']}') IS NULL CREATE LOGIN [{n['user']}] WITH PASSWORD = N'$PW'; "
                             f"IF DB_ID(N'{n['database']}') IS NULL CREATE DATABASE [{n['database']}]; "
                             f"EXEC('USE [{n['database']}]; IF USER_ID(N''{n['user']}'') IS NULL "
                             f"CREATE USER [{n['user']}] FOR LOGIN [{n['user']}]; "
                             f"ALTER ROLE db_owner ADD MEMBER [{n['user']}]; REVOKE CONNECT FROM guest;'); "
                             f"USE master; DENY VIEW ANY DATABASE TO [{n['user']}];"),
        "login": lambda n: ('IFS= read -r PW; SQLCMDPASSWORD="$PW" /opt/mssql-tools18/bin/sqlcmd -S localhost '
                            f"-U '{n['user']}' -d '{n['database']}' -C -b -h -1 -Q 'SET NOCOUNT ON; SELECT 1' >/dev/null"),
        "env": lambda n, pw: (f"Server={n['host']},1433;Database={n['database']};User Id={n['user']};"
                              f"Password={pw};TrustServerCertificate=True"),
    },
    "mongo": {
        "exists": lambda n: (f"db.getSiblingDB('{n['database']}').getUser('{n['user']}') ? 'yes' : 'no'"),
        "create": lambda n: (f"db.getSiblingDB('{n['database']}').createUser({{user: '{n['user']}', "
                             f"pwd: process.env.PW, roles: [{{role: 'readWrite', db: '{n['database']}'}}]}})"),
        "login": lambda n: ("IFS= read -r PW; export PW; mongosh --quiet --host localhost "
                            f"--authenticationDatabase '{n['database']}' -u '{n['user']}' "
                            "--eval 'db.runCommand({ping: 1}).ok' -p \"$PW\" >/dev/null"),
        "env": lambda n, pw: (f"mongodb://{n['user']}:{pw}@{n['host']}:27017/{n['database']}"
                              f"?authSource={n['database']}"),
    },
    "postgres": {
        "exists": lambda n: (f"SELECT CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{n['user']}') "
                             f"AND EXISTS (SELECT 1 FROM pg_database WHERE datname = '{n['database']}') "
                             "THEN 'yes' ELSE 'no' END"),
        "login": lambda n: ('IFS= read -r PW; PGPASSWORD="$PW" psql -h localhost -U '
                            f"'{n['user']}' -d '{n['database']}' -tAc 'SELECT 1' >/dev/null"),
        "env": lambda n, pw: f"postgresql://{n['user']}:{pw}@{n['host']}:5432/{n['database']}",
    },
    "redis": {
        "login": lambda n: 'IFS= read -r PW; REDISCLI_AUTH="$PW" redis-cli --no-auth-warning PING | grep -q PONG',
    },
    "minio": {
        "login": lambda n: ("IFS= read -r A; IFS= read -r B; mc alias set hostkitcheck http://localhost:9000 "
                            f"\"$A\" \"$B\" >/dev/null && mc ls hostkitcheck/{n['bucket']} >/dev/null; "
                            "r=$?; mc alias remove hostkitcheck >/dev/null 2>&1; exit $r"),
    },
}


def needs():
    for s in order():
        path = os.path.join(STACKS, s, "needs.json")
        if os.path.exists(path):
            yield s, json.load(open(path))


def provision_one(app, engine, n, check):
    """Returns a list of problems (empty = fine)."""
    e, svc, problems = ENGINE[engine], n["service"], []
    for key in ("database", "user", "bucket"):
        if key in n and not NAME.match(n[key]):
            return [f"{key} {n[key]!r}: letters, digits, - and _ only"]
    if engine in ("mssql", "mongo", "postgres"):
        if engine == "mssql":
            r = in_engine(svc, f"{e['sql']} \"{e['exists'](n)}\"")
        elif engine == "mongo":
            r = in_engine(svc, "mongosh --quiet -u \"$MONGODB_INITDB_ROOT_USERNAME\" -p \"$MONGODB_INITDB_ROOT_PASSWORD\" "
                               f"--authenticationDatabase admin --eval \"{e['exists'](n)}\"")
        else:
            r = in_engine(svc, f"psql -U \"$POSTGRES_USER\" -d postgres -tAc \"{e['exists'](n)}\"")
        if r.returncode != 0:
            return [f"could not query {svc}: {r.stderr.strip()[:200]}"]
        if r.stdout.strip().splitlines()[-1:] != ["yes"]:
            if check:
                return [f"{n['database']} / {n['user']} missing on {svc}"]
            problems += create(app, engine, n)
    elif engine == "minio":
        r = in_engine(svc, 'mc alias set hostkitroot http://localhost:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" '
                           f'>/dev/null && mc stat hostkitroot/{n["bucket"]} >/dev/null 2>&1 && echo yes || echo no; '
                           'mc alias remove hostkitroot >/dev/null 2>&1')
        if r.stdout.strip() != "yes":
            if check:
                return [f"bucket {n['bucket']} missing on {svc}"]
            problems += create(app, engine, n)
    # The credentials each env file holds must log in.
    for spec in n.get("env", []):
        path = os.path.join(n["app_dir"], spec["file"])
        c = creds_from(engine, spec, env_file(path))
        var = spec.get("url") or spec.get("connection_string") or spec.get("password") or spec.get("access_key")
        if c is None:
            problems.append(f"{spec['file']}: {var} not set")
            continue
        user, pw, db = c
        if engine in ("mssql", "postgres") and (user != n["user"] or db != n["database"]):
            problems.append(f"{spec['file']}: {var} names {user}@{db}, app.yml says {n['user']}@{n['database']}")
            continue
        stdin = f"{user}\n{pw}\n" if engine == "minio" else f"{pw}\n"
        r = in_engine(svc, e["login"](n), stdin=stdin)
        if r.returncode != 0:
            problems.append(f"{spec['file']}: {var} does not log in to {svc}")
    return problems


def postgres_create_sql(n, pw):
    """The role (with its password) and database an app needs, when missing.
    A password from an existing env file may hold quotes: doubled, as SQL wants."""
    pw = pw.replace("'", "''")
    return (f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{n['user']}') THEN "
            f"CREATE ROLE \"{n['user']}\" LOGIN PASSWORD '{pw}'; END IF; END $$;\n"
            f"SELECT 'CREATE DATABASE \"{n['database']}\" OWNER \"{n['user']}\"' "
            f"WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = '{n['database']}')\\gexec\n"
            f"REVOKE CONNECT ON DATABASE \"{n['database']}\" FROM PUBLIC;\n"
            f"GRANT CONNECT ON DATABASE \"{n['database']}\" TO \"{n['user']}\";\n")


def create(app, engine, n):
    """Creates the missing pieces; the password comes from the app's env file when
    it already has one, otherwise it is generated and written there."""
    spec = (n.get("env") or [{}])[0]
    path = os.path.join(n["app_dir"], spec.get("file", ".env"))
    have = creds_from(engine, spec, env_file(path)) if spec else None
    if engine == "minio":
        access, secret_key = (have[0], have[1]) if have else ("hostkit-" + app + "-" + password()[:8].lower(), password())
        policy = json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": ["s3:*"],
                             "Resource": [f"arn:aws:s3:::{n['bucket']}", f"arn:aws:s3:::{n['bucket']}/*"]}]})
        r = in_engine(n["service"], "IFS= read -r A; IFS= read -r B; IFS= read -r P; "
                      'mc alias set hostkitroot http://localhost:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null && '
                      f"mc mb --ignore-existing hostkitroot/{n['bucket']} >/dev/null && "
                      f"printf %s \"$P\" > /tmp/hostkit-policy.json && "
                      f"mc admin policy create hostkitroot {app}-rw /tmp/hostkit-policy.json >/dev/null && "
                      'mc admin user add hostkitroot "$A" "$B" >/dev/null && '
                      f"mc admin policy attach hostkitroot {app}-rw --user \"$A\" >/dev/null; "
                      "r=$?; rm -f /tmp/hostkit-policy.json; mc alias remove hostkitroot >/dev/null 2>&1; exit $r",
                      stdin=f"{access}\n{secret_key}\n{policy}\n")
        if r.returncode != 0:
            return [f"creating bucket {n['bucket']} failed: {r.stderr.strip()[:200]}"]
        if not have:
            for spec in n.get("env", []):
                p = os.path.join(n["app_dir"], spec["file"])
                append_env(p, spec["access_key"], access)
                append_env(p, spec["secret_key"], secret_key)
        log(f"{app}: created bucket {n['bucket']} and its user")
        return []
    pw = have[1] if have and have[1] else password()
    e = ENGINE[engine]
    if engine == "mssql":
        sql = e["create"](n).replace("$PW", pw.replace("'", "''"))
        r = in_engine(n["service"], f"IFS= read -r Q; {e['sql']} \"$Q\"", stdin=sql + "\n")
    elif engine == "mongo":
        r = in_engine(n["service"], "IFS= read -r PW; export PW; mongosh --quiet -u \"$MONGODB_INITDB_ROOT_USERNAME\" "
                      "-p \"$MONGODB_INITDB_ROOT_PASSWORD\" --authenticationDatabase admin "
                      f"--eval \"{e['create'](n)}\" >/dev/null", stdin=pw + "\n")
    else:
        r = in_engine(n["service"], 'psql -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres -f - >/dev/null',
                      stdin=postgres_create_sql(n, pw))
    if r.returncode != 0:
        return [f"creating {n['database']} / {n['user']} failed: {r.stderr.strip()[:200]}"]
    if not have:
        for spec in n.get("env", []):
            var = spec.get("url") or spec.get("connection_string")
            if var:
                append_env(os.path.join(n["app_dir"], spec["file"]), var, e["env"](n, pw))
    log(f"{app}: created {n['database']} / {n['user']} on {n['service']}")
    return []


def cmd_provision(a):
    bad = 0
    for app, ns in needs():
        if a.apps and app not in a.apps:
            continue
        for engine, n in ns.items():
            for p in provision_one(app, engine, n, a.check):
                print(f"{app} {engine}: {p}")
                bad += 1
    if bad:
        sys.exit(1)
    log("every need is met and every credential logs in")


# -- install ----------------------------------------------------------------------

def same(a, b):
    return os.path.exists(b) and sha(a) == sha(b)


def cmd_install(a):
    """Copies a bundle (laid out as under ROOT, plus etc/) into place. nginx's
    folder goes through cmd_nginx, so it is validated before nginx sees it."""
    src = os.path.abspath(a.bundle)
    # An app set to down, or gone from the bundle, loses its data: only with
    # its name in --confirm-remove, and checked before anything is installed.
    plan = lifecycle_plan(src)
    blocked = unconfirmed(plan, a.confirm_remove)
    for act, s in plan:
        print(f"{'would ' if a.dry_run else ''}{act}: {s}" + (" (needs -e hostkit_confirm_remove=" + s + ")"
                                                              if (act, s) in blocked else ""))
    if blocked and not a.dry_run:
        sys.exit("hostkit: nothing installed: " + ", ".join(f"{act} {s}" for act, s in blocked)
                 + " would delete data; deploy again with -e hostkit_confirm_remove=<app>[,<app>]")
    certs = certs_plan(src)
    if certs:
        missing = missing_certs(certs)
        if missing:
            sys.exit("hostkit: nothing installed: certificate files missing (edge.certs): " + ", ".join(missing))
    staged = os.path.join(src, "config", "edge", "nginx")
    live = os.path.join(ROOT, "config", "edge", "nginx")
    nginx_changed, new_certs = False, []
    if os.path.isdir(staged):
        before = {os.path.relpath(os.path.join(d, f), live): sha(os.path.join(d, f))
                  for d, _, fs in os.walk(live) for f in fs} if os.path.isdir(live) else {}
        after = {os.path.relpath(os.path.join(d, f), staged): sha(os.path.join(d, f))
                 for d, _, fs in os.walk(staged) for f in fs}
        nginx_changed = before != after
        new_certs = certs_changed(certs) if certs else []
    old_compose = os.path.join(STACKS, "edge", "compose.yml")
    new_compose = os.path.join(src, "stacks", "edge", "compose.yml")
    old_mode = edge_mode(open(old_compose).read()) if os.path.exists(old_compose) else None
    new_mode = edge_mode(open(new_compose).read()) if os.path.exists(new_compose) else None
    switching = bool(old_mode and new_mode and old_mode != new_mode)
    # An edge rendered before hostkit 0.3.0 mounts its config at /etc/nginx/kit;
    # the new config includes /etc/nginx/hostkit/...: it cannot be reloaded.
    old_layout = (os.path.exists(old_compose) and "/etc/nginx/kit:" in open(old_compose).read()
                  and os.path.exists(new_compose) and "/etc/nginx/hostkit:" in open(new_compose).read())
    recreate = (f"edge.tls {old_mode} -> {new_mode}" if switching
                else "the edge's layout changes (hostkit 0.3.0)" if old_layout else None)
    # The new nginx config and certificates are tested before anything at
    # all is installed (with the new bundle's nginx image).
    staged_certs = None
    if (nginx_changed or new_certs) and not a.dry_run:
        staged_certs = nginx_test(staged, certs, nginx_image(os.path.dirname(new_compose)))
    if recreate and not a.dry_run:
        snapshot_edge()
    try:
        changed = []
        for d, _, fs in os.walk(src):
            rel = os.path.relpath(d, src)
            if rel == os.path.join("config", "edge", "nginx") or rel.startswith(os.path.join("config", "edge", "nginx") + os.sep):
                continue
            if rel == ".hostkit" or rel.startswith(".hostkit" + os.sep):
                continue
            for f in fs:
                s_path = os.path.join(d, f)
                r = os.path.normpath(os.path.join(rel, f))
                dst = os.path.join("/", r) if r.startswith("etc" + os.sep) else os.path.join(ROOT, r)
                if same(s_path, dst):
                    continue
                changed.append(dst)
                if a.dry_run:
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                tmp = dst + ".hostkit-new"
                shutil.copy2(s_path, tmp)
                os.chmod(tmp, os.stat(s_path).st_mode & 0o777)
                os.replace(tmp, dst)
        for c in changed:
            print(f"{'would change' if a.dry_run else 'changed'}: {c}")
        # A stack rendered before hostkit 0.3.0 named its overlay kit.yml; the new
        # .env names hostkit.yml, so the old file goes once both are in place.
        for s in sorted(os.listdir(STACKS)) if os.path.isdir(STACKS) else []:
            legacy = os.path.join(STACKS, s, "kit.yml")
            if os.path.exists(legacy) and os.path.exists(os.path.join(STACKS, s, "hostkit.yml")):
                print(f"{'would remove' if a.dry_run else 'removed'}: {legacy} (renamed hostkit.yml)")
                if not a.dry_run:
                    os.remove(legacy)
        if nginx_changed or new_certs:
            if a.dry_run:
                for f in sorted(set(before) | set(after)):
                    if before.get(f) != after.get(f):
                        print(f"would change: {live}/{f}")
                for f in new_certs:
                    print(f"would change: {CERTS_LIVE}/{f}")
            else:
                nginx_apply(staged, certs, staged_certs, reload=not recreate)
                print(f"changed: {live}/")
                for f in new_certs:
                    print(f"changed: {CERTS_LIVE}/{f}")
    except BaseException as e:
        # The new edge files may be in place: the previous edge comes back.
        if recreate and not a.dry_run:
            cause = e.code if isinstance(e, SystemExit) else repr(e)
            edge_rollback(recreate, f"the install stopped: {cause}")
        raise
    if recreate:
        if a.dry_run:
            print(f"would recreate the edge: {recreate}")
        else:
            recreate_edge(recreate)
            print(f"changed: {recreate} (edge recreated)")


# -- folders --------------------------------------------------------------------

def declared_folders():
    for s in order():
        path = os.path.join(STACKS, s, "folders.json")
        if os.path.exists(path):
            for name, f in json.load(open(path)).items():
                yield s, name, f


def folder_problems(f):
    p = f["path"]
    if not os.path.isdir(p):
        return [f"{p}: missing"]
    st, out = os.stat(p), []
    if f.get("owner"):
        uid, _, gid = f["owner"].partition(":")
        if st.st_uid != int(uid) or (gid and st.st_gid != int(gid)):
            out.append(f"{p}: owner {st.st_uid}:{st.st_gid}, the app needs {f['owner']}")
    if f.get("mode") and (st.st_mode & 0o7777) != int(f["mode"], 8):
        out.append(f"{p}: mode {oct(st.st_mode & 0o7777)[2:]}, the app needs {f['mode']}")
    return out


def cmd_folders(a):
    bad = 0
    for s, name, f in declared_folders():
        problems = folder_problems(f)
        if a.check:
            for p in problems:
                print(f"{s}: {p}")
            bad += len(problems)
            continue
        if not problems:
            continue
        p = f["path"]
        os.makedirs(p, exist_ok=True)
        uid, gid = -1, -1
        if f.get("owner"):
            u, _, g = f["owner"].partition(":")
            uid, gid = int(u), int(g) if g else -1
        targets = [p]
        if f.get("recursive"):
            for d, ds, fs in os.walk(p):
                targets += [os.path.join(d, x) for x in ds + fs]
        for t in targets:
            if uid != -1:
                os.lchown(t, uid, gid)
        if f.get("mode"):
            os.chmod(p, int(f["mode"], 8))
        log(f"{s}: {p} owner {f.get('owner') or '-'} mode {f.get('mode') or '-'}")
    if bad:
        sys.exit(1)


# -- drift ----------------------------------------------------------------------

def tracked_files():
    roots = [STACKS, os.path.join(ROOT, "config", "edge"), os.path.join(ROOT, "config", "services")]
    for r in roots:
        for d, _, fs in os.walk(r):
            for f in fs:
                if f in ("MANIFEST", "MANIFEST.commit", *WIPED_MARKERS):
                    continue
                yield os.path.join(d, f)
    if os.path.exists("/etc/logrotate.d/hostkit-nginx"):
        yield "/etc/logrotate.d/hostkit-nginx"


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def cmd_manifest(a):
    with open(os.path.join(STACKS, "MANIFEST"), "w") as f:
        for p in sorted(tracked_files()):
            f.write(f"{sha(p)}  {p}\n")
    open(os.path.join(STACKS, "MANIFEST.commit"), "w").write(a.commit + "\n")
    log(f"manifest written ({a.commit})")


def cmd_drift(_):
    out = []
    # 1. Files changed by hand since the last deploy.
    man = {}
    path = os.path.join(STACKS, "MANIFEST")
    if os.path.exists(path):
        for line in open(path):
            h, p = line.rstrip("\n").split("  ", 1)
            man[p] = h
        now = set(tracked_files())
        for p in sorted(set(man) | now):
            if p not in now:
                out.append(f"file removed since deploy: {p}")
            elif p not in man:
                out.append(f"file added since deploy: {p}")
            elif sha(p) != man[p]:
                out.append(f"file changed since deploy: {p}")
    else:
        out.append("no MANIFEST: deploy with the playbook first")
    # 2. Containers that no longer match their stack's files. Compose's dry run
    # says what `up` would do (its config hash cannot: it ignores env files).
    for s in order():
        if state(s) == "paused":
            out += [f"{s}: paused, but {c['Name'].lstrip('/')} runs" for c in running_containers(s)]
            continue
        if state(s) == "down":
            out += [f"{s}: down, but container {c['Name'].lstrip('/')} exists" for c in containers(project(s))]
            continue
        r = compose(s, "--dry-run", "up", "-d", "--pull", "never", check=False)
        states = dry_run_states(r.stdout + r.stderr)
        for name, verb in states.items():
            if verb != "Running":
                out.append(f"{s}: container {name} would {verb.lower()}: what runs differs from its files")
        if r.returncode != 0:
            out.append(f"{s}: compose dry run failed: {r.stderr.strip()[:160]}")
        elif not states and containers(project(s)):
            out.append(f"{s}: compose's dry run gave no container line: its output format changed? "
                       f"(dry_run_states in hostkit.py)")
    # 3. Env files: names vs the examples, unused files, our hostnames.
    hosts = set(open(os.path.join(STACKS, "hosts.txt")).read().split()) if os.path.exists(
        os.path.join(STACKS, "hosts.txt")) else set()
    zones = {".".join(h.split(".")[-2:]) for h in hosts}
    used = set()
    for s in order():
        listed = os.path.join(STACKS, s, "env-files.txt")
        if os.path.exists(listed):
            used.update(line.strip() for line in open(listed) if line.strip())
        ex_dir = os.path.join(STACKS, s, "examples")
        if os.path.isdir(ex_dir):
            for ex in os.listdir(ex_dir):
                # APP_DIR: the app's folder, or the engines' (services.env_dir).
                real = os.path.join(stack_var(s, "APP_DIR") or os.path.join(ROOT, "apps", s),
                                    ex.removesuffix(".example"))
                want = set(env_file(os.path.join(ex_dir, ex)))
                have = set(env_file(real))
                for k in sorted(want - have):
                    out.append(f"{real}: {k} is in the example but not set")
                for k in sorted(have - want):
                    out.append(f"{real}: {k} is set but not in the example")
    for p in used:
        for k, v in env_file(p).items():
            for h in re.findall(r"https?://(?:[^/@\s]*@)?([A-Za-z0-9.-]+)", v):
                h = h.lower()
                if ".".join(h.split(".")[-2:]) in zones and h not in hosts:
                    out.append(f"{p}: {k} points at {h}, which this server does not serve")
    apps_root = os.path.join(ROOT, "apps")
    for d in sorted(os.listdir(apps_root)) if os.path.isdir(apps_root) else []:
        for f in sorted(os.listdir(os.path.join(apps_root, d))):
            p = os.path.join(apps_root, d, f)
            if f.startswith(".env") and os.path.isfile(p) and p not in used:
                out.append(f"{p}: no stack uses this env file (stale secrets?)")
    # 4. Stacks and containers the deploy no longer lists.
    deployed = order()
    for s in stray_stacks(deployed):
        out.append(f"{s}: app removed from the repository but still here: the next deploy with "
                   f"-e hostkit_confirm_remove={s} destroys it")
    projects = {project(s) for s in deployed}
    for line in run(["docker", "ps", "--format", '{{.Names}}\t{{.Label "com.docker.compose.project"}}']).stdout.splitlines():
        name, _, proj = line.partition("\t")
        if proj not in projects:
            out.append(f"container {name}: not from any deployed stack (project {proj or 'none'})")
    # 5. Folders the apps write to: owner and mode as declared.
    for s, name, f in declared_folders():
        out += [f"{s}: {p}" for p in folder_problems(f)]
    # 6. Credentials.
    for app, ns in needs():
        for engine, n in ns.items():
            for p in provision_one(app, engine, n, check=True):
                out.append(f"{app} {engine}: {p}")
    ignore_file = os.path.join(STACKS, "drift-ignore.txt")
    ignore = [p.strip() for p in open(ignore_file) if p.strip() and not p.startswith("#")] \
        if os.path.exists(ignore_file) else []
    out = drift_not_ignored(out, ignore)
    commit = open(os.path.join(STACKS, "MANIFEST.commit")).read().strip() if os.path.exists(
        os.path.join(STACKS, "MANIFEST.commit")) else "unknown"
    print(f"deployed from {commit}")
    for line in out:
        print(line)
    if out:
        print(f"{len(out)} difference(s)")
        sys.exit(1)
    print("no drift")


def drift_not_ignored(lines, patterns):
    """The drift lines no `drift.ignore` pattern covers. A pattern is matched
    against what comes before a line's first ':' — a path, or `container
    <name>` for a container that no stack started (e.g. a proxy run on its own)."""
    return [line for line in lines if not any(fnmatch.fnmatch(line.split(":")[0], g) for g in patterns)]


def main():
    ap = argparse.ArgumentParser(prog="hostkit", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(f=cmd_status)
    sub.add_parser("networks").set_defaults(f=cmd_networks)
    sub.add_parser("volumes").set_defaults(f=cmd_volumes)
    up = sub.add_parser("up")
    up.add_argument("stacks", nargs="*")
    up.add_argument("--pull", choices=["missing", "always", "never"], default="missing")
    up.add_argument("--timeout", type=int, default=240)
    up.set_defaults(f=cmd_up)
    bt = sub.add_parser("boot")
    bt.add_argument("--timeout", type=int, default=240, help="seconds each stack has to be healthy")
    bt.add_argument("--deadline", type=int, default=1200, help="seconds for every stack together")
    bt.set_defaults(f=cmd_boot)
    ng = sub.add_parser("nginx")
    ng.add_argument("staged")
    ng.set_defaults(f=cmd_nginx)
    sub.add_parser("caddy-reload").set_defaults(f=cmd_caddy_reload)
    pu = sub.add_parser("pull")
    pu.add_argument("stacks", nargs="*")
    pu.add_argument("--always", action="store_true", help="also fetch newer images for floating tags")
    pu.set_defaults(f=cmd_pull)
    lc = sub.add_parser("lifecycle")
    lc.add_argument("--confirm-remove", default="", help="apps (comma-separated) whose data may be deleted")
    lc.add_argument("--plan", action="store_true", help="only list what it would do")
    lc.set_defaults(f=cmd_lifecycle)
    pr = sub.add_parser("provision")
    pr.add_argument("apps", nargs="*")
    pr.add_argument("--check", action="store_true")
    pr.set_defaults(f=cmd_provision)
    fo = sub.add_parser("folders")
    fo.add_argument("--check", action="store_true")
    fo.set_defaults(f=cmd_folders)
    sub.add_parser("drift").set_defaults(f=cmd_drift)
    ins = sub.add_parser("install")
    ins.add_argument("bundle")
    ins.add_argument("--dry-run", action="store_true", help="only list what would change")
    ins.add_argument("--confirm-remove", default="", help="apps (comma-separated) whose data may be deleted")
    ins.set_defaults(f=cmd_install)
    im = sub.add_parser("images")
    im.add_argument("--prune", action="store_true")
    im.add_argument("--dry-run", action="store_true", help="with --prune: only list what it would delete")
    im.set_defaults(f=cmd_images)
    rb = sub.add_parser("rollback")
    rb.add_argument("stack")
    rb.add_argument("service")
    rb.add_argument("--timeout", type=int, default=240)
    rb.set_defaults(f=cmd_rollback)
    mf = sub.add_parser("manifest")
    mf.add_argument("commit")
    mf.set_defaults(f=cmd_manifest)
    a = ap.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
