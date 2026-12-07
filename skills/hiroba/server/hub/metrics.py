"""Wait-time metrics: what the hub logs to .review/metrics.jsonl (through metricslog.py) and the numbers read back.

Writing: the hub notes each moment where it sees it. A session's poll cursor passing a click or a message (pickup,
from note_poll), the reviewer opening a card's page (view), a card posted over the API, a card file the folder scan
finds new or gone, a session's heartbeat state changing, and periods with no agent listening for clicks (the
Inbox's "No agent is listening" banner). Claims and blockers are logged by board.py's core (metricslog), which
the hub and the local CLI both run. Nothing here may fail or slow a request: every entry point swallows errors.

Reading: compute() is pure, over parsed lines of versions.jsonl, decisions.jsonl and metrics.jsonl, so a team
version can group the same lines by reviewer, agent or space later. report() loads the files and calls it.
Layer: config -> store -> messages -> metrics (store and messages names are imported at call time)."""
from __future__ import annotations

import bisect
import json
import math
import threading
import time
from datetime import datetime

import metricslog  # metricslog.py next to serve.py: the writer, shared with board.py
from hub.config import CLICKS, DECISIONS, LISTENERS, ROOT, SIGNAL, STOPPING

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


def _walk_cards():
    """(rel, path) of every visible .md card, never entering a dot folder (.review, its versions, .sessions...)."""
    import os
    for top, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in files:
            if name.endswith(".md") and not name.startswith("."):
                full = os.path.join(top, name)
                yield os.path.relpath(full, ROOT).replace(os.sep, "/"), full


def _last_actions() -> dict:
    """{path: the last card-wide click action on it}, from one read of decisions.jsonl."""
    out = {}
    for e in metricslog.lines(DECISIONS):
        if not e.get("item") and e.get("action") in SIGNAL and isinstance(e.get("path"), str):
            out[e["path"]] = e["action"]
    return out


def scan_cards() -> None:
    """One pass over the cards. A version the hub has not logged yet (not in versions.jsonl, not posted over the
    API) is logged as card.seen: an agent that writes the file itself is seen here, within EVERY seconds. A card
    whose file is gone (sent, handled or removed) is logged as card.gone with its last sha and the last card-wide
    action on its path (which may belong to an earlier card of the same name). Its time is when this scan noticed,
    so it is an upper bound: the file went within the last EVERY s. A file this scan can't read keeps its last
    entry: an error is not a card going away."""
    import os
    from hub.store import _last_version, sha
    cur = {}
    for rel, full in _walk_cards():
        old = _CARDS.get(rel)
        try:
            st = os.stat(full)
            sig = (st.st_mtime_ns, st.st_size)
            if old and old[0] == sig:
                cur[rel] = old
                continue
            with open(full, "rb") as fh:
                digest = sha(fh.read())
        except FileNotFoundError:
            continue  # gone between the listing and the read: gone
        except OSError:
            if old:
                cur[rel] = old
            continue
        if digest != (old[1] if old else None) and _last_version.get(rel) != digest and _POSTED.get(rel) != digest:
            log("card.seen", path=rel, sha=digest)
        cur[rel] = (sig, digest)
    if _SCANNED[0]:
        gone = sorted(set(_CARDS) - set(cur))
        last = _last_actions() if gone else {}
        for rel in gone:
            log("card.gone", path=rel, sha=_CARDS[rel][1], last=last.get(rel))
            _POSTED.pop(rel, None)
    _CARDS.clear()
    _CARDS.update(cur)
    _SCANNED[0] = True


_EXPIRED: set = set()
_BOOT = [time.time()]  # when this process started: a claim that ran out before it was not seen running out


def scan_claims(now: float) -> None:
    """A claim that ran out while this hub ran and was neither taken over nor released: logged at its own expiry
    time (exact). One that ran out before the hub started is left alone (a leftover file, logged on every restart
    otherwise). Taken over, board.claim logs it; the reader keeps one per claim."""
    for f in (ROOT / ".claims").glob("*.json"):
        try:
            c = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        exp = c.get("expires") if isinstance(c, dict) else None
        if isinstance(exp, bool) or not isinstance(exp, (int, float)) or exp > now or exp < _BOOT[0]:
            continue
        key = (str(c.get("card")), c.get("since"), exp)
        if key not in _EXPIRED:
            _EXPIRED.add(key)
            log("claim.expired", exp, session=c.get("owner_id") or "", since=c.get("since"),
                **metricslog.claim_target(ROOT, str(c.get("card") or ""), True if c.get("is_card") is True else None))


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
    for step in (scan_cards, lambda: scan_claims(now), _sync_beats, lambda: listen_check(now)):
        try:
            step()
        except Exception as e:  # noqa: BLE001 - a full disk or an odd file must not stop the watcher
            print(f"metrics watcher: {type(e).__name__}: {e}", flush=True)


def _sync_beats() -> None:
    """Read the local heartbeat files (sync_sessions, what every board page does), so a local session's state
    changes are logged within EVERY seconds even when nobody has a page open."""
    from hub.sessions import sync_sessions
    sync_sessions()


def watcher() -> None:
    while not STOPPING.is_set():
        watch_once()
        STOPPING.wait(EVERY)


# ---------- reading: the numbers ----------

CLICK_ACTIONS = CLICKS + ("asked",)  # what the reviewer does to a card: not "edited" (a save) or "reopened"
CLOSING = ("accepted", "rejected", "dismissed", "chose", "read")
REWORK = ("rejected", "refresh")
SILENCE = 3 * 86400  # an open blocked or waiting stretch ends this long after the session was last heard from


def _t(s) -> float | None:
    try:
        return datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


def stat(vals) -> dict:
    """count, median and p90 (nearest rank) of durations in seconds; never a mean alone."""
    v = sorted(vals)
    n = len(v)
    if not n:
        return {"count": 0, "median": None, "p90": None}
    med = v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2
    return {"count": n, "median": round(med), "p90": round(v[max(0, math.ceil(0.9 * n) - 1)])}


def _closes(e: dict) -> bool:
    """A click that ends a card's round: a final answer. Not a Not now with a reason (it waits for the answer)."""
    return e.get("action") in CLOSING and not (e.get("action") == "dismissed" and str(e.get("note") or "").strip())


def compute(versions, decisions, events, now: float, days: float, silence: float = SILENCE) -> dict:
    """The wait-time numbers over the last `days` days, from parsed lines (any iterables, read once each). Pure: no
    files, no clock. Events are grouped in one pass; the work after that is per card and per session."""
    since = now - days * 86400
    inside = lambda t: t is not None and since <= t <= now

    # When each version was first known: versions.jsonl (first shown by the hub), a post over the API, a folder scan.
    posted: dict = {}
    for e in versions:
        if isinstance(e, dict) and e.get("path") and e.get("sha"):
            t = _t(e.get("ts"))
            if t is not None:
                k = (e["path"], e["sha"])
                if k not in posted or t < posted[k]:
                    posted[k] = t

    viewed, gone, picked, direct, bcast = {}, {}, {}, {}, {}
    sess, lis, claims, seen_exp = {}, [], {}, set()
    stale = refused = 0
    first = None
    for e in events:
        if not isinstance(e, dict):
            continue
        t = _t(e.get("ts"))
        if t is None:
            continue
        if first is None:
            first = e.get("ts")  # the first line written: when logging began (lines may carry an earlier exact time)
        ev = e.get("ev")
        if ev in ("card.post", "card.seen"):
            if e.get("path") and e.get("sha"):
                k = (e["path"], e["sha"])
                if k not in posted or t < posted[k]:
                    posted[k] = t
        elif ev == "card.view":
            k = (e.get("path"), e.get("sha"))
            if k not in viewed or t < viewed[k]:
                viewed[k] = t
        elif ev == "card.gone":
            gone.setdefault(e.get("path"), []).append(t)
        elif ev == "click.pickup":
            k = (e.get("click_ts"), e.get("path"), e.get("sha"), e.get("item"))
            if k not in picked or t < picked[k]:
                picked[k] = t
        elif ev == "msg.pickup":
            if e.get("to") == "*":
                k = (e.get("msg"), e.get("msg_ts"), e.get("session"))
                d = bcast
            else:
                k = (e.get("msg"), e.get("msg_ts"))
                d = direct
            if k not in d or t < d[k]:
                d[k] = t
        elif ev in ("session.state", "session.blocker"):
            if e.get("session"):
                sess.setdefault(e["session"], []).append((t, ev == "session.blocker", e.get("state")))
        elif ev in ("listen.none", "listen.back", "hub.start", "hub.stop"):
            lis.append((t, ev))
        elif ev == "click.stale":
            stale += inside(t)
        elif ev == "click.refused":
            refused += inside(t)
        elif isinstance(ev, str) and ev.startswith("claim.") and inside(t):
            if ev == "claim.expired":
                k = (e.get("card") or e.get("key"), e.get("session"), e.get("since"))  # the watcher and a takeover
                if k in seen_exp:
                    continue
                seen_exp.add(k)
            claims[ev[6:]] = claims.get(ev[6:], 0) + 1
    log_from = _t(first)

    per_path: dict = {}  # path -> sorted [(t, sha)]
    for (p, h), t in posted.items():
        per_path.setdefault(p, []).append((t, h))
    for lst in per_path.values():
        lst.sort()
    for lst in gone.values():
        lst.sort()

    by_path: dict = {}  # card-wide clicks per path, in time order
    first_click: dict = {}
    to_pickup, waiting_pickup = [], 0
    for e in decisions:
        if not isinstance(e, dict) or not e.get("path"):
            continue
        t = None
        if e.get("action") in SIGNAL and log_from is not None:  # click to pickup: clicks since logging began
            t = _t(e.get("ts"))
            if inside(t) and t >= log_from:
                got = picked.get((e.get("ts"), e["path"], e.get("sha"), e.get("item")))
                if got is None:
                    waiting_pickup += 1
                elif got >= t:
                    to_pickup.append(got - t)
        if e.get("item") or e.get("action") not in CLICK_ACTIONS:
            continue
        t = _t(e.get("ts")) if t is None else t
        if t is None:
            continue
        by_path.setdefault(e["path"], []).append((t, e))
        k = (e["path"], e.get("sha"))
        if k not in first_click or t < first_click[k][0]:
            first_click[k] = (t, e["action"])

    to_view, to_click, per_action = [], [], {}
    for k, t in posted.items():
        if not inside(t):
            continue
        if k in viewed and viewed[k] >= t:
            to_view.append(viewed[k] - t)
        if k in first_click and first_click[k][0] >= t:
            d, act = first_click[k][0] - t, first_click[k][1]
            to_click.append(d)
            per_action.setdefault(act, []).append(d)

    msg_pick = lambda d: [t - m for k, t in d.items() if (m := _t(k[1])) is not None and inside(m) and t >= m]

    # Per card: Accept or a pick to gone, a question to the next version, and rounds. A round runs from the card's
    # previous final click (or its file going away) to the next one, and counts the versions posted in it.
    approved_gone, answered, rounds = [], [], []
    rework = 0
    for p, lst in by_path.items():
        lst.sort(key=lambda x: x[0])
        vers = per_path.get(p, [])
        vts = [v for v, _h in vers]
        gts = gone.get(p, [])
        start, sent_back = float("-inf"), False
        for t, e in lst:
            a = e["action"]
            if inside(t):
                if a in ("accepted", "chose"):
                    i = bisect.bisect_left(gts, t)
                    if i < len(gts):
                        approved_gone.append(gts[i] - t)
                if a == "asked" or (a == "dismissed" and str(e.get("note") or "").strip()):
                    for v, h in vers[bisect.bisect_left(vts, t):]:
                        if h != e.get("sha"):
                            answered.append(v - t)
                            break
            if a in REWORK:
                sent_back = True
            if _closes(e):
                g = bisect.bisect_left(gts, t)
                begin = max(start, gts[g - 1] if g else float("-inf"))
                if inside(t):
                    rounds.append(max(1, bisect.bisect_right(vts, t) - bisect.bisect_right(vts, begin)))
                    rework += sent_back
                start, sent_back = t, False

    rewritten = 0
    for (p, h), t in viewed.items():
        if inside(t) and (p, h) not in first_click:
            vers = per_path.get(p, [])
            if any(hh != h for _v, hh in vers[bisect.bisect_right([v for v, _ in vers], t):]):
                rewritten += 1

    # Per session: time blocked (a blocker set until cleared) and time waiting on the user (heartbeat "waiting").
    # A stretch also ends when the session ends or is forgotten, and `silence` after it was last heard from.
    def span(a, b):
        a, b = max(a, since), min(b, now)
        return b - a if b > a else 0

    sessions: dict = {}
    for sid, lst in sess.items():
        lst.sort(key=lambda x: x[0])
        cap = min(now, lst[-1][0] + silence)
        wait = blk = 0.0
        w0 = b0 = None
        for t, is_blk, st in lst:
            if is_blk:
                if st == "set" and b0 is None:
                    b0 = t
                elif st == "cleared" and b0 is not None:
                    blk += span(b0, t)
                    b0 = None
                continue
            if w0 is not None and st != "waiting":
                wait += span(w0, t)
                w0 = None
            if st == "waiting" and w0 is None:
                w0 = t
            if st in ("ended", "forgotten") and b0 is not None:
                blk += span(b0, t)
                b0 = None
        wait_now, blk_now = w0 is not None and cap >= now, b0 is not None and cap >= now
        if w0 is not None:
            wait += span(w0, cap)
        if b0 is not None:
            blk += span(b0, cap)
        if wait or blk or wait_now or blk_now or lst[-1][0] >= since:
            sessions[sid] = {"waiting_s": round(wait), "blocked_s": round(blk), "waiting_now": wait_now,
                             "blocked_now": blk_now}

    # No agent listening: from listen.none to listen.back, or to the hub stopping or starting again.
    lis.sort(key=lambda x: x[0])
    deaf, began = [], None
    for t, ev in lis:
        if began is None and ev == "listen.none":
            began = t
        elif began is not None and ev != "listen.none":
            if span(began, t):
                deaf.append(span(began, t))
            began = None
    if began is not None and span(began, now):
        deaf.append(span(began, now))

    return {
        "days": days, "since": metricslog.iso(since), "now": metricslog.iso(now),
        "metrics_from": first,
        "posted_to_view": stat(to_view),
        "posted_to_click": {"all": stat(to_click), **{a: stat(v) for a, v in sorted(per_action.items())}},
        "click_to_pickup": {**stat(to_pickup), "not_picked_up": waiting_pickup},
        "message_to_pickup": stat(msg_pick(direct)),
        "broadcast_to_pickup": stat(msg_pick(bcast)),
        "approved_to_gone": stat(approved_gone),
        "asked_to_answer": stat(answered),
        "rounds": {**stat(rounds), "cards": len(rounds), "rework_share": round(rework / len(rounds), 3) if rounds else None},
        "overtaken": {"stale_clicks": stale, "refused_clicks": refused, "rewritten_after_view": rewritten},
        "sessions": sessions,
        "no_listener": {"total_s": round(sum(deaf)), "periods": stat(deaf), "now": began is not None},
        "claims": claims,
    }


def report(days: float = 30, now: float | None = None) -> dict:
    """compute() over this hub's files, streamed, with each session's current name."""
    import ids
    from hub.settings import forget_days
    from hub.store import VERSION_LOG
    out = compute(metricslog.lines(VERSION_LOG), metricslog.lines(DECISIONS), metricslog.events(ROOT),
                  time.time() if now is None else now, days, silence=forget_days() * 86400)
    out["logging"] = metricslog.enabled(ROOT)
    for sid, d in out["sessions"].items():
        try:
            rec = ids.get(ROOT, sid)
        except ids.IdError:
            rec = None
        d["name"] = (rec.get("name") or "") if rec else ""
    return out
