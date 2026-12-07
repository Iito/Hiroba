"""Wait-time metrics, the writer: one append-only event log, <root>/.review/metrics.jsonl.

One JSON object per line, {"ts": ISO seconds (local time, like decisions.jsonl), "ev": name, ...}. A line holds
ids, card paths, shas, action and state names, session ids, line numbers and times, and nothing else: never a note,
a message's text, a card's text, a token, a prompt or a passcode. log() keeps only the field names in FIELDS, so a
caller can't put text in by mistake. A line is flat, so a later field (a space, a reviewer) is one more key.

Shared by the hub and the local board.py (claims and blockers are written by board.py's core, which both run), so
it takes the root, like sessionlog.py. Writing never fails and never slows the caller: errors are dropped, nothing is
fsynced, one lock per process and one O_APPEND write per line. Past MAX_BYTES the log moves to metrics.jsonl.1 (one
old file is kept) and starts again. Two processes rotating at the same instant can lose the lines between; appends
alone never lose anything.

The "metrics" feature in Settings (settings.json, features.metrics, on by default) turns the writing off; reading
what is there still works (hub/metrics.py).
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

NAME = "metrics.jsonl"
MAX_BYTES = 20 * 1024 * 1024
FIELD_MAX = 300  # a card path is the longest value a line holds
# Every field a line may carry. Anything else passed to log() is dropped: these are all ids, paths, shas, names
# of actions and states, numbers and times.
FIELDS = ("session", "by", "path", "item", "sha", "now_sha", "action", "line", "click_ts", "msg", "msg_ts", "to",
          "state", "prev", "card", "since", "expires", "ttl", "holder", "last", "where", "at")
_LOCK = threading.Lock()
_ON: dict = {}  # settings.json path -> (file signature, on)


def path(root) -> Path:
    return Path(root) / ".review" / NAME


def enabled(root) -> bool:
    """features.metrics in <root>/.review/settings.json: on unless it is false. Read only when the file changed."""
    f = Path(root) / ".review" / "settings.json"
    try:
        st = f.stat()
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return True
    got = _ON.get(str(f))
    if got and got[0] == sig:
        return got[1]
    try:
        d = json.loads(f.read_text())
        on = (d.get("features") or {}).get("metrics") is not False if isinstance(d, dict) else True
    except (OSError, ValueError, AttributeError):
        on = True
    _ON[str(f)] = (sig, on)
    return on


def iso(ts=None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else float(ts)).isoformat(timespec="seconds")


def line(ev: str, ts=None, **fields) -> bytes:
    out = {"ts": iso(ts), "ev": ev}
    for k in FIELDS:
        v = fields.get(k)
        if v is None or isinstance(v, bool):
            continue
        if isinstance(v, str):
            out[k] = "".join(c for c in v if c.isprintable())[:FIELD_MAX]
        elif isinstance(v, (int, float)):
            out[k] = v
    return (json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def log(root, ev: str, ts=None, **fields) -> bool:
    """Append one event; `ts` (epoch seconds) when the moment was earlier than now and is known exactly. True if
    it was written. Never raises."""
    try:
        if not enabled(root):
            return False
        data = line(ev, ts, **fields)
        p = path(root)
        with _LOCK:
            try:
                size = p.stat().st_size
            except FileNotFoundError:
                size = 0
            if size and size + len(data) > MAX_BYTES:
                os.replace(p, p.with_name(NAME + ".1"))
            p.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(p), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
        return True
    except Exception:  # noqa: BLE001 - a metric is never a reason for the work to fail
        return False


def read(root) -> list:
    """Every event in metrics.jsonl.1 then metrics.jsonl, oldest file first; a damaged line is skipped."""
    out = []
    p = path(root)
    for f in (p.with_name(NAME + ".1"), p):
        try:
            raw = f.read_bytes().decode("utf-8", errors="replace").split("\n")[:-1]
        except OSError:
            continue
        for l in raw:
            try:
                e = json.loads(l)
            except ValueError:
                continue
            if isinstance(e, dict) and isinstance(e.get("ev"), str):
                out.append(e)
    return out
