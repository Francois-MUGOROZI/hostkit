"""The `hostkit` command: runs the playbooks and scripts shipped in this
package against a server folder kept anywhere, with hostkit's own Ansible and
Python, after checking the folder's version pin.

  hostkit <operation> <server-folder> [extra arguments, passed through]
"""
import glob
import json
import os
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import yaml

from hostkit import HOME, __version__

SOURCE = os.environ.get("HOSTKIT_SOURCE", "git+ssh://git@github.com/Francois-MUGOROZI/hostkit")

# Operation -> how it runs. Playbooks take the server folder as inventory;
# scripts get their arguments unchanged, with the folder as `-i` where they
# take one.
PLAYBOOKS = {"render": "render.yml", "deploy": "deploy.yml", "host": "host.yml", "bootstrap": "bootstrap.yml"}
FOLDER_SCRIPTS = {"rebuild": "ops/rebuild.sh", "operator-check": "ops/operator-check.sh",
                  "backup-retag": "ops/backup-retag.sh"}
SCRIPTS = {
    "test-server": "ops/test-server.sh",
    "restore-server": "ops/restore-server.sh",
    "check-server": "ops/check-server.sh",
    "check-backup-access": "ops/check-backup-access.sh",
    "egress-lockdown": "ops/egress-lockdown.sh",
    "fetch-logs": "ops/fetch-logs.sh",
}
# Operations that change a server: a version mismatch or a dev build stops
# them. render and validate only warn.
GUARDED = {"deploy", "host", "bootstrap", "rebuild", "backup-retag"}
# Operations that read the operator's secrets file.
SECRETS_USERS = {"rebuild", "operator-check", "check-backup-access", "fetch-logs"}

USAGE = f"""usage: hostkit <operation> [arguments]

Server folder operations (extra arguments go to ansible-playbook or the script):
  render <folder> [args]       write <folder>/rendered/ from the settings and apps
  deploy <folder> [args]       ship the rendered state and start the stacks (--check --diff, -e hostkit_stacks=…)
  host <folder> [args]         host setup roles (--tags backup, --check --diff)
  bootstrap <folder> [args]    take over a machine once (-e ansible_host=<ip> …)
  validate <folder>… [checks]  render, nginx, keepalive, compose, edge (edge --update records answers)
  rebuild <folder> [args]      machine to working server (--create digitalocean | --address <ip>, --fresh | --from-backup <host>)
  operator-check <folder>      is this machine ready to operate the server
  backup-retag <folder> [--dry-run] [--back]   backup tags kit-* -> hostkit-* (once, after 0.3.0)

Other operations (arguments as the script takes them, see --help of each):
  {" ".join(sorted(SCRIPTS))}

  --version                    this hostkit's version
  path                         where hostkit is installed
  ansible-version              the Ansible hostkit runs, and its collections path

Env: HOSTKIT_ALLOW_VERSION_MISMATCH=1, HOSTKIT_ALLOW_DEV=1 (overrides, with a warning),
     HOSTKIT_SECRETS (default ~/.config/hostkit/secrets.env)."""


class Stop(Exception):
    """A refusal: printed and exit status 2."""


def warn(msg):
    print(f"hostkit: warning: {msg}", file=sys.stderr)


# ---------------------------------------------------------------- the build

def install_record():
    """The installer's record of where this hostkit came from (PEP 610
    direct_url.json), or None for an install from an index."""
    try:
        text = metadata.distribution("hostkit").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return {"dir_info": {}, "url": Path(HOME).parents[1].as_uri()}  # running from a source tree
    return json.loads(text) if text else None


def dev_source(record):
    """The source folder of a dev build, else None. Only a local folder counts
    (editable or not); a wheel file or a git tag is a release build."""
    if not record or "dir_info" not in record:
        return None
    url = record.get("url", "")
    return url[len("file://"):] if url.startswith("file://") else url


def build_version():
    """0.1.0, or 0.1.0+dev.<sha>[.dirty] for a build from a source folder."""
    src = dev_source(install_record())
    if src is None:
        return __version__
    def git(*args):
        r = subprocess.run(["git", "-C", src, *args], capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else ""
    sha = git("rev-parse", "--short", "HEAD") or "unknown"
    dirty = ".dirty" if git("status", "--porcelain") else ""
    return f"{__version__}+dev.{sha}{dirty}"


# ------------------------------------------------------------ the folder pin

class _Loader(yaml.SafeLoader):
    """Reads settings files whatever tags they carry (e.g. !vault)."""


_Loader.add_multi_constructor("", lambda loader, suffix, node: None)


def _pins(data, found):
    if isinstance(data, dict):
        for k, v in data.items():
            if k == "hostkit_version" and not isinstance(v, (dict, list)):
                found.add(str(v))
            else:
                _pins(v, found)
    elif isinstance(data, list):
        for v in data:
            _pins(v, found)


def folder_pin(folder):
    """The hostkit_version a server folder's settings name (host_vars,
    group_vars, hosts.yml), or None. Several different values are refused."""
    folder = Path(folder)
    files = [folder / n for n in ("hosts.yml", "hosts.yaml")]
    for d in ("host_vars", "group_vars"):
        files += [Path(p) for p in glob.glob(str(folder / d / "*"))]
        files += [Path(p) for p in glob.glob(str(folder / d / "*" / "*"))]
    found = set()
    for f in files:
        if f.is_file() and f.suffix in (".yml", ".yaml", ""):
            try:
                _pins(yaml.load(f.read_text(), Loader=_Loader), found)
            except (yaml.YAMLError, UnicodeDecodeError):
                continue
    if len(found) > 1:
        raise Stop(f"{folder} names several hostkit_version values: {', '.join(sorted(found))}")
    return found.pop() if found else None


def check_folder(op, folder, argv):
    """Stops a guarded operation on a version mismatch; warns otherwise."""
    if not Path(folder).is_dir():
        raise Stop(f"{folder}: no such server folder")
    pin = folder_pin(folder)
    if pin is None or pin == __version__:
        return
    msg = (f"{folder} pins hostkit {pin}, this is hostkit {__version__}. Run the pinned version:\n"
           f"  uvx --from {SOURCE}@v{pin} hostkit {' '.join(argv)}")
    if op not in GUARDED:
        warn(msg)
    elif os.environ.get("HOSTKIT_ALLOW_VERSION_MISMATCH") == "1":
        warn(msg + "\n(going ahead: HOSTKIT_ALLOW_VERSION_MISMATCH=1)")
    else:
        raise Stop(msg)


def check_dev(op, version):
    if op not in GUARDED or "+dev." not in version:
        return
    if os.environ.get("HOSTKIT_ALLOW_DEV") == "1":
        warn(f"hostkit {version} is a dev build (going ahead: HOSTKIT_ALLOW_DEV=1)")
    else:
        raise Stop(f"hostkit {version} is a dev build (installed from a source folder): {op} runs only a "
                   f"release build. Install a tag, or set HOSTKIT_ALLOW_DEV=1 to go ahead.")


# ---------------------------------------------------------------- secrets

def secrets_file():
    return Path(os.environ.get("HOSTKIT_SECRETS") or Path.home() / ".config/hostkit/secrets.env")


def tracked_by_git(path):
    """True when git tracks this file (a secret must never be committed)."""
    path = Path(path)
    if not path.exists():
        return False
    r = subprocess.run(["git", "-C", str(path.resolve().parent), "ls-files", "--error-unmatch", path.resolve().name],
                       capture_output=True)
    return r.returncode == 0


def check_secrets():
    f = secrets_file()
    if tracked_by_git(f):
        raise Stop(f"{f} is tracked by git: secrets must stay out of any repository (git rm --cached it)")


# ------------------------------------------------------------- running

def child_env(version):
    """Every child runs hostkit's own Ansible, Python and collections."""
    env = dict(os.environ)
    bin_dir = os.path.dirname(sys.executable)
    env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
    env["ANSIBLE_CONFIG"] = str(HOME / "ansible" / "ansible.cfg")
    env["ANSIBLE_COLLECTIONS_PATH"] = collections_path()
    env["HOSTKIT_HOME"] = str(HOME)
    env["HOSTKIT_BUILD"] = version
    env["HOSTKIT_SECRETS"] = str(secrets_file())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def collections_path():
    """The folder holding ansible_collections inside hostkit's environment."""
    try:
        import ansible_collections
        return str(Path(list(ansible_collections.__path__)[0]).parent)
    except ImportError:
        return ""


def command(op, args):
    """The child command line for an operation."""
    if op in PLAYBOOKS:
        folder, rest = args[0], args[1:]
        return ["ansible-playbook", "-i", folder, str(HOME / "ansible" / PLAYBOOKS[op]), *rest]
    if op in FOLDER_SCRIPTS:
        folder, rest = args[0], args[1:]
        return ["bash", str(HOME / FOLDER_SCRIPTS[op]), "-i", folder, *rest]
    if op == "validate":
        return ["bash", str(HOME / "ci" / "validate.sh"), *args]
    return ["bash", str(HOME / SCRIPTS[op]), *args]


VALIDATE_CHECKS = {"render", "nginx", "compose", "edge", "keepalive"}


def validate_folders(args):
    """validate's server folders: every argument that is not a check or an option."""
    return [a for a in args if not a.startswith("-") and a not in VALIDATE_CHECKS]


def ansible_version():
    import ansible
    from ansible import release
    try:
        community = metadata.version("ansible")
    except metadata.PackageNotFoundError:
        community = "not installed"
    print(f"ansible-core {release.__version__} ({Path(ansible.__file__).parent})")
    print(f"ansible {community}")
    print(f"python {sys.version.split()[0]} ({sys.executable})")
    print(f"collections path {collections_path()}")


def run(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if argv else 2
    op, args = argv[0], argv[1:]
    if op == "--version":
        print(build_version())
        return 0
    if op == "path":
        print(HOME)
        return 0
    if op == "ansible-version":
        ansible_version()
        return 0
    if op not in PLAYBOOKS and op not in FOLDER_SCRIPTS and op not in SCRIPTS and op != "validate":
        raise Stop(f"unknown operation {op!r} (hostkit --help)")

    version = build_version()
    if op in PLAYBOOKS or op in FOLDER_SCRIPTS:
        if not args or args[0].startswith("-"):
            raise Stop(f"usage: hostkit {op} <server-folder> [arguments]")
        check_folder(op, args[0], argv)
    elif op == "validate":
        folders = validate_folders(args)
        if not folders:
            raise Stop("usage: hostkit validate <server-folder>… [render|nginx|keepalive|compose|edge] [--update]")
        for f in folders:
            check_folder(op, f, argv)
    check_dev(op, version)
    if op in SECRETS_USERS:
        check_secrets()
    # The child replaces this process: Ctrl-C and other signals reach it
    # directly (a terraform apply finishes its own cleanup), and its exit
    # status is the command's.
    argv = command(op, args)
    sys.stdout.flush()
    sys.stderr.flush()
    os.execvpe(argv[0], argv, child_env(version))


def main():
    try:
        sys.exit(run(sys.argv[1:]))
    except Stop as e:
        print(f"hostkit: {e}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
