"""The local fallback bus: while the hub can't be reached, sessions on this machine still message each other.

Any agent that runs board.py (Claude Code, Codex, Gemini CLI, Vibe, Pi) uses it the same way: board.py send, inbox
and wait fall back to it on their own when the hub doesn't answer at all (a connection error or a timeout, never a
refusal: a 401 or 403 is the hub speaking). One folder per hub, this user's only (0700):

    <state>/hiroba/bus/<key>/
        presence/<id>.json   who is on this machine: {id, name, space, host, sid, ts}. Written by every client that
                             learns its hub id from the hub (board.py, the heartbeat hook, wake-hook.py, the Pi
                             extension), so an outage finds the ids they already had.
        messages.jsonl       messages sent while the hub was unreachable, one JSON object a line, append-only.
        status/<id>.json     the last status a session reported during the outage.
        lock                 held across a write (an O_EXCL file, as ids.py takes: works on Windows too).

A message stays on this machine and in its sender's space (the hub's rules on which space reads which aren't known
here, so a work session reaches work sessions only). None is ever "verified": only the user's signed-in browser on
the hub can say that. Nothing is forwarded to the hub afterwards, so the user never sees these messages there.
"bus": false in config.json turns it off, and what is a week old is cleared.
Standard library only.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import time
from datetime import datetime
from pathlib import Path

import ids  # ids.py next to this file

PRESENT_FOR = 6 * 3600  # a presence record older than this is a session that has gone (the board's Quiet line)
# A host that beats, and whose listener keeps its record fresh (board.py wait, the wake module, the Pi extension):
# quiet this long, it is gone.
BEATS = ("claude", "codex", "gemini", "vibe", "pi")
BEATS_FOR = 30 * 60
KEEP_FOR = 7 * 86400  # a message or a kept status older than this is cleared
MAX_BODY = 8000  # as the hub: 1 to 8000 characters
LOCK_WAIT = 5.0
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")  # a host's session id
RESERVED = ("user", "hub")  # the hub's own names: no session id, sender or presence on the bus may be one


def _sender_id(v) -> bool:
    """An id a bus message may come from: shaped as the hub's are, so it can't read as a word (user, admin)."""
    return ids.is_id(v) and v.lower() not in RESERVED
SPACE_RE = re.compile(r"[a-z][a-z0-9-]{0,30}")


def _text(s: str) -> str:
    """`s` as it can be printed: a lone surrogate (JSON can carry one) would fail every reader's print, and the
    cursor with it, so that message and all behind it would never get through."""
    return s.encode("utf-8", "replace").decode("utf-8")


class BusError(Exception):
    """A message the bus won't take: says why, in a line fit to print."""


def _state_home() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")


def hub_key(cfg: dict) -> str:
    """The folder name for the hub config.json names (HIROBA_URL, else its url, else this machine's hub): a hash of
    the hub's account, so two hubs never share a bus and no url lands in a path."""
    url = (os.environ.get("HIROBA_URL") or (cfg.get("url") if isinstance(cfg.get("url"), str) else "") or "").strip()
    try:
        import keystore
        account = keystore.account(keystore.hub_base(url, cfg))
    except Exception:  # noqa: BLE001  no keystore next to this file: the url as written
        account = url.rstrip("/").lower() or f"http://127.0.0.1:{cfg.get('port') or 8790}"
    return hashlib.sha256(account.encode()).hexdigest()[:16]


def enabled(cfg: dict) -> bool:
    """The bus is on unless config.json says "bus": false."""
    return not (isinstance(cfg, dict) and cfg.get("bus") is False)


def any_space_key(cfg: dict, env=None) -> bool:
    """HIROBA_TOKEN where config.json or the environment names a space besides personal: that key could be any
    space's, so the session's space can't be told, and it is not on the bus."""
    env = os.environ if env is None else env
    if not env.get("HIROBA_TOKEN"):
        return False
    return bool(cfg.get("space_keys")) or any(
        str(v or "").strip() not in ("", "personal") for v in (cfg.get("default_space"), env.get("HIROBA_SPACE")))


def in_use(cfg: dict) -> bool:
    """Whether a message was ever sent on this hub's bus here: until then a listener has nothing to look for."""
    return enabled(cfg) and (_state_home() / "hiroba" / "bus" / hub_key(cfg) / "messages.jsonl").exists()


def bus_dir(cfg: dict) -> Path:
    """This hub's bus folder, made private. Raises BusError when the bus is off, or a folder of it is a link or
    someone else's: whoever owns it could put words in a session's inbox."""
    if not enabled(cfg):
        raise BusError('the fallback bus is off ("bus": false in config.json)')
    d = _state_home() / "hiroba" / "bus" / hub_key(cfg)
    for p in (d.parent, d, d / "presence", d / "status"):
        try:
            p.mkdir(mode=0o700, parents=True, exist_ok=True)
            st = os.lstat(p)
            mine = not hasattr(os, "geteuid") or st.st_uid == os.geteuid()
            if not stat.S_ISDIR(st.st_mode) or not mine:
                raise BusError(f"{p} is a link or another user's: the fallback bus is not used")
            if os.name == "posix" and st.st_mode & 0o077:
                os.chmod(p, 0o700)
        except OSError as e:
            raise BusError(f"the fallback bus folder {p} can't be used ({e.strerror or e})")
    return d


@contextlib.contextmanager
def _lock(d: Path):
    path = d / "lock"
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        try:
            os.close(os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            break
        except FileExistsError:
            try:  # a lock left by a process that died mid-write: older than any write takes
                if time.time() - path.stat().st_mtime > 30:
                    path.unlink()
                    continue
            except OSError:
                continue
            if time.monotonic() > deadline:
                raise BusError("the local bus is busy; try again")
            time.sleep(0.02)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


def _write_json(path: Path, obj: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def _read_json(path: Path) -> dict | None:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return d if isinstance(d, dict) else None


def one_line(v, cap: int) -> str:
    """A peer's short text, safe to print in a list: on one line (every line-separator variant collapsed), no control
    characters (no terminal escape, nothing that moves the cursor), at most `cap` characters. A status or a name on
    the bus comes from another session, and a line of its own could pose as "#n from user (verified)"."""
    t = re.sub(r"[\r\n\x0b\x0c\x1c-\x1e\x85\u2028\u2029]+", " ", _text(str(v or "")))
    return re.sub(r"[\x00-\x08\x1b\x7f-\x9f]", "", t).strip()[:cap]


def sender_name(name, fallback: str) -> str:
    """A sender's name as the hub would accept it ([a-z0-9-], at most 63), never "user" or "hub": only the user's
    signed-in browser on the hub sends as user, and a bus message must not pose as one."""
    n = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")[:63].rstrip("-")
    return fallback if n in ("", "user", "hub") else n


STATUS_FIELDS = {"task": 300, "card": 300, "blocker": 300, "summary": 300}


def _space(s) -> str:
    """"" and "personal" are one space, the base."""
    return s if isinstance(s, str) and SPACE_RE.fullmatch(s) and s != "personal" else ""


def note(cfg: dict, rec: dict, host: str = "", sid: str = "", space: str = "") -> None:
    """Record that the session `rec` (the hub's {id, name}) works on this machine. Never raises: presence is a
    convenience for an outage, and must not break the command that learned it."""
    try:
        sid_ = sid if isinstance(sid, str) and ID_RE.fullmatch(sid) else ""
        if space is None or any_space_key(cfg) or not isinstance(rec, dict) or not _sender_id(rec.get("id")) or rec.get("legacy"):
            return
        d = bus_dir(cfg)
        path = d / "presence" / f"{rec['id']}.json"
        old = _read_json(path) or {}
        if not sid_ and old.get("sid"):  # a note that names no host session changes nobody's
            sid_, host = old["sid"], old.get("host") or host
        # Broadcasts from before a session's first record are not for it (inbox).
        since = old["since"] if isinstance(old.get("since"), int) else len(_messages(d))
        _write_json(path, {"id": rec["id"], "name": one_line(rec.get("name"), 80), "space": _space(space),
                           "host": one_line(host, 16), "sid": sid_, "since": since, "ts": int(time.time())})
    except Exception:  # noqa: BLE001
        pass


def present(cfg: dict, now: float | None = None) -> list:
    """The sessions seen on this machine within PRESENT_FOR, newest first."""
    now = time.time() if now is None else now
    out = []
    try:
        records = list((bus_dir(cfg) / "presence").glob("*.json"))
    except BusError:
        return []
    for p in records:
        r = _read_json(p)
        if (r and _sender_id(r.get("id")) and isinstance(r.get("ts"), (int, float))
                and -60 <= now - r["ts"] <= (BEATS_FOR if r.get("host") in BEATS else PRESENT_FOR)):
            # Rebuilt from checked fields: any session can write the folder, and a name or host lands in a printed
            # line or a command's text (wake-hook.py watch). A name as the hub would have it, never user or hub.
            out.append({"id": r["id"], "name": sender_name(r.get("name"), r["id"]), "space": _space(r.get("space")),
                        "host": one_line(r.get("host"), 16), "ts": r["ts"],
                        "sid": r["sid"] if isinstance(r.get("sid"), str) and ID_RE.fullmatch(r["sid"]) else ""})
    return sorted(out, key=lambda r: -r["ts"])


def touch(cfg: dict, who: str) -> None:
    """A listener is still there: date its record now. Never raises."""
    try:
        if not _sender_id(who):
            return
        p = bus_dir(cfg) / "presence" / f"{who}.json"
        r = _read_json(p)
        if r:
            _write_json(p, {**r, "ts": int(time.time())})
    except Exception:  # noqa: BLE001
        pass


def _prune(d: Path, now: float) -> None:
    """Clear what is older than KEEP_FOR. A message's line stays, empty: positions are the cursors. Called under
    the lock."""
    old = datetime.fromtimestamp(now - KEEP_FOR).isoformat(timespec="seconds")
    msgs = _messages(d)
    if any(m and str(m.get("ts", "")) < old for m in msgs):
        tmp = d / f".messages.{os.getpid()}.tmp"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("".join("\n" if not m or str(m.get("ts", "")) < old else json.dumps(m) + "\n" for m in msgs))
        os.replace(tmp, d / "messages.jsonl")
    for p in (*(d / "presence").glob("*.json"), *(d / "status").glob("*.json")):
        with contextlib.suppress(OSError):
            if now - p.stat().st_mtime > KEEP_FOR:
                p.unlink()


def find(cfg: dict, sid: str | None = None, who: str | None = None) -> dict | None:
    """A session on this machine: by its host session id, else by its hub id, else by a name only one has."""
    recs = present(cfg)
    if sid:
        hit = next((r for r in recs if r.get("sid") == sid), None)
        if hit:
            return hit
    if who:
        hit = next((r for r in recs if r["id"] == who), None)
        if hit:
            return hit
        named = [r for r in recs if r.get("name") and r["name"].lower() == who.lower()]
        if len(named) == 1:
            return named[0]
    return None


def _own_file(path: Path) -> bool:
    """Whether `path` is a plain file of this user's, or nothing yet: never a link, nor a file someone left there."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and (not hasattr(os, "geteuid") or st.st_uid == os.geteuid())


def _messages(d: Path) -> list:
    try:
        if not _own_file(d / "messages.jsonl"):
            return []
        raw = (d / "messages.jsonl").read_bytes().decode("utf-8", "replace")  # one bad byte spoils one line only
    except OSError:
        return []
    out = []
    for line in raw.split("\n")[:-1]:  # whole lines only: one still being written is read next time, as in TypeScript
        try:
            m = json.loads(line)
        except (ValueError, RecursionError):
            m = None
        out.append(m if isinstance(m, dict) else None)  # a torn line keeps its place: positions are the cursors
    return out


def post(cfg: dict, frm: dict, to: str | None, body: str, re_: str | None = None, urgent: bool = False) -> dict:
    """Queue a message from the session `frm` (a presence record) to `to` (an id, a name, or * for this machine's
    sessions of the sender's space), or, with `re_` alone, to the sender of that local message. Returns it."""
    if not isinstance(body, str) or not body.strip():
        raise BusError("the message is empty")
    if len(body) > MAX_BODY:
        raise BusError(f"the message is longer than {MAX_BODY} characters")
    if not _sender_id(frm.get("id")):
        raise BusError("this session has no id the bus can send from")
    if frm.get("space") is None:
        raise BusError("this session has no space here, so it is not on the bus (board.py doctor says why)")
    if any_space_key(cfg):
        raise BusError("HIROBA_TOKEN says nothing of this session's space: no fallback bus")
    d = bus_dir(cfg)
    space = _space(frm.get("space"))
    with _lock(d):
        if not _own_file(d / "messages.jsonl"):
            raise BusError(f"{d / 'messages.jsonl'} is a link or another user's: the fallback bus is not used")
        _prune(d, time.time())
        msgs = _messages(d)
        target = None
        if re_:
            orig = next((c for c in map(_clean, msgs) if c and c["id"] == re_), None)
            if orig is None:
                raise BusError(f"no local message {re_}: answer a message from the hub once it is back")
            if not to:
                to = orig["from_id"]
        if not to:
            raise BusError("pass --to or --re")
        if to != "*":
            target = find(cfg, who=to)
            if target is None:
                raise BusError(f"no session \"{to}\" on this machine: while the hub is unreachable, only this "
                               "machine's sessions can be reached")
            if _space(target.get("space")) != space:
                raise BusError(f"{target.get('name') or target['id']} works in another space: while the hub is "
                               "unreachable a message stays in its sender's space")
            if target["id"] == frm["id"]:
                raise BusError("that is this session")
        n = len(msgs) + 1
        m = {"id": f"L{n}", "ts": datetime.now().isoformat(timespec="seconds"),
             "from": sender_name(frm.get("name"), frm["id"]), "from_id": frm["id"], "to": target["id"] if target else "*",
             "body": _text(body), "space": space, "local": True}
        if target and target.get("name"):
            m["to_name"] = target["name"]
        if re_:
            m["re"] = re_
        if urgent and m["to"] != "*":  # as the hub: never interrupt every session at once
            m["urgent"] = True
        torn = False  # a write that stopped halfway: end its line, or this one joins it and is never read
        with contextlib.suppress(OSError):
            with open(d / "messages.jsonl", "rb") as f:
                f.seek(-1, os.SEEK_END)
                torn = f.read(1) != b"\n"
        fd = os.open(str(d / "messages.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(("\n" if torn else "") + json.dumps(m) + "\n")  # ASCII: no separator of any reader's sits inside a line
    return m


def inbox(cfg: dict, me: dict, after: int = 0) -> tuple:
    """(messages for the session `me` past position `after`, the position to keep): those addressed to it, and
    broadcasts of its space from other sessions."""
    if me.get("space", "") is None or any_space_key(cfg):
        return [], after
    try:
        msgs = _messages(bus_dir(cfg))
    except BusError:
        return [], after
    space = _space(me.get("space"))
    since = (_read_json(bus_dir(cfg) / "presence" / f"{me['id']}.json") or {}).get("since") if _sender_id(me.get("id")) else 0
    since = since if isinstance(since, int) and since <= len(msgs) else 0
    out = []
    start = 0 if after > len(msgs) else after  # a cleared file: from its start
    for i, m in enumerate(msgs[start:], start):
        c = _clean(m)
        if c and c["from_id"] != me["id"] and c["space"] == space and (c["to"] == me["id"] or c["to"] == "*" and i >= since):
            out.append(c)
    return out, len(msgs)


MSG_ID = re.compile(r"L[0-9]{1,12}")
TS_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z?")


def _clean(m) -> dict | None:
    """A bus message rebuilt from its known fields, each checked: any session can write the file, and every field
    lands in a printed header (#L3 from ... at ...). Never verified (see sender_name); None for one that isn't sound."""
    if not isinstance(m, dict) or not MSG_ID.fullmatch(str(m.get("id"))) or not isinstance(m.get("body"), str):
        return None
    if not _sender_id(m.get("from_id")) or not (m.get("to") == "*" or ID_RE.fullmatch(str(m.get("to") or ""))):
        return None
    out = {"id": m["id"], "ts": m["ts"] if isinstance(m.get("ts"), str) and TS_RE.fullmatch(m["ts"]) else "1970-01-01T00:00:00",
           "from": sender_name(m.get("from"), m["from_id"]), "from_id": m["from_id"], "to": m["to"],
           "body": _text(m["body"][:MAX_BODY]), "space": _space(m.get("space")), "local": True}
    if out["to"] != "*":
        out["to_id"] = out["to"]  # what the listeners match an urgent one by
    if MSG_ID.fullmatch(str(m.get("re"))):
        out["re"] = m["re"]
    if m.get("urgent") is True and out["to"] != "*":
        out["urgent"] = True
    return out


def wait(cfg: dict, me: dict, after: int, timeout: float) -> tuple:
    """inbox(), waiting up to `timeout` seconds for something to arrive (polls the file twice a second)."""
    end = time.time() + max(0.0, timeout)
    while True:
        got, pos = inbox(cfg, me, after)
        if got or time.time() >= end:
            return got, pos
        time.sleep(min(0.5, max(0.0, end - time.time())))


def save_status(cfg: dict, who: str, status: dict) -> None:
    """Keep the last status a session reported while the hub was unreachable, for `list` meanwhile."""
    if _sender_id(who):
        kept = {k: one_line(status.get(k), cap) for k, cap in STATUS_FIELDS.items() if status.get(k)}
        points = status.get("points") if isinstance(status.get("points"), list) else []
        kept["points"] = [one_line(x, 300) for x in points[:10] if x]
        d = bus_dir(cfg)
        with _lock(d):
            _write_json(d / "status" / f"{who}.json", {**kept, "ts": int(time.time())})


def drop_status(cfg: dict, who: str) -> None:
    """The hub has a newer status: forget the one kept in an outage. Never raises."""
    with contextlib.suppress(Exception):
        if _sender_id(who):
            (_state_home() / "hiroba" / "bus" / hub_key(cfg) / "status" / f"{who}.json").unlink()


def statuses(cfg: dict) -> dict:
    """{id: the last status it reported during an outage}."""
    try:
        d = bus_dir(cfg)
    except BusError:
        return {}
    return {p.stem: s for p in sorted((d / "status").glob("*.json")) if (s := _read_json(p))}
