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
UPDATE_ACTIONS = ("check", "apply", "rollback", "branches", "copy", "channel", "test")
# The branch channel (a dev hub): the branch name goes into request.json, which the host updater reads. It checks
# the name again and asks git; this is the same pattern, so a name that can't pass there is never written here.
BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")


def valid_branch(name) -> bool:
    return (isinstance(name, str) and bool(BRANCH_RE.fullmatch(name)) and ".." not in name and "//" not in name
            and "@{" not in name and not name.endswith(("/", ".", ".lock")) and name != "HEAD"
            and not any(p.startswith(".") or p.endswith(".lock") for p in name.split("/")))


# Channels (see the design): which code a hub follows. The host updater owns the choice and the list of channels it
# allows (status.json: channel/track, allow_channels); the hub may only ask. Everything read from status.json is
# untrusted: wrong types are ignored, so a bad file reads like an old updater's.
CHANNELS = ("releases", "main", "branch")
CHANNEL_NAMES = {"releases": "Releases", "main": "Main", "branch": "Branch"}
HIDDEN_BRANCHES = frozenset({"credits"})  # never a hub: the README's generated table. The updater skips it too.


# Only branches named <prefix>... are offered or requested. The host updater enforces it (status "branch_prefix");
# the hub repeats it so an older host updater, which says nothing, still gets the default. A status that says ""
# or something that isn't a prefix never widens it: the hub falls back to the default.
DEFAULT_BRANCH_PREFIX = "dev/"
BRANCH_PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,30}/")


def branch_prefix(st: dict) -> str:
    v = st.get("branch_prefix") if isinstance(st, dict) else None
    return v if isinstance(v, str) and BRANCH_PREFIX_RE.fullmatch(v) else DEFAULT_BRANCH_PREFIX


def branch_allowed(name, st: dict) -> bool:
    """A branch the hub may list or ask for: a valid name under the prefix with a name after it, not hidden."""
    pre = branch_prefix(st)
    return (valid_branch(name) and name.startswith(pre) and len(name) > len(pre)
            and name not in hidden_branches(st))


def _dict(x) -> dict:
    return x if isinstance(x, dict) else {}


def update_channel(st: dict) -> str:
    """The channel the hub follows: status "channel", else the older "track", else Releases."""
    for k in ("channel", "track"):
        v = st.get(k)
        if isinstance(v, str) and v in CHANNELS:
            return v
    return "releases"


def allowed_channels(st: dict) -> list:
    """The channels the host allows, in CHANNELS order; [] when the updater didn't say (an older one). Releases is
    always in a told list, so a hub can always come back."""
    got = st.get("allow_channels")
    if not isinstance(got, list):
        return []
    have = {c for c in got if isinstance(c, str)}
    return [c for c in CHANNELS if c in have or c == "releases"] if have else []


def hidden_branches(st: dict) -> set:
    got = st.get("hidden_branches")
    return set(HIDDEN_BRANCHES) | {b for b in got if isinstance(b, str)} if isinstance(got, list) else set(HIDDEN_BRANCHES)


def offered_branches(st: dict) -> list:
    """[{name, sha}] the branch picker may offer: a valid name, a full sha, not hidden (by us or by the status)."""
    out = []
    for b in st.get("branches") if isinstance(st.get("branches"), list) else []:
        if (isinstance(b, dict) and branch_allowed(b.get("name"), st) and not b.get("hidden")
                and isinstance(b.get("sha"), str) and re.fullmatch(r"[0-9a-f]{40}", b["sha"])):
            out.append({"name": b["name"], "sha": b["sha"], "updater": b.get("updater") is True})
    return out


def test_allowed(st: dict, dev: bool) -> bool:
    """Whether "Run tests" is offered: on a dev hub whose host updater says it can (status "tests_available")."""
    return dev and st.get("tests_available") is True


def channel_branch(st: dict) -> str:
    b = st.get("branch")
    return b if valid_branch(b) else ""


def copy_allowed(st: dict, dev: bool) -> bool:
    """Whether "copy the real hub's cards again" applies: on the Branch channel as before, and on a dev hub on any
    channel when the host says it has a copy source (status "copy_available": true)."""
    return update_channel(st) == "branch" or (dev and st.get("copy_available") is True)


def channel_label(st: dict) -> str:
    """"MAIN · abc1234" / "BRANCH name · abc1234" for the strip and footer; "" on Releases."""
    ch = update_channel(st)
    if ch == "releases":
        return ""
    sha_ = str(_dict(st.get("running")).get("sha") or "")
    sha_ = sha_[:7] if re.fullmatch(r"[0-9a-f]{7,40}", sha_) else ""
    name = channel_branch(st) if ch == "branch" else ""
    return " · ".join(x for x in (ch.upper() + (" " + name if name else ""), sha_) if x)


def _str(x) -> str:
    return x if isinstance(x, str) else ""


def _num(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and abs(x) < 4e12 else 0


def _commit(c) -> dict:
    c = _dict(c)
    return {"sha": _str(c.get("sha")), "subject": _str(c.get("subject")), "tag": _str(c.get("tag"))}


def status_view(st: dict) -> dict:
    """status.json as the Settings page reads it: the fields it shows with the right types, anything else dropped
    (a host bug, or a hub that was handed a hostile file, must not break the page). An empty dict stays empty."""
    if not st:
        return {}
    out = {k: _str(st.get(k)) for k in ("state", "message", "branch", "repo", "channel", "track")}
    out["updated"] = _num(st.get("updated"))
    out["log"] = [_str(x) for x in st.get("log")] if isinstance(st.get("log"), list) else []
    for k in ("running", "latest", "previous"):
        d = st.get(k)
        if not isinstance(d, dict) or not d:
            out[k] = {}
            continue
        v = _commit(d)
        if k == "latest":
            v.update(checked=_num(d.get("checked")), ahead=bool(d.get("ahead")),
                     commits=[_commit(c) for c in (d.get("commits") if isinstance(d.get("commits"), list) else [])[:15]])
            if isinstance(d.get("fast_forward"), bool):
                v["fast_forward"] = d["fast_forward"]
        out[k] = v
    for k in ("allow_channels", "branches", "hidden_branches", "copy_available", "tests_available", "dev_updater",
              "dev_updater_ready"):
        if k in st:
            out[k] = st[k]
    out["branch_prefix"] = branch_prefix(st)
    return out


def in_container() -> bool:
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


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


def update_request(action: str, sha_: str = "", by: str = "", branch: str = "", channel: str = "", non_ff: bool = False,
                   dev_updater: bool = False) -> dict:
    if action not in UPDATE_ACTIONS:
        raise ValueError("unknown update action")
    req = {"id": secrets.token_hex(4), "action": action, "sha": sha_[:40], "ts": int(time.time()), "by": by[:80]}
    if branch:
        if not valid_branch(branch):
            raise ValueError("bad branch name")
        req["branch"] = branch
    if channel:
        if channel not in CHANNELS:
            raise ValueError("bad channel")
        req["channel"] = channel
    if non_ff:
        req["allow_non_ff"] = True
    if dev_updater:  # a request, not a permission: the host installs one only for a maintainer-signed commit
        req["dev_updater"] = True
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
