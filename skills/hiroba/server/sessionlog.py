"""Per-session history for Hiroba's session pages: an append-only event log and a small meta file,
both keyed by the hub id (see ids.py), both under <root>/.sessions/.

    <root>/.sessions/log/<id>.jsonl   one short JSON line per event, {"t": type, "ts": seconds, ...}
    <root>/.sessions/meta/<id>.json   current details and counters (atomic replace)

A page for one session reads one meta file and the tail of one log; it never scans decisions.jsonl
or the message log. Standard library only; every function takes `root` first, like ids.py, so the
hub and the local board.py can both call it. Nothing here raises on a missing or unwritable file:
history is a record of the work, never a reason for the work to fail.

Caps: a line is at most MAX_LINE bytes (written with one O_APPEND write); a log holds at most
MAX_EVENTS events or MAX_BYTES bytes, then the oldest half is dropped and a `trimmed` line leads.
Inside one process (the hub's threads) an append and a trim never interleave, so nothing is lost. Two
processes (the hub and a local board.py) trimming the same log at the same instant can still lose the
lines appended in between; appends alone never lose anything.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
from pathlib import Path

MAX_EVENTS = 2000
MAX_BYTES = 256 * 1024
MAX_LINE = 1024             # a whole event line, newline included
FIELD_MAX = 200             # one string field of an event
TAIL_BYTES = 64 * 1024      # what a page view reads at most
_COUNT_AT = 36000           # 2000 shortest lines: below this size the event cap cannot be hit
_COUNTS: dict = {}          # log path -> events believed to be in it; set by one count, then kept by append

# The details a client may report, each with its length cap. See clean() for what is let through.
FIELDS = {"agent": 32, "agent_version": 32, "model": 80, "effort": 16, "mode": 32,
          "client": 16, "os": 32, "via": 8}
VIA = ("hook", "self")      # who reported: a hook (trusted) or the agent itself
COUNTS = ("posted", "accepted", "rejected", "msg_in", "msg_out", "turns")

_ID = re.compile(r"[a-z0-9]{4,6}")
_TYPE = re.compile(r"[a-z_]{1,16}")
_BAD = re.compile(r"[^A-Za-z0-9 ._:/@+()\[\]-]")
_SPACE = re.compile(r"\s+")
_LOCK = threading.RLock()


# ---- paths ------------------------------------------------------------------------------------

def _ok(id_) -> bool:
    return isinstance(id_, str) and bool(_ID.fullmatch(id_))


def log_path(root, id_) -> Path:
    return Path(root) / ".sessions" / "log" / f"{id_}.jsonl"


def meta_path(root, id_) -> Path:
    return Path(root) / ".sessions" / "meta" / f"{id_}.json"


# ---- sanitising -------------------------------------------------------------------------------

def clean(raw, cap: int) -> str:
    """A client-supplied label as stored: text only (a number is accepted, a bool, list or object is
    not), whitespace folded to one space, every character outside [A-Za-z0-9 ._:/@+()\\[\\]-] dropped,
    then cut to `cap`. Nothing that survives can open a tag, an entity or a quote, and the page still
    escapes it."""
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        return ""
    s = _BAD.sub("", _SPACE.sub(" ", str(raw))).strip()
    return s[:cap].strip()


def clean_fields(body) -> dict:
    """The details present in a request body, cleaned; keys that are absent or empty after cleaning
    are left out (absent means "no change", never "clear"). Reads only the names in FIELDS."""
    out: dict = {}
    if not isinstance(body, dict):
        return out
    for k, cap in FIELDS.items():
        v = clean(body.get(k), cap)
        if k == "via" and v not in VIA:
            continue
        if v:
            out[k] = v
    return out


# ---- the event log ----------------------------------------------------------------------------

def _line(t: str, ts: int, fields: dict) -> bytes | None:
    ev = {}
    for k, v in fields.items():
        if not isinstance(k, str) or k in ("t", "ts"):
            continue
        if isinstance(v, str):
            v = "".join(c for c in v if c.isprintable())[:FIELD_MAX]
        elif not (v is None or isinstance(v, (int, float))):   # no nested data in an event
            continue
        ev[k] = v
    ev = {"t": t, "ts": ts, **ev}
    for _ in range(40):
        b = (json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(b) <= MAX_LINE:
            return b
        longest = max((k for k in ev if k not in ("t", "ts") and isinstance(ev[k], str)),
                      key=lambda k: len(ev[k]), default=None)
        if longest is None:
            return None
        ev[longest] = ev[longest][:len(ev[longest]) // 2]
    return None


def append(root, id_, t: str, /, now=None, **fields) -> bool:
    """Add one event to a session's log. True if it was written. `t` is a short lowercase type
    (a-z and _, at most 16); `fields` are short strings or numbers. The log is trimmed when it
    passes its caps."""
    if not _ok(id_) or not isinstance(t, str) or not _TYPE.fullmatch(t):
        return False
    ts = int(time.time()) if now is None else int(now)
    line = _line(t, ts, fields)
    if line is None:
        return False
    p = log_path(root, id_)
    with _LOCK:   # a trim rewrites the file: an append between its read and its replace would be lost
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(p), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, line)
                size = os.fstat(fd).st_size
            finally:
                os.close(fd)
        except OSError:
            return False
        key = str(p)
        if size > MAX_BYTES:
            trim(root, id_, now=ts)
        elif size > _COUNT_AT or key in _COUNTS:
            # Below _COUNT_AT the event cap cannot be hit. Above it the lines are counted once (the
            # first time this process sees the log that big) and then by adding one per append, so a
            # normal append reads nothing. A count gone stale (another process, a purge) is put right by
            # the next trim, which counts the real lines.
            n = _COUNTS.get(key)
            if n is None:
                n = len(_rows(p))
            else:
                n += 1
            _COUNTS[key] = n
            if n > MAX_EVENTS:
                trim(root, id_, now=ts)
    return True


def _rows(p: Path) -> list:
    try:
        data = p.read_bytes()
    except OSError:
        return []
    return [r for r in data.split(b"\n") if r.strip()]


def trim(root, id_, now=None) -> int:
    """Enforce the caps: over MAX_EVENTS events or MAX_BYTES bytes, keep the newest half (and fewer
    if the bytes still do not fit) and put a `trimmed` line, with the running count of dropped
    events, first. Returns how many lines were dropped (0 when within the caps)."""
    if not _ok(id_):
        return 0
    p = log_path(root, id_)
    ts = int(time.time()) if now is None else int(now)
    with _LOCK:
        rows = _rows(p)
        _COUNTS[str(p)] = len(rows)
        if len(rows) <= MAX_EVENTS and sum(len(r) + 1 for r in rows) <= MAX_BYTES:
            return 0
        keep = rows[len(rows) // 2:]
        while len(keep) > 1 and sum(len(r) + 1 for r in keep) > MAX_BYTES // 2:
            keep = keep[len(keep) // 2:]
        dropped = 0
        for r in rows[:len(rows) - len(keep)]:
            try:
                ev = json.loads(r)
            except ValueError:
                ev = {}
            d = ev.get("dropped") if isinstance(ev, dict) and ev.get("t") == "trimmed" else None
            dropped += d if isinstance(d, int) and not isinstance(d, bool) and d > 0 else 1
        head = _line("trimmed", ts, {"dropped": dropped})
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_bytes(head + b"\n".join(keep) + b"\n")
            os.replace(tmp, p)
            _COUNTS[str(p)] = len(keep) + 1
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink()
            return 0
    return len(rows) - len(keep)


def _tail_one(p: Path, max_bytes: int) -> list:
    try:
        with open(p, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            start = max(0, size - max_bytes)
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    rows = data.split(b"\n")
    if start > 0:
        rows = rows[1:]            # the first row is most likely cut in the middle
    out = []
    for r in rows:
        try:
            ev = json.loads(r)
        except ValueError:
            continue
        if isinstance(ev, dict) and isinstance(ev.get("t"), str):
            out.append(ev)
    return out


def log_bytes(root, ids) -> int:
    """The size of the logs of one hub id or several together (0 for a missing one)."""
    n = 0
    for i in ([ids] if isinstance(ids, str) else ids):
        try:
            n += log_path(root, i).stat().st_size if _ok(i) else 0
        except OSError:
            pass
    return n


def tail(root, ids, limit: int | None = None, max_bytes: int = TAIL_BYTES) -> list:
    """The newest events, oldest first. `ids` is one hub id or several (a session and the ids folded
    into it, see ids.ids_of): their events are merged by time. Reads at most `max_bytes` from the end of
    each file, skips a line that is cut or not JSON, and returns at most `limit` events (the newest)."""
    ids = [ids] if isinstance(ids, str) else sorted(ids)
    evs = []
    for i in ids:
        if _ok(i):
            evs.extend(_tail_one(log_path(root, i), max_bytes))
    # Always by time (stable, so equal seconds keep file order): a line appended late, or the logs of
    # several ids, must not come out of order.
    evs.sort(key=lambda e: e["ts"] if isinstance(e.get("ts"), (int, float)) and not isinstance(e.get("ts"), bool) else 0)
    return evs[-limit:] if limit else evs


# ---- the meta file ----------------------------------------------------------------------------

def get_meta(root, id_) -> dict:
    """The meta record, {} when there is none. Do not rely on any key being present."""
    if not _ok(id_):
        return {}
    try:
        d = json.loads(meta_path(root, id_).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _save_meta(root, id_, d: dict) -> bool:
    p = meta_path(root, id_)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False
    return True


def field_via(meta: dict, key: str) -> str:
    """Who reported `key`: "hook", "self" or "" (never reported). Per field (meta["via_<key>"]); a meta
    file written before that has one `via` for the whole record, which is read for the fields with none."""
    v = meta.get("via_" + key) if isinstance(meta, dict) else None
    if v not in VIA:
        v = meta.get("via") if isinstance(meta, dict) and meta.get(key) else ""
    return v if v in VIA else ""


def update_meta(root, id_, fields: dict, now=None) -> dict:
    """Fold reported details (already cleaned: see clean_fields) into the meta file. Empty values
    change nothing. Each detail remembers who reported it (meta["via_<name>"]): a report with a `via`
    of "hook" is a hook's, and a report with none or an unknown one counts as the agent's own ("self").
    A self-reported value never replaces one a hook reported, but may fill a blank. A changed model,
    when one was known before, appends a `model` event {from, to}. Writes only when something changed.
    Returns the meta as it is now. `via` is the client's own label: it says what the client claims, not
    what the hub has verified."""
    if not _ok(id_) or not isinstance(fields, dict):
        return {}
    ts = int(time.time()) if now is None else int(now)
    with _LOCK:
        meta = get_meta(root, id_)
        new = dict(meta)
        via = clean(fields.get("via"), FIELDS["via"])
        via = via if via in VIA else "self"
        old_model = meta.get("model", "")
        for k, cap in FIELDS.items():
            v = clean(fields.get(k), cap)
            if k == "via" or not v:
                continue
            if via == "self" and meta.get(k) and field_via(meta, k) == "hook":
                continue
            new[k] = v
            new["via_" + k] = via
        if new != meta:
            _save_meta(root, id_, new)
            if old_model and new.get("model") and new["model"] != old_model:
                append(root, id_, "model", now=ts, **{"from": old_model, "to": new["model"]})
        return new


SUMMARY_MAX = 600


def clean_summary(raw) -> str:
    """The summary as stored: text, control characters dropped, whitespace folded, cut to SUMMARY_MAX.
    Unicode stays; the page escapes it and links it through linkify."""
    if not isinstance(raw, str):
        return ""
    return _SPACE.sub(" ", "".join(c if c.isprintable() or c in "\n\t" else " " for c in raw)).strip()[:SUMMARY_MAX].strip()


def set_summary(root, id_, text, now=None) -> bool:
    """Replace the agent-written summary (meta["summary"], summary_ts) and log a `summary` event. A text
    equal to the current one changes nothing. Returns whether it was written."""
    text = clean_summary(text)
    if not _ok(id_) or not text:
        return False
    ts = int(time.time()) if now is None else int(now)
    with _LOCK:
        meta = get_meta(root, id_)
        if meta.get("summary") == text:
            return False
        meta["summary"], meta["summary_ts"] = text, ts
        if not _save_meta(root, id_, meta):
            return False
    append(root, id_, "summary", now=ts, text=text)
    return True


def bump(root, id_, key: str, n: int = 1) -> None:
    """Add to one of the counters in meta["counts"] (posted, accepted, rejected, msg_in, msg_out, turns)."""
    if not _ok(id_) or key not in COUNTS:
        return
    with _LOCK:
        meta = get_meta(root, id_)
        counts = meta.get("counts") if isinstance(meta.get("counts"), dict) else {}
        counts[key] = (counts[key] if isinstance(counts.get(key), int) else 0) + int(n)
        meta["counts"] = counts
        _save_meta(root, id_, meta)


def life(root, id_, alive: bool, new: bool = False, now=None) -> str:
    """Note that a session is running (alive) or has ended, writing `start`, `resume` or `end` once per
    change. meta["life"] is "on" or "off" and is what makes a repeated call a no-op, so any path that
    sees the session (a heartbeat, /api/session, a local sync) may call it every time. The first
    sighting writes `start` only when `new` (the registry just minted the id): a session that existed
    before history began is recorded silently. Returns the event written, or "". One meta read per
    call; a write only on a change."""
    if not _ok(id_):
        return ""
    ts = int(time.time()) if now is None else int(now)
    with _LOCK:
        meta = get_meta(root, id_)
        prev = meta.get("life")
        if alive:
            if prev == "on":
                return ""
            ev = "resume" if prev == "off" else ("start" if new else "")
        else:
            if prev == "off":
                return ""
            ev = "end"
        meta["life"] = "on" if alive else "off"
        if not _save_meta(root, id_, meta):
            return ""
        if ev:
            append(root, id_, ev, now=ts)
        return ev


# ---- retention --------------------------------------------------------------------------------

def purge(root, ids) -> int:
    """Delete the log and meta file of each id (a forgotten session). Returns how many files went."""
    n = 0
    for i in ([ids] if isinstance(ids, str) else ids):
        if not _ok(i):
            continue
        for p in (log_path(root, i), meta_path(root, i)):
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
        _COUNTS.pop(str(log_path(root, i)), None)
    return n
