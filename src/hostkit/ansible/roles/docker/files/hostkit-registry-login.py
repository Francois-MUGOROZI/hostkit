#!/usr/bin/env python3
"""Logs Docker in to image registries from <dir>/registry-<host>.env (USER=,
TOKEN=), the server's own copy of each registry's read-only token. Managed by
Ansible (roles/docker); the files live in infra/, so the backup restores them.

  hostkit-registry-login [--dir <dir>] [--adopt] [<host>...]
      log in where needed; with no host, every registry-*.env in <dir>
  --adopt   a host with no file yet whose login Docker already holds (an
            existing server): write the file from that login

One line per host: unchanged | logged in | adopted | missing | login FAILED.
Never prints a credential.
"""
import argparse
import base64
import glob
import json
import os
import subprocess
import sys

CONFIG = os.path.expanduser("~/.docker/config.json")


def read_env(path):
    out = {}
    for line in open(path):
        k, _, v = line.strip().partition("=")
        if k and not k.startswith("#"):
            out[k] = v.strip().strip("'\"")
    return out


def current_auth(host):
    try:
        return json.load(open(CONFIG)).get("auths", {}).get(host, {}).get("auth")
    except (OSError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("hosts", nargs="*")
    ap.add_argument("--dir", default="/root/infra")
    ap.add_argument("--adopt", action="store_true")
    a = ap.parse_args()
    hosts = a.hosts or [os.path.basename(p)[len("registry-"):-len(".env")]
                        for p in sorted(glob.glob(os.path.join(a.dir, "registry-*.env")))]
    bad = False
    for host in hosts:
        path = os.path.join(a.dir, f"registry-{host}.env")
        if not os.path.exists(path):
            have = current_auth(host)
            if a.adopt and have:
                user, _, token = base64.b64decode(have).decode().partition(":")
                old = os.umask(0o077)
                try:
                    with open(path, "w") as f:
                        f.write(f"# Read-only registry token for {host} (hostkit-registry-login). Never in git.\n"
                                f"USER={user}\nTOKEN={token}\n")
                finally:
                    os.umask(old)
                print(f"{host}: adopted")
            else:
                print(f"{host}: missing ({path})")
                bad = True
            continue
        env = read_env(path)
        want = base64.b64encode(f"{env.get('USER', '')}:{env.get('TOKEN', '')}".encode()).decode()
        if current_auth(host) == want:
            print(f"{host}: unchanged")
            continue
        r = subprocess.run(["docker", "login", host, "-u", env.get("USER", ""), "--password-stdin"],
                           input=env.get("TOKEN", ""), capture_output=True, text=True)
        if r.returncode != 0:
            detail = r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "no detail"
            print(f"{host}: login FAILED ({detail})")
            bad = True
        else:
            print(f"{host}: logged in")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
