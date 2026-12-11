"""Agent messages, how far each session has read (cursors) and the long polls over both.
Layer: config -> net -> store -> messages."""
from __future__ import annotations  # "int | None" hints on Python 3.9

import json
import os
import threading
import time
from datetime import datetime

import ids
import sessionlog
from hub.config import CLICK, DECISIONS, LISTENERS, REVIEW, ROOT, STOPPING, WAKE
from hub.store import _from_end, _rec, _scope, clicks_for, jsonl_lines
from hub import metrics


# ---------- agent messages ----------
# One append-only log; a message's id is its line number (counted by jsonl_lines, like the click log).
# A line carries both the names and the ids of its two ends: routing uses the ids, and a line from
# before ids (no to_id) is matched by name against every name a session has had.

MSGLOG = ROOT / ".messages" / "log.jsonl"
MSG = threading.Condition()  # held while appending; wakes agents blocked in /api/inbox
MSG_LISTENERS: dict = {}  # session id -> {"active": n, "ts": last seen}: sessions polling for their messages
LISTEN_LOCK = threading.Lock()


def _listen(key: str, delta: int) -> None:
    """Count the session `key` (its id) into (+1) or out of (-1) a message poll, or mark it seen now (0)."""
    with LISTEN_LOCK:
        l = MSG_LISTENERS.setdefault(key, {"active": 0, "ts": 0})
        l["active"] += delta
        l["ts"] = time.time()


def _end(who) -> dict:
    """One end of a message as {"id", "name"}; a bare string is a session id when the registry knows
    it, else a name with no id (a line like 0.13's)."""
    if isinstance(who, dict):
        return who
    rec = ids.get(ROOT, str(who))
    return {"id": rec["id"], "name": rec.get("name", "")} if rec else {"id": "", "name": str(who)}


def post_message(frm, to, body: str, re_: int | None = None, verified: bool = False,
                 urgent: bool = False, space: str = "") -> int:
    """Append a message. `frm` and `to` are {"id", "name"} ({"id": "user", ...} for the reviewer,
    {"id": "*", ...} for everyone). A bare name is stored as a line with no id, as before 0.14.
    `space`, on a hub with spaces, is the sender's: a broadcast reaches only sessions that see it."""
    frm, to = _end(frm), _end(to)
    with MSG:
        MSGLOG.parent.mkdir(parents=True, exist_ok=True)
        try:
            n = len(jsonl_lines(MSGLOG))
        except OSError:
            n = 0
        m = {"id": n + 1, "ts": datetime.now().isoformat(timespec="seconds"),
             "from": frm["name"] or frm["id"], "to": to["name"] or to["id"], "body": body}
        if frm["id"]:
            m["from_id"] = frm["id"]
        if to["id"]:
            m["to_id"] = to["id"]
        if re_:
            m["re"] = re_
        if verified:  # set only by POST /api/say, behind the reviewer sign-in
            m["verified"] = True
        # Urgent asks for a running turn to be interrupted, so an agent may only ask it of one named
        # session: an agent's urgent broadcast would wake and interrupt every session at once. The
        # verified reviewer may still mark a message to everyone urgent.
        if urgent and (m["to"] != "*" or verified):
            m["urgent"] = True
        if space:
            m["space"] = space
        with MSGLOG.open("a") as f:
            at = os.fstat(f.fileno()).st_size   # where this line starts: the session page seeks here
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
        MSG.notify_all()
    with WAKE:
        WAKE.notify_all()
    if to["id"] != "*":   # history, direct messages only: ids and where the line sits, never the body
        extra = {"re": re_} if re_ else {}
        for mine, t, other in ((frm["id"], "msg_out", to["id"]), (to["id"], "msg_in", frm["id"])):
            if mine and mine != "user":
                sessionlog.append(ROOT, mine, t, msg=n + 1, peer=other, off=at, **extra)
                sessionlog.bump(ROOT, mine, t)
    return n + 1


def msg_to(m: dict, mine: set, names: set) -> bool:
    """Whether a message is addressed to this session itself: by id, or by name for a line with no id."""
    if m.get("to_id"):
        return m["to_id"] in mine
    return m.get("to") in names


def msg_from(m: dict, mine: set, names: set) -> bool:
    if m.get("from_id"):
        return m["from_id"] in mine
    return m.get("from") in names


def messages_for(who, after: int) -> tuple:
    """(log line count, messages for the session past line `after`): direct ones, and broadcasts from
    others. A session never gets a message from before it existed."""
    try:
        lines = jsonl_lines(MSGLOG)
    except OSError:
        return 0, []
    if after > len(lines):  # the log was cleared or rotated: everything in it is new
        after = 0
    rec, mine, names, m0, _c0 = _scope(who)
    if m0 > len(lines):  # the log was cleared: this session's start is "from the top" again
        m0 = 0
    seen = session_scope(rec)  # a hub with spaces: a broadcast reaches the sessions that see its sender's space
    out = []
    for raw in lines[max(after, m0):]:
        try:
            m = json.loads(raw)
        except ValueError:
            continue
        if m.get("to") == "*":
            if not msg_from(m, mine, names) and (seen is None or msg_space(m) in (None, *seen.spaces)):
                out.append(m)
        elif msg_to(m, mine, names):
            out.append(m)
    return len(lines), out


def msg_space(m: dict) -> str | None:
    """The space a message was sent from, on a hub with spaces: None for the reviewer's own (every session may read
    those); else the one recorded with it, else (a line from before spaces) its sender session's, else card_space."""
    if m.get("from_id") == "user" or (not m.get("from_id") and m.get("from") == "user"):
        return None
    sp = m.get("space")
    if isinstance(sp, str) and sp:
        return sp
    rec = ids.get(ROOT, m["from_id"]) if isinstance(m.get("from_id"), str) and m["from_id"] else None
    return session_space(rec) if rec is not None else owner_space(None)


def down_message_ok(text: str, frm_space: str, to_space: str) -> bool:
    """Whether a message may go down: from a session of `frm_space` to one of `to_space`, a space that can't read
    `frm_space` (work to personal). The owner's rule (design 16.7 b): only when the text passes the work-vocabulary
    check. That check comes with the carry (S3), which replaces this function; until then nothing goes down, so a
    hub can't be talked into carrying work words into personal by a message."""
    return False


def recent_messages(n: int = 30) -> list:
    """The last n messages, newest first, for the Sessions page."""
    try:
        lines = jsonl_lines(MSGLOG)[-n:]
    except OSError:
        return []
    out = []
    for raw in reversed(lines):
        try:
            out.append(json.loads(raw))
        except ValueError:
            pass
    return out


def heal_starts(who) -> None:
    """Persist the reset of a session's start lines after log.jsonl or decisions.jsonl was cleared, so a
    log that grows past the old start does not hide its first lines again. Only keyed long polls call
    this: reading counts (/api/signal) writes nothing."""
    try:
        rec = _rec(who)
        if ids.get(ROOT, rec["id"]) is not None:
            ids.reset_starts(ROOT, ids.ids_of(ROOT, rec), len(jsonl_lines(MSGLOG)) if MSGLOG.exists() else 0,
                             len(jsonl_lines(DECISIONS)) if DECISIONS.exists() else 0)
    except (OSError, ids.IdError):
        pass


def wait_messages(who, after: int, timeout: float) -> dict:
    rec = _rec(who)
    heal_starts(rec)
    end = time.time() + timeout
    note_poll(rec["id"], "msg", after)  # the cursor it sends is how far it has read
    _listen(rec["id"], 1)
    try:
        # Check and wait under the lock post_message holds, so a message can't land in between.
        with MSG:
            while True:
                _listen(rec["id"], 0)
                n, out = messages_for(rec, after)
                left = end - time.time()
                if out or left <= 0 or STOPPING.is_set():
                    return {"lines": n, "messages": out}
                MSG.wait(min(left, 20))
    finally:
        _listen(rec["id"], -1)


def _iso_ts(s) -> float:
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except ValueError:
        return 0.0


def msg_state(who) -> dict:
    """How a session stands with its messages. listening: blocked in a poll now, or polled within the
    last minute (a waiter re-arms between polls). last: when it last polled, 0 for never. unread:
    messages past the cursor it last sent. waiting_since: when the oldest unread message addressed
    to it was sent, 0 for none; broadcasts don't count, or one "*" would flag every session."""
    rec = _rec(who)
    _r, mine, names, _m0, _c0 = _scope(rec)
    p = polls().get(rec["id"], {})
    l = MSG_LISTENERS.get(rec["id"])
    unread = messages_for(rec, p.get("msg", 0))[1]
    direct = [_iso_ts(m.get("ts")) for m in unread if m.get("to") != "*" and msg_to(m, mine, names)]
    return {"listening": bool(l and (l["active"] > 0 or time.time() - l["ts"] < 60)),
            "last": max(l["ts"] if l else 0, p.get("msg_ts", 0)),
            "unread": len(unread), "waiting_since": min(direct) if direct else 0}


# ---------- how far each session has read ----------
# The cursor a session sends with a poll is the last line it has safely handled. Remembering it
# lets the pages say whether a click or a message has been picked up, per session.

POLLS = REVIEW / "polls.json"  # {session id: {"click": line, "click_ts": ts, "msg": line, "msg_ts": ts}}
POLLS_LOCK = threading.Lock()


def polls() -> dict:
    try:
        d = json.loads(POLLS.read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}


def _save_polls(d: dict) -> None:
    REVIEW.mkdir(exist_ok=True)
    tmp = POLLS.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False))
    os.replace(tmp, POLLS)


def note_poll(key: str, kind: str, after: int) -> None:
    """Remember that session `key` (its id) has read its clicks (kind "click") or messages ("msg") up to line `after`."""
    if after < 0:
        return
    with POLLS_LOCK:
        d = polls()
        prev = d.get(key, {}).get(kind)
        d.setdefault(key, {}).update({kind: after, kind + "_ts": int(time.time())})
        _save_polls(d)
    metrics.note_pickups(key, kind, prev, after)  # what this cursor passed was picked up by now (never raises)


def _higher(a: dict, b: dict) -> dict:
    """Two poll entries for one session: the further cursor of each kind, with its time."""
    out = dict(a)
    for kind in ("click", "msg"):
        if kind in b and b[kind] >= out.get(kind, -1):
            out[kind] = b[kind]
            ts = max(b.get(kind + "_ts", 0), out.get(kind + "_ts", 0))
            if ts:
                out[kind + "_ts"] = ts
    return out


def merge_cursors(into_id: str, from_id: str) -> None:
    """A named session was folded into a host session: it keeps the higher read cursors of the two."""
    with POLLS_LOCK:
        d = polls()
        if from_id not in d:
            return
        gone = d.pop(from_id)
        d[into_id] = _higher(d.get(into_id, {}), gone)
        _save_polls(d)


_FOLDED: set = set()  # merged ids whose cursors are already carried over (per process; merging is idempotent)


def fold_merged() -> None:
    """Carry the read cursors of every session folded into another over to the survivor."""
    pending = [(i, r["merged"]) for i, r in ids.load(ROOT)["sessions"].items()
               if r.get("merged") and i not in _FOLDED]
    for i, into in pending:
        rec = ids.get(ROOT, into)
        if rec is not None and rec["id"] != i:
            merge_cursors(rec["id"], i)
        _FOLDED.add(i)


def msg_wakes(m: dict, who) -> bool:
    """Whether a message is worth starting a turn for: one addressed to the session itself, or the
    reviewer's own words. A broadcast from another agent waits for the session's next notice, even
    if an older log marked it urgent (post_message no longer lets an agent do that)."""
    _r, mine, names, _m0, _c0 = _scope(who)
    return (m.get("to") != "*" and msg_to(m, mine, names)) or (m.get("from") == "user" and m.get("verified") is True)


def click_wakes(line: str, who) -> bool:
    """Whether a click is worth starting a turn for: one on a card the session owns. A click on a
    card nobody owns reaches every listener, so it waits for the session's next notice."""
    _r, mine, names, _m0, _c0 = _scope(who)
    try:
        e = json.loads(line)
    except ValueError:
        return False
    if e.get("owner_id"):
        return e["owner_id"] in mine
    return bool(e.get("owner")) and e["owner"] in names


def wake_counts(who, clicks: list, got: list) -> tuple:
    """(waking, urgent) among these clicks and messages for the session."""
    rec = _rec(who)
    return (sum(1 for c in clicks if click_wakes(c, rec)) + sum(1 for m in got if msg_wakes(m, rec)),
            sum(1 for m in got if m.get("urgent") is True and msg_wakes(m, rec)))


def signal_counts(who, after: int | None = None, mafter: int | None = None) -> dict:
    """Counts only, never content, and nothing is written: what waits for the session past its cursors
    (the ones given, else the ones its last poll sent). Cheap enough for a hook to ask on every tool call."""
    rec = _rec(who)
    p = polls().get(rec["id"], {})
    after = _from_end(p.get("click", -1) if after is None else after)
    mafter = max(0, p.get("msg", 0) if mafter is None else mafter)
    n, clicks = clicks_for(rec, after)
    m, got = messages_for(rec, mafter)
    waking, urgent = wake_counts(rec, clicks, got)
    return {"pending": len(clicks) + len(got), "urgent": urgent, "waking": waking,
            "cursor": {"click": n, "msg": m}}


def wait_both(who, after: int, mafter: int, timeout: float, msgs: bool, wake: bool = False) -> dict:
    """Block until a click for the session or (with msgs) a message for it lands, or timeout. With
    `wake`, only something worth a turn (msg_wakes, click_wakes) ends the wait early; whatever else
    has landed by then comes back with it, or at the timeout."""
    rec = _rec(who)
    key = rec["id"]
    if msgs:
        heal_starts(rec)
    end = time.time() + timeout
    after = _from_end(after)
    note_poll(key, "click", after)
    if msgs:
        note_poll(key, "msg", mafter)
        _listen(key, 1)
    with CLICK:
        metrics.listener_arrives()  # before it counts: ends a stretch with no agent listening
        LISTENERS.setdefault(key, {"active": 0, "ts": 0})["active"] += 1
    try:
        # Checked and slept on under WAKE, which every click and message takes to notify,
        # so neither can land between the check and the sleep.
        with WAKE:
            while True:
                LISTENERS[key]["ts"] = time.time()
                if msgs:
                    _listen(key, 0)
                n, clicks = clicks_for(rec, after)
                m, got = messages_for(rec, mafter) if msgs else (mafter, [])
                left = end - time.time()
                waking, urgent = wake_counts(rec, clicks, got)
                if (waking if wake else (clicks or got)) or left <= 0 or STOPPING.is_set():
                    return {"lines": n, "clicks": clicks, "msg_lines": m, "messages": got, "msgs": msgs,
                            "waking": waking, "urgent": urgent}
                WAKE.wait(min(left, 20))
    finally:
        with CLICK:
            LISTENERS[key]["active"] -= 1
            LISTENERS[key]["ts"] = time.time()
        if msgs:
            _listen(key, -1)


# Upward names (pairing is above messages): bound at the end so the import cycle resolves, only called at run time.
from hub.pairing import owner_space, session_scope, session_space  # noqa: E402
