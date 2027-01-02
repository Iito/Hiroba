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
the hub can say that. When the hub answers again, board.py forwards what is still owed (pending()/mark_forwarded()).
Standard library only.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

PRESENT_FOR = 6 * 3600  # a presence record older than this is a session that has gone (the board's Quiet line)
MAX_BODY = 8000  # as the hub: 1 to 8000 characters
LOCK_WAIT = 5.0
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
RESERVED = ("user", "hub")  # the hub's own names: no session id, sender or presence on the bus may be one


def _sender_id(v) -> bool:
    """An id a bus message may come from: id-shaped, and never user or hub in any case."""
    return isinstance(v, str) and bool(ID_RE.fullmatch(v)) and v.lower() not in RESERVED
SPACE_RE = re.compile(r"[a-z][a-z0-9-]{0,30}")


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


def bus_dir(cfg: dict) -> Path:
    d = _state_home() / "hiroba" / "bus" / hub_key(cfg)
    for p in (d.parent, d, d / "presence", d / "status"):
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(p, 0o700)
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
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def one_line(v, cap: int) -> str:
    """A peer's short text, safe to print in a list: on one line (every line-separator variant collapsed), no control
    characters (no terminal escape, nothing that moves the cursor), at most `cap` characters. A status or a name on
    the bus comes from another session, and a line of its own could pose as "#n from user (verified)"."""
    t = re.sub(r"[\r\n\x0b\x0c\x1c-\x1e\x85\u2028\u2029]+", " ", str(v or ""))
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
        if space is None or not isinstance(rec, dict) or not _sender_id(rec.get("id")) or rec.get("legacy"):
            return
        d = bus_dir(cfg)
        _write_json(d / "presence" / f"{rec['id']}.json",
                    {"id": rec["id"], "name": one_line(rec.get("name"), 80), "space": _space(space),
                     "host": one_line(host, 16), "sid": sid_, "ts": int(time.time())})
    except Exception:  # noqa: BLE001
        pass


def present(cfg: dict, now: float | None = None) -> list:
    """The sessions seen on this machine within PRESENT_FOR, newest first."""
    now = time.time() if now is None else now
    out = []
    for p in (bus_dir(cfg) / "presence").glob("*.json"):
        r = _read_json(p)
        if r and _sender_id(r.get("id")) and isinstance(r.get("ts"), (int, float)) and now - r["ts"] <= PRESENT_FOR:
            # Rebuilt from checked fields: any session can write the folder, and a name or host lands in a printed
            # line or a command's text (wake-hook.py watch). A name as the hub would have it, never user or hub.
            out.append({"id": r["id"], "name": sender_name(r.get("name"), r["id"]), "space": _space(r.get("space")),
                        "host": one_line(r.get("host"), 16), "ts": r["ts"],
                        "sid": r["sid"] if isinstance(r.get("sid"), str) and ID_RE.fullmatch(r["sid"]) else ""})
    return sorted(out, key=lambda r: -r["ts"])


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


def _messages(d: Path) -> list:
    try:
        raw = (d / "messages.jsonl").read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in raw.split("\n")[:-1] if raw.endswith("\n") else raw.split("\n") if raw else []:  # as the TypeScript readers
        try:
            m = json.loads(line)
        except ValueError:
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
    d = bus_dir(cfg)
    space = _space(frm.get("space"))
    with _lock(d):
        msgs = _messages(d)
        target = None
        if re_:
            orig = next((m for m in msgs if m and m.get("id") == re_), None)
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
        m = {"id": f"L{n}", "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "from": sender_name(frm.get("name"), frm["id"]), "from_id": frm["id"], "to": target["id"] if target else "*",
             "body": body, "space": space, "local": True}
        if target and target.get("name"):
            m["to_name"] = target["name"]
        if re_:
            m["re"] = re_
        if urgent:
            m["urgent"] = True
        fd = os.open(str(d / "messages.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(m) + "\n")  # ASCII: no separator of any reader's sits inside a line
    return m


def inbox(cfg: dict, me: dict, after: int = 0) -> tuple:
    """(messages for the session `me` past position `after`, the position to keep): those addressed to it, and
    broadcasts of its space from other sessions."""
    if me.get("space", "") is None:
        return [], after
    msgs = _messages(bus_dir(cfg))
    space = _space(me.get("space"))
    out = []
    for m in msgs[after:]:
        c = _clean(m)
        if c and c["from_id"] != me["id"] and c["space"] == space and c["to"] in (me["id"], "*"):
            out.append(c)
    return out, len(msgs)


MSG_ID = re.compile(r"L[0-9]{1,12}")
TS_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def _clean(m) -> dict | None:
    """A bus message rebuilt from its known fields, each checked: any session can write the file, and every field
    lands in a printed header (#L3 from ... at ...). Never verified (see sender_name); None for one that isn't sound."""
    if not isinstance(m, dict) or not MSG_ID.fullmatch(str(m.get("id"))) or not isinstance(m.get("body"), str):
        return None
    if not _sender_id(m.get("from_id")) or not (m.get("to") == "*" or ID_RE.fullmatch(str(m.get("to") or ""))):
        return None
    out = {"id": m["id"], "ts": m["ts"] if isinstance(m.get("ts"), str) and TS_RE.fullmatch(m["ts"]) else "1970-01-01T00:00:00Z",
           "from": sender_name(m.get("from"), m["from_id"]), "from_id": m["from_id"], "to": m["to"],
           "body": m["body"][:MAX_BODY], "space": _space(m.get("space")), "local": True}
    if MSG_ID.fullmatch(str(m.get("re"))):
        out["re"] = m["re"]
    if m.get("urgent") is True:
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
    """Keep the last status a session reported while the hub was unreachable, for forwarding."""
    if ID_RE.fullmatch(who or ""):
        kept = {k: one_line(status.get(k), cap) for k, cap in STATUS_FIELDS.items() if status.get(k)}
        points = status.get("points") if isinstance(status.get("points"), list) else []
        kept["points"] = [one_line(x, 300) for x in points[:10] if x]
        d = bus_dir(cfg)
        with _lock(d):
            _write_json(d / "status" / f"{who}.json", {**kept, "ts": int(time.time())})


def pending(cfg: dict) -> tuple:
    """(messages, statuses) still owed to the hub: messages not yet forwarded, and the saved statuses."""
    d = bus_dir(cfg)
    msgs = [m for m in _messages(d) if m and not m.get("forwarded")]
    stats = []
    for p in sorted((d / "status").glob("*.json")):
        s = _read_json(p)
        if s:
            stats.append((p.stem, s))
    return msgs, stats


def mark_forwarded(cfg: dict, msg_ids=(), status_ids=()) -> None:
    """Record that the hub has these messages and statuses now, so they are never sent to it twice."""
    d = bus_dir(cfg)
    with _lock(d):
        if msg_ids:
            msgs = _messages(d)
            done = set(msg_ids)
            lines = []
            for m in msgs:
                if m and m.get("id") in done:
                    m = {**m, "forwarded": True}
                lines.append(json.dumps(m) if m else "")
            tmp = d / f".messages.{os.getpid()}.tmp"
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("".join(line + "\n" for line in lines))  # same line count: every cursor keeps its place
            os.replace(tmp, d / "messages.jsonl")
        for sid in status_ids:
            with contextlib.suppress(OSError):
                (d / "status" / f"{sid}.json").unlink()
