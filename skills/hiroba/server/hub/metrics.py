"""Wait-time metrics: what the hub logs to .review/metrics.jsonl (through metricslog.py) and the numbers read back.

The hub notes each moment where it sees it. A session's poll cursor passing a click or a message (pickup,
from note_poll), the reviewer opening a card's page (view), a card posted over the API, a card file the folder scan
finds new or gone, a session's heartbeat state changing, and periods with no agent listening for clicks (the
Inbox's "No agent is listening" banner). Claims and blockers are logged by board.py's core (metricslog), which
the hub and the local CLI both run. Nothing here may fail or slow a request: every entry point swallows errors.
Layer: config -> store -> messages -> metrics (store and messages names are imported at call time)."""
from __future__ import annotations

import json
import threading
import time

import metricslog  # metricslog.py next to serve.py: the writer, shared with board.py
from hub.config import DECISIONS, LISTENERS, ROOT, SIGNAL, STOPPING

EVERY = 20.0  # seconds between folder scans: a card's "gone" time is at most this late
LISTEN_GRACE = 60  # a listener counts for a minute after its last poll (pairing.listening)
_LOCK = threading.Lock()


def log(ev: str, ts=None, **fields) -> bool:
    return metricslog.log(ROOT, ev, ts, **fields)


# ---------- pickups: a session's poll cursor passing a click or a message ----------

def note_pickups(key: str, kind: str, old, new) -> None:
    """Session `key` moved its `kind` cursor ("click" or "msg") from `old` to `new`: every click or message for it
    in between was handled by then. Nothing for a first cursor (old None: there is no earlier place to pass from),
    a cursor that went back, or one past the end of the log (it was cleared)."""
    try:
        if not isinstance(old, int) or isinstance(old, bool) or old < 0 or new <= old or not metricslog.enabled(ROOT):
            return
        if kind == "click":
            _click_pickups(key, old, new)
        elif kind == "msg":
            _msg_pickups(key, old, new)
    except Exception:  # noqa: BLE001 - a metric never fails a poll
        pass


def _click_pickups(key: str, old: int, new: int) -> None:
    from hub.store import _scope, click_is_for, jsonl_lines
    lines = jsonl_lines(DECISIONS)
    if new > len(lines):
        return
    _r, mine, names, _m0, c0 = _scope(key)
    if c0 > len(lines):
        c0 = 0
    for i in range(max(old, c0), new):
        try:
            e = json.loads(lines[i])
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("action") in SIGNAL and click_is_for(e, mine, names):
            log("click.pickup", session=key, line=i + 1, click_ts=e.get("ts"), path=e.get("path"), item=e.get("item"),
                sha=e.get("sha"), action=e.get("action"))


def _msg_pickups(key: str, old: int, new: int) -> None:
    from hub.messages import MSGLOG, msg_from, msg_to
    from hub.store import _scope, jsonl_lines
    lines = jsonl_lines(MSGLOG)
    if new > len(lines):
        return
    _r, mine, names, m0, _c0 = _scope(key)
    if m0 > len(lines):
        m0 = 0
    for i in range(max(old, m0), new):
        try:
            m = json.loads(lines[i])
        except ValueError:
            continue
        if not isinstance(m, dict):
            continue
        if m.get("to") == "*":
            if msg_from(m, mine, names):
                continue
            to = "*"
        elif msg_to(m, mine, names):
            to = "direct"
        else:
            continue
        log("msg.pickup", session=key, msg=m.get("id") if isinstance(m.get("id"), int) else i + 1, msg_ts=m.get("ts"), to=to)


# ---------- cards: posted, viewed, seen by the folder scan, gone ----------

_VIEWED: set = set()  # (path, sha) whose page this process has logged a view of
_POSTED: dict = {}  # path -> sha posted over the API, so the scan doesn't log it again
_CARDS: dict = {}  # path -> ((mtime_ns, size), sha) as the last scan found it
_SCANNED = [False]


def note_view(rel: str, digest: str) -> None:
    """The reviewer opened a card's page: logged the first time per version (per hub process; the reader keeps the
    earliest). Only the page counts: the Inbox lists cards, which is not reading one."""
    try:
        key = (rel, digest)
        if key in _VIEWED:
            return
        if len(_VIEWED) > 20000:
            _VIEWED.clear()
        _VIEWED.add(key)
        log("card.view", path=rel, sha=digest, by="reviewer", where="page")
    except Exception:  # noqa: BLE001
        pass


def note_post(rel: str, digest: str, session: str = "") -> None:
    """A card written over POST /api/draft: the exact moment it was posted."""
    try:
        _POSTED[rel] = digest
        log("card.post", path=rel, sha=digest, session=session or None)
    except Exception:  # noqa: BLE001
        pass


def scan_cards() -> None:
    """One pass over the cards. A version the hub has not logged yet (not in versions.jsonl, not posted over the
    API) is logged as card.seen: an agent that writes the file itself is seen here, within EVERY seconds. A card
    whose file is gone (sent, handled or removed) is logged as card.gone with its last sha and last card-wide
    action. Its time is when this scan noticed, so it is an upper bound: the file went within the last EVERY s."""
    from hub.store import _last_version, history, sha, visible
    cur = {}
    for f in ROOT.rglob("*.md"):
        try:
            if not visible(f) or not f.is_file():
                continue
            rel = f.relative_to(ROOT).as_posix()
            st = f.stat()
            sig = (st.st_mtime_ns, st.st_size)
            old = _CARDS.get(rel)
            if old and old[0] == sig:
                cur[rel] = old
                continue
            digest = sha(f.read_bytes())
            if digest != (old[1] if old else None) and _last_version.get(rel) != digest and _POSTED.get(rel) != digest:
                log("card.seen", path=rel, sha=digest)
            cur[rel] = (sig, digest)
        except OSError:
            continue
    if _SCANNED[0]:
        for rel in sorted(set(_CARDS) - set(cur)):
            last = [h.get("action") for h in history(rel) if not h.get("item") and h.get("action") in SIGNAL]
            log("card.gone", path=rel, sha=_CARDS[rel][1], last=last[-1] if last else None)
            _POSTED.pop(rel, None)
    _CARDS.clear()
    _CARDS.update(cur)
    _SCANNED[0] = True


_EXPIRED: set = set()


def scan_claims(now: float) -> None:
    """A claim that ran out and was neither taken over nor released: logged at its own expiry time (exact). Taken
    over, board.claim logs it; the reader keeps one per claim."""
    for f in (ROOT / ".claims").glob("*.json"):
        try:
            c = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        exp = c.get("expires") if isinstance(c, dict) else None
        if isinstance(exp, bool) or not isinstance(exp, (int, float)) or exp > now:
            continue
        key = (str(c.get("card")), c.get("since"), exp)
        if key not in _EXPIRED:
            _EXPIRED.add(key)
            log("claim.expired", exp, card=c.get("card"), session=c.get("owner_id") or "", since=c.get("since"))


# ---------- sessions: heartbeat state transitions ----------

_STATES: dict = {}  # hub id -> the last state logged


def note_state(sid: str, state: str, ts=None) -> None:
    """A heartbeat says session `sid` (its hub id) is in `state` as of `ts`: logged only when it changed. The first
    beat this process sees of a session is logged too (prev left out): its state as of that beat."""
    try:
        if not sid or not isinstance(state, str):
            return
        with _LOCK:
            prev = _STATES.get(sid)
            if prev == state:
                return
            _STATES[sid] = state
        log("session.state", ts, session=sid, state=state, prev=prev)
    except Exception:  # noqa: BLE001
        pass


# ---------- no agent listening (the Inbox banner's condition) ----------

_DEAF = [None]  # None: not checked yet; True: nobody listening since a "listen.none" was logged; False: someone is


def _last_heard(listeners: dict):
    """(someone polling now, the moment the last listener stops counting: its last poll + LISTEN_GRACE, or None)."""
    vals = list(listeners.values())
    if any(l.get("active", 0) > 0 for l in vals):
        return True, None
    return False, (max(l.get("ts", 0) for l in vals) + LISTEN_GRACE) if vals else None


def listen_check(now: float | None = None) -> None:
    """From the watcher: the banner's condition started when the last listener's minute ran out (exact), or at the
    first check when nobody had polled since the hub started."""
    now = time.time() if now is None else now
    try:
        busy, until = _last_heard(LISTENERS)
        with _LOCK:
            if busy or (until is not None and until > now):
                if _DEAF[0]:
                    log("listen.back", now)
                _DEAF[0] = False
                return
            if _DEAF[0] is not True:
                log("listen.none", until if until is not None and _DEAF[0] is False else now)
                _DEAF[0] = True
    except Exception:  # noqa: BLE001
        pass


def listener_arrives(now: float | None = None) -> None:
    """A session starts a long poll for clicks (called before it is counted in). Ends a period with no listener at
    this exact moment; a period that began and ended between two watcher passes is logged whole."""
    now = time.time() if now is None else now
    try:
        busy, until = _last_heard(LISTENERS)
        with _LOCK:
            if _DEAF[0] is True:
                log("listen.back", now)
            elif _DEAF[0] is False and not busy and until is not None and until < now:
                log("listen.none", until)
                log("listen.back", now)
            _DEAF[0] = False
    except Exception:  # noqa: BLE001
        pass


# ---------- the watcher ----------

def watch_once(now: float | None = None) -> None:
    now = time.time() if now is None else now
    if not metricslog.enabled(ROOT):  # off: nothing to compare against when it comes back on
        _CARDS.clear()
        _SCANNED[0] = False
        _DEAF[0] = None
        return
    for step in (scan_cards, lambda: scan_claims(now), lambda: listen_check(now)):
        try:
            step()
        except Exception as e:  # noqa: BLE001 - a full disk or an odd file must not stop the watcher
            print(f"metrics watcher: {type(e).__name__}: {e}", flush=True)


def watcher() -> None:
    while not STOPPING.is_set():
        watch_once()
        STOPPING.wait(EVERY)
