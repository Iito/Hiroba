"""One session's page, /board/<id>: its summary, what it is doing now, its details, a compose box and its history.

Reads only this session's own files: the registry (already loaded for every page), its heartbeat and
status files, its meta file, the tail of its event log, and one seek into the message log per message
row on the page. It never scans decisions.jsonl or the message log."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import json
import re
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

import ids
import sessionlog
from hub import messages
from hub.config import ROOT, _req, sealed_msg
from hub.sessions import CLAIMS, _read_json, _status_file
from hub.settings import feature, forget_days
from hub.pages.base import _css, ago, esc, href, linkify, page, sess_href
from hub.pages.board import PANES, layout, pane_page, say_html, session_state, view_scope

PAGE = 50   # timeline rows per page
FILTERS = {  # chip name -> the event types it keeps; None keeps all
    "all": None,
    "cards": ("claim", "release", "post", "click"),
    "messages": ("msg_in", "msg_out"),
    "status": ("start", "resume", "end", "rename", "task", "point", "blocker", "unblock", "model", "summary", "trimmed"),
}
LABEL = {"waiting": "needs you", "working": "working", "idle": "idle", "stale": "stale", "ended": "ended"}
AGENTS = {"claude": "Claude Code", "claude-code": "Claude Code", "codex": "Codex", "gemini": "Gemini CLI",
          "vibe": "Mistral Vibe", "pi": "Pi", "omp": "oh-my-pi", "openclaw": "OpenClaw"}
EMPTY = "<span class='nr'>not reported</span>"
BODY_MAX = 1200


def bodies_visible() -> bool:
    """Whether this request may read message bodies in a timeline. With a reviewer passcode set only the
    signed-in reviewer may (a timeline reaches back days; /board shows the latest 30 to every device);
    with none set it is as open as /board. The one place to change for per-session reviewers later."""
    return not getattr(_req, "required", False) or bool(getattr(_req, "signed_in", False))


# ---- routing ----------------------------------------------------------------------------------

def _shell(title: str, inner: str) -> bytes:
    return page(title, f"{_css('board.css', 'session.css')}{inner}", "board")


def _in_list(rec: dict, pane: str) -> str:
    """The session's pane beside the Sessions list (on a phone, alone with a way back)."""
    return layout(rec["id"], "", pane, False)


def _notfound(title: str, text: str) -> bytes:
    return _shell(title, f"<h1>{esc(title)}</h1><div class='empty'>{text}</div><p><a href='/board'>Back to Sessions</a></p>")


def route(seg: str, query: str = "") -> tuple:
    """(status, body or "", location) for /board/<seg>: the page, a redirect to the id a name or a folded id
    stands for, a 410 for a forgotten id, or a 404."""
    seg = urllib.parse.unquote(seg).strip("/")
    if not seg or len(seg) > 64 or "/" in seg:
        return 404, _notfound("Not found", "No such session."), ""
    if seg in dict(PANES):   # Messages, Inbox, Backlog, Claims: not sessions, and never an id
        out = pane_page(seg)
        return (200, out, "") if out else (404, _notfound("Not found", "That part of the Sessions page is off or empty."), "")
    rec = ids.get(ROOT, seg)
    scope = view_scope()
    if rec is not None and scope is not None and not scope.sees(rec):  # a sealed space's session, over plain HTTP
        return 403, _notfound("HTTPS only", esc(sealed_msg("session"))), ""
    if rec is not None and not rec.get("merged"):
        if rec["id"] != seg:   # a folded id, or the id in another case: the survivor's page
            return 302, b"", sess_href(rec["id"])
        return 200, session_page(rec, query), ""
    key = ids.norm(seg)
    if key and not ids.is_id(seg):
        now = time.time()
        fd = forget_days()
        hits = [r for r in ids.load(ROOT)["sessions"].values()
                if not r.get("merged") and r.get("name") == key and ids.is_live(ROOT, r, now, fd)
                and (scope is None or scope.sees(r))]
        if len(hits) == 1:
            return 302, b"", sess_href(hits[0]["id"])
        if hits:
            links = "".join(f"<li><a href='{sess_href(r['id'])}'>{esc(r.get('name') or r['id'])} · {esc(r['id'])}</a></li>"
                            for r in hits[:10])
            return 404, _notfound("Several sessions", f"More than one session is called {esc(key)}. Pick one:<ul>{links}</ul>"), ""
    if ids.is_id(seg) and seg in ids.retired_ids(ROOT):
        days = ids.window(forget_days(), ROOT) // 86400
        return 410, _notfound("Session forgotten", f"Session <code>{esc(seg)}</code> was forgotten after {days} days without activity."), ""
    return 404, _notfound("Not found", "No session has that id or name."), ""


# ---- pieces -----------------------------------------------------------------------------------

def when(ts) -> str:
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or ts <= 0:
        return ""
    t = datetime.fromtimestamp(ts)
    short = t.strftime("%H:%M" if t.date() == datetime.now().date() else "%b %d %H:%M")
    return f"<time title='{esc(t.strftime('%Y-%m-%d %H:%M:%S'))}'>{esc(short)}</time>"


def card_link(rel) -> str:
    """A card by name, linked when its file is still there (a name with no folder, or one that climbs, never is)."""
    rel = str(rel or "")
    name = esc(Path(rel).stem or rel)
    parts = Path(rel).parts
    if rel and not rel.startswith("/") and ".." not in parts and len(parts) > 1 and (ROOT / rel).is_file():
        return f"<a href='{href(rel)}'>{name}</a>"
    return f"<span>{name}</span>"


def _who(by_id: dict, id_) -> str:
    """The other end of a message, named from the registry already in memory."""
    id_ = str(id_ or "")
    if id_ == "user":
        return "<b>you</b>"
    rec = by_id.get(id_)
    to = sess_href(rec["id"]) if rec else ""
    if rec and to:
        return f"<a href='{to}'><b>{esc(rec.get('name') or rec['id'])}</b> <code class='sid'>{esc(rec['id'])}</code></a>"
    return f"<b>{esc(id_ or '?')}</b>"


def read_message(f, ev: dict, mine: set):
    """The message line an event points at, or None. One seek and one read; the line must still be that
    message (id equal) and involve this session, else the log was cleared or rotated since."""
    off, mid = ev.get("off"), ev.get("msg")
    if f is None or isinstance(off, bool) or not isinstance(off, int) or off < 0 or isinstance(mid, bool) or not isinstance(mid, int):
        return None
    try:
        f.seek(off)
        m = json.loads(f.readline(65536))
    except (OSError, ValueError):
        return None
    if not isinstance(m, dict) or m.get("id") != mid or not ({m.get("from_id"), m.get("to_id")} & mine):
        return None
    return m


def event_html(ev: dict, by_id: dict, mine: set, f, show_bodies: bool) -> str:
    t = ev.get("t")
    g = lambda k: str(ev.get(k, ""))  # noqa: E731  (every field is client text: escaped where it is used)
    head, extra, cls = "", "", t if isinstance(t, str) else "x"
    if t == "start":
        head = "started"
    elif t == "resume":
        head = "resumed"
    elif t == "end":
        head = "ended"
    elif t == "rename":
        head = f"renamed <b>{esc(g('from'))}</b> → <b>{esc(g('to'))}</b>"
    elif t == "model":
        head = f"model <b>{esc(g('from'))}</b> → <b>{esc(g('to'))}</b>"
    elif t in ("task", "point", "summary"):
        head = f"{t}: {linkify(g('text'))}"
    elif t == "blocker":
        head = f"blocked: {esc(g('text'))}"
    elif t == "unblock":
        head = "unblocked"
    elif t == "claim":
        head = f"claimed {card_link(g('card'))}"
    elif t == "release":
        head = f"released {card_link(g('card'))}"
    elif t == "post":
        head = f"posted {card_link(g('card'))}"
    elif t == "click":
        item = f" · {esc(g('item'))}" if ev.get("item") not in (None, "") else ""
        head = f"you {esc(g('action'))} {card_link(g('rel'))}{item}"
    elif t in ("msg_out", "msg_in"):
        mid = ev.get("msg")
        mid = mid if isinstance(mid, int) and not isinstance(mid, bool) else 0
        arrow = "to" if t == "msg_out" else "from"
        link = f"<a href='/board/messages#m{mid}'>#{mid}</a>" if mid else "message"
        head = f"message {link} {arrow} {_who(by_id, ev.get('peer'))}"
        m = read_message(f, ev, mine) if show_bodies else None
        if m is not None:
            body = str(m.get("body", ""))
            extra = f"<div class='mb'>{linkify(body[:BODY_MAX])}{'…' if len(body) > BODY_MAX else ''}</div>"
    elif t == "trimmed":
        head = f"older history was trimmed ({esc(g('dropped'))} events)"
    else:
        head = esc(str(t))
    return f"<li class='ev {esc(cls)}'><span class='tm'>{when(ev.get('ts'))}</span><div>{head}{extra}</div></li>"


def listen_line(rec: dict) -> str:
    """Listening state from the in-memory listeners and polls.json: msg_state() would read the whole message log."""
    l = messages.MSG_LISTENERS.get(rec["id"])
    last = max(l["ts"] if l else 0, messages.polls().get(rec["id"], {}).get("msg_ts", 0) or 0)
    if l and (l["active"] > 0 or time.time() - l["ts"] < 60):
        return "listening for messages"
    return f"not listening, last listened {ago(last)}" if last else "never listened"


def _n(counts, k) -> int:
    v = counts.get(k) if isinstance(counts, dict) else 0
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def auto_summary(meta: dict, stat: dict) -> str:
    """The line shown when the agent wrote no summary ("auto"), plain text from the counters and the
    status file: "3 cards posted (2 accepted), 5 messages, blocked 40 min on X, last task Y". The hub
    calls no model. "" when there is nothing to say."""
    counts = meta.get("counts") if isinstance(meta, dict) else {}
    stat = stat if isinstance(stat, dict) else {}
    bits = []
    posted, accepted = _n(counts, "posted"), _n(counts, "accepted")
    if posted:
        bits.append(f"{posted} card{'s' if posted != 1 else ''} posted" + (f" ({accepted} accepted)" if accepted else ""))
    msgs = _n(counts, "msg_in") + _n(counts, "msg_out")
    if msgs:
        bits.append(f"{msgs} message{'s' if msgs != 1 else ''}")
    if stat.get("blocker"):
        since = stat.get("blocker_since")
        mins = int((time.time() - since) // 60) if isinstance(since, (int, float)) and not isinstance(since, bool) and since > 0 else 0
        bits.append((f"blocked {mins} min on " if mins >= 1 else "blocked on ") + str(stat["blocker"])[:120])
    if stat.get("task"):
        bits.append("last task " + str(stat["task"])[:120])
    return ", ".join(bits)


def summary_html(meta: dict, stat: dict) -> str:
    text = meta.get("summary")
    if isinstance(text, str) and text.strip():
        ts = meta.get("summary_ts")
        age = f" <span class='meta'>updated {esc(ago(ts))}</span>" if isinstance(ts, (int, float)) and ts > 0 else ""
        return f"<section class='sum'><p>{linkify(text)}</p>{age}</section>"
    auto = auto_summary(meta, stat)
    return f"<section class='sum'><p>{esc(auto)}</p><span class='meta'>auto</span></section>" if auto else ""


def filter_chips(rec_id: str, cur: str) -> str:
    return "<nav class='chips' aria-label='Filter the timeline'>" + "".join(
        f"<a class='{'on' if k == cur else ''}' href='{sess_href(rec_id)}{'' if k == 'all' else '?f=' + k}#timeline'>{k.title()}</a>"
        for k in FILTERS) + "</nav>"


def row(label: str, value: str) -> str:
    return f"<dt>{esc(label)}</dt><dd>{value or EMPTY}</dd>"


def merged_counts(id_list) -> dict:
    """The counters of a session and of the ids folded into it, summed."""
    total: dict = {}
    for i in id_list:
        c = sessionlog.get_meta(ROOT, i).get("counts")
        for k, v in (c.items() if isinstance(c, dict) else ()):
            if k in sessionlog.COUNTS and isinstance(v, int) and not isinstance(v, bool) and v > 0:
                total[k] = total.get(k, 0) + v
    return total


def parse_cursor(raw):
    """A `before` value, "<ts>" or "<ts>.<n>": (ts, n) or None. n counts, among the events of that second,
    which one it is (see _events), so rows that share a second are not skipped or repeated."""
    m = re.fullmatch(r"(\d{1,12})(?:\.(\d{1,6}))?", str(raw or ""))
    return (int(m.group(1)), int(m.group(2) or 0)) if m else None


def cursor_str(c) -> str:
    return f"{c[0]}.{c[1]}"


def _events(id_list, cur: str, before) -> list:
    """[(cursor, event)], oldest first. The cursor is (ts, n): the event's second and its place among the
    events of that second. It does not depend on how far back the read went, so a page that opens
    while events arrive never skips or repeats a row. The newest 64 KB of each log is read; when that
    cannot fill a page of what the filter keeps, or an Older link points further back, the whole log
    (at most MAX_BYTES) is read."""
    keep = FILTERS[cur]

    def build(max_bytes):
        out, seen = [], {}
        for e in sessionlog.tail(ROOT, id_list, max_bytes=max_bytes):
            ts = e.get("ts") if isinstance(e.get("ts"), int) and not isinstance(e.get("ts"), bool) else 0
            n = seen.get(ts, 0)
            seen[ts] = n + 1
            out.append(((ts, n), e))
        return out

    evs = build(sessionlog.TAIL_BYTES)
    want = [c for c, e in evs if (keep is None or e["t"] in keep) and (before is None or c < before)]
    if len(want) <= PAGE and sessionlog.log_bytes(ROOT, id_list) > sessionlog.TAIL_BYTES:
        evs = build(sessionlog.MAX_BYTES + sessionlog.MAX_LINE)
    return evs


# ---- the page ---------------------------------------------------------------------------------

def session_page(rec: dict, query: str = "") -> bytes:
    return page(rec.get("name") or rec["id"], _in_list(rec, session_pane(rec, query)), "board")


def session_pane(rec: dict, query: str = "") -> str:
    """What the pane shows for one session: its header, summary, now, details, compose box and timeline."""
    q = urllib.parse.parse_qs(query or "")
    cur = q.get("f", ["all"])[0]
    cur = cur if cur in FILTERS else "all"
    before = parse_cursor(q.get("before", [""])[0])
    now, fd = time.time(), forget_days()
    rid = rec["id"]
    sessions = ids.load(ROOT)["sessions"]
    mine = ids.ids_of(ROOT, rec)
    pub = ids.public(ROOT, rec, now, fd)
    beat = ids.beat_of(ROOT, rec)
    if not beat.get("ts"):
        beat = {}
    stat = _read_json(_status_file(rid))
    meta = sessionlog.get_meta(ROOT, rid)
    meta = {**meta, "counts": merged_counts(sorted(mine))}   # a folded id's own counters add to the survivor's
    st = pub["state"]
    if st != "ended":
        st = session_state(beat, stat, now) if beat else st
    ended, f = st == "ended", feature("prompts")
    names = {rec.get("name", "")} | {n for r in mine for n in ids.names_of(sessions.get(r, {}))}
    names.discard("")

    # header
    since = beat.get("ts") or stat.get("ts") or rec.get("seen") or 0
    aka = " · ".join(x for x in (f"was {esc(pub['was'])}" if pub["was"] else "",
                                 f"aka {esc(', '.join(pub['aka']))}" if pub["aka"] else "",
                                 f"includes {esc(', '.join(sorted(mine - {rid})))}" if len(mine) > 1 else "") if x)
    title = esc(rec.get("name") or rid)
    head = (f"<header class='sh'><h2 class='sname'>{title}<code class='sid'>{esc(rid)}</code></h2>"
            f"<span class='st {esc(st)}'>{esc(LABEL.get(st, st))}{' · ' + esc(ago(since)) if since else ''}</span>"
            f"{f'<div class=meta>{aka}</div>' if aka else ''}</header>")

    # now
    held = []
    if feature("claims"):
        for c in CLAIMS.glob("*.json"):
            c = _read_json(c)
            if c.get("expires", 0) > now and ((c.get("owner_id") or c.get("owner")) in (mine | names)):
                held.append(f"<li>holds {card_link(c.get('card'))} until {esc(datetime.fromtimestamp(c['expires']).strftime('%H:%M'))}</li>")
    pts = "".join(f"<li>{linkify(str(p.get('text', '')))}</li>" for p in reversed(stat.get("points", [])[-3:]) if isinstance(p, dict))
    now_rows = "".join((
        f"<div class='task'>{esc(stat['task'])}</div>" if stat.get("task") else "<div class='meta'>no task reported</div>",
        f"<div class='blk'>blocked: {esc(stat['blocker'])}</div>" if stat.get("blocker") else "",
        f"<div class='blk'>{esc(beat.get('detail', ''))}</div>" if st == "waiting" and beat.get("detail") else "",
        f"<ul>{pts}</ul>" if pts else "",
        f"<div class='meta'>card: {card_link(stat['card'])}</div>" if stat.get("card") else "",
        f"<ul class='held'>{''.join(held)}</ul>" if held else "",
        f"<div class='meta'>{esc(listen_line(rec))}</div>" if feature("messages") and not ended else "",
        f"<div class='ask' title='{esc(beat['last_prompt'])}'>last ask: {esc(beat['last_prompt'])}</div>" if f and beat.get("last_prompt") else "",
    ))

    # details
    tag = lambda k: " <span class='tag'>self-reported</span>" if sessionlog.field_via(meta, k) == "self" else ""  # noqa: E731
    events = _events(sorted(mine), cur, before)    # the one read of the log: details, timeline
    changed = sum(1 for _, e in events if e.get("t") == "model")
    model = esc(pub["model"]) + (tag("model") if pub["model"] else "")
    if changed:
        model += f" <a class='meta' href='{sess_href(rid)}?f=status#timeline'>changed {changed}×</a>"
    cwd = esc((beat.get("cwd") or "").replace(str(Path.home()), "~"))
    if cwd and beat.get("branch"):
        cwd += f" @ <code>{esc(beat['branch'])}</code>"
    host = rec.get("host") or beat.get("host") or ""
    agent = esc(AGENTS.get(str(pub["agent"]).lower(), pub["agent"])) + (f" {esc(pub['agent_version'])}" if pub["agent"] and pub["agent_version"] else "")
    machine = esc(host or "this machine") + (f" · {esc(meta['os'])}" if isinstance(meta.get("os"), str) and meta["os"] else "")
    sid = rec.get("sid") if rec.get("kind") != "name" else ""
    details = "<dl class='kv'>" + "".join((
        row("Agent", agent + (tag("agent") if pub["agent"] else "")),
        row("Model", model), row("Effort", esc(pub["effort"]) + (tag("effort") if pub["effort"] else "")),
        row("Mode", esc(pub["mode"]) + (tag("mode") if pub["mode"] else "")),
        row("Machine", machine), row("Directory", cwd),
        row("Started", when(rec.get("created"))), row("Last seen", when(beat.get("ts") or rec.get("seen"))),
        row("Hiroba client", esc(pub["client"])),
        row("Session id", f"<code>{esc(str(sid)[:8])}</code>" if sid else ""),
    )) + "</dl>"

    # compose
    if ended:
        compose = "<div class='meta'>This session has ended; it cannot be messaged.</div>"
    elif st == "stale":
        compose = "<div class='meta'>This session has been quiet for a while; a message would not reach it.</div>"
    else:
        compose = say_html([(rid, rec.get("name", ""))], only=True)

    # timeline
    keep = FILTERS[cur]
    shown = [(c, e) for c, e in reversed(events)
             if (keep is None or e["t"] in keep) and (before is None or c < before)]
    more = len(shown) > PAGE
    shown = shown[:PAGE]
    by_id = sessions
    fh = None
    if any(e["t"] in ("msg_in", "msg_out") for _, e in shown) and bodies_visible():
        try:
            fh = open(messages.MSGLOG, "rb")
        except OSError:
            fh = None
    try:
        rows = "".join(event_html(e, by_id, mine, fh, bodies_visible()) for _, e in shown)
    finally:
        if fh is not None:
            fh.close()
    older = (f"<a class='older' href='{sess_href(rid)}?{'f=' + cur + '&' if cur != 'all' else ''}before={cursor_str(shown[-1][0])}#timeline'>Older</a>"
             if more else "")
    first = events[0][1].get("ts") if events else 0
    since_note = f"<div class='meta'>history since {esc(datetime.fromtimestamp(first).strftime('%Y-%m-%d'))}</div>" if first else ""
    gate = ("" if bodies_visible() else
            "<div class='meta'>Message text is shown to the signed-in reviewer only. <a href='/login'>Sign in</a>.</div>")
    timeline = (f"<h2 id='timeline'>Timeline</h2>{filter_chips(rid, cur)}{gate}"
                f"<ol class='tl'>{rows or '<li class=empty>Nothing here yet.</li>'}</ol>{older}{since_note}")

    body = (f"<div class='sp{' ended' if ended else ''}'>{head}{summary_html(meta, stat)}"
            f"<section class='now'><h2>Now</h2>{now_rows}</section>"
            f"<section><h2>Details</h2>{details}</section>"
            f"<section><h2>Message</h2>{compose}</section>"
            f"<section>{timeline}</section></div>")
    return body
