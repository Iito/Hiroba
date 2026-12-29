"""Pairing: a key per machine, approved with a PIN on /settings; devices.json; device lookup.
Layer: config -> net -> store -> messages -> pairing."""
from __future__ import annotations  # "dict | None" hints on Python 3.9

import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path

import ids
from hub import config
from hub.config import LISTENERS, REVIEW, ROOT, STOPPING
from hub.store import sha



# ---------- pairing: a key per machine, approved with a PIN on /settings ----------
# A new machine asks with POST /api/pair/start and shows the PIN it gets back; the reviewer types
# that PIN on /settings. Typing it, rather than clicking a request, proves the request approved is
# the one on the screen in front of them, not one some other device on the LAN sent. Approval
# stores only a hash of the machine's new key and adds the machine's IP to the allowlist.

DEVICES = REVIEW / "devices.json"
PAIR = threading.Condition()  # guards PAIRS and devices.json; wakes /api/pair/poll
PAIRS: dict = {}  # request id -> {name, ip, pin, ts, status, token}
PAIR_TTL = 600
PAIR_MAX = 5  # pending at once: anyone on the LAN can start one
PAIR_COOLDOWN = 30  # seconds between two pairing requests from one address
_pair_asked: dict = {}  # address -> when it last asked
# Endpoints a paired machine's key opens even from an IP that isn't allowlisted (its DHCP lease
# changed, say). The review pages and approvals stay allowlist-only: an agent can't approve anything.
AGENT_PATHS = {"/api/draft", "/api/status", "/api/claim", "/api/release", "/api/beat",
               "/api/message", "/api/inbox", "/api/board", "/api/wait", "/api/signal", "/api/session",
               "/api/finding", "/api/archive", "/api/image", "/api/summary", "/api/card"}
_dev_cache: tuple = (None, [])


def is_agent_path(path: str) -> bool:
    return path in AGENT_PATHS or path == "/api/ref" or path.startswith("/api/ref/")


def _dev_stamp() -> tuple:
    # Not mtime alone: on a coarse-clock filesystem two saves in one tick share it, and a revoked
    # key would stay cached as valid. Saves here update the cache directly; this catches hand edits.
    st = DEVICES.stat()
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def load_devices() -> list:
    global _dev_cache
    try:
        stamp = _dev_stamp()
    except OSError:
        return []
    if _dev_cache[0] != stamp:
        _dev_cache = (stamp, _read_json(DEVICES).get("devices", []))
    return _dev_cache[1]


def save_devices(devs: list) -> None:
    global _dev_cache
    REVIEW.mkdir(exist_ok=True)
    tmp = DEVICES.with_suffix(f".{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps({"devices": devs}, indent=1, ensure_ascii=False))
    tmp.replace(DEVICES)
    _dev_cache = (_dev_stamp(), [dict(d) for d in devs])


# ---------- the local agent key: what this machine's own agents send, read from a file only the hub's user can read ----
# Kept in the drafts folder's .review, where the hub can always write (a container's config folder is mounted
# read-only) and this machine's agents already look (root, from the same config.json): <root>/.review/local-agent/key,
# the folder 0700, the file 0600. Never in config.json, never logged, never served (no path with a dot part is). A dev
# hub answers no agent: it makes none, and removes one a copy of prod's cards brought along.

LOCAL_KEY = REVIEW / "local-agent" / "key"
_local_cache: tuple = (None, "")


def ensure_local_key(rotate: bool = False) -> Path | None:
    """Make the local agent key if there is none (or a new one, rotate): the folder 0700, the file 0600 from the
    start, moved into place in one step. A dev hub removes it instead. The path, or None on a dev hub."""
    global _local_cache
    if config.DEV:
        shutil.rmtree(LOCAL_KEY.parent, ignore_errors=True)
        return None
    LOCAL_KEY.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(LOCAL_KEY.parent, 0o700)
    if LOCAL_KEY.exists() and not rotate:
        os.chmod(LOCAL_KEY, 0o600)
        return LOCAL_KEY
    tmp = LOCAL_KEY.with_name(f".key.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as h:
        h.write(secrets.token_hex(32) + "\n")
    os.replace(tmp, LOCAL_KEY)
    _local_cache = (None, "")
    return LOCAL_KEY


def local_key() -> str:
    """The local agent key, read again when the file changes (a rotation needs no restart); "" when there is none."""
    global _local_cache
    try:
        st = LOCAL_KEY.stat()
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        if _local_cache[0] != stamp:
            _local_cache = (stamp, LOCAL_KEY.read_text().strip())
    except OSError:
        return ""
    return _local_cache[1]


def is_local_key(token: str) -> bool:
    k = "" if config.DEV else local_key()
    try:
        return bool(token) and bool(k) and hmac.compare_digest(token, k)
    except TypeError:  # a non-ASCII bearer never matches
        return False


def device_for_token(token: str) -> dict | None:
    if not token:
        return None
    h = sha(token.encode())
    return next((d for d in load_devices() if hmac.compare_digest(d.get("token_sha", ""), h)), None)


def touch_device(dev: dict, ip: str) -> None:
    """Last seen (written at most every 5 minutes) and the address the key last came from."""
    now = int(time.time())
    if now - dev.get("last_seen", 0) < 300 and dev.get("seen_ip") == ip:
        return
    with PAIR:
        devs = [dict(d) for d in load_devices()]
        for d in devs:
            if d["id"] == dev["id"]:
                d["last_seen"], d["seen_ip"] = now, ip
        save_devices(devs)


def _prune_pairs(now: float) -> None:
    for k, p in list(PAIRS.items()):
        if p["status"] == "pending" and now - p["ts"] > PAIR_TTL:
            p["status"] = "expired"
        if now - p["ts"] > PAIR_TTL + 300:  # never collected: forget it, and any key it carried
            PAIRS.pop(k)


def pair_start(name: str, ip: str, space: str = "", clear: bool = False) -> dict | int | None:
    """A pending pairing and its PIN; or the seconds to wait when this address asked within PAIR_COOLDOWN; or None
    when PAIR_MAX requests are already pending. One pending request per address: a new one replaces it. `space` is
    the space the machine asks a key for (board.py pair --space): only a wish, shown on the PIN form, where the
    reviewer approves it or picks another. `clear`: the request came over plain HTTP from another machine, so its
    key would come back in the clear, and pair_approve gives it no key that works in or reads a sealed space."""
    with PAIR:
        now = time.time()
        _prune_pairs(now)
        for a, t in list(_pair_asked.items()):
            if now - t >= PAIR_COOLDOWN:
                _pair_asked.pop(a)
        if ip in _pair_asked:
            return max(1, int(PAIR_COOLDOWN - (now - _pair_asked[ip])) + 1)
        for k, p in list(PAIRS.items()):
            if p["ip"] == ip and p["status"] == "pending":  # one pending request per machine
                PAIRS.pop(k)
        if sum(p["status"] == "pending" for p in PAIRS.values()) >= PAIR_MAX:
            return None
        _pair_asked[ip] = now  # only a request that was made counts toward the cooldown
        taken = {p["pin"] for p in PAIRS.values() if p["status"] == "pending"}
        pin = f"{secrets.randbelow(10 ** 6):06d}"
        while pin in taken:
            pin = f"{secrets.randbelow(10 ** 6):06d}"
        rid = secrets.token_hex(16)
        PAIRS[rid] = {"name": name, "ip": ip, "pin": pin, "ts": now, "status": "pending", "token": "", "space": space,
                      "clear": clear}
        return {"id": rid, "pin": f"{pin[:3]}-{pin[3:]}", "expires": int(now + PAIR_TTL)}


def pending_pairs() -> list:
    with PAIR:
        _prune_pairs(time.time())
        return [{"id": k, "name": p["name"], "ip": p["ip"], "ts": p["ts"], "space": p.get("space", "")}
                for k, p in PAIRS.items() if p["status"] == "pending"]


def approved_space(asked: str, chosen) -> str:
    """The space a new key gets: the one the reviewer picked on the PIN form, else the one the machine asked for, else
    the base. "" on a hub without spaces, where a key carries none. Raises ValueError for a space the hub doesn't hold."""
    if not config.SPACES_CONF:
        if (chosen or asked or config.BASE_SPACE) != config.BASE_SPACE:
            raise ValueError("this hub has no spaces")
        return ""
    want = chosen or asked or config.BASE_SPACE
    if not isinstance(want, str) or want not in config.SPACES_CONF["spaces"]:
        raise ValueError("pick a space this hub has for the key")
    return want


def device_space(dev: dict | None) -> str | None:
    """The space a key works in: a paired machine's own (none recorded: the base); the shared token and this machine
    without a key: the base. None for a space this hub doesn't hold (removed from the config): such a key reads and
    writes nothing in the reference, rather than falling back to the base."""
    sp = (dev or {}).get("space") or config.BASE_SPACE
    if sp == config.BASE_SPACE:
        return sp
    return sp if config.SPACES_CONF and sp in config.SPACES_CONF["spaces"] else None


def pair_approve(pin: str, space=None) -> dict | None:
    """The new device for the pending request with this PIN, or None. Raises ValueError (approving nothing) when the
    space can't be given: see approved_space."""
    pin = re.sub(r"\D", "", pin)
    with PAIR:
        _prune_pairs(time.time())
        hit = next((p for p in PAIRS.values() if p["status"] == "pending" and hmac.compare_digest(p["pin"], pin)), None)
        if not hit:
            return None
        sp = approved_space(hit.get("space", ""), space)
        if hit.get("clear") and config.view_sealed(sp or config.BASE_SPACE):
            raise ValueError(f"the machine asked over plain HTTP, and a key of {sp or config.BASE_SPACE} goes only over "
                             "HTTPS. Have it pair again with --url set to the hub's https name")
        token = secrets.token_hex(32)
        # Re-pairing the same machine (same name, address and space) replaces its old key; one machine may hold a key
        # per space.
        same = lambda d: (d.get("name") == hit["name"] and d.get("ip") == hit["ip"]
                          and (d.get("space") or config.BASE_SPACE) == (sp or config.BASE_SPACE))
        devs = [dict(d) for d in load_devices() if not same(d)]
        dev = {"id": secrets.token_hex(4), "name": hit["name"], "ip": hit["ip"], "token_sha": sha(token.encode()),
               "created": int(time.time()), "last_seen": 0, **({"space": sp} if sp else {})}
        save_devices(devs + [dev])
        hit["status"], hit["token"], hit["approved_space"] = "approved", token, sp
        PAIR.notify_all()
        return dev


def pair_deny(rid: str) -> bool:
    with PAIR:
        p = PAIRS.get(rid)
        if not p or p["status"] != "pending":
            return False
        p["status"] = "denied"
        PAIR.notify_all()
        return True


def pair_poll(rid: str, ip: str, timeout: float, clear: bool = False) -> dict | str | None:
    """The request's status; the new key comes back exactly once, to the machine that asked. "sealed" when the poll
    came over plain HTTP (`clear`) and the key works in or reads a sealed space: the key isn't handed out, and the
    request stays for a poll over HTTPS (one started over HTTPS and polled in the clear, X1)."""
    end = time.time() + timeout
    with PAIR:
        while True:
            _prune_pairs(time.time())
            p = PAIRS.get(rid)
            if not p or p["ip"] != ip:
                return None
            if p["status"] != "pending" or time.time() >= end or STOPPING.is_set():
                out = {"status": p["status"]}
                if p["status"] == "approved":
                    sealed = config.view_sealed(p.get("approved_space") or config.BASE_SPACE)
                    if clear and sealed:
                        return "sealed"
                    out.update(token=p["token"], name=p["name"])
                    if sealed:  # this key goes only over HTTPS: the client records it beside the key (board.py pair)
                        out["https_only"] = True
                    if p.get("approved_space"):  # only on a hub with spaces: the space the reviewer gave the key
                        out["space"] = p["approved_space"]
                if p["status"] != "pending":
                    PAIRS.pop(rid)
                return out
            PAIR.wait(min(end - time.time(), 20))


def revoke_device(dev_id: str) -> bool:
    with PAIR:
        devs = [dict(d) for d in load_devices()]
        keep = [d for d in devs if d.get("id") != dev_id]
        if len(keep) == len(devs):
            return False
        save_devices(keep)
        return True


def single_machine() -> bool:
    """A hub with no shared token and no paired machine: one computer, nothing to tell apart. Only there does an
    address alone (a direct connection from this machine, no key) count as an agent, as before 0.24.0."""
    return not config.TOKEN and not load_devices()


def listening(who: str | None = None, scope=None) -> bool:
    # Waiting now, or seen in the last minute (board.py wait re-arms between long-polls). With a scope (a hub with
    # spaces), any of the listeners that scope sees.
    if who is None:
        return any(listening(k) for k in (list(LISTENERS) if scope is None else listeners_seen(scope)))
    l = LISTENERS.get(who)
    return bool(l and (l["active"] > 0 or time.time() - l["ts"] < 60))


# ---------- the space of a session (G1) ----------
# On a hub with spaces a session belongs to the space of the key that registered it (its record's owner: "dev:<id>",
# "local" or "shared"). A caller sees the sessions of its own space and of the spaces it reads, and acts only as
# sessions of its own space. A session outside its view is absent, never hidden: every reply is the one a session
# that doesn't exist gets. Without "spaces" in the config none of this runs (a scope is None).

def owner_space(owner) -> str:
    """The space of what a key registered (a session, and so the cards it posts): the paired key's space; this
    machine without a key and the shared token: the base. A key that is gone or whose space the hub no longer holds,
    and an owner nobody recorded: card_space (by default the most restricted space), so work never lands in personal
    by default. Only on a hub with spaces."""
    if owner in ("local", "shared"):
        return config.BASE_SPACE
    if isinstance(owner, str) and owner.startswith("dev:"):
        dev = next((d for d in load_devices() if d.get("id") == owner[4:]), None)
        sp = device_space(dev) if dev else None
        if sp:
            return sp
    return config.SPACES_CONF["card_space"]


def session_space(rec) -> str:
    """The space of a session record: the one it was registered in (ids pins "space" at mint; sessions.stamp_spaces
    pins the older ones once), so revoking or re-pairing its key never moves it. A space the config no longer holds
    stays as it is: no key sees it. Only an unpinned record (an instant before stamp_spaces) goes by its owner's key
    now (owner_space). Only on a hub with spaces."""
    sp = rec.get("space") if isinstance(rec, dict) else None
    if isinstance(sp, str) and sp:
        return sp
    return owner_space(rec.get("owner") if isinstance(rec, dict) else None)


class Scope:
    """What one caller may see and do among the sessions on a hub with spaces. `home` is the space it acts in (None
    for a key whose space the hub no longer holds: it sees and acts as nothing), `spaces` that space and every space
    it reads. ids.py takes it as `scope`: sees() decides what a lookup finds, owns() what a caller may act as. None in
    place of a Scope means no limit: a hub without spaces, or the signed-in reviewer."""
    __slots__ = ("home", "spaces")

    def __init__(self, home, spaces):
        self.home, self.spaces = home, frozenset(spaces)

    def sees(self, rec) -> bool:
        return session_space(rec) in self.spaces

    def owns(self, rec) -> bool:
        return self.home is not None and session_space(rec) == self.home


class ClearScope(Scope):
    """The signed-in reviewer's request over plain HTTP on a hub with a sealed space (X1): it sees and acts as the
    sessions of every space but the sealed ones, as the reviewer does, and nothing of a sealed space: not its sessions,
    messages, claims, clicks or cards (hub/drafts.drafts, hub/handler's card_sealed). `home` is None: the reviewer has
    no space of its own to register a session in."""
    __slots__ = ()

    def owns(self, rec) -> bool:
        return self.sees(rec)


def space_scope(space) -> Scope | None:
    """The Scope of a caller in `space`; None on a hub without spaces."""
    if not config.SPACES_CONF:
        return None
    sp = config.SPACES_CONF["spaces"].get(space) if isinstance(space, str) else None
    return Scope(space, sp["closure"]) if sp else Scope(None, ())


def key_scope(dev) -> Scope | None:
    """The Scope of a request's key (the device it belongs to; None for the shared token or this machine)."""
    return space_scope(device_space(dev)) if config.SPACES_CONF else None


def session_scope(rec) -> Scope | None:
    """The Scope of a session: what it may receive (a broadcast, a click) is what its own space sees."""
    return space_scope(session_space(rec)) if config.SPACES_CONF else None


def listener_key(who: str, scope) -> str:
    """The LISTENERS key of an anonymous waiter (board.py wait with no session): its label, or on a hub with spaces
    "<space>:<label>", so a label never names a waiter of a space another key can't see. A session's own key is its
    id, which has no ":"."""
    return who if scope is None else f"{scope.home or ''}:{who}"


def listeners_seen(scope) -> list:
    """The LISTENERS keys a caller may see: every one without a scope; else the sessions it sees and the anonymous
    waiters of the spaces it sees."""
    keys = list(LISTENERS)
    if scope is None:
        return keys
    out = []
    for k in keys:
        if ":" in k:
            if k.split(":", 1)[0] in scope.spaces:
                out.append(k)
            continue
        rec = ids.get(ROOT, k)
        if rec is not None and rec["id"] == k and scope.sees(rec):
            out.append(k)
    return out


# Upward name (pairing is below sessions): bound at the end so the import cycle resolves, only called at run time.
from hub.sessions import _read_json  # noqa: E402
