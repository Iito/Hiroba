#!/usr/bin/env python3
"""The container half of install.sh: create, remove, adopt and unadopt a hub, and put the host updater in place.

  install.sh --container [--name N] [--port P] [--dev] [--copy-from ROOT] [--src-url URL]
                         [--allow-channels releases,main,branch] [--channel C] [--branch-prefix dev/]
  install.sh --container [--name N] --remove [--yes] [--purge-data] | --adopt | --unadopt
  install.sh --container [--name N] --allow-channels LIST     (a hub that exists: rewrites that one key)
  install.sh --container [--name N] --key-units  (a hub that exists: the key socket units and hiroba-key, design 8.4)
  install.sh --updater-rollback
  every form takes --dry-run: it prints exactly what would be written and run, and changes nothing.

Everything the updater believes about a hub is written here, and only here, into
~/.config/hiroba-updater/<name>.json (folder 700, file 600). The checks are the updater's own: this file loads
updater.py from the folder next to it and uses its validate_config and isolation_problems, so the installer
and the updater can't disagree about a name or a path. Every external command is an argv list; nothing is
passed through a shell, and nothing read from a hub's data folder is ever used here.

Standard library only; run by install.sh as `python3 -I`.
"""
from __future__ import annotations

import argparse
import fcntl
import getpass
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

if sys.version_info < (3, 12):  # before anything that needs a newer Python, so an old one gets this and not a traceback
    sys.exit("install.sh --container needs Python 3.12 or newer; this is Python %d.%d. Install Python 3.12 or newer on this host (the distribution's python3 package, or python.org)." % sys.version_info[:2])
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("hiroba_updater_checks", HERE / "updater.py")
U = importlib.util.module_from_spec(spec)
spec.loader.exec_module(U)

HOME = Path.home()
HOME_REAL = Path(os.path.realpath(HOME))
CFGDIR = HOME_REAL / ".config" / "hiroba-updater"
SHARE = HOME_REAL / ".local" / "share" / "hiroba-updater"
_xdg = os.environ.get("XDG_CONFIG_HOME", "")
UNIT_DIR = (Path(_xdg) if _xdg.startswith("/") else HOME / ".config") / "systemd" / "user"
DEFAULT_URL = "https://github.com/Iito/hiroba.git"
SUB = "skills/hiroba/server"
SUB_DEPTH = len(SUB.split("/"))
HEALTH_RE = re.compile(r"http://127\.0\.0\.1:(\d{1,5})/login")
BACKUP_RE = re.compile(r"backup-\d{8}-\d{12}-([a-z0-9-]+)")
URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(?::\d+)?/[A-Za-z0-9._~/-]+|git@[A-Za-z0-9.-]+:[A-Za-z0-9._~/-]+|ssh://git@[A-Za-z0-9.-]+(?::\d+)?/[A-Za-z0-9._~/-]+")
ENV_KEYS = ("HIROBA_SRC", "HIROBA_DEPLOY", "HIROBA_DATA", "HIROBA_TRACK", "HIROBA_MIN_BASE", "HIROBA_COPY_FROM",
            "HIROBA_TEST_IMAGE", "HIROBA_HEALTH", "HIROBA_UPDATER_STATE", "GIT_SSH_COMMAND")


class Die(Exception):
    pass


def die(msg: str):
    raise Die(msg)


# ---------- the plan: every action is described once, and the same line is printed by --dry-run and by a real run ----------

class Steps:
    def __init__(self, dry: bool):
        self.dry = dry

    def do(self, desc: str, fn=None) -> None:
        print(("[dry-run] " if self.dry else "") + desc, flush=True)
        if not self.dry and fn is not None:
            fn()

    def say(self, line: str) -> None:  # only on a real run
        if not self.dry:
            print(line, flush=True)

    def mkdir(self, path: Path, mode: int = 0o755, fix_mode: bool = True) -> None:
        """Create the folder with `mode`; a folder that exists keeps its mode unless fix_mode."""
        def go():
            existed = path.is_dir()
            path.mkdir(mode=mode, parents=True, exist_ok=True)
            if fix_mode or not existed:
                os.chmod(path, mode)
        self.do(f"mkdir -m {mode:o} {path}", go)

    def write(self, path: Path, text: str, mode: int) -> None:
        body = "".join("    | " + l + "\n" for l in text.rstrip("\n").split("\n"))
        self.do(f"write {path} (mode {mode:o})\n{body.rstrip(chr(10))}", lambda: write_file(path, text.encode(), mode))

    def write_bytes(self, path: Path, data: bytes, mode: int, label: str) -> None:
        self.do(f"write {path} (mode {mode:o}): {label}", lambda: write_file(path, data, mode))

    def run(self, argv: list, check: bool = True, cwd: Path | None = None, env: dict | None = None, note: str = "") -> None:
        def go():
            r = subprocess.run([str(a) for a in argv], cwd=cwd, env=env, capture_output=True, text=True)
            if r.returncode and check:
                sys.stderr.write((r.stdout + r.stderr)[-2000:])
                die(f"{argv[0]} {argv[1] if len(argv) > 1 else ''} failed ({r.returncode})")
        self.do("run " + shlex.join(str(a) for a in argv) + (f"  (in {cwd})" if cwd else "") + (f"  {note}" if note else ""), go)

    def remove(self, path: Path) -> None:
        self.do(f"remove {path}", lambda: remove_path(path))


def write_file(path: Path, data: bytes, mode: int) -> None:
    """Atomically: a temporary file of the right mode beside it, then rename. Never follows a link at `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except BaseException:
        os.unlink(tmp)
        raise
    os.replace(tmp, path)


PROTECTED = None


def remove_path(path: Path) -> None:
    """Delete a file or folder this installer owns: never a link, never outside the home folder, never the home
    folder, the config/share/state roots, or anything that holds them."""
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or Path(os.path.realpath(path)) != path:
        die(f"refusing to remove {path}: it is, or passes through, a symlink")
    if path == HOME_REAL or HOME_REAL not in path.parents:
        die(f"refusing to remove {path}: not inside {HOME_REAL}")
    for p in (HOME_REAL / ".config", HOME_REAL / ".local", HOME_REAL / ".local" / "share", HOME_REAL / ".local" / "state",
              HOME_REAL / ".cache", CFGDIR, SHARE, UNIT_DIR, HOME_REAL / ".ssh"):
        if path == p or path in p.parents:
            die(f"refusing to remove {path}: it holds {p}")
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


# ---------- shared pieces ----------

def unit_name(name: str) -> str:
    return "hiroba-updater" if name == "default" else f"hiroba-{name}-updater"


def tree_version() -> str:
    try:
        v = json.loads((HERE.parent / "version.json").read_text())["version"]
    except (OSError, ValueError, KeyError):
        v = "0.0.0"
    return v if re.fullmatch(r"\d+\.\d+\.\d+", str(v)) else "0.0.0"


def vtuple(v: str) -> tuple:
    return tuple(int(x) for x in v.split("."))


def host_updater_steps(S: Steps) -> None:
    """Put this tree's updater.py in ~/.local/share/hiroba-updater, unless the installed one is as new or newer
    (a person who wants an older one uses --updater-rollback). The old copy is kept as updater.py.prev."""
    v = tree_version()
    installed = (SHARE / "updater.py").is_file()
    have = U.installed_version() if installed else None
    if installed and have >= vtuple(v):
        S.do(f"keep the host updater {'.'.join(map(str, have))} (this tree has {v})")
        return
    S.mkdir(SHARE, 0o755)
    code = (HERE / "updater.py").read_bytes()
    if (SHARE / "updater.py").is_file():
        S.do(f"copy {SHARE / 'updater.py'} to {SHARE / 'updater.py.prev'}",
             lambda: (shutil.copy2(SHARE / "updater.py", SHARE / "updater.py.prev"),
                      shutil.copy2(SHARE / "updater.version", SHARE / "updater.version.prev")
                      if (SHARE / "updater.version").is_file() else None))
    S.write_bytes(SHARE / "updater.py", code, 0o755, f"the host updater, version {v}")
    S.write(SHARE / "updater.version", v + "\n", 0o644)


def unit_texts(cfg: dict) -> dict:
    name = cfg["name"]
    unit = unit_name(name)
    rel = Path(cfg["data"]).relative_to(HOME_REAL)
    head = (f"# Generated by install.sh --container for the hub '{name}'. Edit nothing here: the settings are in\n"
            f"# ~/.config/hiroba-updater/{name}.json, which only install.sh writes.\n")
    path = (head + f"[Unit]\nDescription=Hiroba: watch for self-update requests ({name})\n\n[Path]\n"
            f"PathExists=%h/{rel}/.review/update/request.json\nUnit={unit}.service\n\n[Install]\nWantedBy=default.target\n")
    service = (head + f"[Unit]\nDescription=Hiroba: self-update (check, update, roll back) ({name})\n\n[Service]\nType=oneshot\n"
               f"ExecStart=/usr/bin/python3 %h/.local/share/hiroba-updater/updater.py --hub {name}\nTimeoutStartSec=45min\n")
    return {UNIT_DIR / f"{unit}.path": path, UNIT_DIR / f"{unit}.service": service}


# ---------- the key socket (design 8.4, owner decision 16.4 b): no key file anywhere ----------
# A user .socket in the hub's own config folder (<config_dir>/key/mk.sock; the container mounts that folder read-only at
# /config, so the hub reads socket:/config/key/mk.sock). For each connection its service writes the hub's master key from
# the user keyring (`keyctl pipe`), or from a TPM credential when hiroba-key tpm-seal made one, and nothing when there is
# no key (the hub stays locked). It lives in the config folder, not in /run/user, so the mount exists before the user
# manager does at boot and needs no change to compose.yml. Each hub has its own folder, key name and units: the dev hub
# never reaches the real hub's key.

KEY_SCRIPT = SHARE / "hiroba-key"
KEY_LINK = HOME_REAL / ".local" / "bin" / "hiroba-key"


def key_unit_base(name: str) -> str:
    return "hiroba-key" if name == "default" else f"hiroba-{name}-key"


def key_unit_texts(cfg: dict) -> dict:
    name = cfg["name"]
    base = key_unit_base(name)
    sock = Path(cfg["config_dir"]) / "key" / "mk.sock"
    cred = CFGDIR / f"{name}.mk.cred"
    desc = f"hiroba:mk:{name}"
    head = (f"# Generated by install.sh --container for the hub '{name}'. Edit nothing here: install.sh --container "
            f"--key-units writes it again.\n")
    socket_text = (head + f"[Unit]\nDescription=Hiroba: the master key of hub {name}, for its container\n\n[Socket]\n"
                   f"ListenStream={sock}\nSocketMode=0600\nDirectoryMode=0700\nAccept=yes\nMaxConnections=16\n\n"
                   "[Install]\nWantedBy=sockets.target\n")
    # sh: a TPM credential when there is one (its failure is said on the socket, never a fallback to the keyring);
    # else the keyring: no key, nothing written (locked). $$ is a literal $ for systemd.
    script = (f"c={cred}; if [ -e \"$$c\" ]; then systemd-creds --user decrypt --name=hiroba-mk-{name} \"$$c\" - "
              f"|| echo \"error: the TPM credential did not decrypt\"; exit 0; fi; "
              f"k=$$(keyctl search @u user {desc} 2>/dev/null) || exit 0; "
              f"keyctl pipe \"$$k\" || echo \"error: keyctl pipe failed for {desc}\"")
    service = (head + f"[Unit]\nDescription=Hiroba: hand hub {name}'s master key to one connection\n"
               "CollectMode=inactive-or-failed\n\n[Service]\n"
               f"ExecStart=/bin/sh -c '{script}'\n"
               "StandardInput=socket\nStandardOutput=socket\nStandardError=journal\n"
               "# One short-lived instance per connection: keep them out of the journal while the hub polls a locked key.\n"
               "LogLevelMax=notice\nTimeoutStartSec=20\n"
               "# Never KeyringMode=private: keyctl then can't read the user keyring (EACCES). User units inherit.\n")
    return {UNIT_DIR / f"{base}.socket": socket_text, UNIT_DIR / f"{base}@.service": service}


def key_steps(S: Steps, cfg: dict) -> None:
    """hiroba-key beside the host updater (unless an installed copy comes with a newer updater), ~/.local/bin/hiroba-key
    linking to it, and this hub's key socket and service, enabled."""
    have = U.installed_version() if (SHARE / "updater.py").is_file() else None
    if not KEY_SCRIPT.is_file() or have is None or have <= vtuple(tree_version()):
        S.mkdir(SHARE, 0o755)
        S.write_bytes(KEY_SCRIPT, (HERE / "hiroba_key.py").read_bytes(), 0o755, f"hiroba-key, version {tree_version()}")
    else:
        S.do(f"keep {KEY_SCRIPT} (it came with the newer host updater)")
    if KEY_LINK.is_symlink() and os.readlink(KEY_LINK) == str(KEY_SCRIPT):
        pass
    elif KEY_LINK.exists() or KEY_LINK.is_symlink():
        S.do(f"leave {KEY_LINK} alone (it isn't this installer's link): run {KEY_SCRIPT} by its full path")
    else:
        S.mkdir(KEY_LINK.parent, 0o755, fix_mode=False)
        S.do(f"link {KEY_LINK} -> {KEY_SCRIPT}", lambda: os.symlink(KEY_SCRIPT, KEY_LINK))
    S.mkdir(Path(cfg["config_dir"]) / "key", 0o700)
    for p, text in key_unit_texts(cfg).items():
        S.write(p, text, 0o644)
    base = key_unit_base(cfg["name"])
    S.run(["systemctl", "--user", "daemon-reload"])
    S.run(["systemctl", "--user", "enable", "--now", f"{base}.socket"])
    S.run(["systemctl", "--user", "restart", f"{base}.socket"], note="(the unit text may have changed)")


def key_units(a, S: Steps) -> None:
    name = a.name or "default"
    try:
        cfg = U.read_config(name, HOME_REAL)
    except U.ConfigError as e:
        die(str(e))
    key_steps(S, cfg)
    S.say(f"done: the key socket of hub {name} ({key_unit_base(name)}.socket); with \"encryption\": {{\"key\": "
          "\"socket:/config/key/mk.sock\"}} in its config.json, run hiroba-key unlock" + ("" if name == "default" else f" --hub {name}"))


def config_text(cfg: dict) -> str:
    keys = ("name", "dev", "port", "src", "deploy", "data", "config_dir", "project", "container", "image", "test_image",
            "allow_channels", "min_base", "copy_from", "supplies_updater", "git_ssh_command", "state", "allow_compose_changes",
            "branch_prefix")
    out = {k: cfg[k] for k in keys}
    # run_tests only when it isn't the default for this kind of hub: an older updater (after --updater-rollback)
    # refuses a key it doesn't know, and would stop on every hub config this installer wrote.
    if cfg.get("run_tests", not cfg["dev"]) != (not cfg["dev"]):
        out["run_tests"] = cfg["run_tests"]
    return json.dumps(out, indent=2) + "\n"


def env_text(cfg: dict) -> str:
    lines = ["# Generated by install.sh --container. The updater takes these from the host config",
             f"# (~/.config/hiroba-updater/{cfg['name']}.json); this file only makes `docker compose` by hand agree.",
             f"COMPOSE_PROJECT_NAME={cfg['project']}", f"HIROBA_NAME={cfg['container']}", f"HIROBA_IMAGE={cfg['image']}"]
    if cfg["dev"]:
        lines.append("HIROBA_DEV=1")
    lines += [f"HIROBA_DATA={cfg['data']}", f"HIROBA_CONFIG_DIR={cfg['config_dir']}",
              f"HIROBA_UID={os.getuid()}", f"HIROBA_GID={os.getgid()}"]
    return "\n".join(lines) + "\n"


def channel_text(channel: str) -> str:
    return json.dumps({"channel": channel, "switch_back": False})


def registry(exclude: str = "") -> dict:
    try:
        reg = U.load_registry(HOME_REAL)
    except U.ConfigError as e:
        die(str(e))
    return {k: v for k, v in reg.items() if k != exclude}


def check_isolated(cfg: dict, others: dict) -> None:
    bad = U.isolation_problems(cfg, others, HOME_REAL) + U.env_problems(cfg)
    if bad:
        die("this hub isn't isolated from the others: " + "; ".join(bad))


def validate(raw: dict, name: str) -> dict:
    try:
        return U.validate_config(raw, name, HOME_REAL)
    except U.ConfigError as e:
        die(str(e))


def parse_channels(text: str) -> list:
    parts = [p for p in text.split(",") if p]
    if not parts or any(p not in U.CHANNELS for p in parts):
        die("--allow-channels takes a comma-separated list of releases, main, branch")
    return [c for c in U.CHANNELS if c == "releases" or c in parts]


def lock_state(state: Path):
    """The updater's lock, taken so no update runs while a unit is rewritten. None if no updater ever ran here."""
    try:
        fd = os.open(state / "lock", os.O_RDWR | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        die("an update is running (the updater holds its lock): try again when it has finished")
    return fd


def reload_units(S: Steps, unit: str, enable: bool = False) -> None:
    S.run(["systemctl", "--user", "daemon-reload"])
    if enable:
        S.run(["systemctl", "--user", "enable", "--now", f"{unit}.path"])
    else:
        S.run(["systemctl", "--user", "restart", f"{unit}.path"])


# ---------- create ----------

def check_host_python() -> None:
    """The updater units run /usr/bin/python3, which can be another Python than the one running this: it must be
    3.12 or newer too, or the updater would refuse every request. (A container hub is a Linux host's; on macOS this
    only runs in tests.)"""
    if sys.platform != "linux":
        return
    r = subprocess.run(["/usr/bin/python3", "-c", "import sys; sys.exit(sys.version_info < (3, 12))"], capture_output=True)
    if r.returncode:
        die("the updater runs /usr/bin/python3, which isn't Python 3.12 or newer: install your distribution's python3 "
            "package (3.12 or newer) first")


def create(a, S: Steps) -> None:
    check_host_python()
    name = a.name or "default"
    if a.name is not None and not U.valid_hub_name(a.name):
        die(f"{a.name!r} isn't a hub name: lower-case letters, digits and -, up to 21 characters; "
            "'default', 'test', 'updater' and anything ending -test are taken")
    port = a.port if a.port is not None else (8790 if name == "default" else None)
    if port is None:
        die("a named hub needs its own --port")
    if a.copy_from and not a.dev:
        die("--copy-from is for a dev hub (--dev): the real hub's cards are only ever copied into one")
    url = a.src_url if a.src_url is not None else DEFAULT_URL
    if not URL_RE.fullmatch(url) and not (url.startswith("/") and U.SAFE_PATH_RE.fullmatch(url)):
        die("--src-url must be an https:// or ssh git address, or an absolute path of plain characters")
    channels = parse_channels(a.allow_channels) if a.allow_channels else list(U.CHANNELS)
    channel = a.channel or "releases"  # every new hub starts on Releases, dev or not
    if channel not in channels:
        die(f"--channel {channel} isn't in --allow-channels")
    d = U.derived_names(name, HOME_REAL)
    raw = {"name": name, "dev": bool(a.dev), "port": port, "src": str(d["src"]), "deploy": str(d["deploy"]),
           "data": str(d["data"]), "config_dir": str(d["config_dir"]), "project": d["project"], "container": d["container"],
           "image": d["image"], "test_image": d["test_image"], "allow_channels": channels, "min_base": "",
           "copy_from": a.copy_from or "", "supplies_updater": not a.dev, "git_ssh_command": "",
           "state": str(HOME_REAL / ".local" / "state" / "hiroba-updater" / name),
           "allow_compose_changes": False}
    if a.branch_prefix is not None:
        raw["branch_prefix"] = a.branch_prefix  # validated below: never empty
    cfg = validate(raw, name)
    reg = registry()
    if name in reg or (CFGDIR / f"{name}.json").exists():
        die(f"hub {name} already exists (use --allow-channels to change what it may do, --remove to delete it)")
    check_isolated(cfg, reg)
    for key in ("src", "deploy"):
        if Path(cfg[key]).exists():
            die(f"{cfg[key]} exists already: I won't write over it")
    for key in ("data", "config_dir"):
        p = Path(cfg[key])
        if p.exists() and (not p.is_dir() or any(p.iterdir())):
            die(f"{cfg[key]} exists and isn't empty: I won't write over it")
    if cfg["dev"] and cfg["copy_from"] and not Path(cfg["copy_from"]).is_dir():
        die(f"--copy-from {cfg['copy_from']} isn't a folder")
    unit = unit_name(name)
    if any(p.exists() for p in unit_texts(cfg)):
        die(f"{unit}.path/.service exist already: adopt that hub with --adopt, or remove the units first")
    src, deploy, data = Path(cfg["src"]), Path(cfg["deploy"]), Path(cfg["data"])

    S.mkdir(CFGDIR, 0o700)
    host_updater_steps(S)
    for p, mode in ((data, 0o755), (data / ".review", 0o755), (data / ".review" / "update", 0o755), (Path(cfg["config_dir"]), 0o700),
                    (Path(cfg["state"]), 0o700)):
        S.mkdir(p, mode)
    hub_conf = {"port": port, **({"dev": True} if cfg["dev"] else {})}
    S.write(Path(cfg["config_dir"]) / "config.json", json.dumps(hub_conf, indent=2) + "\n", 0o600)
    S.run(["git", "clone", "--quiet", "--", url, src])
    S.do(f"deploy the newest release (a vX.Y.Z tag merged in origin/main) of {src} into {deploy}, and write {deploy}/.deployed",
         lambda: deploy_release(src, deploy))
    S.write(deploy / "container" / ".env", env_text(cfg), 0o600)
    S.write(CFGDIR / f"{name}.json", config_text(cfg), 0o600)
    S.write(Path(cfg["state"]) / "channel.json", channel_text(channel), 0o600)
    updater = SHARE / "updater.py"
    S.run([sys.executable, updater, "--hub", name, "--start"], note="(guard, docker compose up -d --build, wait for /login)")
    S.run([sys.executable, updater, "--hub", name, "--init"], note="(first status for the Settings page)")
    for p, text in unit_texts(cfg).items():
        S.write(p, text, 0o644)
    reload_units(S, unit, enable=True)
    key_steps(S, cfg)
    S.run(["loginctl", "enable-linger", os.environ.get("USER") or getpass.getuser()], check=False, note="(keeps the units running after logout)")
    S.say(f"done: hub {name} on port {port}, channel {channel}; units {unit}.path/.service; host config {CFGDIR / (name + '.json')}")


def newest_release(src: Path) -> tuple:
    def git(*args) -> str:
        r = subprocess.run(["git", "-C", str(src), *args], capture_output=True, text=True)
        if r.returncode:
            die(f"git {args[0]} failed in {src}: {r.stderr.strip()[-200:]}")
        return r.stdout.strip()
    for tag in git("tag", "-l", "v[0-9]*", "--sort=-v:refname", "--merged", "origin/main").splitlines():
        parts = tag[1:].split(".")
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            return tag, git("rev-parse", f"{tag}^{{commit}}")
    die("no release (vX.Y.Z tag) is merged into origin/main of that repository")


def deploy_release(src: Path, deploy: Path) -> None:
    tag, sha = newest_release(src)
    deploy.mkdir(parents=True)
    arch = subprocess.run(["git", "-C", str(src), "archive", sha, SUB], capture_output=True)
    if arch.returncode:
        die("git archive failed: " + arch.stderr.decode(errors="replace")[-200:])
    r = subprocess.run(["tar", "-x", "-C", str(deploy), f"--strip-components={SUB_DEPTH}"], input=arch.stdout, capture_output=True)
    if r.returncode:
        die("tar failed: " + r.stderr.decode(errors="replace")[-200:])
    subprocess.run(["git", "-C", str(src), "checkout", "--quiet", "--detach", sha], capture_output=True)
    write_file(deploy / ".deployed", (sha + "\n").encode(), 0o644)
    print(f"deployed {tag} ({sha[:7]})", flush=True)


# ---------- allow-channels on a hub that exists ----------

def set_allow_channels(a, S: Steps) -> None:
    name = a.name or "default"
    channels = parse_channels(a.allow_channels)
    f = CFGDIR / f"{name}.json"
    if not f.exists():
        die(f"hub {name} doesn't exist")
    U.read_config(name, HOME_REAL)  # refuses a config that is already bad
    raw = json.loads(f.read_text())  # as written: only the one key changes
    raw["allow_channels"] = channels
    validate(raw, name)
    S.write(f, json.dumps(raw, indent=2) + "\n", 0o600)
    S.say(f"done: hub {name} may use {', '.join(channels)}")


# ---------- remove ----------

def remove(a, S: Steps) -> None:
    name = a.name or "default"
    if name == "default" and not a.yes:
        die("that is the default hub, the real one: pass --yes to remove it")
    try:
        cfg = U.read_config(name, HOME_REAL)
    except U.ConfigError as e:
        die(str(e))
    reg = registry()
    bad = U.isolation_problems(cfg, reg, HOME_REAL)
    if bad:
        die("not removing: the config overlaps another hub's folders (" + "; ".join(bad) + ")")
    unit = unit_name(name)
    lock = None if S.dry else lock_state(Path(cfg["state"]))
    try:
        S.run(["systemctl", "--user", "disable", "--now", f"{unit}.path"], check=False)
        S.run(["systemctl", "--user", "stop", f"{unit}.service"], check=False)
        S.run(["systemctl", "--user", "disable", "--now", f"{key_unit_base(name)}.socket"], check=False)
        for p in [*unit_texts(cfg), *key_unit_texts(cfg)]:
            S.remove(p)
        reload_units_remove(S)
        deploy = Path(cfg["deploy"])
        if (deploy / "container" / "compose.yml").is_file():
            U.HUB = cfg
            env = U.compose_env()
            S.run(["docker", "compose", "-p", cfg["project"], "-f", "container/compose.yml", "down"], check=False, cwd=deploy, env=env,
                  note=f"(with COMPOSE_PROJECT_NAME={cfg['project']}, HIROBA_NAME={cfg['container']}, HIROBA_IMAGE={cfg['image']} from the host config)")
        S.run(["docker", "rmi", cfg["image"], cfg["test_image"]], check=False)
        paths = [deploy, Path(cfg["deploy"] + ".prev"), Path(cfg["deploy"] + ".swap"), Path(cfg["src"]), Path(cfg["config_dir"]), Path(cfg["state"])]
        if a.purge_data:
            paths += [Path(cfg["data"]), Path(cfg["data"] + ".before-main"), Path(cfg["data"] + ".before-branch")]
        if (SHARE / "dev" / name).exists():  # a branch's updater this dev hub was using
            paths.append(SHARE / "dev" / name)
        for p in paths:
            S.remove(p)
        forget_key_steps(S, name)  # before the host config: a refusal here leaves a hub that --remove can finish
        S.remove(CFGDIR / f"{name}.json")
        if not a.purge_data:
            S.do(f"keep {cfg['data']} (the cards): pass --purge-data to delete it too")
    finally:
        if lock is not None:
            os.close(lock)
    S.say(f"done: hub {name} removed")


def forget_key(name: str) -> None:
    """Take hiroba:mk:NAME out of the user keyring (revoked, then unlinked), as hiroba-key lock does. Says what is left
    and how to remove it when it can't."""
    desc = f"hiroba:mk:{name}"
    if not shutil.which("keyctl"):
        print(f"  no keyctl on this host, so no {desc} in a keyring to take out", flush=True)
        return
    run = lambda *a: subprocess.run(["keyctl", *a], capture_output=True, text=True, timeout=30)
    kid = run("search", "@u", "user", desc).stdout.strip()
    if not kid.isdigit():
        print(f"  {desc} isn't in your user keyring", flush=True)
        return
    run("revoke", kid)
    run("unlink", kid, "@u")
    if run("search", "@u", "user", desc).stdout.strip().isdigit():
        print(f"  {desc} is still in your user keyring: take it out with keyctl unlink $(keyctl search @u user {desc}) @u",
              flush=True)
    else:
        print(f"  {desc} is out of your user keyring", flush=True)


def forget_key_steps(S: Steps, name: str) -> None:
    """A removed hub leaves no master key behind: its TPM credential (the file named by the hub's own name in this
    installer's config folder, never a link) and its key in the user keyring."""
    S.remove(CFGDIR / f"{name}.mk.cred")
    S.do(f"take hiroba:mk:{name} out of the user keyring (keyctl revoke, unlink), if it is there", lambda: forget_key(name))


def reload_units_remove(S: Steps) -> None:
    S.run(["systemctl", "--user", "daemon-reload"])


# ---------- adopt / unadopt ----------

def expand(value: str, what: str) -> str:
    value = value.replace("%h", str(HOME))
    if "%" in value or "$" in value:
        die(f"{what}: only %h is understood in a unit ({value!r})")
    return value


def read_unit_file(path: Path) -> str:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return ""
    if not os.path.isfile(path) or os.path.islink(path) or st.st_uid != os.getuid():
        die(f"{path} isn't a plain file of this user")
    return path.read_text()


def unit_environment(texts: list) -> dict:
    env: dict = {}
    for text in texts:
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("Environment="):
                try:
                    items = shlex.split(line[len("Environment="):])
                except ValueError:
                    die(f"can't read the unit line {line[:60]!r}")
                for item in items:
                    if "=" in item:
                        k, v = item.split("=", 1)
                        env[k] = v
            elif line == "Environment=":
                env.clear()
    return env


def found_path(value: str, what: str) -> str:
    return str(Path(os.path.realpath(expand(value, what))))


def adopt(a, S: Steps) -> None:
    check_host_python()
    name = a.name or "default"
    if a.name is not None and not U.valid_hub_name(a.name):
        die(f"{a.name!r} isn't a hub name")
    if (CFGDIR / f"{name}.json").exists():
        die(f"hub {name} is adopted already (--unadopt first to start again)")
    unit = unit_name(name)
    svc, pth = UNIT_DIR / f"{unit}.service", UNIT_DIR / f"{unit}.path"
    dropdir = UNIT_DIR / f"{unit}.service.d"
    if not svc.is_file() and not pth.is_file():
        die(f"no {unit}.service or .path in {UNIT_DIR}: nothing to adopt")
    drops = sorted(dropdir.glob("*.conf")) if dropdir.is_dir() and not dropdir.is_symlink() else []
    texts = [read_unit_file(svc)] + [read_unit_file(p) for p in drops]
    env = unit_environment(texts)
    base = U.derived_names(name, HOME_REAL)
    legacy_state = HOME_REAL / ".cache" / "hiroba-updater"

    def path_for(key, default):
        return found_path(env[key], key) if env.get(key) else str(default)

    deploy = path_for("HIROBA_DEPLOY", base["deploy"])
    src = path_for("HIROBA_SRC", base["src"])
    state = path_for("HIROBA_UPDATER_STATE", legacy_state)
    # container/.env of the deployed folder: what compose has been using
    try:
        denv = U.parse_env_text((Path(deploy) / "container" / ".env").read_text())
    except OSError:
        denv = {}
    if name != "default":
        for k in ("COMPOSE_PROJECT_NAME", "HIROBA_NAME", "HIROBA_IMAGE"):
            if not denv.get(k):
                die(f"{deploy}/container/.env doesn't set {k}: I can't tell what that hub's container is called")
    dev = denv.get("HIROBA_DEV", "").lower() in ("1", "true", "yes", "on")
    # the drafts folder, from up to three places that must agree
    wants = {}
    if env.get("HIROBA_DATA"):
        wants["the unit's HIROBA_DATA"] = found_path(env["HIROBA_DATA"], "HIROBA_DATA")
    pe = [l.split("=", 1)[1].strip() for l in read_unit_file(pth).splitlines() if l.strip().startswith("PathExists=")]
    if pe:
        v = expand(pe[0], "PathExists")
        tail = "/.review/update/request.json"
        if not v.endswith(tail):
            die(f"the path unit watches {v}, which isn't <drafts>/.review/update/request.json")
        wants["the path unit"] = str(Path(os.path.realpath(v[:-len(tail)])))
    if denv.get("HIROBA_DATA"):
        wants["container/.env"] = str(U.real_path(denv["HIROBA_DATA"], Path(deploy) / "container"))
    if len(set(wants.values())) > 1:
        die("these disagree about the drafts folder: " + "; ".join(f"{k}: {v}" for k, v in wants.items()))
    data = next(iter(wants.values()), str(base["data"]))
    cfgd = str(U.real_path(denv["HIROBA_CONFIG_DIR"], Path(deploy) / "container")) if denv.get("HIROBA_CONFIG_DIR") else str(base["config_dir"])
    track = env.get("HIROBA_TRACK", "releases")
    if track not in U.CHANNELS:
        die(f"HIROBA_TRACK={track!r} isn't a channel")
    port = a.port
    m = HEALTH_RE.fullmatch(env.get("HIROBA_HEALTH", ""))
    if m:
        if port is not None and port != int(m.group(1)):
            die(f"--port {port} disagrees with the unit's HIROBA_HEALTH ({m.group(1)})")
        port = int(m.group(1))
    elif env.get("HIROBA_HEALTH"):
        die("HIROBA_HEALTH isn't http://127.0.0.1:<port>/login: pass --port after checking it")
    if port is None:
        if name != "default":
            die("the unit has no HIROBA_HEALTH: pass --port")
        port = 8790
    raw = {"name": name, "dev": dev, "port": port, "src": src, "deploy": deploy, "data": data, "config_dir": cfgd,
           "project": denv.get("COMPOSE_PROJECT_NAME") or base["project"], "container": denv.get("HIROBA_NAME") or base["container"],
           "image": denv.get("HIROBA_IMAGE") or base["image"], "test_image": env.get("HIROBA_TEST_IMAGE") or base["test_image"],
           "allow_channels": list(U.CHANNELS), "min_base": env.get("HIROBA_MIN_BASE", ""),
           "copy_from": found_path(env["HIROBA_COPY_FROM"], "HIROBA_COPY_FROM") if dev and env.get("HIROBA_COPY_FROM") else "",
           "supplies_updater": not dev, "git_ssh_command": expand(env.get("GIT_SSH_COMMAND", ""), "GIT_SSH_COMMAND"), "state": state,
           "allow_compose_changes": False}
    cfg = validate(raw, name)
    reg = registry()
    check_isolated(cfg, reg)
    for note in sorted(k for k in env if k.startswith("HIROBA_") and k not in ENV_KEYS):
        S.do(f"note: {note} in the unit isn't carried over (the host config has no key for it)")
    lock = None if S.dry else lock_state(Path(cfg["state"]))
    try:
        backup = CFGDIR / f"backup-{time.strftime('%Y%m%d-%H%M%S')}{int(time.time() * 1e6) % 1000000:06d}-{name}"
        S.mkdir(CFGDIR, 0o700)
        S.mkdir(backup, 0o700)
        saved = [p for p in (svc, pth) if p.is_file()] + drops
        manifest = {"unit": unit, "files": [str(p) for p in saved], "dropdir": str(dropdir) if drops else "", "state": cfg["state"]}
        for p in saved:
            rel = p.relative_to(UNIT_DIR)
            S.do(f"copy {p} to {backup / rel} (keeping its mode and times)",
                 lambda p=p, rel=rel: (( backup / rel).parent.mkdir(parents=True, exist_ok=True), shutil.copy2(p, backup / rel)))
        S.write(backup / "manifest.json", json.dumps(manifest, indent=2) + "\n", 0o600)
        host_updater_steps(S)
        S.write(CFGDIR / f"{name}.json", config_text(cfg), 0o600)
        S.mkdir(Path(cfg["state"]), 0o700, fix_mode=False)  # a state folder that exists keeps its mode
        S.write(Path(cfg["state"]) / "channel.json", channel_text(track), 0o600)
        for p, text in unit_texts(cfg).items():
            S.write(p, text, 0o644)
        for p in drops:
            S.do(f"remove {p}", lambda p=p: p.unlink())
        if drops:
            S.do(f"remove {dropdir} if it is empty now", lambda: dropdir.rmdir() if not any(dropdir.iterdir()) else None)
        reload_units(S, unit)
    finally:
        if lock is not None:
            os.close(lock)
    S.say(f"done: adopted hub {name} (channel {track}); the old files are in {backup}; undo with --unadopt")


def unadopt(a, S: Steps) -> None:
    name = a.name or "default"
    if a.name is not None and not U.valid_hub_name(a.name):
        die(f"{a.name!r} isn't a hub name")
    unit = unit_name(name)
    backups = sorted(p for p in CFGDIR.glob("backup-*") if (m := BACKUP_RE.fullmatch(p.name)) and m.group(1) == name and p.is_dir())
    if not backups:
        die(f"no backup of hub {name} in {CFGDIR}: nothing to restore")
    backup = backups[-1]
    try:
        manifest = json.loads((backup / "manifest.json").read_text())
    except (OSError, ValueError):
        die(f"{backup}/manifest.json is missing or damaged")
    if manifest.get("unit") != unit:
        die("that backup is for another unit")
    try:
        cfg = U.read_config(name, HOME_REAL)
    except U.ConfigError:
        cfg = None
    state = Path(cfg["state"]) if cfg else Path(manifest["state"])
    lock = None if S.dry else lock_state(state)
    try:
        files = manifest.get("files")
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            die("the backup's manifest is damaged")
        for f in files:  # all of them are checked before the first one is restored
            if Path(f).parent not in (UNIT_DIR, UNIT_DIR / f"{unit}.service.d") or Path(f).name in ("", ".", ".."):
                die(f"the backup names {f}, outside the unit folder")
        restored = set()
        for f in files:
            p = Path(f)
            rel = p.relative_to(UNIT_DIR)
            restored.add(p)
            S.do(f"restore {p} from {backup / rel} (keeping its mode and times)",
                 lambda p=p, rel=rel: (p.parent.mkdir(parents=True, exist_ok=True), shutil.copy2(backup / rel, p)))
        for p in (UNIT_DIR / f"{unit}.path", UNIT_DIR / f"{unit}.service"):
            if p not in restored:
                S.remove(p)
        S.remove(CFGDIR / f"{name}.json")
        S.remove(state / "channel.json")
        reload_units(S, unit)
    finally:
        if lock is not None:
            os.close(lock)
    S.say(f"done: hub {name} is back on its old units; the backup stays in {backup}")


# ---------- the host updater ----------

def updater_rollback(a, S: Steps) -> None:
    prev = SHARE / "updater.py.prev"
    if not prev.is_file():
        die(f"no {prev}: nothing to go back to")
    cur = U.installed_version()
    pv = SHARE / "updater.version.prev"
    ver = pv.read_text().strip() if pv.is_file() else "0.0.0"
    if not re.fullmatch(r"\d+\.\d+\.\d+", ver):
        die(f"{pv} doesn't hold a version")
    S.write_bytes(SHARE / "updater.py", prev.read_bytes() if not S.dry else b"", 0o755, "the previous host updater")
    S.write(SHARE / "updater.version", ver + "\n", 0o644)
    # A promotion must not put the version we left straight back.
    S.write(SHARE / "updater.hold", ".".join(map(str, cur)) + "\n", 0o644)
    S.say(f"done: the host updater is {ver} again; releases up to {'.'.join(map(str, cur))} are not promoted over it")


# ---------- main ----------

def main(argv: list) -> int:
    p = argparse.ArgumentParser(prog="install.sh", allow_abbrev=False, add_help=True)
    p.add_argument("--container", action="store_true")
    p.add_argument("--updater-rollback", action="store_true")
    p.add_argument("--name")
    p.add_argument("--port", type=int)
    p.add_argument("--dev", action="store_true")
    p.add_argument("--copy-from")
    p.add_argument("--src-url")
    p.add_argument("--allow-channels")
    p.add_argument("--channel", choices=U.CHANNELS)
    p.add_argument("--branch-prefix", help="the Branch channel offers only branches named PREFIX... (default dev/)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--remove", action="store_true")
    p.add_argument("--adopt", action="store_true")
    p.add_argument("--unadopt", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--purge-data", action="store_true")
    p.add_argument("--key-units", action="store_true")
    a = p.parse_args(argv)
    modes = [m for m in ("remove", "adopt", "unadopt", "updater_rollback", "key_units") if getattr(a, m)]
    if len(modes) > 1:
        p.error("choose one of --remove, --adopt, --unadopt, --updater-rollback, --key-units")
    if a.updater_rollback is False and not a.container:
        p.error("--container is required")
    S = Steps(a.dry_run)
    try:
        if a.updater_rollback:
            updater_rollback(a, S)
        elif a.remove:
            remove(a, S)
        elif a.adopt:
            adopt(a, S)
        elif a.unadopt:
            unadopt(a, S)
        elif a.key_units:
            key_units(a, S)
        elif a.allow_channels and (CFGDIR / f"{a.name or 'default'}.json").exists():
            if a.port or a.dev or a.copy_from or a.src_url or a.channel or a.branch_prefix is not None:
                die("that hub exists: with --allow-channels give nothing else (it rewrites that one key)")
            set_allow_channels(a, S)
        else:
            create(a, S)
    except Die as e:
        print(f"install.sh: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
