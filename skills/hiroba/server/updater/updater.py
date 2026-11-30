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

After a switch or a rollback it runs the NEWLY deployed copy of this script once with --refresh, so
status.json carries whatever fields that version's check adds, without waiting for another click on
"Check for updates". The refresh is a plain check: it doesn't read requests and never starts another
refresh, and it keeps the state and message the switch ended with. A copy too old to know --refresh
just finds no request and exits.

It writes <drafts>/.review/update/status.json for the page. Stdlib only, like the hub.

Paths (environment overrides): HIROBA_SRC (a clone of the repo; the public one over HTTPS
needs no key), HIROBA_DEPLOY (the server folder compose runs from), HIROBA_DATA (the drafts
folder the container mounts), HIROBA_TRACK ("releases", the default: the newest vX.Y.Z tag on
main; "main": the tip of main, every push).
"""
from __future__ import annotations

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
TRACK = "main" if os.environ.get("HIROBA_TRACK", "releases") == "main" else "releases"
HEALTH = os.environ.get("HIROBA_HEALTH", "http://127.0.0.1:8790/login")
HEALTH_WAIT = int(os.environ.get("HIROBA_HEALTH_WAIT", "90"))
KEEP = ["container/.env"]  # host-only files that stay put across versions
MARK = ".deployed"  # the commit a server folder holds, written by this script

LOCK = Path(os.environ.get("HIROBA_UPDATER_STATE", HOME / ".cache" / "hiroba-updater")) / "lock"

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


def compose_up(folder: Path) -> None:
    run(["docker", "compose", "-f", "container/compose.yml", "up", "-d", "--build"], cwd=folder, timeout=1200)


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
        run(["docker", "build", "-q", "-t", "hiroba-test", "-f", tree / SUB / "container/Dockerfile.test", tree / SUB / "container"],
            timeout=1200)
        cmd = ["docker", "run", "--rm", "--network", "none", "-e", "PYTHONDONTWRITEBYTECODE=1", "-v", f"{tree}:/src",
               "-w", "/src", "hiroba-test", "python3", "-m", "unittest", *[t.replace("/", ".")[:-3] for t in tests_for(tree)]]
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
    status["latest"]["commits"] = []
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
    compose_up(DEPLOY)
    if not healthy():
        raise RuntimeError("the previous version didn't answer either: look at `docker logs hiroba`")


def rollback() -> None:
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
        status["log"] = []
        try:
            {"check": lambda: check(), "apply": lambda: apply(str(req.get("sha") or "")),
             "rollback": rollback}.get(req.get("action"), lambda: step("failed", "unknown request"))()
        except Exception as e:
            step("failed", str(e))
        # A switch or rollback that ended: the page should show the new version's own status fields.
        if req.get("action") in ("apply", "rollback") and status.get("state") in ("done", "rolled-back"):
            refresh_with_deployed()


if __name__ == "__main__":
    main()
