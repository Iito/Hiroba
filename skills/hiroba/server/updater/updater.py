#!/usr/bin/env python3
"""Self-update for the inbox hub's container. Runs on the host, never inside the container.

The hub's Settings page writes <drafts>/.review/update/request.json; a systemd path unit
(hiroba-updater.path) starts this script, which handles every waiting request:

  check     fetch main and its release tags, and list what's newer than the running commit
  apply     fetch again; only the newest release (a vX.Y.Z tag on main), as a fast-forward of
            what runs, is ever deployed:
            run the tests in a throwaway container, keep a copy of the running server folder,
            switch, wait for the hub to answer, and put the copy back if it doesn't
  rollback  swap the running server folder with the kept copy

With HIROBA_TRACK=branch (a dev hub, tried beside the real one) the requests are different: `branches`
lists the repo's branches, `apply` with a branch and its sha deploys that branch's tip after the tests,
`copy` refreshes the cards from the real hub's folder (HIROBA_COPY_FROM, read only), and `test` (any dev hub)
runs the tests on the running commit without switching anything. A branch name
comes from a file the dev hub can write, so it is validated here and never trusted (see valid_branch).

After a switch or a rollback it runs the NEWLY deployed copy of this script once with --refresh, so
status.json carries whatever fields that version's check adds, without waiting for another click on
"Check for updates". The refresh is a plain check: it doesn't read requests and never starts another
refresh, and it keeps the state and message the switch ended with. A copy too old to know --refresh
just finds no request and exits.

It writes <drafts>/.review/update/status.json for the page. Stdlib only, like the hub.

Two ways to say which hub this is. `updater.py --hub NAME` reads ~/.config/hiroba-updater/NAME.json, a file
only install.sh writes (see load_config): paths, port, compose names, the channel a hub may ask for. Nothing in
a request can change any of it. The channel itself (releases, main or branch) is host state in
<state>/channel.json; a `channel` request moves it, but only to a channel the config's allow_channels lists
("releases" always). Every compose call is preceded by the isolation guard across ALL registered hubs, and
the compose environment comes from the config, so container/.env can only agree with it. The host runs one
copy of this script (~/.local/share/hiroba-updater/updater.py) for every hub; it is replaced only by install.sh
or by promote_updater (after a healthy deploy of a verified release tag on a hub that is on Releases). A hub
on Main or Branch never supplies host code, and nothing deployed is ever run on the host.

Without --hub it reads the environment as it always did (old units keep working):
Paths (environment overrides): HIROBA_SRC (a clone of the repo; the public one over HTTPS
needs no key), HIROBA_DEPLOY (the server folder compose runs from), HIROBA_DATA (the drafts
folder the container mounts), HIROBA_TRACK ("releases", the default: the newest vX.Y.Z tag on
main; "main": the tip of main, every push; "branch": a branch named dev/... chosen on the page, see
above). Branch channel only: HIROBA_MIN_BASE (a tag the branch must contain), HIROBA_COPY_FROM (the real
hub's drafts folder, copied into HIROBA_DATA on every deploy), HIROBA_TEST_IMAGE (the test image's name).
HIROBA_BUILD_LOCK (default ~/.cache/hiroba-build.lock) is shared by every updater on the machine: image
builds (the test image, `compose up --build`) never run at once. The test runs themselves are outside it, and a
rollback waits for it at most HIROBA_ROLLBACK_LOCK_WAIT seconds (default 120) before building anyway.
Branch channel: HIROBA_PROD_DEPLOY (the real hub's server folder, default ~/hiroba-server) is never deployed to,
HIROBA_APPLY_INTERVAL (default 60 s) is the least time between two branch deploys, and
HIROBA_BRANCH_PREFIX (default "dev/"; "*" = any branch) limits the branches offered and deployed.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import re
import os
import shutil
import stat
import subprocess
import sys

if sys.version_info < (3, 12):  # before anything that needs a newer Python, so an old one gets this and not a traceback
    sys.exit("Hiroba's updater needs Python 3.12 or newer; this is Python %d.%d. Install Python 3.12 or newer on this host (the distribution's python3 package, or python.org)." % sys.version_info[:2])
import tempfile
import time
import urllib.request
from pathlib import Path

HOME = Path.home()
SRC = Path(os.environ.get("HIROBA_SRC", HOME / "hiroba-src"))
DEPLOY = Path(os.environ.get("HIROBA_DEPLOY", HOME / "hiroba-server"))
PREV = DEPLOY.with_name(DEPLOY.name + ".prev")
DATA = Path(os.environ.get("HIROBA_DATA", HOME / "drafts"))
DIR = DATA / ".review" / "update"
SUB = os.environ.get("HIROBA_SUB", "skills/hiroba/server")  # the server folder inside the repo
# Built-in fallback; a tree that carries updater/tests.txt names its own tests (see tests_for).
TESTS = ["tests/test_hiroba.py", "tests/test_hiroba_ids.py", "tests/test_reference_store.py", "tests/test_webpush.py"]
BRANCH = os.environ.get("HIROBA_BRANCH", "main")
# Releases by default: main takes several pushes a day, and a tag is a version someone meant to ship.
TRACK = {"main": "main", "branch": "branch"}.get(os.environ.get("HIROBA_TRACK", "releases"), "releases")
MIN_BASE = os.environ.get("HIROBA_MIN_BASE", "")
COPY_FROM = os.environ.get("HIROBA_COPY_FROM", "")
TEST_IMAGE = os.environ.get("HIROBA_TEST_IMAGE", "hiroba-test")
BUILD_LOCK = Path(os.environ.get("HIROBA_BUILD_LOCK", HOME / ".cache" / "hiroba-build.lock"))
ROLLBACK_LOCK_WAIT = float(os.environ.get("HIROBA_ROLLBACK_LOCK_WAIT", "120"))
APPLY_INTERVAL = float(os.environ.get("HIROBA_APPLY_INTERVAL", "60"))
PROD_DEPLOY = Path(os.environ.get("HIROBA_PROD_DEPLOY", HOME / "hiroba-server"))
HEALTH = os.environ.get("HIROBA_HEALTH", "http://127.0.0.1:8790/login")
HEALTH_WAIT = int(os.environ.get("HIROBA_HEALTH_WAIT", "90"))
KEEP = ["container/.env"]  # host-only files that stay put across versions
MARK = ".deployed"  # the commit a server folder holds, written by this script

LOCK = Path(os.environ.get("HIROBA_UPDATER_STATE", HOME / ".cache" / "hiroba-updater")) / "lock"
BRANCH_FILE = LOCK.parent / "branch.json"  # host-only: the branch and commit the dev hub runs (and the one before)
APPLY_FILE = LOCK.parent / "last-apply"  # host-only: when the last branch deploy started

CHANNELS = ("releases", "main", "branch")
HUB: dict | None = None  # the validated host config of the hub this run serves (--hub); None: environment form
HUB_NAME = ""
ALLOWED: list = [TRACK]  # the channels a request may move to
SWITCH_BACK = False  # channel.json: this hub just came back to Releases, so one non-fast-forward is allowed
CONFIG_DIR = HOME / ".config" / "hiroba-updater"
SHARE_DIR = HOME / ".local" / "share" / "hiroba-updater"
HOST_UPDATER = SHARE_DIR / "updater.py"
HOST_VERSION = ""
DEV_COPY = False  # this process is a dev hub's copy of a branch's updater, run by the host updater

status: dict = {}
_dir_fd = -1

# DIR lives in the drafts folder, which the hub's container can write. So everything this script
# does there goes through a directory descriptor opened without following symlinks, component by
# component: a hub that swapped .review or update for a link can't make the updater write elsewhere.
# The lock lives in a host-only folder.


def open_dir() -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(DATA, os.O_RDONLY | os.O_DIRECTORY)
    for part in (".review", "update"):
        try:
            os.mkdir(part, 0o755, dir_fd=fd)
        except FileExistsError:
            pass
        nxt = os.open(part, flags, dir_fd=fd)
        os.close(fd)
        fd = nxt
    if os.fstat(fd).st_uid != os.getuid():
        raise RuntimeError(f"{DIR} isn't owned by this user")
    return fd


def read_file(name: str) -> str | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=_dir_fd)
    except OSError:
        return None
    with os.fdopen(fd) as f:
        return f.read(1_000_000)


def is_dev() -> bool:
    return HUB["dev"] if HUB is not None else TRACK == "branch"


def save() -> None:
    status["updated"] = int(time.time())
    status.update(channel=TRACK, allow_channels=list(ALLOWED),
                  copy_available=bool(COPY_FROM) and (HUB is not None or TRACK == "branch"),
                  hidden_branches=sorted(SKIP_BRANCHES), branch_prefix=BRANCH_PREFIX,
                  tests_available=is_dev())
    if HUB is not None:
        status.update(hub=HUB_NAME, host_updater=HOST_VERSION)
        if HUB["dev"]:
            status.update(dev_updater=str(dev_marker().get("sha") or "")[:7], dev_updater_ready=bool(maintainers()))
    tmp = f".status.{os.getpid()}.tmp"
    try:
        os.unlink(tmp, dir_fd=_dir_fd)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=_dir_fd)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(status, indent=1))
    os.replace(tmp, "status.json", src_dir_fd=_dir_fd, dst_dir_fd=_dir_fd)


def log(line: str) -> None:
    print(line, flush=True)
    status.setdefault("log", []).append(time.strftime("%H:%M:%S ") + line)
    status["log"] = status["log"][-200:]
    save()


def step(state: str, message: str) -> None:
    status.update(state=state, message=message)
    log(f"[{state}] {message}")


def run(cmd: list, cwd: Path | None = None, timeout: int = 600, check: bool = True, env: dict | None = None) -> str:
    log("$ " + " ".join(str(c) for c in cmd))
    r = subprocess.run([str(c) for c in cmd], cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    out = (r.stdout + r.stderr).strip()
    for line in out.splitlines()[-30:]:
        log("  " + line)
    if check and r.returncode:
        err = RuntimeError(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} failed ({r.returncode})")
        err.output = r.stdout + "\n" + r.stderr
        raise err
    return r.stdout.strip()


def git(*args, **kw) -> str:
    return run(["git", "-C", SRC, *args], **kw)


def deployed(folder: Path) -> str:
    try:
        return (folder / MARK).read_text().strip()
    except OSError:
        return ""


def commit(sha: str) -> dict:
    if not sha:
        return {}
    try:
        subject = git("log", "-1", "--format=%s", sha, check=False)
    except Exception:
        subject = ""
    return {"sha": sha, "subject": subject, "tag": release_tag(sha)}


def repo_url() -> str:
    """The clone's remote as a plain https page address (https://github.com/owner/repo), for the
    Settings page to link a version to its release. "" for anything else: an ssh remote is turned
    into https, and a user name or token in the URL is never passed on."""
    try:
        return web_url(git("config", "--get", "remote.origin.url", check=False).strip())
    except Exception:
        return ""


def web_url(url: str) -> str:
    m = re.match(r"^git@([\w.-]+):([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url) or \
        re.match(r"^(?:https|ssh)://(?:[^@/]*@)?([\w.-]+)(?::\d+)?/([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url)
    return f"https://{m.group(1)}/{m.group(2)}" if m else ""


def release_tag(sha: str) -> str:
    """The highest vX.Y.Z tag on this exact commit, or "". The Settings page names a version by it:
    a release tagged on a commit whose subject carries no version would otherwise show as a bare sha."""
    try:
        tags = git("tag", "-l", "v[0-9]*", "--sort=-v:refname", "--points-at", sha, check=False).splitlines()
    except Exception:
        return ""
    for tag in tags:
        parts = tag[1:].split(".")
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            return tag
    return ""


def newest_release() -> tuple:
    """(tag, sha) of the highest vX.Y.Z tag that main contains, or ("", "") when none does. Only tags
    on main count, so a tag pushed on a side branch is never deployed."""
    for tag in git("tag", "-l", "v[0-9]*", "--sort=-v:refname", "--merged", f"origin/{BRANCH}", check=False).splitlines():
        parts = tag[1:].split(".")
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            return tag, git("rev-parse", f"{tag}^{{commit}}")
    return "", ""


def ancestor(a: str, b: str) -> bool:
    return bool(a) and bool(b) and subprocess.run(["git", "-C", str(SRC), "merge-base", "--is-ancestor", a, b]).returncode == 0


def check() -> str:
    if TRACK == "branch":
        return check_branches()
    step("checking", f"fetching {BRANCH}" + (" and its releases" if TRACK == "releases" else ""))
    git("fetch", "--quiet", "--tags", "--force", "origin", BRANCH, timeout=120)
    run_sha = deployed(DEPLOY)
    tag = ""
    if TRACK == "main":
        tip = git("rev-parse", f"origin/{BRANCH}")
    else:
        tag, tip = newest_release()
    status["track"] = TRACK
    status["repo"] = repo_url()
    status["running"] = commit(run_sha)
    status["previous"] = commit(deployed(PREV)) if PREV.exists() else {}
    # Running something newer than the latest release (deployed by hand, or from main before): nothing
    # to offer until a release passes it.
    if TRACK == "releases" and SWITCH_BACK and tip and run_sha and tip != run_sha and not ancestor(run_sha, tip):
        # Back on Releases from main or a branch: the newest release isn't a fast-forward of what runs, once.
        status["latest"] = {"sha": tip, "subject": commit(tip).get("subject", ""), "checked": int(time.time()),
                            "fast_forward": False, "switch_back": True, "commits": [], "tag": tag}
        step("idle", f"back on Releases: switch to {tag}")
        return tip
    ahead = bool(tag) and tip != run_sha and ancestor(tip, run_sha)
    if not tip or ahead:
        status["latest"] = {"sha": run_sha, "subject": commit(run_sha).get("subject", ""), "checked": int(time.time()),
                            "fast_forward": True, "commits": [], "tag": tag, "ahead": ahead}
        step("idle", f"running ahead of the latest release {tag}" if ahead else "no release tagged on main yet")
        return run_sha
    ff = ancestor(run_sha, tip)
    rng = f"{run_sha}..{tip}" if ff else tip
    lines = git("log", "--format=%H%x09%s", "-n", "30", rng, check=False).splitlines()
    status["latest"] = {"sha": tip, "subject": commit(tip).get("subject", ""), "checked": int(time.time()),
                        "fast_forward": ff or not run_sha, "tag": tag,
                        "commits": [{"sha": l.split("\t", 1)[0], "subject": l.split("\t", 1)[-1]} for l in lines if l]}
    n = len(status["latest"]["commits"]) if ff else 0
    where = f"release {tag}" if tag else BRANCH
    step("idle", "up to date" if tip == run_sha else (f"{n} newer commit(s) in {where}" if ff else f"{where} is at {tip[:7]}"))
    return tip


# ---------- the branch channel (a dev hub) ----------

BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
MAX_BRANCHES = 100
# Branches that are never a hub: `credits` holds only the README's generated table. Not listed, and
# refused if asked for by name (heads() is also what an apply checks the name against).
SKIP_BRANCHES = frozenset(b for b in os.environ.get("HIROBA_SKIP_BRANCHES", "credits").split(",") if b)
# Only branches named <prefix>... may be listed, picked or deployed: `dev/0.22`, `dev/inbox-merge`. The default
# lives here (DEFAULT_BRANCH_PREFIX) and in hub/update.py (the hub side repeats it, so an older host updater that
# says nothing still gets it). A hub's host config can't empty it; only the environment form can, by setting
# HIROBA_BRANCH_PREFIX to "*" on purpose (a hand-made install that deploys any branch).
DEFAULT_BRANCH_PREFIX = "dev/"
BRANCH_PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,30}/")


def env_branch_prefix() -> str:
    """HIROBA_BRANCH_PREFIX: unset or empty is the default, "*" alone means any branch, anything else must be a
    valid prefix (a bad value falls back to the default, never to "any"). An empty value is not "any": a unit
    line left blank by mistake must not open every branch."""
    v = os.environ.get("HIROBA_BRANCH_PREFIX")
    if v == "*":
        return ""
    if not v or not BRANCH_PREFIX_RE.fullmatch(v):
        return DEFAULT_BRANCH_PREFIX
    return v


BRANCH_PREFIX = env_branch_prefix()


def branch_offered(name) -> bool:
    """Whether a branch may be listed or deployed: a safe name that starts with the prefix (case-sensitive) and
    has a name after it."""
    if not valid_branch(name):
        return False
    return name.startswith(BRANCH_PREFIX) and len(name) > len(BRANCH_PREFIX) and name not in SKIP_BRANCHES


def valid_branch(name) -> bool:
    """Whether a branch name is safe to hand to git. It comes from request.json, a file the dev hub's
    container writes, so nothing about it is trusted: a strict pattern (fullmatch, so a trailing newline
    fails), none of git's special sequences, then git's own check-ref-format."""
    if not isinstance(name, str) or not BRANCH_RE.fullmatch(name):
        return False
    if ".." in name or "//" in name or "@{" in name or name.endswith(("/", ".", ".lock")) or name == "HEAD":
        return False
    if any(part.startswith(".") or part.endswith(".lock") for part in name.split("/")):
        return False
    return subprocess.run(["git", "check-ref-format", "--branch", name], capture_output=True).returncode == 0


def remote_heads() -> dict:
    """{name: sha} of the branches the remote has right now: refs/heads/* only, never refs/pull/*."""
    heads = {}
    for line in git("ls-remote", "--heads", "origin", timeout=120).splitlines():
        sha, _, ref = line.partition("\t")
        if SHA_RE.fullmatch(sha) and ref.startswith("refs/heads/") and branch_offered(ref[len("refs/heads/"):]):
            heads[ref[len("refs/heads/"):]] = sha
    return heads


def check_branches() -> str:
    step("checking", "listing the repo's branches")
    heads = remote_heads()
    run_sha = deployed(DEPLOY)
    status["track"] = TRACK
    status["repo"] = repo_url()
    status["running"] = commit(run_sha)
    status["previous"] = commit(deployed(PREV)) if PREV.exists() else {}
    status["branches"] = [{"name": n, "sha": heads[n]} for n in sorted(heads)[:MAX_BRANCHES]]
    mark_updater_changes(status["branches"])
    status["branch"] = running_branch(run_sha)
    step("idle", f"{len(status['branches'])} branch(es)" + (f", {len(heads)} in all" if len(heads) > MAX_BRANCHES else ""))
    return run_sha


def running_branch(run_sha: str) -> str:
    """The branch the running commit was deployed from, from the host-only state file ("" if it isn't known).
    The file keeps the last two deploys, so a rollback can still name the branch it went back to."""
    try:
        d = json.loads(BRANCH_FILE.read_text())
    except (OSError, ValueError):
        return ""
    for e in (d, d.get("previous")) if isinstance(d, dict) else ():
        if isinstance(e, dict) and run_sha and e.get("sha") == run_sha and isinstance(e.get("branch"), str):
            return e["branch"] if valid_branch(e["branch"]) else ""
    return ""


def record_branch(branch: str, sha: str, before: dict | None = None) -> None:
    """Note what runs now; `before` is what ran until this deploy (kept as "previous" when its branch is known)."""
    status["branch"] = branch
    entry = {"branch": branch, "sha": sha}
    if before is None:  # the same commit again (a no-op deploy): keep what the file already says
        try:
            old = json.loads(BRANCH_FILE.read_text())
            before = old.get("previous") if isinstance(old, dict) and old.get("sha") == sha else None
        except (OSError, ValueError):
            before = None
    if isinstance(before, dict) and before.get("branch") and before.get("sha") and before.get("sha") != sha:
        entry["previous"] = {"branch": before["branch"], "sha": before["sha"]}
    BRANCH_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = BRANCH_FILE.with_name(BRANCH_FILE.name + ".tmp")
    tmp.write_text(json.dumps(entry))
    os.replace(tmp, BRANCH_FILE)


def rate_limit() -> None:
    """At most one branch deploy per APPLY_INTERVAL: refused (not queued) inside the window, with the wait."""
    try:
        last = float(APPLY_FILE.read_text())
    except (OSError, ValueError):
        last = 0.0
    wait = last + APPLY_INTERVAL - time.time()
    if wait > 0:
        raise RuntimeError(f"a branch was deployed a moment ago: wait {int(wait) + 1} s and deploy again")
    APPLY_FILE.parent.mkdir(parents=True, exist_ok=True)
    APPLY_FILE.write_text(str(time.time()))


def apply_branch(branch, want) -> None:
    if not branch_offered(branch):  # before the guard, git or docker
        shown = branch[:60] if isinstance(branch, str) else "that"
        raise RuntimeError(f"{shown} isn't a branch this hub may deploy: only branches named {BRANCH_PREFIX}... are offered"
                           if BRANCH_PREFIX else "that isn't a branch name this updater will deploy")
    guard()
    want = want if isinstance(want, str) else ""
    heads = remote_heads()  # fresh: the page's list may be old
    if branch not in heads:
        raise RuntimeError(f"{branch} isn't a branch of the repo (any more): list the branches again")
    git("fetch", "--quiet", "--no-tags", "--force", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", timeout=300)
    tip = git("rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}")
    if not SHA_RE.fullmatch(want) or want != tip:
        raise RuntimeError(f"{branch} is at {tip[:7]}, not {want[:7]}: list the branches again and pick it again")
    check_min_base(tip)
    status["track"] = TRACK
    if tip == deployed(DEPLOY):
        record_branch(branch, tip)
        step("idle", "already running that version")
        return
    check_compose(tip)
    rate_limit()
    old_sha = deployed(DEPLOY)
    before = {"branch": running_branch(old_sha), "sha": old_sha}
    deploy(tip)
    if status.get("state") == "done":
        record_branch(branch, tip, before)
        status["running"] = commit(tip)
        step("done", f"running {branch} at {tip[:7]}")


# ---------- a dev hub running its branch's updater ----------
# A dev hub can try a branch's updater.py before it is released. Only this script, as released, installs that copy,
# and only when the request asks for it AND the commit carries an SSH signature by a key listed in
# ~/.config/hiroba-updater/maintainers on the host. The request is written by the dev hub's container, which runs
# branch code, so the signature is the lock and the request's tick is not. Every deploy, rollback and channel change
# stays here; the copy runs the other requests, and the deploy it was installed for. It runs as this user, outside
# any container: the signature says who wrote it, not that it is safe.

SSH_SIG = "-----BEGIN SSH SIGNATURE-----"
COPY_ACTIONS = ("check", "branches", "copy", "test")


def dev_dir() -> Path:
    return SHARE_DIR / "dev" / HUB_NAME


def dev_marker() -> dict:
    try:
        d = json.loads((dev_dir() / "from.json").read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def host_sum() -> str:
    try:
        return hashlib.sha256(HOST_UPDATER.read_bytes()).hexdigest()
    except OSError:
        return ""


def drop_dev_updater(why: str) -> None:
    if HUB is None or not dev_dir().exists():
        return
    shutil.rmtree(dev_dir(), ignore_errors=True)
    log(f"removed the branch's updater: {why}")


def keys_sum() -> str:
    path = maintainers()
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest() if path else ""
    except OSError:
        return ""


def dev_updater() -> Path | None:
    """This dev hub's copy, if what it was installed for still holds: the same host updater, the same maintainer
    list (a removed key must take its copy with it), the Branch channel, and its commit running."""
    if HUB is None or not HUB["dev"] or not dev_dir().exists():
        return None
    copy = dev_dir() / "updater.py"
    mark = dev_marker()
    why = ""
    if not copy.is_file() or not host_sum() or mark.get("host") != host_sum():
        why = "the host updater was replaced since"
    elif not keys_sum() or mark.get("keys") != keys_sum():
        why = "the maintainer list changed since"
    elif TRACK != "branch" or not mark.get("sha") or mark.get("sha") != deployed(DEPLOY):
        why = "the hub no longer runs the commit it came with"
    if why:
        drop_dev_updater(why)
        return None
    return copy


def maintainers() -> Path | None:
    """The host's list of keys that may sign a branch updater (ssh allowed_signers format), if it is a plain file
    only this user can write. No hub mounts this folder."""
    path = CONFIG_DIR / "maintainers"
    try:
        _safe_stat(CONFIG_DIR, True)
        _safe_stat(path, False)
        return path if path.stat().st_size else None
    except (OSError, ConfigError):
        return None


def signed_by_maintainer(tip: str) -> bool:
    """Whether `tip`, or an annotated tag on it, has an SSH signature by a listed key. A PGP signature never counts:
    git would check it against this user's keyring, not the list (GitHub signs its own merges that way)."""
    keys = maintainers()
    if keys is None:
        return False
    # git picks the verifier from the signature itself, so the others are turned off, not just left unasked
    cmd = ["git", "-C", str(SRC), "-c", "gpg.format=ssh", "-c", f"gpg.ssh.allowedSignersFile={keys}",
           "-c", "gpg.ssh.program=ssh-keygen", "-c", "gpg.program=false", "-c", "gpg.openpgp.program=false",
           "-c", "gpg.x509.program=false"]

    def out(*args):
        return subprocess.run([*cmd, *args], capture_output=True, text=True, errors="replace", timeout=60)

    head = out("cat-file", "commit", tip).stdout.split("\n\n", 1)[0]
    # exactly one signature header, and SSH: git would verify the first of several
    sigs = [line for line in head.split("\n") if line.startswith("gpgsig")]
    if sigs == [f"gpgsig {SSH_SIG}"] and out("verify-commit", tip).returncode == 0:
        return True
    git("fetch", "--quiet", "--no-tags", "--force", "--prune", "origin", "+refs/tags/*:refs/devtags/*", timeout=300)
    for ref in out("for-each-ref", "--points-at", tip, "--format=%(refname)", "refs/devtags").stdout.split():
        tag = out("cat-file", "tag", ref)
        last = tag.stdout[max(tag.stdout.rfind("-----BEGIN "), 0):]  # the block git verifies
        if (tag.returncode == 0 and tag.stdout.startswith(f"object {tip}\n") and last.startswith(SSH_SIG)
                and out("verify-tag", ref).returncode == 0):
            return True
    return False


def mark_updater_changes(branches: list) -> None:
    """On a dev hub, say which listed branches ship an updater.py that differs from the host's, so the page can
    offer it. This fetches the listed branches; nothing in them runs."""
    if HUB is None or not HUB["dev"] or not HOST_UPDATER.is_file() or not branches:
        return
    try:
        specs = [f"+refs/heads/{b['name']}:refs/remotes/origin/{b['name']}" for b in branches]
        git("fetch", "--quiet", "--no-tags", "--force", "origin", *specs, timeout=300)
        host = HOST_UPDATER.read_bytes()
        for b in branches:
            blob = git_blob(f"refs/remotes/origin/{b['name']}", f"{SUB}/updater/updater.py")
            b["updater"] = bool(blob) and blob != host
    except Exception as e:  # the list matters more than the box
        log(f"couldn't compare the branches' updaters: {type(e).__name__}")


def install_dev_updater(branch, want) -> str:
    """Put the branch's updater.py aside for this dev hub and return the commit. Raises with why it won't."""
    if TRACK != "branch" or not branch_offered(branch):
        raise RuntimeError("only a branch this hub may deploy can supply one")
    if maintainers() is None:
        raise RuntimeError(f"no maintainer key is listed in {CONFIG_DIR / 'maintainers'} on the host")
    git("fetch", "--quiet", "--no-tags", "--force", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", timeout=300)
    tip = git("rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}")
    if not isinstance(want, str) or want != tip:
        raise RuntimeError(f"{branch} has moved: list the branches again")
    if not signed_by_maintainer(tip):
        raise RuntimeError(f"{tip[:7]} isn't signed by a listed maintainer")
    blob = git_blob(tip, f"{SUB}/updater/updater.py")
    if not blob or len(blob) > 2_000_000:
        raise RuntimeError(f"there's no updater.py in {tip[:7]}")
    if b"HIROBA_DEV_COPY" not in blob:  # an older script would not take the request from us
        raise RuntimeError("its updater is too old to run this way")
    dev_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    (dev_dir() / "updater.py").write_bytes(blob)
    (dev_dir() / "from.json").write_text(json.dumps({"sha": tip, "branch": branch, "host": host_sum(), "keys": keys_sum()}))
    if not run_dev_copy(["--probe"]):
        drop_dev_updater("it didn't start")
        raise RuntimeError("its updater doesn't start")
    log(f"this hub now uses the updater of {branch} at {tip[:7]}")
    return tip


def run_dev_copy(args: list, request: str | None = None) -> bool:
    """Run the copy under our lock and wait. It writes status.json itself, so reload it. False if it failed."""
    global status
    env = {**os.environ, "HIROBA_UPDATER_LOCK_HELD": "1", "HIROBA_DEV_COPY": "1"}
    try:
        r = subprocess.run([sys.executable, str(dev_dir() / "updater.py"), "--hub", HUB_NAME, *args], env=env,
                           input=request or "", capture_output=True, text=True, timeout=5400)
        ok, tail = r.returncode == 0, r.stderr.strip().splitlines()[-8:]
    except (OSError, subprocess.SubprocessError) as e:
        ok, tail = False, [type(e).__name__]
    status = load_status() or status
    if not ok:
        for line in tail:
            log("  " + line)
    return ok


# ---------- the host config, and what keeps every hub off every other ----------
# ~/.config/hiroba-updater/<name>.json is written only by install.sh. The hub's container can't reach it
# (never mounted), and nothing in a request can change a value in it. Everything is validated on load: a
# value that fails stops the updater before it touches git, rsync or docker.

class ConfigError(Exception):
    pass


HUB_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,20}")
SAFE_PATH_RE = re.compile(r"/[A-Za-z0-9._@+/-]+")  # no spaces, quotes, $, %, newlines: safe in units, .env and argv
PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
CONTAINER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
IMAGE_RE = re.compile(r"[a-z0-9][a-z0-9_./-]{0,60}(?::[A-Za-z0-9_.-]{1,40})?")
MIN_BASE_RE = re.compile(r"v[0-9][0-9A-Za-z.-]{0,30}")
CONFIG_KEYS = frozenset(("name", "dev", "port", "src", "deploy", "data", "config_dir", "project", "container", "image",
                         "test_image", "allow_channels", "min_base", "copy_from", "supplies_updater", "git_ssh_command",
                         "state", "allow_compose_changes", "branch_prefix", "run_tests"))


def valid_hub_name(name, allow_default: bool = False) -> bool:
    """A hub name an installer may create, or (allow_default) the name of the default hub's config file.
    `test`, `updater` and `*-test` are refused: they would collide with the derived image names."""
    if not isinstance(name, str) or not HUB_NAME_RE.fullmatch(name):
        return False
    if name == "default":
        return allow_default
    return name not in ("test", "updater") and not name.endswith("-test")


def default_names(home: Path = HOME) -> dict:
    """What the default hub is called: the names a named hub must never use."""
    return {"project": "container", "container": "hiroba", "image": "hiroba:latest", "test_image": "hiroba-test",
            "src": home / "hiroba-src", "deploy": home / "hiroba-server", "data": home / "drafts",
            "config_dir": home / ".config" / "hiroba", "state": home / ".cache" / "hiroba-updater"}


def derived_names(name: str, home: Path = HOME) -> dict:
    """What a hub called `name` is called by default (the default hub keeps today's names)."""
    if name == "default":
        return default_names(home)
    return {"project": f"hiroba-{name}", "container": f"hiroba-{name}", "image": f"hiroba-{name}:latest",
            "test_image": f"hiroba-{name}-test", "src": home / f"hiroba-{name}-src", "deploy": home / f"hiroba-{name}-server",
            "data": home / f"drafts-{name}", "config_dir": home / ".config" / f"hiroba-{name}",
            "state": home / ".local" / "state" / "hiroba-updater" / name}


def _path_value(raw: dict, key: str, home_real: Path, required: bool = True) -> str:
    v = raw.get(key, "")
    if v == "" and not required:
        return ""
    if not isinstance(v, str) or not SAFE_PATH_RE.fullmatch(v) or "//" in v or v.endswith("/") \
            or any(part in ("", ".", "..") for part in v.split("/")[1:]):
        raise ConfigError(f"{key} must be an absolute path made of letters, digits and . _ @ + - /")
    real = Path(os.path.realpath(v))  # symlinks resolved: a link can't carry a path out of the home folder
    if real == home_real or home_real not in real.parents:
        raise ConfigError(f"{key} ({v}) isn't inside {home_real}")
    return str(real)


def _text_value(raw: dict, key: str, pattern, default: str) -> str:
    v = raw.get(key, default)
    if not isinstance(v, str) or not pattern.fullmatch(v):
        raise ConfigError(f"{key} isn't a valid value")
    return v


def validate_config(raw, name: str, home: Path = HOME) -> dict:
    """The host config as a normalized dict, or ConfigError. Paths come back resolved and inside `home`."""
    if not isinstance(raw, dict):
        raise ConfigError("the config isn't a JSON object")
    unknown = sorted(str(k)[:40] for k in set(raw) - CONFIG_KEYS)
    if unknown:
        raise ConfigError("unknown key(s): " + ", ".join(unknown))
    if raw.get("name") != name:
        raise ConfigError(f"name must be {name!r}")
    home_real = Path(os.path.realpath(home))
    d = derived_names(name, home_real)
    out: dict = {"name": name}
    for key, default in (("dev", False), ("supplies_updater", None), ("allow_compose_changes", False), ("run_tests", None)):
        v = raw.get(key, default)
        if key in ("supplies_updater", "run_tests") and v is None:
            v = not out["dev"]  # a real hub supplies the updater and tests every deploy; a dev hub does neither
        if not isinstance(v, bool):
            raise ConfigError(f"{key} must be true or false")
        out[key] = v
    out["supplies_updater"] = out["supplies_updater"] and not out["dev"]  # a dev clone may point at a fork
    port = raw.get("port")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ConfigError("port must be a number from 1 to 65535")
    out["port"] = port
    for key in ("src", "deploy", "data", "config_dir", "state"):
        out[key] = _path_value({key: raw.get(key, str(d[key]))}, key, home_real)
    out["project"] = _text_value(raw, "project", PROJECT_RE, d["project"])
    out["container"] = _text_value(raw, "container", CONTAINER_RE, d["container"])
    out["image"] = _text_value(raw, "image", IMAGE_RE, d["image"])
    out["test_image"] = _text_value(raw, "test_image", IMAGE_RE, d["test_image"])
    ac = raw.get("allow_channels", ["releases"])
    if not isinstance(ac, list) or any(c not in CHANNELS for c in ac):
        raise ConfigError("allow_channels must be a list of releases, main, branch")
    out["allow_channels"] = [c for c in CHANNELS if c == "releases" or c in ac]  # releases is always allowed
    mb = raw.get("min_base", "")
    if mb != "" and not (isinstance(mb, str) and MIN_BASE_RE.fullmatch(mb)):
        raise ConfigError("min_base isn't a version tag")
    out["min_base"] = mb
    # Never empty here: "any branch" is reachable only through the environment form.
    out["branch_prefix"] = _text_value(raw, "branch_prefix", BRANCH_PREFIX_RE, DEFAULT_BRANCH_PREFIX)
    out["copy_from"] = _path_value(raw, "copy_from", home_real, required=False)
    g = raw.get("git_ssh_command", "")
    if not isinstance(g, str) or len(g) > 300 or any(ord(c) < 32 or ord(c) == 127 for c in g):
        raise ConfigError("git_ssh_command isn't a single printable line")
    out["git_ssh_command"] = g
    return out


def _safe_stat(path: Path, want_dir: bool) -> None:
    st = os.lstat(path)  # lstat: a symlink is refused, not followed
    if not (stat.S_ISDIR(st.st_mode) if want_dir else stat.S_ISREG(st.st_mode)):
        raise ConfigError(f"{path} isn't a plain {'folder' if want_dir else 'file'}")
    if st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise ConfigError(f"{path} must be owned by this user and not writable by anyone else")


def read_config(name: str, home: Path = HOME) -> dict:
    if not valid_hub_name(name, allow_default=True):
        raise ConfigError(f"{name!r} isn't a hub name")
    cfgdir = Path(home) / ".config" / "hiroba-updater"
    path = cfgdir / f"{name}.json"
    try:
        _safe_stat(cfgdir, True)
        _safe_stat(path, False)
        with open(path) as f:
            raw = json.loads(f.read(200_000))
    except (OSError, ValueError) as e:
        raise ConfigError(f"can't read {path}: {type(e).__name__}") from None
    try:
        return validate_config(raw, name, home)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None


def load_registry(home: Path = HOME) -> dict:
    """{name: config} of every registered hub. One unreadable or invalid file refuses the lot: a neighbour
    that can't be read can't be checked against."""
    cfgdir = Path(home) / ".config" / "hiroba-updater"
    try:
        names = sorted(os.listdir(cfgdir))
    except OSError:
        return {}
    return {f[:-5]: read_config(f[:-5], home) for f in names if f.endswith(".json")}  # backup-... folders are skipped


def overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def hub_paths(cfg: dict) -> dict:
    deploy, data = Path(cfg["deploy"]), Path(cfg["data"])
    return {"src": Path(cfg["src"]), "deploy": deploy, "deploy.prev": deploy.with_name(deploy.name + ".prev"),
            "deploy.swap": deploy.with_name(deploy.name + ".swap"), "data": data,
            "data.before-main": data.with_name(data.name + ".before-main"),
            "data.before-branch": data.with_name(data.name + ".before-branch"),
            "config_dir": Path(cfg["config_dir"]), "state": Path(cfg["state"])}


def _image_key(image: str) -> str:
    return image if ":" in image.rsplit("/", 1)[-1] else image + ":latest"


def isolation_problems(cfg: dict, others: dict, home: Path = HOME) -> list:
    """Every way this hub could touch another one (or the host's own files); [] when it can't. Pure: runs nothing."""
    home_real = Path(os.path.realpath(home))
    name, bad = cfg["name"], []
    mine = hub_paths(cfg)
    labels = sorted(mine)
    for i, a in enumerate(labels):  # a hub's own folders must not sit inside each other
        for b in labels[i + 1:]:
            if overlaps(mine[a], mine[b]):
                bad.append(f"{a} ({mine[a]}) and {b} ({mine[b]}) overlap")
    reserved = {"the updater's config folder": home_real / ".config" / "hiroba-updater",
                "the host updater's folder": home_real / ".local" / "share" / "hiroba-updater"}
    for label, p in mine.items():
        for what, r in reserved.items():
            if overlaps(p, r):
                bad.append(f"{label} ({p}) overlaps {what}")
    if name != "default":
        d = default_names(home_real)
        for key in ("project", "container", "test_image"):
            if cfg[key] == d[key]:
                bad.append(f"{key} {cfg[key]!r} is the default hub's")
        if _image_key(cfg["image"]) == _image_key(d["image"]):
            bad.append(f"image {cfg['image']!r} is the default hub's")
        for key in ("src", "deploy", "data", "config_dir", "state"):
            if overlaps(mine[key], Path(d[key])):
                bad.append(f"{key} ({mine[key]}) is, or holds, the default hub's {d[key]}")
    mine_images = {_image_key(cfg["image"]), _image_key(cfg["test_image"])}
    for oname, o in sorted(others.items()):
        if oname == name:
            continue
        for key in ("project", "container", "port"):
            if cfg[key] == o[key]:
                bad.append(f"{key} {cfg[key]!r} is also hub {oname}'s")
        if mine_images & {_image_key(o["image"]), _image_key(o["test_image"])}:
            bad.append(f"an image name is also hub {oname}'s")
        theirs = hub_paths(o)
        for a, pa in mine.items():
            for b, pb in theirs.items():
                if overlaps(pa, pb):
                    bad.append(f"{a} ({pa}) and hub {oname}'s {b} ({pb}) overlap")
    if cfg["dev"] and cfg["copy_from"]:  # copy_from is honoured only on a dev hub, so only then is it checked
        src = Path(cfg["copy_from"])
        for label, p in mine.items():
            if overlaps(src, p):
                bad.append(f"copy_from ({src}) overlaps this hub's {label}")
        for oname, o in sorted(others.items()):
            if oname == name:
                continue
            for label, p in hub_paths(o).items():
                if overlaps(src, p) and not (label == "data" and src == p):
                    bad.append(f"copy_from ({src}) overlaps hub {oname}'s {label}")
        for what, r in reserved.items():
            if overlaps(src, r):
                bad.append(f"copy_from overlaps {what}")
    return bad


def parse_env_text(text: str) -> dict:
    out: dict = {}
    for line in text.splitlines():
        m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if m:
            v = m.group(2)
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            out[m.group(1)] = v
    return out


def env_problems(cfg: dict) -> list:
    """container/.env is a generated convenience for `docker compose` by hand; where it names something it must
    say what the host config says. (A missing line is fine: the environment supplies it.)"""
    try:
        env = parse_env_text((Path(cfg["deploy"]) / "container" / ".env").read_text())
    except OSError:
        return []
    bad = []
    for key, want in (("COMPOSE_PROJECT_NAME", cfg["project"]), ("HIROBA_NAME", cfg["container"]), ("HIROBA_IMAGE", cfg["image"])):
        if key in env and env[key] != want:
            bad.append(f"container/.env {key}={env[key]!r} but the host config says {want!r}")
    if "HIROBA_DEV" in env and (env["HIROBA_DEV"].lower() in ("1", "true", "yes", "on")) != cfg["dev"]:
        bad.append(f"container/.env HIROBA_DEV={env['HIROBA_DEV']!r} disagrees with dev={cfg['dev']}")
    for key, want in (("HIROBA_DATA", cfg["data"]), ("HIROBA_CONFIG_DIR", cfg["config_dir"])):
        if env.get(key) and real_path(env[key], Path(cfg["deploy"]) / "container") != Path(want):
            bad.append(f"container/.env {key}={env[key]!r} but the host config says {want!r}")
    return bad


def hub_guard() -> str:
    """Refuse (raise) unless this hub is isolated from every other registered hub; returns its compose project.
    Run before every compose call and before any request: nothing has been run or changed when it raises."""
    try:
        reg = load_registry(HOME)
    except ConfigError as e:
        raise RuntimeError(f"refusing: {e}") from None
    if reg.get(HUB_NAME) != HUB:
        raise RuntimeError("refusing: the host config changed since this run started: run the updater again")
    bad = isolation_problems(HUB, reg, HOME) + env_problems(HUB)
    if bad:
        raise RuntimeError("refusing: this hub isn't isolated from the others: " + "; ".join(bad))
    return HUB["project"]


COMPOSE_STRIP = ("COMPOSE_PROJECT_NAME", "COMPOSE_FILE", "COMPOSE_PATH_SEPARATOR", "COMPOSE_PROFILES", "COMPOSE_ENV_FILES",
                 "HIROBA_NAME", "HIROBA_IMAGE", "HIROBA_DEV", "HIROBA_CONFIG_DIR", "HIROBA_DATA")


def compose_env() -> dict:
    """The environment of a compose call: ours, minus anything that names a hub, plus this hub's names from the
    host config (compose lets the environment win over container/.env)."""
    env = {k: v for k, v in os.environ.items() if k not in COMPOSE_STRIP}
    env.update(COMPOSE_PROJECT_NAME=HUB["project"], HIROBA_NAME=HUB["container"], HIROBA_IMAGE=HUB["image"],
               HIROBA_DEV="1" if HUB["dev"] else "", HIROBA_CONFIG_DIR=HUB["config_dir"], HIROBA_DATA=HUB["data"])
    return env


def read_channel() -> tuple:
    """(channel, switch_back) from the host-only <state>/channel.json. Missing, unreadable or no longer allowed:
    Releases."""
    default = "releases"
    try:
        d = json.loads((LOCK.parent / "channel.json").read_text())
    except (OSError, ValueError):
        d = {}
    d = d if isinstance(d, dict) else {}
    ch = d.get("channel")
    if ch not in CHANNELS:
        ch = default
    if ch not in ALLOWED:
        ch = "releases"
    return ch, d.get("switch_back") is True and ch == "releases"


def write_channel(channel: str, switch_back: bool) -> None:
    global TRACK, SWITCH_BACK
    LOCK.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    f = LOCK.parent / "channel.json"
    tmp = f.with_name("channel.json.tmp")
    tmp.write_text(json.dumps({"channel": channel, "switch_back": switch_back, "changed": int(time.time())}))
    os.replace(tmp, f)
    TRACK, SWITCH_BACK = channel, switch_back and channel == "releases"


def installed_version() -> tuple:
    """The host updater's release as (major, minor, patch), from the file install.sh or a promotion wrote next to it."""
    try:
        m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", (SHARE_DIR / "updater.version").read_text().strip())
    except OSError:
        m = None
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def configure_hub(name: str) -> None:
    """Switch every module setting from the environment to the host config of hub `name`. The environment's
    HIROBA_SRC, _DEPLOY, _DATA, _TRACK and the rest are then ignored: only the config says."""
    global HUB, HUB_NAME, SRC, DEPLOY, PREV, DATA, DIR, TRACK, MIN_BASE, COPY_FROM, TEST_IMAGE, HEALTH, LOCK
    global BRANCH_FILE, APPLY_FILE, ALLOWED, SWITCH_BACK, HOST_VERSION, BRANCH_PREFIX
    cfg = read_config(name, HOME)
    HUB, HUB_NAME = cfg, name
    SRC, DEPLOY, DATA = Path(cfg["src"]), Path(cfg["deploy"]), Path(cfg["data"])
    PREV = DEPLOY.with_name(DEPLOY.name + ".prev")
    DIR = DATA / ".review" / "update"
    MIN_BASE, TEST_IMAGE = cfg["min_base"], cfg["test_image"]
    BRANCH_PREFIX = cfg["branch_prefix"]
    COPY_FROM = cfg["copy_from"] if cfg["dev"] else ""
    HEALTH = f"http://127.0.0.1:{cfg['port']}/login"
    LOCK = Path(cfg["state"]) / "lock"
    BRANCH_FILE, APPLY_FILE = LOCK.parent / "branch.json", LOCK.parent / "last-apply"
    ALLOWED = list(cfg["allow_channels"])
    TRACK, SWITCH_BACK = read_channel()
    HOST_VERSION = ".".join(map(str, installed_version())) if (SHARE_DIR / "updater.version").is_file() else ""
    if cfg["git_ssh_command"]:
        os.environ["GIT_SSH_COMMAND"] = cfg["git_ssh_command"]


# ---------- what keeps the dev hub off the real one (the environment form, without --hub) ----------
# The dev hub's isolation (container, image, project, config folder, data folder) lives in its hand-written
# container/.env. A missing line would make a dev `stop` stop the real hub, a dev `up` replace its container, or
# mount the real config folder into dev. So in branch mode every compose call is preceded by this check.

def read_env(folder: Path) -> dict:
    """container/.env as compose reads it (KEY=VALUE lines, optional quotes), the process environment on top."""
    out: dict = {}
    try:
        text = (folder / "container" / ".env").read_text()
    except OSError:
        text = ""
    for line in text.splitlines():
        m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if m:
            v = m.group(2)
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            out[m.group(1)] = v
    for k in ("COMPOSE_PROJECT_NAME", "HIROBA_NAME", "HIROBA_IMAGE", "HIROBA_DEV", "HIROBA_CONFIG_DIR", "HIROBA_DATA"):
        if os.environ.get(k):
            out[k] = os.environ[k]
    return out


def real_path(value: str, base: Path) -> Path:
    value = value.replace("${HOME}", str(HOME)).replace("$HOME", str(HOME))
    p = Path(value).expanduser()
    return (p if p.is_absolute() else base / p).resolve()


def dev_guard() -> str:
    """Refuse (raise) unless this dev folder cannot touch the real hub; returns the compose project name.
    Nothing has been run or changed when it raises."""
    env = read_env(DEPLOY)
    bad = []
    project = env.get("COMPOSE_PROJECT_NAME", "")
    if not project or project == "container" or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project):
        bad.append("COMPOSE_PROJECT_NAME must be set to the dev project's own name (not 'container')")
    if env.get("HIROBA_NAME", "") in ("", "hiroba"):
        bad.append("HIROBA_NAME must be set to the dev container's own name (not 'hiroba')")
    if env.get("HIROBA_IMAGE", "") in ("", "hiroba", "hiroba:latest"):
        bad.append("HIROBA_IMAGE must be set to the dev image's own name (not 'hiroba:latest')")
    if env.get("HIROBA_DEV", "").lower() not in ("1", "true", "yes", "on"):
        bad.append("HIROBA_DEV=1 must be set")
    cfg = env.get("HIROBA_CONFIG_DIR", "")
    if not cfg or real_path(cfg, DEPLOY / "container") == real_path("~/.config/hiroba", HOME):
        bad.append("HIROBA_CONFIG_DIR must be set to the dev hub's own config folder (not ~/.config/hiroba)")
    data = env.get("HIROBA_DATA", "")
    if not data or real_path(data, DEPLOY / "container") != DATA.resolve() or DATA.resolve() == real_path("~/drafts", HOME):
        bad.append(f"HIROBA_DATA must be set to the dev drafts folder {DATA} (never the real hub's)")
    prod = PROD_DEPLOY.expanduser().resolve()
    here = DEPLOY.resolve()
    if here in (prod, prod.with_name(prod.name + ".prev")):
        bad.append(f"the deploy folder {DEPLOY} is the real hub's")
    if overlaps(DATA.resolve(), prod) or overlaps(DATA.resolve(), here):
        bad.append("the dev drafts folder overlaps a server folder")
    if bad:
        raise RuntimeError("refusing: container/.env of the dev hub isn't isolated from the real hub: " + "; ".join(bad))
    return project


def prod_project() -> str:
    """The compose project of the real hub: what compose would pick itself (the environment, container/.env,
    else the folder name `container`), passed explicitly so the file's `name:` isn't what decides it."""
    return read_env(DEPLOY).get("COMPOSE_PROJECT_NAME") or "container"


def container_name() -> str:
    if HUB is not None:
        return HUB["container"]
    return read_env(DEPLOY).get("HIROBA_NAME") or "hiroba"


def guard() -> str:
    """The isolation check that runs before any docker call; returns the compose project name."""
    if HUB is not None:
        return hub_guard()
    return dev_guard() if TRACK == "branch" else prod_project()


def compose(folder: Path, *args, timeout: int = 1200) -> str:
    project = guard()
    return run(["docker", "compose", "-p", project, "-f", "container/compose.yml", *args], cwd=folder, timeout=timeout,
               env=compose_env() if HUB is not None else None)


def check_min_base(tip: str) -> None:
    """The tip must contain HIROBA_MIN_BASE, so a stale branch (with an older compose file that would
    collide with the real hub's container) is refused."""
    if not MIN_BASE:
        return
    if not re.fullmatch(r"v[0-9][0-9A-Za-z.-]{0,30}", MIN_BASE):
        raise RuntimeError("HIROBA_MIN_BASE isn't a version tag")
    ref = f"refs/tags/{MIN_BASE}^{{commit}}"
    # Fetched every time, not only when missing: a branch deploy fetches no tags, so a tag that moved (a history
    # rewrite) stayed at its old commit here and refused every branch. Offline, the copy here is used.
    git("fetch", "--quiet", "origin", f"+refs/tags/{MIN_BASE}:refs/tags/{MIN_BASE}", timeout=120, check=False)
    if not ancestor(git("rev-parse", "--verify", ref), tip):
        raise RuntimeError(f"that branch doesn't contain {MIN_BASE}: merge main into it first")


# What the copy leaves out, and leaves alone on the dev side (rsync protects excluded paths from --delete):
# the dev hub's own passcode and sessions, its device bindings, push subscriptions and keys, the updater's
# request and status (a copied request.json would start the dev updater), the polls file, a local reference
# database, the push watcher's cursor, and half-written temp files. And no production key material (design 8.6): the
# real hub's keys.json (wrapped keys, useless alone, but never the dev hub's to hold), the clicks it queued for its own
# unlock, and its space sorting. The dev hub makes a throwaway key of its own to try encryption.
COPY_EXCLUDES = ["/.review/reviewer.json", "/.review/devices.json", "/.review/push.json", "/.review/vapid.json",
                 "/.review/update/", "/.review/polls.json", "/.review/reference.sqlite3*", "/.watch_cursor", "*.tmp",
                 "/.review/keys.json", "/.review/ref_pending.jsonl", "/.review/space_sort.json", "/.review/local-agent/"]


def sync_cards() -> None:
    """Refresh the dev hub's drafts folder from the real hub's. The real folder is only ever rsync's
    source: no --remove-source-files, no hard links (an append on the copy must not reach the original)."""
    src = Path(COPY_FROM).expanduser().resolve()
    dst = DATA.resolve()
    if not src.is_dir():
        raise RuntimeError(f"{COPY_FROM} isn't a folder")
    if src == dst or src in dst.parents or dst in src.parents:
        raise RuntimeError("the folder to copy from and the dev folder are the same or inside each other: refusing")
    step("copying", f"copying the cards from {src}")
    compose(DEPLOY, "stop", timeout=300)
    excl = [a for e in COPY_EXCLUDES for a in ("--exclude", e)]
    run(["rsync", "-a", "--delete", "--safe-links", *excl, f"{src}/", f"{dst}/"], timeout=1800)


def copy_cards() -> None:
    guard()
    if not COPY_FROM:
        raise RuntimeError("this hub's host config has no copy_from: there is nothing to copy from" if HUB is not None
                           else "HIROBA_COPY_FROM isn't set: there is nothing to copy from")
    if not (DEPLOY / "container" / "compose.yml").is_file():
        raise RuntimeError("no dev hub deployed yet")
    sync_cards()
    try:
        compose_up(DEPLOY, build=False)
    except RuntimeError:
        raise RuntimeError("the dev hub didn't start without a build: its image may be missing; deploy a branch instead")
    step("health", "waiting for the hub to answer")
    if not healthy():
        raise RuntimeError(f"the hub didn't answer within {HEALTH_WAIT} s after the copy")
    step("done", "copied the cards again")


def prune_images() -> None:
    """Drop the dangling images this project's builds leave behind (never anything the real hub owns)."""
    project = guard()
    run(["docker", "image", "prune", "-f", "--filter", f"label=com.docker.compose.project={project}"], check=False)


def healthy() -> bool:
    end = time.time() + HEALTH_WAIT
    while time.time() < end:
        try:
            with urllib.request.urlopen(HEALTH, timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(2)
    return False


@contextlib.contextmanager
def build_lock(wait: float | None = None):
    """One image build at a time on the machine: prod's and dev's updaters share this lock. Blocks, or with
    `wait` gives up after that many seconds and yields False (the caller goes on without it)."""
    BUILD_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(BUILD_LOCK, "w") as f:
        got = True
        if wait is None:
            fcntl.flock(f, fcntl.LOCK_EX)
        else:
            end = time.time() + wait
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.time() >= end:
                        got = False
                        break
                    time.sleep(min(0.2, max(0.01, end - time.time())))
        yield got


def compose_up(folder: Path, build: bool = True, lock_wait: float | None = None) -> None:
    """`up -d --build` under the build lock; `build=False` is `up -d --no-build` (it fails if the image is
    missing rather than building unlocked). A rollback passes lock_wait: it goes on without the lock after that."""
    if not build:
        compose(folder, "up", "-d", "--no-build")
        return
    with build_lock(lock_wait) as got:
        if not got:
            log(f"the build lock is still held after {lock_wait:g} s; restoring without it (the previous version matters more)")
        compose(folder, "up", "-d", "--build")


def copy_tree(src: Path, dst: Path, keep_host_files: bool) -> None:
    excl = []
    for k in (KEEP + [MARK] if keep_host_files else []):
        excl += ["--exclude", k]
    run(["rsync", "-a", "--checksum", "--delete", "--exclude", "__pycache__", *excl, f"{src}/", f"{dst}/"])


def plain(tree: Path, rel: str) -> Path:
    """tree/rel, refused when it or a folder above it is a link: the host reads these files from code that isn't
    trusted, and a link would make it read one of its own."""
    path = tree / rel
    if os.path.realpath(path) != os.path.join(os.path.realpath(tree), os.path.normpath(rel)):
        raise RuntimeError(f"refusing to run the tests: {rel} is, or is under, a symbolic link")
    return path


def tests_for(tree: Path) -> list:
    """The tests to run for the tree about to be deployed: its updater/tests.txt (one path per line, # for
    comments), else the built-in list. This script is the deployed (old) copy, so the new version names its own."""
    try:
        lines = plain(tree, f"{SUB}/updater/tests.txt").read_text().splitlines()
    except OSError:
        return TESTS
    found = [l.strip() for l in lines if l.strip() and not l.lstrip().startswith("#")]
    if not all(re.fullmatch(r"tests/\w+\.py", t) for t in found):  # they end up on a command line and in the log
        raise RuntimeError("refusing to run the tests: updater/tests.txt may only name tests/<name>.py files")
    return found or TESTS


def failed_tests(err: Exception) -> str:
    """The names on unittest's FAIL: and ERROR: lines in a failed run's output, at most five of them ("" if none)."""
    names = list(dict.fromkeys(re.findall(r"^(?:FAIL|ERROR): (\w+)", getattr(err, "output", ""), re.M)))
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return ", ".join(names[:5]) + more


def test(tip: str) -> str | None:
    """Run the tests for `tip`; a second run rules out a one-off. Returns None when the first run passed, else what
    failed in it (maybe ""). Raises when both runs fail."""
    step("testing", f"running the tests for {tip[:7]} in a throwaway container")
    with tempfile.TemporaryDirectory(prefix="hiroba-test-") as tmp:
        tree = Path(tmp) / "src"
        tree.mkdir()
        arch = subprocess.run(["git", "-C", str(SRC), "archive", tip], capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(tree)], input=arch, check=True)
        mods = [t.replace("/", ".")[:-3] for t in tests_for(tree)]
        dockerfile = plain(tree, f"{SUB}/container/Dockerfile.test")
        with build_lock():  # only the image build; the test runs below can take half an hour and don't need it
            run(["docker", "build", "-q", "-t", TEST_IMAGE, "-f", dockerfile, tree / SUB / "container"],
                timeout=1200)
        # A tree with tests/run.py (0.23.0 on) runs them several at a time, one worker per CPU, from bytecode compiled
        # once outside the tree; an older tree, one at a time. The runner is the tree's own, like its tests: it runs in
        # the same throwaway container with no network.
        runner = ["python3", "tests/run.py", *mods] if (tree / "tests" / "run.py").is_file() else ["python3", "-m", "unittest", *mods]
        cmd = ["docker", "run", "--rm", "--network", "none", "-e", "PYTHONDONTWRITEBYTECODE=1", "-v", f"{tree}:/src",
               "-w", "/src", TEST_IMAGE, *runner]
        try:
            run(cmd, timeout=1800)
        except RuntimeError as first:
            # One retry: a timing-sensitive test can fail once on a busy Pi. A real break fails twice.
            log("tests failed; running them once more to rule out a one-off")
            run(cmd, timeout=1800)
            return failed_tests(first)
    return None


def run_tests_now() -> None:
    """A dev hub's `test` request: the tests for what runs, and nothing is switched. Nothing in the request is used."""
    guard()
    sha = deployed(DEPLOY)
    if not sha:
        raise RuntimeError("nothing is recorded as running, so there is nothing to test")
    try:
        once = test(sha)
    except RuntimeError as e:
        names = failed_tests(e)
        raise RuntimeError(f"tests failed for {sha[:7]}: {names}" if names else str(e)) from None
    flaky = "" if once is None else f", but the first run failed: {once or 'see the log'}"
    step("done", f"tests passed for {sha[:7]}{flaky}")


def apply(want: str, allow_non_ff: bool = False) -> None:
    tip = check()
    where = f"the latest release ({status['latest'].get('tag')})" if TRACK == "releases" else BRANCH
    if not want or not tip.startswith(want):
        raise RuntimeError(f"{where} is at {tip[:7]}, not {want[:7]}: check again and pick the new version")
    if not status["latest"]["fast_forward"]:
        # One non-fast-forward is allowed: coming back to Releases from a commit that isn't an ancestor of the tag.
        if not (allow_non_ff and SWITCH_BACK and status["latest"].get("switch_back")):
            raise RuntimeError(f"{where} isn't a fast-forward of what runs (history was rewritten?): deploy by hand")
    if tip == deployed(DEPLOY):
        step("idle", "already running that version")
        return
    if TRACK != "releases":
        check_min_base(tip)
        check_compose(tip)
    deploy(tip)
    if status.get("state") == "done" and SWITCH_BACK:
        write_channel("releases", False)  # back on a release: the one-off permission is spent


def deploy(tip: str) -> None:
    """Tests, a kept copy of what runs, the switch, the health check and the rollback. Shared by both channels.
    A dev hub skips the tests unless its host config sets run_tests: it exists to try code that may be broken,
    holds only a copy of the cards, and still gets the health check and the rollback below."""
    if HUB is None or HUB["run_tests"]:
        test(tip)
    else:
        log(f"not running the tests for {tip[:7]}: a dev hub (set run_tests in its host config to run them)")
    step("switching", f"switching the hub to {tip[:7]}")
    # Only snapshot a deploy that actually answers as the rollback target: a broken running version
    # must not overwrite a known-good .prev. If it isn't healthy, keep the existing .prev instead.
    if healthy():
        copy_tree(DEPLOY, PREV, keep_host_files=False)  # the running version, .env and marker included
    elif not PREV.exists():
        raise RuntimeError("the running hub isn't answering and there's no previous copy to fall back to; deploy by hand")
    else:
        log("the running hub isn't answering; keeping the existing previous copy as the rollback target")
    git("checkout", "--quiet", "--detach", tip)
    try:
        # Inside the rollback try: a mid-copy failure (killed, out of disk) now rolls back instead of
        # leaving a half-old/half-new deploy.
        copy_tree(SRC / SUB, DEPLOY, keep_host_files=True)
        (DEPLOY / MARK).write_text(tip + "\n")
        if COPY_FROM and (HUB is not None or TRACK == "branch"):  # a dev hub with a copy source, on any channel
            sync_cards()  # after the tests, before the new hub starts
        compose_up(DEPLOY)
        step("health", "waiting for the hub to answer")
        if not healthy():
            raise RuntimeError(f"the new hub didn't answer within {HEALTH_WAIT} s")
    except Exception as e:
        log(f"rolling back: {e}")
        restore()
        status["running"], status["previous"] = commit(deployed(DEPLOY)), commit(deployed(PREV))
        step("rolled-back", f"{tip[:7]} didn't come up ({e}); back on {deployed(DEPLOY)[:7] or 'the previous version'}")
        return
    status["running"], status["previous"] = commit(tip), commit(deployed(PREV))
    if isinstance(status.get("latest"), dict):
        status["latest"]["commits"] = []
    if TRACK == "branch":
        prune_images()
    step("done", f"running {tip[:7]}")


def restore() -> None:
    status["state"] = "rolling-back"
    prev_sha = deployed(PREV)
    # Keep the host-only files (container/.env) and don't let rsync clobber the marker, same as the
    # forward path; then stamp the marker to the version actually restored. Overwriting the live .env
    # with a stale one from an older previous copy could break the container's secrets/config.
    copy_tree(PREV, DEPLOY, keep_host_files=True)
    if prev_sha:
        (DEPLOY / MARK).write_text(prev_sha + "\n")
    compose_up(DEPLOY, lock_wait=ROLLBACK_LOCK_WAIT)
    if not healthy():
        raise RuntimeError(f"the previous version didn't answer either: look at `docker logs {container_name()}`")


def rollback() -> None:
    if HUB is not None or TRACK == "branch":
        guard()
    if not PREV.exists():
        raise RuntimeError("no previous version kept")
    step("rolling-back", f"going back to {deployed(PREV)[:7] or 'the previous version'}")
    swap = DEPLOY.with_name(DEPLOY.name + ".swap")
    copy_tree(DEPLOY, swap, keep_host_files=False)
    try:
        restore()
    finally:
        copy_tree(swap, PREV, keep_host_files=False)
        shutil.rmtree(swap, ignore_errors=True)
    if TRACK == "branch":
        status["branch"] = running_branch(deployed(DEPLOY))
    status["running"], status["previous"] = commit(deployed(DEPLOY)), commit(deployed(PREV))
    step("done", f"rolled back; running {deployed(DEPLOY)[:7] or 'the previous version'}")


def git_blob(ref: str, path: str) -> bytes | None:
    r = subprocess.run(["git", "-C", str(SRC), "show", f"{ref}:{path}"], capture_output=True)
    return r.stdout if r.returncode == 0 else None


def releases_in(*merged_into: str) -> list:
    """The vX.Y.Z tags that every one of the given refs contains, highest first."""
    sets = []
    for ref in merged_into:
        out = subprocess.run(["git", "-C", str(SRC), "tag", "-l", "v[0-9]*", "--sort=-v:refname", "--merged", ref],
                             capture_output=True, text=True).stdout.split()
        sets.append(out)
    return [t for t in sets[0] if all(t in other for other in sets[1:]) and len(t[1:].split(".")) == 3
            and all(p.isdigit() for p in t[1:].split("."))]


def check_compose(tip: str) -> None:
    """Off Releases, a tree's container/compose.yml must be byte-identical to a released one: a branch's compose
    file can mount any host folder into a container that runs with the user's rights. The baselines are the newest
    release on main and the newest release the tree itself contains. Hub mode only, and `allow_compose_changes`
    in the host config turns it off."""
    if HUB is None or TRACK == "releases" or HUB["allow_compose_changes"]:
        return
    path = f"{SUB}/container/compose.yml"
    want = git_blob(tip, path)
    if want is None:
        raise RuntimeError("that tree has no container/compose.yml")
    git("fetch", "--quiet", "--tags", "--force", "origin", BRANCH, timeout=120)
    baselines = set()
    for tags in (releases_in(f"origin/{BRANCH}"), releases_in(f"origin/{BRANCH}", tip)):
        if tags:
            baselines.add(git_blob(tags[0], path))
    if want not in baselines:
        raise RuntimeError("its container/compose.yml differs from the released one (a compose file can mount host folders): "
                           "set allow_compose_changes in this hub's host config to deploy it anyway")


def snapshot_review(to: str) -> None:
    """Before a real hub leaves Releases: a copy of its .review (cards, state, passcode) beside the drafts folder,
    for going back. Refused if .review is anything but a plain folder of ours; links inside are not followed."""
    src = DATA / ".review"
    st = os.lstat(src)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise RuntimeError(f"{src} isn't a plain folder of this user: not snapshotting, not changing channel")
    dst = DATA.with_name(DATA.name + ".before-" + to)
    dst.mkdir(mode=0o700, exist_ok=True)
    os.chmod(dst, 0o700)
    step("snapshot", f"keeping a copy of .review in {dst}")
    (dst / ".review").mkdir(mode=0o700, exist_ok=True)
    run(["rsync", "-rtp", "--no-links", "--delete", "--exclude", "/update/", f"{src}/", f"{dst}/.review/"], timeout=1800)


def change_channel(want) -> None:
    """A channel request. The hub may only ask for one the host config allows ("releases" always). A change
    deploys nothing; it ends in a check, so the page can offer what to deploy next."""
    if HUB is None:
        raise RuntimeError("the channel is fixed by this updater's unit (it was started without --hub)")
    if not isinstance(want, str) or want not in CHANNELS or want not in ALLOWED:
        raise RuntimeError(f"this hub may not use the channel {str(want)[:20]!r}")
    if want == TRACK:
        step("idle", f"already on {want}")
        return
    hub_guard()
    if TRACK == "releases" and not HUB["dev"]:
        snapshot_review(want)
    write_channel(want, switch_back=(want == "releases"))
    status["track"] = TRACK
    for k in ("latest", "branches", "branch"):
        status.pop(k, None)
    check()


def promote_updater() -> None:
    """After a healthy deploy of a verified release on a hub that is on Releases and supplies the updater: replace
    the host copy with that release's updater.py, if it is a higher version than the installed one. The file is
    taken with `git show <tag>:...` from the clone, never from the deployed folder, and kept as updater.py.prev."""
    if HUB is None or TRACK != "releases" or not HUB["supplies_updater"] or status.get("state") != "done":
        return
    tag, sha = newest_release()
    if not tag or sha != deployed(DEPLOY):
        return  # what runs isn't exactly the newest release on main
    new = tuple(int(x) for x in tag[1:].split("."))
    if new <= installed_version():
        return
    try:  # install.sh --updater-rollback leaves the version it went back from here: not promoted again
        hold = tuple(int(x) for x in (SHARE_DIR / "updater.hold").read_text().strip().split("."))
    except (OSError, ValueError):
        hold = (0, 0, 0)
    if new <= hold:
        return
    if not healthy():
        return
    blob = git_blob(tag, f"{SUB}/updater/updater.py")
    if not blob or len(blob) > 2_000_000:
        log(f"not promoting {tag}: no updater.py in it")
        return
    try:
        compile(blob, "updater.py", "exec")
    except (SyntaxError, ValueError):
        log(f"not promoting {tag}: its updater.py doesn't compile")
        return
    global HOST_VERSION
    SHARE_DIR.mkdir(parents=True, exist_ok=True)
    if HOST_UPDATER.is_file():
        shutil.copy2(HOST_UPDATER, HOST_UPDATER.with_name("updater.py.prev"))
        if (SHARE_DIR / "updater.version").is_file():
            shutil.copy2(SHARE_DIR / "updater.version", SHARE_DIR / "updater.version.prev")
    tmp = HOST_UPDATER.with_name("updater.py.new")
    tmp.write_bytes(blob)
    os.chmod(tmp, 0o755)
    os.replace(tmp, HOST_UPDATER)
    vtmp = SHARE_DIR / "updater.version.tmp"
    vtmp.write_text(tag[1:] + "\n")
    os.replace(vtmp, SHARE_DIR / "updater.version")
    HOST_VERSION = tag[1:]
    log(f"the host updater is now {tag}")


def refresh_with_host() -> None:
    """After a switch or rollback on a hub with a host config: one check by the HOST copy of this script (which
    may just have been promoted). Never the deployed copy: on Main or Branch that is unreleased code."""
    global status
    if not HOST_UPDATER.is_file():
        return refresh()
    keep = {k: status.get(k) for k in ("state", "message")}
    try:
        r = subprocess.run([sys.executable, str(HOST_UPDATER), "--hub", HUB_NAME, "--refresh"], capture_output=True,
                           text=True, timeout=300, env={**os.environ, "HIROBA_UPDATER_LOCK_HELD": "1"})
        if r.returncode:
            log(f"the host updater's check exited {r.returncode}")
    except Exception as e:
        log(f"the host updater's check didn't run: {type(e).__name__}")
    status = load_status() or status
    status.update(keep)
    save()


def start_hub() -> None:
    """--start (install.sh, once): the guard, then `compose up -d --build` of the deployed release, and the health check."""
    hub_guard()
    step("switching", f"starting {HUB['container']}")
    compose_up(DEPLOY)
    step("health", "waiting for the hub to answer")
    if not healthy():
        raise RuntimeError(f"the hub didn't answer within {HEALTH_WAIT} s")
    step("done", "started")


def load_status() -> dict:
    try:
        st = json.loads(read_file("status.json") or "{}")
    except ValueError:
        return {}
    return st if isinstance(st, dict) else {}


def refresh_with_deployed() -> None:
    """Run a check with the copy that was just deployed, so the page shows what that version reports.
    The child runs under our lock (HIROBA_UPDATER_LOCK_HELD) and we wait for it, so requests that arrive
    meanwhile are still picked up by our loop. A missing, older or broken copy changes nothing."""
    global status
    new = DEPLOY / "updater" / "updater.py"
    if not new.is_file():
        return
    keep = {k: status.get(k) for k in ("state", "message")}
    log(f"asking the deployed updater ({deployed(DEPLOY)[:7] or 'this version'}) to check")
    try:
        r = subprocess.run([sys.executable, str(new), "--refresh"], capture_output=True, text=True, timeout=300,
                           env={**os.environ, "HIROBA_UPDATER_LOCK_HELD": "1"})
        if r.returncode:
            log(f"the deployed updater's check exited {r.returncode}")
    except Exception as e:
        log(f"the deployed updater's check didn't run: {type(e).__name__}")
    status = load_status() or status  # the child wrote status.json; don't overwrite it with our copy
    status.update(keep)  # whatever the child's check ended on, the page keeps how the switch ended
    save()


def refresh() -> None:
    """--refresh: one check, then put back the state and message the switch ended with."""
    keep = {k: status.get(k) for k in ("state", "message")}
    try:
        check()
    except Exception as e:
        log(f"refresh check failed: {e}")
    status.update(keep)
    save()


def parse_args(argv: list) -> tuple:
    """(hub name or None, the remaining arguments). `--hub NAME` or `--hub=NAME`."""
    hub, rest, i = None, [], 0
    while i < len(argv):
        if argv[i] == "--hub" and i + 1 < len(argv):
            hub, i = argv[i + 1], i + 2
        elif argv[i].startswith("--hub="):
            hub, i = argv[i][len("--hub="):], i + 1
        else:
            rest.append(argv[i])
            i += 1
    return hub, rest


def parse_request(raw: str) -> dict:
    try:
        req = json.loads(raw)
    except ValueError:
        return {}
    return req if isinstance(req, dict) else {}


def handle(req: dict) -> None:
    global status
    status["request"] = {k: req.get(k) for k in ("id", "action", "sha", "ts", "by")}
    if TRACK == "branch":
        status["request"]["branch"] = str(req.get("branch") or "")[:100]
    if req.get("action") == "channel":
        status["request"]["channel"] = str(req.get("channel") or "")[:20]
    status["log"] = []
    try:
        if HUB is not None:
            hub_guard()  # every hub against every other, before anything runs
        actions = {"check": lambda: check(), "rollback": rollback,
                   "apply": lambda: apply_branch(req.get("branch"), req.get("sha")) if TRACK == "branch"
                   else apply(str(req.get("sha") or ""), req.get("allow_non_ff") is True),
                   "channel": lambda: change_channel(req.get("channel"))}
        if TRACK == "branch":
            actions.update(branches=lambda: check_branches())
        if is_dev():
            actions.update(copy=copy_cards, test=run_tests_now)
        if HUB is None:
            actions.pop("channel")
        actions.get(req.get("action"), lambda: step("failed", "unknown request"))()
    except Exception as e:
        step("failed", str(e))
    done = req.get("action") in ("apply", "rollback") and status.get("state") in ("done", "rolled-back")
    if HUB is not None:
        if done and req.get("action") == "apply":
            try:
                promote_updater()  # only ever a verified release, from a Releases hub (see its docstring)
            except Exception as e:
                log(f"the host updater wasn't promoted: {type(e).__name__}: {e}")
        if done and DEV_COPY:
            refresh()  # the host updater's check would report the released script's fields, not this one's
        elif done:
            refresh_with_host()
    # A switch or rollback that ended: the page should show the new version's own status fields.
    # Not on the branch channel: the deployed copy of this script is the branch's own code, and the
    # dev updater runs only released code on the host.
    elif TRACK != "branch" and done:
        refresh_with_deployed()


def route(raw: str, req: dict) -> None:
    """One request, by the released script or by this dev hub's copy of a branch's (see "a dev hub running its
    branch's updater" above)."""
    action = req.get("action")
    if action in ("apply", "rollback", "channel"):
        drop_dev_updater(f"a new {action}")
        if action == "apply" and req.get("dev_updater") is True:
            status["log"] = []
            try:
                if HUB is None or not HUB["dev"]:
                    raise RuntimeError("only a dev hub can use a branch's updater")
                hub_guard()
                tip = install_dev_updater(req.get("branch"), req.get("sha"))
            except Exception as e:
                why = str(e)
                handle(req)  # the branch still deploys, with this updater
                status["message"] = f"{status.get('message', '')}; its updater isn't used: {why}"
                log(f"not using the branch's updater: {why}")
                return
            ok = run_dev_copy(["--one"], raw)
            if not ok:
                drop_dev_updater("it stopped")
                step("failed", "the branch's updater stopped and was removed: deploy again")
            elif status.get("state") not in ("done", "idle") or deployed(DEPLOY) != tip:
                drop_dev_updater("the deploy didn't go through")
                save()
            return
    elif action in COPY_ACTIONS and dev_updater():
        if not run_dev_copy(["--one"], raw):
            drop_dev_updater("it stopped")
            step("failed", "the branch's updater stopped and was removed: try again")
        return
    handle(req)


def main() -> None:
    global status, _dir_fd, DEV_COPY
    hub, args = parse_args(sys.argv[1:])
    if "--hub" in sys.argv[1:] and hub is None or (hub is not None and not valid_hub_name(hub, allow_default=True)):
        sys.exit("usage: updater.py [--hub NAME] [--init | --refresh | --start]")
    if hub is not None:
        try:
            configure_hub(hub)
        except ConfigError as e:
            sys.exit(f"hiroba-updater: {e}")
    DEV_COPY = HUB is not None and HUB["dev"] and os.environ.get("HIROBA_DEV_COPY") == "1"
    if args == ["--probe"]:
        return  # it compiles, imports and reads this hub's config
    LOCK.parent.mkdir(mode=0o700 if HUB is not None else 0o777, parents=True, exist_ok=True)
    lock = open(LOCK, "w")
    try:
        if os.environ.get("HIROBA_UPDATER_LOCK_HELD") != "1" or not (DEV_COPY or args == ["--refresh"]):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # another run is going; it picks up the new request when it's done
    _dir_fd = open_dir()
    status = load_status()
    if args in (["--refresh"], ["--init"]) and not DEV_COPY and dev_updater():
        if run_dev_copy(args):
            return
        drop_dev_updater("it stopped")
    if args == ["--refresh"]:
        return refresh()
    if args == ["--init"]:  # first setup: record what runs and fetch main once
        check()
        return
    if args == ["--start"] and HUB is not None:
        try:
            start_hub()
        except Exception as e:
            step("failed", str(e))
            sys.exit(1)
        return
    if args == ["--one"] and DEV_COPY:  # one request, from the host updater, on stdin
        return handle(parse_request(sys.stdin.read()))
    while True:
        raw = read_file("request.json")
        if raw is None:
            break
        try:
            os.unlink("request.json", dir_fd=_dir_fd)
        except FileNotFoundError:
            pass
        route(raw, parse_request(raw))


if __name__ == "__main__":
    main()
