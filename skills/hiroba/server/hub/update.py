"""Self-update, the hub side: request.json out, status.json in. The page and its poller stay in serve.py.
Layer: config -> update."""
from __future__ import annotations  # "dict | None" hints on Python 3.9

import json
import os
import re
import secrets
import time

from hub.config import REVIEW


# ---------- self-update: Settings asks, an updater on the host does the work ----------
# The hub never touches Docker (that would make any hub bug root on the host). It writes
# <root>/.review/update/request.json; updater/updater.py, started on the host by a systemd path
# unit, fetches main, runs the tests in a throwaway container, switches the hub, checks it answers,
# rolls back if not, and writes status.json for this page. The updater only ever deploys the tip of
# main it fetched itself, so a request can't name arbitrary code.

UPDATE_DIR = REVIEW / "update"
UPDATE_ACTIONS = ("check", "apply", "rollback", "branches", "copy")
# The branch channel (a dev hub): the branch name goes into request.json, which the host updater reads. It checks
# the name again and asks git; this is the same pattern, so a name that can't pass there is never written here.
BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")


def valid_branch(name) -> bool:
    return (isinstance(name, str) and bool(BRANCH_RE.fullmatch(name)) and ".." not in name and "//" not in name
            and "@{" not in name and not name.endswith(("/", ".", ".lock")) and name != "HEAD"
            and not any(p.startswith(".") or p.endswith(".lock") for p in name.split("/")))


UPDATE_BUSY_STATES = ("queued", "checking", "testing", "switching", "health", "rolling-back", "copying")
# A busy status older than this means the updater was killed mid-run and won't finish: don't wedge the
# buttons at "testing"/"switching" forever. Longer than the health wait, so a real run isn't cut off.
UPDATE_BUSY_TTL = 3600


def update_status() -> dict:
    try:
        d = json.loads((UPDATE_DIR / "status.json").read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def update_busy(st: dict) -> bool:
    """Whether an update is actively running. A busy state whose status hasn't been touched within the
    TTL is treated as stale (a killed updater left it behind), so the buttons unwedge. A busy status
    with no timestamp to age it by is treated as live (the updater stamps one on every step)."""
    if st.get("state") not in UPDATE_BUSY_STATES:
        return False
    updated = st.get("updated")
    return not updated or time.time() - updated < UPDATE_BUSY_TTL


def update_request(action: str, sha_: str = "", by: str = "", branch: str = "") -> dict:
    if action not in UPDATE_ACTIONS:
        raise ValueError("unknown update action")
    req = {"id": secrets.token_hex(4), "action": action, "sha": sha_[:40], "ts": int(time.time()), "by": by[:80]}
    if branch:
        if not valid_branch(branch):
            raise ValueError("bad branch name")
        req["branch"] = branch
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = UPDATE_DIR / f".request.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(req))
    os.replace(tmp, UPDATE_DIR / "request.json")
    return req


def update_write_queued(label: str) -> None:
    """Mark the update busy the instant a request is written, before the host updater wakes: this makes
    update_busy() true at once (so a second tab can't double-submit) and gives the poller something to
    show. A full-dict atomic write that preserves running/latest/previous; the host updater overwrites
    "queued" within seconds. Any failure here is logged and swallowed so it never breaks the 202."""
    try:
        st = update_status()
        st.update(state="queued", message=f"update requested by {label}"[:200], updated=int(time.time()))
        UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = UPDATE_DIR / f".status.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(st))
        os.replace(tmp, UPDATE_DIR / "status.json")
    except Exception as e:
        print(f"update: couldn't write queued status: {e}", flush=True)
