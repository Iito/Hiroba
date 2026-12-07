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


# ---------- reading: the numbers ----------

CLICK_ACTIONS = CLICKS + ("asked",)  # what the reviewer does to a card: not "edited" (a save) or "reopened"
CLOSING = ("accepted", "rejected", "dismissed", "chose", "read")
REWORK = ("rejected", "refresh")


def _t(s) -> float | None:
    try:
        return datetime.fromisoformat(str(s)).timestamp()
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


def _intervals(evs: list, start_on, end_on, since: float, now: float) -> tuple:
    """(durations clipped to [since, now], open at the end) of periods that start at an event start_on(e) is true
    for and end at the next one end_on(e) is true for. evs is sorted by time."""
    out, began = [], None
    for t, e in evs:
        if began is None and start_on(e):
            began = t
        elif began is not None and end_on(e):
            a, b = max(began, since), min(t, now)
            if b > a:
                out.append(b - a)
            began = None
            if start_on(e):
                began = t
    if began is not None and now > max(began, since):
        out.append(now - max(began, since))
    return out, began is not None


def compute(versions: list, decisions: list, events: list, now: float, days: float) -> dict:
    """The wait-time numbers over the last `days` days, from parsed lines. Pure: no files, no clock."""
    since = now - days * 86400
    inside = lambda t: t is not None and since <= t <= now
    evs = sorted(((_t(e.get("ts")), e) for e in events if isinstance(e, dict)), key=lambda x: x[0] or 0)
    evs = [(t, e) for t, e in evs if t is not None]
    by = lambda name: [(t, e) for t, e in evs if e.get("ev") == name]

    # When each version was first known: versions.jsonl (first seen by the hub), a post over the API, a folder scan.
    posted: dict = {}
    for e in versions:
        t = _t(e.get("ts"))
        if t is not None and e.get("path") and e.get("sha"):
            k = (e["path"], e["sha"])
            posted[k] = min(posted.get(k, t), t)
    for t, e in by("card.post") + by("card.seen"):
        if e.get("path") and e.get("sha"):
            k = (e["path"], e["sha"])
            posted[k] = min(posted.get(k, t), t)
    per_path: dict = {}
    for (p, h), t in posted.items():
        per_path.setdefault(p, []).append((t, h))
    for p in per_path:
        per_path[p].sort()
    viewed: dict = {}
    for t, e in by("card.view"):
        k = (e.get("path"), e.get("sha"))
        viewed[k] = min(viewed.get(k, t), t)
    clicks = []
    for e in decisions:
        if isinstance(e, dict) and not e.get("item") and e.get("action") in CLICK_ACTIONS and e.get("path"):
            t = _t(e.get("ts"))
            if t is not None:
                clicks.append((t, e))
    clicks.sort(key=lambda x: x[0])
    first_click: dict = {}
    for t, e in clicks:
        first_click.setdefault((e["path"], e.get("sha")), (t, e["action"]))
    gone = {}
    for t, e in by("card.gone"):
        gone.setdefault(e.get("path"), []).append(t)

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

    # A click to the first session that picked it up; a message to its addressee, a broadcast to each reader.
    picked: dict = {}
    for t, e in by("click.pickup"):
        k = (e.get("line"), e.get("click_ts"), e.get("path"))
        picked[k] = min(picked.get(k, t), t)
    to_pickup = [t - c for (_l, cts, _p), t in picked.items() if (c := _t(cts)) is not None and inside(c) and t >= c]
    direct, bcast = {}, {}
    for t, e in by("msg.pickup"):
        if e.get("to") == "*":
            k = (e.get("msg"), e.get("msg_ts"), e.get("session"))
            bcast[k] = min(bcast.get(k, t), t)
        else:
            k = (e.get("msg"), e.get("msg_ts"))
            direct[k] = min(direct.get(k, t), t)
    msg_pick = lambda d: [t - m for k, t in d.items() if (m := _t(k[1])) is not None and inside(m) and t >= m]

    approved_gone, answered = [], []
    for t, e in clicks:
        if not inside(t):
            continue
        p = e["path"]
        if e["action"] in ("accepted", "chose"):
            later = [g for g in gone.get(p, []) if g >= t]
            if later:
                approved_gone.append(later[0] - t)
        if e["action"] == "asked" or (e["action"] == "dismissed" and str(e.get("note") or "").strip()):
            nxt = [v for v, h in per_path.get(p, []) if v >= t and h != e.get("sha")]
            if nxt:
                answered.append(nxt[0] - t)

    # Rounds: the versions a card went through before its final click, counted since its file last went away.
    rounds, rework, finals = [], 0, 0
    for p in {e["path"] for _t_, e in clicks}:
        mine = [(t, e) for t, e in clicks if e["path"] == p]
        closing = [(t, e) for t, e in mine if e["action"] in CLOSING]
        if not closing or not inside(closing[-1][0]):
            continue
        end = closing[-1][0]
        start = max([g for g in gone.get(p, []) if g < end], default=float("-inf"))
        n = len([1 for v, _h in per_path.get(p, []) if start < v <= end])
        rounds.append(max(n, 1))
        finals += 1
        if any(e["action"] in REWORK for t, e in mine if start < t <= end):
            rework += 1

    # Overtaken: clicks the hub refused because the card changed or was already answered; views of a version that
    # was rewritten before any click on it.
    stale = len([1 for t, _e in by("click.stale") if inside(t)])
    refused = len([1 for t, _e in by("click.refused") if inside(t)])
    rewritten = 0
    for (p, h), t in viewed.items():
        if inside(t) and (p, h) not in first_click and any(v > t and hh != h for v, hh in per_path.get(p, [])):
            rewritten += 1

    # Per session: time blocked (a blocker set until cleared) and time waiting on the user (heartbeat "waiting").
    sessions: dict = {}
    sids = {e.get("session") for t, e in evs if e.get("ev") in ("session.state", "session.blocker") and e.get("session")}
    for sid in sorted(sids):
        st = [(t, e) for t, e in evs if e.get("session") == sid and e.get("ev") == "session.state"]
        bl = [(t, e) for t, e in evs if e.get("session") == sid and e.get("ev") == "session.blocker"]
        wait, wait_open = _intervals(st, lambda e: e.get("state") == "waiting", lambda e: e.get("state") != "waiting",
                                     since, now)
        blk, blk_open = _intervals(bl, lambda e: e.get("state") == "set", lambda e: e.get("state") == "cleared",
                                   since, now)
        sessions[sid] = {"waiting_s": round(sum(wait)), "blocked_s": round(sum(blk)),
                         "waiting_now": wait_open, "blocked_now": blk_open}

    # No agent listening: from listen.none to listen.back, or to the hub stopping or starting again.
    lis = [(t, e) for t, e in evs if e.get("ev") in ("listen.none", "listen.back", "hub.start", "hub.stop")]
    deaf, deaf_open = _intervals(lis, lambda e: e.get("ev") == "listen.none", lambda e: e.get("ev") != "listen.none",
                                 since, now)

    claims: dict = {}
    seen_exp = set()
    for t, e in evs:
        ev = e.get("ev", "")
        if not ev.startswith("claim.") or not inside(t):
            continue
        if ev == "claim.expired":
            k = (e.get("card"), e.get("session"), e.get("since"))  # the watcher and a takeover may both log one
            if k in seen_exp:
                continue
            seen_exp.add(k)
        claims[ev[6:]] = claims.get(ev[6:], 0) + 1

    return {
        "days": days, "since": metricslog.iso(since), "now": metricslog.iso(now),
        "metrics_from": evs[0][1].get("ts") if evs else None,
        "posted_to_view": stat(to_view),
        "posted_to_click": {"all": stat(to_click), **{a: stat(v) for a, v in sorted(per_action.items())}},
        "click_to_pickup": stat(to_pickup),
        "message_to_pickup": stat(msg_pick(direct)),
        "broadcast_to_pickup": stat(msg_pick(bcast)),
        "approved_to_gone": stat(approved_gone),
        "asked_to_answer": stat(answered),
        "rounds": {**stat(rounds), "cards": finals, "rework_share": round(rework / finals, 3) if finals else None},
        "overtaken": {"stale_clicks": stale, "refused_clicks": refused, "rewritten_after_view": rewritten},
        "sessions": sessions,
        "no_listener": {"total_s": round(sum(deaf)), "periods": stat(deaf), "now": deaf_open},
        "claims": claims,
    }


def _jsonl(p) -> list:
    from hub.store import jsonl_lines
    try:
        lines = jsonl_lines(p)
    except OSError:
        return []
    out = []
    for l in lines:
        try:
            e = json.loads(l)
        except ValueError:
            continue
        if isinstance(e, dict):
            out.append(e)
    return out


def report(days: float = 30, now: float | None = None) -> dict:
    """compute() over this hub's files, with each session's current name."""
    import ids
    from hub.store import VERSION_LOG
    out = compute(_jsonl(VERSION_LOG), _jsonl(DECISIONS), metricslog.read(ROOT), time.time() if now is None else now,
                  days)
    out["logging"] = metricslog.enabled(ROOT)
    for sid, d in out["sessions"].items():
        try:
            rec = ids.get(ROOT, sid)
        except ids.IdError:
            rec = None
        d["name"] = (rec.get("name") or "") if rec else ""
    return out
