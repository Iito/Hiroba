"""Hiroba session ids: a short address for every session, kept on disk under <root>/.review/.

An id looks like `k7q2`. The hub, the local `board.py` and the local heartbeat hook all call this
module on the same files, so an id can be minted and resolved with or without the server running.
Standard library only. Every function takes `root` (the Hiroba root folder) first.

Files:  <root>/.review/ids.json          the registry (atomic replace)
        <root>/.review/ids-retired.jsonl ids of purged sessions, {"id"} per line, never reissued
        <root>/.review/ids.lock          cross-process lock, created with O_EXCL
"""
from __future__ import annotations

import contextlib
import difflib
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

import sessionlog   # sessionlog.py next to this file: the per-session meta that public() reads

ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
LETTERS = "abcdefghjkmnpqrstuvwxyz"
FORGET_DAYS = 3             # default for the hub's session_forget_days setting (1 to 365)
LIVE_FOR = FORGET_DAYS * 86400   # the default window in seconds; every function takes forget_days
WAS_FOR = 86400             # how long a card says "was <old name>"
SEEN_EVERY = 300            # touch() writes at most this often
RESERVED = {"user", "hub"}
HOST_KINDS = ("claude", "codex", "gemini", "vibe", "pi", "cli")   # "name" is the named kind
VERSION = 1
MAX_NAMES = 100   # name history is kept for the life of the record; this only bounds a runaway
LOCK_WAIT = 3.0
LOCK_STALE = 10.0

_ID_RE = re.compile(r"[a-hjkmnp-z][a-hjkmnp-z2-9]{3,5}")   # exactly what new_id() issues
_SID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")                 # ASCII only; always used with fullmatch
HOST_MAX = 40
_TLOCK = threading.RLock()
_CACHE: dict = {}


class IdError(Exception):
    """code: HTTP status. error: "unknown" | "ambiguous" | "ended" | "not-yours" | "bad" |
    "newer-registry" | "busy". message: one sentence for a person. candidates: public() dicts."""

    def __init__(self, code: int, error: str, message: str, candidates: list | None = None):
        super().__init__(message)
        self.code = code
        self.error = error
        self.message = message
        self.candidates = list(candidates or [])

    def body(self) -> dict:
        return {"error": self.error, "message": self.message, "candidates": self.candidates}


# ---- names and shapes -------------------------------------------------------------------------

def norm(raw) -> str:
    """Session name, normalized exactly like serve.py's agent_name (DNS-1123 label, at most 63)."""
    return re.sub(r"[^a-z0-9]+", "-", str(raw or "").lower()).strip("-")[:63].rstrip("-")


def is_id(s) -> bool:
    """Shape only: 4 to 6 characters from ALPHABET, a letter first, at least one digit."""
    return isinstance(s, str) and bool(_ID_RE.fullmatch(s)) and any(c.isdigit() for c in s)


def _sid_ok(sid) -> bool:
    return isinstance(sid, str) and bool(_SID_RE.fullmatch(sid))


def clean_host(raw) -> str:
    """A host label as stored: printable characters only, at most HOST_MAX (it is echoed in messages)."""
    return "".join(c for c in str(raw or "") if c.isprintable()).strip()[:HOST_MAX]


def _key(raw) -> str:
    return str(raw or "").strip().lower()


def new_id(taken: set, names: set, pick=secrets.choice) -> str:
    """A fresh id that is not in `taken` and equals no name in `names`. After 50 failed draws the
    length grows by one, up to 6 characters."""
    length = 4
    while True:
        for _ in range(50):
            cand = pick(LETTERS) + "".join(pick(ALPHABET) for _ in range(length - 1))
            if is_id(cand) and cand not in taken and cand not in names:
                return cand
        if length < 6:
            length += 1
        # at 6 characters keep drawing; 405,352 four-character ids alone make this unreachable


# ---- files ------------------------------------------------------------------------------------

def _paths(root: Path):
    rv = Path(root) / ".review"
    return rv / "ids.json", rv / "ids-retired.jsonl", rv / "ids.lock"


_SETTINGS_SIG: dict = {}


def _settings_days(root) -> int:
    """session_forget_days from <root>/.review/settings.json (the hub's setting), else the default.
    Local callers (board.py on files, the heartbeat hook) pass no forget_days and land here."""
    p = Path(root) / ".review" / "settings.json"
    try:
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return FORGET_DAYS
    hit = _SETTINGS_SIG.get(str(p))
    if hit and hit[0] == sig:
        return hit[1]
    days = FORGET_DAYS
    try:
        v = json.loads(p.read_text(encoding="utf-8")).get("session_forget_days")
        if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 365:
            days = v
    except (OSError, ValueError, AttributeError):
        pass
    _SETTINGS_SIG[str(p)] = (sig, days)
    return days


def window(forget_days=None, root=None) -> int:
    """The no-activity window in seconds: session_forget_days clamped to 1..365. None means the
    hub's setting in <root>/.review/settings.json (default 3)."""
    if forget_days is None:
        forget_days = _settings_days(root) if root is not None else FORGET_DAYS
    try:
        d = int(forget_days)
    except (TypeError, ValueError):
        d = FORGET_DAYS
    return max(1, min(365, d)) * 86400


def _empty() -> dict:
    return {"v": VERSION, "sessions": {}}


def _corrupt(path: Path, why: str) -> IdError:
    return IdError(503, "corrupt", f"the session registry {path} is {why}; nothing was changed. "
                   "Restore it from a backup or remove the file on purpose, then try again")


def _parse(path: Path) -> dict:
    """Only a MISSING file is an empty registry. An empty, unreadable or garbled file raises
    (503): treating it as empty would reissue old ids and rerun the migration over a good tree."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty()
    except (OSError, ValueError) as e:
        raise _corrupt(path, f"unreadable ({type(e).__name__})")
    try:
        data = json.loads(text)
    except ValueError:
        raise _corrupt(path, "not valid JSON" if text.strip() else "empty")
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
        raise _corrupt(path, "not a registry")
    data["sessions"] = {k: v for k, v in data["sessions"].items() if isinstance(v, dict)}
    if not isinstance(data.get("v"), int):
        data["v"] = VERSION
    return data


def load(root: Path) -> dict:
    """The registry, cached on (mtime_ns, size, inode). A missing file is an empty registry; a file
    that is empty or garbled raises IdError 503. Do not mutate the result."""
    p = _paths(root)[0]
    try:
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    except FileNotFoundError:
        return _empty()
    except OSError as e:
        raise _corrupt(p, f"unreadable ({type(e).__name__})")
    hit = _CACHE.get(str(p))
    if hit and hit[0] == sig:
        return hit[1]
    data = _parse(p)
    _CACHE[str(p)] = (sig, data)
    return data


def _save(root: Path, data: dict) -> None:
    p = _paths(root)[0]
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _break_stale(path: Path) -> bool:
    """Remove a lock nobody has refreshed for LOCK_STALE seconds. True means retry now (it is gone or
    was just removed). The lock is looked at twice, and removed only if it is the same file (inode and
    mtime) both times, so a lock a third process took in between is left alone."""
    try:
        first = os.stat(path)
        if time.time() - first.st_mtime <= LOCK_STALE:
            return False
        second = os.stat(path)
    except OSError:
        return True    # it vanished: try to take it
    if (second.st_ino, second.st_mtime_ns) != (first.st_ino, first.st_mtime_ns) \
            or time.time() - second.st_mtime <= LOCK_STALE:
        return False
    with contextlib.suppress(OSError):
        os.unlink(path)
    return True


@contextlib.contextmanager
def _lock(root: Path):
    with _TLOCK:
        path = _paths(root)[2]
        path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                os.close(os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                break
            except FileExistsError:
                if _break_stale(path):
                    continue
                if time.monotonic() > deadline:
                    raise IdError(503, "busy", "the session registry is busy; try again")
                time.sleep(0.02)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                os.unlink(path)


@contextlib.contextmanager
def _txn(root: Path):
    """Lock, read the file fresh, yield it, and write it back only if it changed."""
    with _lock(root):
        data = _parse(_paths(root)[0])
        if data["v"] > VERSION:
            raise IdError(503, "newer-registry",
                          "the session registry was written by a newer Hiroba; update this copy")
        before = json.dumps(data, sort_keys=True)
        yield data
        if json.dumps(data, sort_keys=True) != before:
            _save(root, data)


def _retired_rows(root: Path) -> list:
    try:
        text = _paths(root)[1].read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rows = []
    for line in text.split("\n"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("id"):
            rows.append(row)
    return rows


def log_lines(root: Path) -> tuple:
    """(message log lines, click log lines). Complete lines only, split on "\\n" like the hub."""
    def count(p: Path) -> int:
        try:
            return len(p.read_bytes().decode("utf-8", errors="replace").split("\n")[:-1])
        except OSError:
            return 0
    root = Path(root)
    return count(root / ".messages" / "log.jsonl"), count(root / ".review" / "decisions.jsonl")


# ---- reading records --------------------------------------------------------------------------

def get(root: Path, id_) -> dict | None:
    """The record for an id, following "merged". A purged id (see sweep) no longer resolves: None."""
    s = _key(id_)
    if not s:
        return None
    sessions = load(root)["sessions"]
    last, hops = None, 0
    while s in sessions and hops < 10:
        rec = sessions[s]
        last = rec
        m = rec.get("merged")
        if not m:
            return rec
        s, hops = _key(m), hops + 1
    return last


def by_sid(root: Path, sid, host=None) -> dict | None:
    """The record for a host session id. The sid alone identifies a session: `host` is only a label
    that may change, so it is accepted for old callers and ignored. Named sessions are never found
    this way."""
    found = [r for r in load(root)["sessions"].values()
             if r.get("kind") != "name" and not r.get("merged") and r.get("sid") == sid]
    return max(found, key=lambda r: _num(r.get("created"))) if found else None


def names_of(rec) -> set:
    out = {e.get("name", "") for e in rec.get("names", []) if isinstance(e, dict)}
    out.add(rec.get("name", ""))
    out.discard("")
    return out


def ids_of(root: Path, rec) -> set:
    """rec["id"] plus every id folded into it, directly or through other merges."""
    out = {rec["id"]}
    sessions = load(root)["sessions"]
    grew = True
    while grew:
        grew = False
        for i, r in sessions.items():
            if r.get("merged") in out and i not in out:
                out.add(i)
                grew = True
    return out


def label(rec) -> str:
    """A session as a refusal names it to an agent: its id, never its name (another session's text)."""
    return rec.get("id", "") or rec.get("name", "")


def _titles(rec) -> list:
    return [e for e in rec.get("names", []) if isinstance(e, dict) and e.get("how") == "title"]


def was(rec, now=None) -> str:
    """The previous title, while the newest title is under WAS_FOR old; else ''."""
    now = time.time() if now is None else now
    titles = _titles(rec)
    if len(titles) >= 2 and now - titles[0].get("ts", 0) < WAS_FOR:
        return titles[1].get("name", "")
    return ""


def aka(rec) -> list:
    return [e["name"] for e in rec.get("names", [])
            if isinstance(e, dict) and e.get("how") == "as" and e.get("name") != rec.get("name")]


def _beat(root: Path, rec):
    """The heartbeat file's JSON, or None when there is none (or kind is "name")."""
    sid = rec.get("sid", "")
    if rec.get("kind") == "name" or not _sid_ok(sid):
        return None
    try:
        data = json.loads((Path(root) / ".sessions" / f"{sid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def beat_of(root: Path, rec) -> dict:
    return _beat(root, rec) or {}


def is_live(root: Path, rec, now=None, forget_days=None) -> bool:
    now = time.time() if now is None else now
    if rec.get("ended"):
        return False
    win = window(forget_days, root)
    kind = rec.get("kind")
    last = _num(rec.get("seen"))
    if kind in HOST_KINDS and kind != "cli":
        b = _beat(root, rec)
        if b is not None:
            if b.get("state") == "ended":
                return False
            last = max(last, _num(b.get("ts")))   # a tab that only polls still counts as active
    return now - last <= win


def _num(v) -> float:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def state_of(root: Path, rec, now=None, forget_days=None) -> str:
    if rec.get("ended"):
        return "ended"
    b = beat_of(root, rec)
    if b.get("state") == "ended":
        return "ended"
    if is_live(root, rec, now, forget_days):
        return b.get("state") if b.get("state") in ("working", "idle", "waiting") else "idle"
    return "stale"


def may_act(rec, caller: str, devices=None) -> bool:
    owner = rec.get("owner", "shared")
    if not isinstance(owner, str):
        return False
    if owner.startswith("dev:") and devices is not None and owner[4:] not in devices:
        owner = "shared"
    if owner.startswith("dev:"):
        return caller == owner or caller == "local"
    if owner == "local":
        return caller == "local"
    return True


def public(root: Path, rec, now=None, forget_days=None) -> dict:
    meta = sessionlog.get_meta(root, rec.get("id", ""))
    kind = rec.get("kind", "")
    # the agent label a host reported, else the host kind ("cli" and named sessions have none)
    agent = meta.get("agent") if isinstance(meta.get("agent"), str) else ""
    detail = {k: meta[k] if isinstance(meta.get(k), str) else ""
              for k in ("agent_version", "model", "effort", "mode", "client")}
    return {"id": rec.get("id", ""), "name": rec.get("name", ""),
            "names": [e.get("name", "") for e in rec.get("names", []) if isinstance(e, dict)],
            "kind": rec.get("kind", ""), "host": rec.get("host", ""),
            "state": state_of(root, rec, now, forget_days), "was": was(rec, now), "aka": aka(rec),
            "created": rec.get("created", 0),
            "agent": agent or (kind if kind in HOST_KINDS and kind != "cli" else ""), **detail}


# ---- writing records --------------------------------------------------------------------------

def _clean_name(raw) -> str:
    n = norm(raw)
    return "" if n in RESERVED else n


def _taken(root: Path, data: dict) -> tuple:
    taken, names = set(data["sessions"]), set()
    for r in data["sessions"].values():
        names |= names_of(r)
    for row in _retired_rows(root):
        taken.add(row["id"])
    return taken, names


def _mint(root: Path, data: dict, born, now, *, sid, host, kind, name, owner, space=None) -> dict:
    taken, names = _taken(root, data)
    m0, c0 = (born or (lambda: log_lines(root)))()
    id_ = new_id(taken, names)
    rec = {"id": id_, "kind": kind, "host": host, "sid": sid, "name": name,
           "names": [{"name": name, "ts": now, "how": "title"}] if name and kind != "name" else [],
           "owner": owner, "created": now, "seen": now, "m0": m0, "c0": c0}
    if space:  # a hub with spaces: the space it is registered in, for its whole life (see _space_of)
        rec["space"] = space
    data["sessions"][id_] = rec
    return rec


def _fold_named(data: dict, rec: dict, n: str, caller, devices, root, now, events: list,
                forget_days=None, scope=None) -> None:
    for r in data["sessions"].values():
        if (r.get("kind") == "name" and r is not rec and not r.get("merged") and r.get("sid") == n
                and is_live(root, r, now, forget_days) and may_act(r, caller, devices) and _owns(scope, r)):
            r["merged"] = rec["id"]
            r["ended"] = now
            events.append("merged")


def ensure(root, sid, host="", kind="claude", name="", caller="local", devices=None,
           alias="", born=None, now=None, forget_days=None, scope=None) -> tuple:
    """Register a host session id, or return its record. Returns (record, events). With a `scope` (the hub's
    pairing.Scope of the caller, on a hub with spaces) an existing record must be of the caller's own space, or one
    of a space it reads that it takes over as an unowned session (it moves up into the caller's space)."""
    now = int(time.time()) if now is None else int(now)
    if not _sid_ok(sid):
        raise IdError(400, "bad", "'sid' must be 1 to 64 letters, digits, '_' or '-'")
    if kind not in HOST_KINDS:
        raise IdError(400, "bad", f"'kind' must be one of {', '.join(HOST_KINDS)}")
    host = clean_host(host)
    name, alias = _clean_name(name), _clean_name(alias)
    events: list = []
    was_name = ""
    with _txn(root) as data:
        found = [r for r in data["sessions"].values()
                 if r.get("kind") != "name" and not r.get("merged") and r.get("sid") == sid]
        rec = max(found, key=lambda r: _num(r.get("created"))) if found else None
        if rec is None:
            rec = _mint(root, data, born, now, sid=sid, host=host, kind=kind, name=name, owner=caller,
                        space=_space_of(scope))
            events.append("new")
        else:
            if _seen(scope, rec) is None:  # outside the caller's view: named nowhere, not even in this error
                raise IdError(403, "not-yours", "that session id belongs to another machine")
            if not may_act(rec, caller, devices):
                raise IdError(403, "not-yours", f"{label(rec)} belongs to another machine")
            # Of a space the caller only reads: never its own, not even one whose key is gone. A key takes over an
            # unowned session (below) only in its own space, so a revoked or re-paired key moves no session.
            _own_space(scope, rec)
            if scope is not None and not rec.get("space"):
                rec["space"] = scope.home  # one registered before spaces, pinned now (it is the caller's own)
            if host and host != rec.get("host", ""):
                rec["host"] = host   # a label, not part of the identity: a renamed machine keeps its id
            owner = rec.get("owner", "shared")
            gone = owner.startswith("dev:") and devices is not None and owner[4:] not in devices
            if (owner == "shared" or gone) and caller.startswith("dev:"):
                rec["owner"] = caller
                events.append("rebound")
            if rec.get("ended") and not rec.get("merged"):
                del rec["ended"]
                events.append("reopened")
            if name and name != rec.get("name", ""):
                had_title = bool(_titles(rec))
                was_name = rec.get("name", "")
                names = [e for e in rec.get("names", []) if e.get("name") != name]
                names.insert(0, {"name": name, "ts": now, "how": "title"})
                rec["names"], rec["name"] = names[:MAX_NAMES], name
                if had_title:
                    events.append("renamed")
        if alias and alias not in names_of(rec):
            names = list(rec.get("names", []))
            at = next((i for i, e in enumerate(names) if e.get("how") == "title"), -1) + 1
            names.insert(at, {"name": alias, "ts": now, "how": "as"})
            rec["names"] = names[:MAX_NAMES]
            if not rec.get("name"):
                rec["name"] = alias
        for n in (name, alias):
            if n:
                _fold_named(data, rec, n, caller, devices, root, now, events, forget_days, scope)
        if now - _num(rec.get("seen")) > SEEN_EVERY:
            rec["seen"] = now
    # History, after the registry lock is gone and never in the way of the registration itself.
    if "new" in events:
        sessionlog.life(root, rec["id"], True, new=True, now=now)
    if "renamed" in events:
        sessionlog.append(root, rec["id"], "rename", now=now, **{"from": was_name, "to": rec.get("name", "")})
    return rec, events


def retired_ids(root: Path) -> set:
    return {row["id"] for row in _retired_rows(root)}


def actor(root, raw, sid=None, host=None, caller="local", devices=None, mint=True,
          born=None, now=None, forget_days=None, touch=True, scope=None) -> dict:
    """Who is calling: resolve an id, a host session id or a name to a record the caller may act as.
    Only mint=True (a keyed, writing call) may write an alias, fold a named session or register a
    name; mint=False reads. touch=False also skips the `seen` stamp (a caller with no key).
    With a `scope` (see ensure) a session outside the caller's view is not there at all, and one of
    another space it reads is refused: a caller acts only as sessions of its own space."""
    now = int(time.time()) if now is None else int(now)
    mark = (lambda r: _touched(root, r, now)) if touch else (lambda r: r)
    rec = _seen(scope, get(root, raw) if _key(raw) else None)
    if rec is not None:
        if not may_act(rec, caller, devices):
            raise IdError(403, "not-yours", f"{label(rec)} belongs to another machine")
        _own_space(scope, rec)
        return mark(rec)
    n = norm(raw)
    if sid:
        rec = _seen(scope, by_sid(root, sid))
        if rec is not None:
            if not may_act(rec, caller, devices):
                raise IdError(403, "not-yours", f"{label(rec)} belongs to another machine")
            _own_space(scope, rec)
            if mint and n and n not in RESERVED and not is_id(n) and n not in names_of(rec):
                rec, _ = ensure(root, rec["sid"], host=rec.get("host", ""), kind=rec["kind"],
                                caller=caller, devices=devices, alias=n, born=born, now=now,
                                forget_days=forget_days, scope=scope)
            return mark(rec)
    if not n or n in RESERVED:
        raise IdError(400, "bad", "'as' must be a session id or name")
    # A retired id is one more session the caller may or may not see: a row that kept its space (a hub with spaces)
    # answers 410 only to a caller that sees that space, else the lookup goes on as for an id never issued.
    gone = {row["id"] for row in _retired_rows(root)
            if scope is None or not isinstance(row.get("space"), str) or scope.sees({"space": row["space"]})}
    if _key(raw) in gone or n in gone:
        raise IdError(410, "ended", f"the session id {n} was retired; it is never reissued")
    mine = [r for r in load(root)["sessions"].values()
            if r.get("kind") != "name" and not r.get("merged") and is_live(root, r, now, forget_days)
            and may_act(r, caller, devices) and _owns(scope, r)]
    for hits in ([r for r in mine if r.get("name") == n], [r for r in mine if n in names_of(r)]):
        if len(hits) == 1:
            return mark(hits[0])
        if len(hits) > 1:
            raise IdError(409, "ambiguous", _ambiguous(root, n, hits, now),
                          [public(root, r, now, forget_days) for r in hits])
    found = _named(root, load(root), n, caller, devices, now, forget_days, scope)
    if found is not None:
        return mark(found)
    if is_id(n) and len(n) == 4:   # looks like an id this registry would issue: never a name
        raise IdError(404, "unknown", f"no session has the id {n}")
    if not mint:
        raise IdError(404, "unknown", f"no session is called {n}")
    with _txn(root) as data:
        found = _named(root, data, n, caller, devices, now, forget_days, scope)   # another caller may have just minted it
        if found is not None:
            return found
        rec = _mint(root, data, born, now, sid=n, host="", kind="name", name=n, owner=caller, space=_space_of(scope))
    return rec


def _named(root, data: dict, n: str, caller, devices, now, forget_days, scope=None):
    for r in data["sessions"].values():
        if (r.get("kind") == "name" and not r.get("merged") and r.get("sid") == n
                and is_live(root, r, now, forget_days) and may_act(r, caller, devices) and _owns(scope, r)):
            return r
    return None


# ---- spaces: a caller's scope (the hub's pairing.Scope; None everywhere but a hub with spaces) ----

def _seen(scope, rec):
    """rec, or None when it is outside the caller's view: then every lookup goes on as if it didn't exist."""
    return rec if rec is None or scope is None or scope.sees(rec) else None


def _owns(scope, rec) -> bool:
    return scope is None or scope.owns(rec)


def _space_of(scope):
    """The space a record minted for this caller is pinned to: its home on a hub with spaces, else none."""
    return scope.home if scope is not None else None


def _own_space(scope, rec) -> None:
    """Refuse acting as a session of a space the caller only reads: it writes to its own space alone."""
    if not _owns(scope, rec):
        raise IdError(403, "not-yours", f"{label(rec)} belongs to another space")


def _touched(root: Path, rec: dict, now) -> dict:
    try:
        touch(root, rec["id"], now)
    except IdError:
        return rec
    return get(root, rec["id"]) or rec


def _ambiguous(root, n, hits, now) -> str:
    who = ", ".join(f"{r['id']} ({r.get('name') or 'no name'}, {r.get('host') or 'this machine'})"
                    for r in hits)
    return f"{len(hits)} live sessions are named {n}: {who}. Send to the id."


def _last_sign(root: Path, rec: dict) -> float:
    b = _beat(root, rec)
    return max(_num(rec.get("ended")), _num(b.get("ts")) if b else 0, _num(rec.get("seen")))


def _when(ts, now) -> str:
    t, n = time.localtime(ts), time.localtime(now)
    if (t.tm_year, t.tm_yday) == (n.tm_year, n.tm_yday):
        return time.strftime("%H:%M", t)
    return time.strftime("%b %d", t).replace(" 0", " ")


def recipient(root, raw, now=None, forget_days=None, scope=None) -> tuple:
    """Who gets a message. Never mints, never writes, never checks ownership. (record, via). With a
    `scope` only the sessions the sender sees are found, named or offered as close matches."""
    now = int(time.time()) if now is None else int(now)
    k = _key(raw)
    if k in ("*", "user"):
        return {"id": k, "name": k}, "id"
    rec = _seen(scope, get(root, k) if k else None)
    if rec is not None:
        if not is_live(root, rec, now, forget_days):
            b = _beat(root, rec) or {}
            if rec.get("ended") or b.get("state") == "ended":
                ts = rec.get("ended") or _num(b.get("ts")) or _last_sign(root, rec)
                raise IdError(410, "ended", f"{label(rec)} ended at {_when(ts, now)}; nothing was sent")
            days = window(forget_days, root) // 86400
            raise IdError(410, "ended", f"{label(rec)} has been quiet since {_when(_last_sign(root, rec), now)} "
                          f"(more than {days} days) and is treated as gone; nothing was sent")
        return rec, "id"
    n = norm(raw)
    live = [r for r in load(root)["sessions"].values() if is_live(root, r, now, forget_days) and _seen(scope, r) is not None]
    for hits, via in (([r for r in live if r.get("name") == n], "name"),
                      ([r for r in live if n in names_of(r)], "was")):
        if n and len(hits) == 1:
            return hits[0], via
        if n and len(hits) > 1:
            raise IdError(409, "ambiguous", _ambiguous(root, n, hits, now),
                          [public(root, r, now, forget_days) for r in hits])
    pool = {x for r in live for x in names_of(r)} | {r["id"] for r in live}
    close = set(difflib.get_close_matches(n, sorted(pool), n=3, cutoff=0.6)) if n else set()
    cands = [r for r in live if names_of(r) & close or r["id"] in close]
    msg = f"no live session is called {n or str(raw).strip()}."
    if cands:
        msg += " Close: " + ", ".join(f"{r.get('name') or r['id']} ({r['id']})" for r in cands) + "."
    raise IdError(404, "unknown", msg, [public(root, r, now, forget_days) for r in cands])


def touch(root: Path, id_, now=None) -> None:
    """Record a sign of life, at most every SEEN_EVERY seconds."""
    now = int(time.time()) if now is None else int(now)
    rec = load(root)["sessions"].get(_key(id_))
    if rec is None or now - _num(rec.get("seen")) <= SEEN_EVERY:
        return
    with _txn(root) as data:
        r = data["sessions"].get(_key(id_))
        if r is not None and now - _num(r.get("seen")) > SEEN_EVERY:
            r["seen"] = now


def reset_starts(root: Path, only, msg_len: int, click_len: int) -> int:
    """A log that was cleared or rotated is shorter than the line a session started after: that start
    now means "from the top". Sets m0 / c0 back to 0 for the given ids where they are past the end of
    the log. Returns how many records changed."""
    todo = [i for i in only if (r := load(root)["sessions"].get(i)) is not None
            and (_num(r.get("m0")) > msg_len or _num(r.get("c0")) > click_len)]
    if not todo:
        return 0
    n = 0
    with _txn(root) as data:
        for i in todo:
            r = data["sessions"].get(i)
            if r is None:
                continue
            if _num(r.get("m0")) > msg_len:
                r["m0"] = 0
                n += 1
            if _num(r.get("c0")) > click_len:
                r["c0"] = 0
                n += 1
    return n


def end(root: Path, id_, now=None) -> None:
    """Mark a session ended (board.py leave). A heartbeat or ensure() reopens it."""
    now = int(time.time()) if now is None else int(now)
    with _txn(root) as data:
        r = data["sessions"].get(_key(id_))
        if r is None:
            if get(root, id_) is not None:
                return
            raise IdError(404, "unknown", f"no session has the id {_key(id_)}")
        fresh = not r.get("ended")
        if fresh:
            r["ended"] = now
        folded = bool(r.get("merged"))
        rid = r["id"]
    if fresh and not folded:   # a folded id's own end says nothing about its survivor
        sessionlog.life(root, rid, False, now=now)


def sweep(root: Path, now=None, forget_days=None) -> int:
    """Purge every record with no sign of life (heartbeat, ended, seen) for the window: its names,
    binding and history go; only its id is kept in ids-retired.jsonl so it is never reissued.
    Returns how many were purged."""
    now = int(time.time()) if now is None else int(now)
    win = window(forget_days, root)
    with _txn(root) as data:
        sess = data["sessions"]
        gone = [r for r in sess.values() if not r.get("merged")
                and not is_live(root, r, now, forget_days) and now - _last_sign(root, r) > win]
        gone_ids = {r["id"] for r in gone}
        for r in sess.values():   # a folded record lives as long as its survivor: it keeps resolving to it
            if not r.get("merged"):
                continue
            end, hops = r, 0
            while end.get("merged") and hops < 10:
                end, hops = sess.get(_key(end["merged"])), hops + 1
                if end is None:
                    break
            if end is None or end.get("merged") or end["id"] in gone_ids:
                gone.append(r)
        if gone:
            with open(_paths(root)[1], "a", encoding="utf-8") as f:
                for r in gone:
                    f.write(json.dumps({"id": r["id"], **({"space": r["space"]} if r.get("space") else {})}) + "\n")
            for r in gone:
                del data["sessions"][r["id"]]
    return len(gone)


def migrated(root: Path) -> bool:
    return bool(load(root).get("migrated"))


def stamp_migrated(root: Path, now=None) -> None:
    now = int(time.time()) if now is None else int(now)
    with _txn(root) as data:
        data["migrated"] = now
