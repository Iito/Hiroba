"""Wait-time metrics, the writer: one append-only event log, <root>/.review/metrics.jsonl.

One JSON object per line, {"ts": ISO seconds (local time, like decisions.jsonl), "ev": name, ...}. A line holds
ids, card paths, shas, action and state names, session ids, line numbers and times, and nothing else: never a note,
a message's text, a card's text, a token, a prompt or a passcode. log() keeps only the field names in FIELDS, so a
caller can't put text in by mistake. A line is flat, so a later field (a space, a reviewer) is one more key.

Shared by the hub and the local board.py (claims and blockers are written by board.py's core, which both run), so
it takes the root, like sessionlog.py. Writing never fails and never slows the caller: errors are dropped (one
warning per process), nothing is fsynced, one lock per process and one O_APPEND write per line. Past MAX_BYTES the
log moves to metrics.jsonl.1 (one old file is kept) and starts again. The move happens under the session registry's
file lock (ids._lock), which every process on this machine shares, and only after the size is read again under it,
so two processes can't both rotate and lose the first one's file. The lock is tried once, never waited for: when it
is busy the line goes to the full file and a later write rotates, so a caller is never stalled.

The "metrics" feature in Settings (settings.json, features.metrics, on by default) turns the writing off; reading
what is there still works (hub/metrics.py).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import os
import sys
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
          "state", "prev", "card", "key", "since", "expires", "ttl", "holder", "last", "where", "at")
_LOCK = threading.Lock()
_WARNED = [False]
_SALT: dict = {}  # root -> this hub's secret for hashing claim keys
SALT_NAME = "metrics.salt"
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


def is_card(root, rel: str) -> bool:
    """Whether a claim key names a card in the folder now."""
    rel = str(rel or "")
    try:
        parts = Path(rel).parts
        return bool(rel.endswith(".md") and parts and not any(x.startswith(".") or x == ".." for x in parts)
                    and (Path(root) / rel).is_file())
    except (OSError, ValueError):
        return False


def _salt(root) -> bytes:
    """This hub's secret for claim key hashes: random, made once in .review/metrics.salt (mode 600), so a short key
    can't be found by hashing guesses, while one key keeps one hash on this hub."""
    k = str(Path(root))
    if k in _SALT:
        return _SALT[k]
    f = Path(root) / ".review" / SALT_NAME
    for _ in range(50):
        try:
            got = f.read_bytes()
            if len(got) >= 32:
                _SALT[k] = got
                return got
        except FileNotFoundError:
            try:
                fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass  # another process is writing it: read it on the next turn
            else:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(secrets.token_hex(32).encode())
                continue
        time.sleep(0.01)
    raise OSError("no metrics salt")


def claim_target(root, rel: str, card: bool | None = None) -> dict:
    """How a claim names what it holds: {"card": path} when it is a card (`card`, else whether the key is a card in
    the folder now), else {"key": a salted hash}. A claim key is free text (a task, a branch), so it is never
    written as is. The claim file keeps whether it was taken on a card, so its release or expiry is named the same
    way after the card is gone."""
    rel = str(rel or "")
    if is_card(root, rel) if card is None else card:
        return {"card": rel}
    try:
        return {"key": "h:" + hmac.new(_salt(root), rel.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:16]}
    except OSError:
        return {}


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
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        with _LOCK:
            p.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(p), flags, 0o644)
            try:
                size = os.fstat(fd).st_size  # the file this fd writes to, not a size read before someone rotated it
                if size and size + len(data) > MAX_BYTES:
                    os.close(fd)
                    fd = -1
                    _rotate(root, p, len(data))  # never waits: when the lock is busy a later write rotates
                    fd = os.open(str(p), flags, 0o644)
                os.write(fd, data)
            finally:
                if fd >= 0:
                    os.close(fd)
        return True
    except Exception as e:  # noqa: BLE001 - a metric is never a reason for the work to fail
        if not _WARNED[0]:
            _WARNED[0] = True
            print(f"metrics: not logged ({type(e).__name__}: {e}); later failures are not reported", file=sys.stderr,
                  flush=True)
        return False


def _rotate(root, p: Path, need: int) -> bool:
    """Move a full log to metrics.jsonl.1 under the cross-process lock (the session registry's, which every hub and
    CLI process on this machine takes), after reading its size again there: another process may have rotated it
    already. Takes the lock without waiting: when it is busy (or held by this very thread) nothing moves, the line
    is appended to the full file, and a later write rotates. True if it moved the file."""
    import ids  # ids.py next to this file
    if not ids._TLOCK.acquire(blocking=False):
        return False
    try:
        lock = ids._paths(Path(root))[2]
        try:
            os.close(os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            return False
        try:
            size = os.stat(p).st_size
            if size + need > MAX_BYTES:
                os.replace(p, p.with_name(NAME + ".1"))
                return True
            return False
        except FileNotFoundError:
            return False
        finally:
            try:
                os.unlink(lock)
            except OSError:
                pass
    finally:
        ids._TLOCK.release()


def lines(f):
    """The JSON objects of a JSONL file, one at a time, split on "\\n" only; a damaged or unfinished line is skipped."""
    try:
        fh = open(f, "rb")
    except OSError:
        return
    with fh:
        for raw in fh:
            if not raw.endswith(b"\n"):
                return  # still being written
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if isinstance(e, dict):
                yield e


def events(root):
    """Every event in metrics.jsonl.1 then metrics.jsonl, in the order written, streamed."""
    p = path(root)
    for f in (p.with_name(NAME + ".1"), p):
        for e in lines(f):
            if isinstance(e.get("ev"), str):
                yield e


def read(root) -> list:
    return list(events(root))
