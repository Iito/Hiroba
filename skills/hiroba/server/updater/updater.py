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
and `copy` refreshes the cards from the real hub's folder (HIROBA_COPY_FROM, read only). A branch name
comes from a file the dev hub can write, so it is validated here and never trusted (see valid_branch).

After a switch or a rollback it runs the NEWLY deployed copy of this script once with --refresh, so
status.json carries whatever fields that version's check adds, without waiting for another click on
"Check for updates". The refresh is a plain check: it doesn't read requests and never starts another
refresh, and it keeps the state and message the switch ended with. A copy too old to know --refresh
just finds no request and exits.

It writes <drafts>/.review/update/status.json for the page. Stdlib only, like the hub.

Paths (environment overrides): HIROBA_SRC (a clone of the repo; the public one over HTTPS
needs no key), HIROBA_DEPLOY (the server folder compose runs from), HIROBA_DATA (the drafts
folder the container mounts), HIROBA_TRACK ("releases", the default: the newest vX.Y.Z tag on
main; "main": the tip of main, every push; "branch": a dev hub, any branch of the repo chosen on the page, see
above). Branch channel only: HIROBA_MIN_BASE (a tag the branch must contain), HIROBA_COPY_FROM (the real
hub's drafts folder, copied into HIROBA_DATA on every deploy), HIROBA_TEST_IMAGE (the test image's name).
HIROBA_BUILD_LOCK (default ~/.cache/hiroba-build.lock) is shared by every updater on the machine: image
builds (the test image, `compose up --build`) never run at once. The test runs themselves are outside it, and a
rollback waits for it at most HIROBA_ROLLBACK_LOCK_WAIT seconds (default 120) before building anyway.
Branch channel: HIROBA_PROD_DEPLOY (the real hub's server folder, default ~/hiroba-server) is never deployed to,
HIROBA_APPLY_INTERVAL (default 60 s) is the least time between two branch deploys.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import re
import os
import shutil
import subprocess
import sys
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


def save() -> None:
    status["updated"] = int(time.time())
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


def run(cmd: list, cwd: Path | None = None, timeout: int = 600, check: bool = True) -> str:
    log("$ " + " ".join(str(c) for c in cmd))
    r = subprocess.run([str(c) for c in cmd], cwd=cwd, capture_output=True, text=True, timeout=timeout)
    out = (r.stdout + r.stderr).strip()
    for line in out.splitlines()[-30:]:
        log("  " + line)
    if check and r.returncode:
        raise RuntimeError(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} failed ({r.returncode})")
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
        if SHA_RE.fullmatch(sha) and ref.startswith("refs/heads/") and valid_branch(ref[len("refs/heads/"):]) \
                and ref[len("refs/heads/"):] not in SKIP_BRANCHES:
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
    dev_guard()
    if not valid_branch(branch):
        raise RuntimeError("that isn't a branch name this updater will deploy")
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
    rate_limit()
    old_sha = deployed(DEPLOY)
    before = {"branch": running_branch(old_sha), "sha": old_sha}
    deploy(tip)
    if status.get("state") == "done":
        record_branch(branch, tip, before)
        status["running"] = commit(tip)
        step("done", f"running {branch} at {tip[:7]}")


# ---------- what keeps the dev hub off the real one ----------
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


def overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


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
    return read_env(DEPLOY).get("HIROBA_NAME") or "hiroba"


def compose(folder: Path, *args, timeout: int = 1200) -> str:
    project = dev_guard() if TRACK == "branch" else prod_project()
    return run(["docker", "compose", "-p", project, "-f", "container/compose.yml", *args], cwd=folder, timeout=timeout)


def check_min_base(tip: str) -> None:
    """The tip must contain HIROBA_MIN_BASE, so a stale branch (with an older compose file that would
    collide with the real hub's container) is refused."""
    if not MIN_BASE:
        return
    if not re.fullmatch(r"v[0-9][0-9A-Za-z.-]{0,30}", MIN_BASE):
        raise RuntimeError("HIROBA_MIN_BASE isn't a version tag")
    ref = f"refs/tags/{MIN_BASE}^{{commit}}"
    if subprocess.run(["git", "-C", str(SRC), "rev-parse", "--verify", "-q", ref], capture_output=True).returncode:
        git("fetch", "--quiet", "origin", f"+refs/tags/{MIN_BASE}:refs/tags/{MIN_BASE}", timeout=120)
    if not ancestor(git("rev-parse", "--verify", ref), tip):
        raise RuntimeError(f"that branch doesn't contain {MIN_BASE}: merge main into it first")


# What the copy leaves out, and leaves alone on the dev side (rsync protects excluded paths from --delete):
# the dev hub's own passcode and sessions, its device bindings, push subscriptions and keys, the updater's
# request and status (a copied request.json would start the dev updater), the polls file, a local reference
# database, the push watcher's cursor, and half-written temp files.
COPY_EXCLUDES = ["/.review/reviewer.json", "/.review/devices.json", "/.review/push.json", "/.review/vapid.json",
                 "/.review/update/", "/.review/polls.json", "/.review/reference.sqlite3*", "/.watch_cursor", "*.tmp"]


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
    dev_guard()
    if not COPY_FROM:
        raise RuntimeError("HIROBA_COPY_FROM isn't set: there is nothing to copy from")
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
    project = dev_guard()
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


def tests_for(tree: Path) -> list:
    """The tests to run for the tree about to be deployed: its updater/tests.txt (one path per line, # for
    comments), else the built-in list. This script is the deployed (old) copy, so the new version names its own."""
    try:
        lines = (tree / SUB / "updater" / "tests.txt").read_text().splitlines()
    except OSError:
        return TESTS
    found = [l.strip() for l in lines if l.strip() and not l.lstrip().startswith("#")]
    return found or TESTS


def test(tip: str) -> None:
    step("testing", f"running the tests for {tip[:7]} in a throwaway container")
    with tempfile.TemporaryDirectory(prefix="hiroba-test-") as tmp:
        tree = Path(tmp) / "src"
        tree.mkdir()
        arch = subprocess.run(["git", "-C", str(SRC), "archive", tip], capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(tree)], input=arch, check=True)
        with build_lock():  # only the image build; the test runs below can take half an hour and don't need it
            run(["docker", "build", "-q", "-t", TEST_IMAGE, "-f", tree / SUB / "container/Dockerfile.test", tree / SUB / "container"],
                timeout=1200)
        cmd = ["docker", "run", "--rm", "--network", "none", "-e", "PYTHONDONTWRITEBYTECODE=1", "-v", f"{tree}:/src",
               "-w", "/src", TEST_IMAGE, "python3", "-m", "unittest", *[t.replace("/", ".")[:-3] for t in tests_for(tree)]]
        try:
            run(cmd, timeout=1800)
        except RuntimeError:
            # One retry: a timing-sensitive test can fail once on a busy Pi. A real break fails twice.
            log("tests failed; running them once more to rule out a one-off")
            run(cmd, timeout=1800)


def apply(want: str) -> None:
    tip = check()
    where = f"the latest release ({status['latest'].get('tag')})" if TRACK == "releases" else BRANCH
    if not want or not tip.startswith(want):
        raise RuntimeError(f"{where} is at {tip[:7]}, not {want[:7]}: check again and pick the new version")
    if not status["latest"]["fast_forward"]:
        raise RuntimeError(f"{where} isn't a fast-forward of what runs (history was rewritten?): deploy by hand")
    if tip == deployed(DEPLOY):
        step("idle", "already running that version")
        return
    deploy(tip)


def deploy(tip: str) -> None:
    """Tests, a kept copy of what runs, the switch, the health check and the rollback. Shared by both channels."""
    test(tip)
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
        if TRACK == "branch" and COPY_FROM:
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
    if TRACK == "branch":
        dev_guard()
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


def main() -> None:
    global status, _dir_fd
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK, "w")
    try:
        if os.environ.get("HIROBA_UPDATER_LOCK_HELD") != "1" or sys.argv[1:] != ["--refresh"]:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # another run is going; it picks up the new request when it's done
    _dir_fd = open_dir()
    status = load_status()
    if sys.argv[1:] == ["--refresh"]:
        return refresh()
    if sys.argv[1:] == ["--init"]:  # first setup: record what runs and fetch main once
        check()
        return
    while True:
        raw = read_file("request.json")
        if raw is None:
            break
        try:
            os.unlink("request.json", dir_fd=_dir_fd)
        except FileNotFoundError:
            pass
        try:
            req = json.loads(raw)
        except ValueError:
            req = {}
        req = req if isinstance(req, dict) else {}
        status["request"] = {k: req.get(k) for k in ("id", "action", "sha", "ts", "by")}
        if TRACK == "branch":
            status["request"]["branch"] = str(req.get("branch") or "")[:100]
        status["log"] = []
        try:
            actions = {"check": lambda: check(), "rollback": rollback,
                       "apply": lambda: apply_branch(req.get("branch"), req.get("sha")) if TRACK == "branch"
                       else apply(str(req.get("sha") or ""))}
            if TRACK == "branch":
                actions.update(branches=lambda: check_branches(), copy=copy_cards)
            actions.get(req.get("action"), lambda: step("failed", "unknown request"))()
        except Exception as e:
            step("failed", str(e))
        # A switch or rollback that ended: the page should show the new version's own status fields.
        # Not on the branch channel: the deployed copy of this script is the branch's own code, and the
        # dev updater runs only released code on the host.
        if TRACK != "branch" and req.get("action") in ("apply", "rollback") and status.get("state") in ("done", "rolled-back"):
            refresh_with_deployed()


if __name__ == "__main__":
    main()
