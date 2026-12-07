"""The board page: sessions, their state, messages and the compose box."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import ids
from datetime import datetime
from pathlib import Path

from hub.config import ROOT, _req
from hub.drafts import drafts
from hub.messages import msg_space, msg_state, polls, recent_messages
from hub.sessions import board_data
from hub.settings import load_settings
from hub.store import card_owners, stats_of
from hub.pages.base import _asset, _css, _js, ago, chip, esc, href, linkify, page, sess_href


BOARD_CSS = _asset("board.css")


QUIET_AFTER = 6 * 3600  # idle or stale this long, a session folds into the Quiet group


def is_quiet(st: str, b: dict, s: dict, now: float) -> bool:
    return st in ("idle", "stale") and now - max(b.get("ts") or 0, s.get("ts") or 0) > QUIET_AFTER


def session_state(b: dict, s: dict, now: float) -> str:
    if not b:
        return "stale"
    age = now - b["ts"]
    st = b.get("state", "idle")
    if st == "working" and age > 2 * 3600:
        return "stale"
    if st == "waiting" and "waiting for your input" in (b.get("detail") or ""):
        return "idle"
    return st


def listen_html(rec) -> str:
    """One line on a session's board card: is it listening for messages, and how many wait for it."""
    s = msg_state(rec)
    if s["listening"]:
        txt, cls = "listening", "on"
    elif s["last"]:
        t = datetime.fromtimestamp(s["last"])
        txt, cls = "deaf since " + t.strftime("%H:%M" if t.date() == datetime.now().date() else "%b %d %H:%M"), "off"
    else:
        txt, cls = "never listened", "off"
    unread = f" · <b>{s['unread']} unread</b>" if s["unread"] else ""
    return f"<div class='meta ls {cls}'>messages: {txt}{unread}</div>"


def end_html(name: str, id_) -> str:
    """One end of a message: the name it had when sent, and its id beside it (when it had one)."""
    code = f"<code class='sid'>{esc(str(id_))}</code>" if id_ and id_ not in ("*", "user") and id_ != name else ""
    to = sess_href(id_)
    ends = f"<b>{esc(name)}</b>{code}"
    return f"<a class='sl' href='{to}'>{ends}</a>" if to else ends


def message_html(m: dict, seen: dict | None = None) -> str:
    try:
        ts = datetime.fromisoformat(m["ts"]).timestamp()
        when = f"<span title='{esc(m['ts'])}'>{esc(ago(ts))}</span>"
    except (KeyError, ValueError):
        when = ""
    to = "<i>everyone</i>" if m.get("to") == "*" else end_html(str(m.get("to", "")), m.get("to_id"))
    re_ = m.get("re")
    reply = f" · re <a href='#m{re_}'>#{re_}</a>" if isinstance(re_, int) else ""
    mid = int(m.get("id", 0))
    tick, to_name = "", str(m.get("to", ""))
    if seen is not None and to_name not in ("*", "user"):  # one named reader: has its cursor passed this message?
        reader = m.get("to_id") or to_name  # cursors are kept by id; a line from before ids has only the name
        tick = (f"<span class='tk ok' title='read by {esc(to_name)}'>✓</span>" if mid <= seen.get(reader, 0)
                else f"<span class='tk' title='not read by {esc(to_name)} yet'>…</span>")
    vf = ("<span class='vf' title='sent by the signed-in reviewer'>verified</span>"
          if m.get("verified") is True and m.get("from") == "user" else "")
    return (f"<div class='msg' id='m{mid}'><div class='mh'>{end_html(str(m.get('from', '')), m.get('from_id'))}{vf} → {to}{reply}"
            f"<span class='mt'>{tick}#{mid} · {when}</span></div>"
            f"<div class='mb'>{linkify(str(m.get('body', '')))}</div></div>")


def say_html(sessions: list, only: bool = False) -> str:
    """The reviewer's compose box on the Sessions page (`only`: just the sessions listed, no "everyone", for
    one session's own page). Only a signed-in reviewer gets it: what it
    sends is stamped from "user" and verified, so it must never be open to every allowed device."""
    if not getattr(_req, "required", False):
        return ("<div class='meta'>To message sessions from here, set a reviewer passcode "
                "(<code>serve.py set-passcode</code>) and sign in.</div>")
    if not getattr(_req, "signed_in", False):
        return "<div class='meta'><a href='/login'>Sign in</a> to message sessions from here.</div>"
    opts = ("" if only else "<option value='*'>everyone</option>") + "".join(
        f"<option value='{esc(i)}'>{esc(n + ' · ' + i if n else i)}</option>" for i, n in sessions)
    return ("<form id='say' class='say'><select id='say-to' aria-label='To'>" + opts + "</select>"
            "<textarea id='say-body' rows='2' maxlength='8000' placeholder='Message a session as yourself'></textarea>"
            "<label class='meta' title='Reaches a running turn after its current tool call, instead of waiting for the turn to end'>"
            "<input type='checkbox' id='say-urgent'> urgent</label>"
            "<button type='submit'>Send</button><span id='say-st' class='meta'></span></form>")


def owner_cell(label: str, oid: str = "", extra: str = "") -> str:
    """A table cell naming a card's owner: the session's current name, its id in the tooltip."""
    rec = ids.get(ROOT, oid) if oid else None
    if rec is not None:
        label, oid = rec.get("name") or rec["id"], rec["id"]
    to = sess_href(oid) if rec is not None else ""
    text = f"<a href='{to}'>{esc(label)}</a>" if to else esc(label)
    return f"<td title='{esc(oid)}'{extra}>{text}</td>" if oid else f"<td{extra}>{text}</td>"


LABEL = {"waiting": "needs you", "working": "working", "idle": "idle", "stale": "stale", "ended": "ended"}
ORDER = {"waiting": 0, "working": 1, "idle": 2, "stale": 3, "quiet": 4, "ended": 5}
def view_scope():
    """The scope the reviewer's page is built for: None (every space), or over plain HTTP on a hub with a sealed space
    a pairing.ClearScope that leaves the sealed spaces out (hub/handler's session_scope, kept in _req.scope)."""
    return getattr(_req, "scope", None)


def message_seen(m: dict) -> bool:
    """Whether a line of the message log may be on this page: always, but over plain HTTP with a sealed space
    (view_scope) not one sent from a sealed space nor one to a session of it."""
    scope = view_scope()
    if scope is None:
        return True
    if msg_space(m) not in (None, *scope.spaces):
        return False
    to = ids.get(ROOT, m["to_id"]) if isinstance(m.get("to_id"), str) and m["to_id"] not in ("", "*", "user") else None
    return to is None or scope.sees(to)


PANES = (("messages", "Messages"), ("inbox", "Inbox"), ("backlog", "Backlog"), ("claims", "Claims"))
# /board/<slug> for these shows the part of the old board that is not a session. None is an id (ids.is_id wants
# 4 to 6 characters and a digit, and "inbox" and "claims" fail the letters), so a session id never lands on one.


def session_rows(d: dict) -> list:
    """The board's sessions as dicts, in list order: needs you, working, idle, stale, ended; the latest first within a state."""
    now, out = d["now"], []
    for id_, sx in d["sessions"].items():
        b, s = sx["beat"], sx["stat"]
        st = session_state(b, s, now)
        out.append({"id": id_, "sx": sx, "b": b, "s": s, "st": st, "ts": b.get("ts") or s.get("ts") or 0,
                    "quiet": is_quiet(st, b, s, now), "blocked": bool(s.get("blocker"))})
    out.sort(key=lambda r: (ORDER.get(r["st"], 5), -r["ts"], r["id"]))
    return out


def default_session(rows: list) -> str:
    """The session /board opens on: the first that needs the reviewer (waiting on them, or blocked), else the
    most recently active. Ended sessions only when nothing else is left. "" when there are none."""
    live = [r for r in rows if r["st"] != "ended"] or rows
    need = [r for r in live if r["st"] == "waiting" or r["blocked"]]
    pick = need[0] if need else max(live, key=lambda r: r["ts"], default=None)
    return pick["id"] if pick else ""


def row_html(r: dict, cur: str) -> str:
    """One session in the list: name and id, its state, the task cut to a line, BLOCKED, the machine when it is not this one."""
    sx, st, b = r["sx"], r["st"], r["b"]
    name, id_ = sx["name"], r["id"]
    host = b.get("host") or sx.get("host") or ""
    label = esc(LABEL.get(st, st))
    cls = f"srow ses {st}" + (" blocked" if r["blocked"] else "") + (" quiet" if r["quiet"] else "")
    task = r["s"].get("task") or ""
    cur_attr = " aria-current='page'" if id_ == cur else ""
    sid = f"<code class='sid'>{esc(id_)}</code>" if name else ""
    blocked = "<span class='bk'>BLOCKED</span>" if r["blocked"] else ""
    where = f"<span class='ss'>on {esc(host)}</span>" if host else ""
    return (f"<a class='{cls}' href='{sess_href(id_)}' data-k='{esc(id_)}'{cur_attr}><span class='sx'>"
            f"<span class='sl1'><b class='sn'>{esc(name or id_)}{sid}</b>"
            f"{blocked}<span class='st {esc(st)}'>{label}</span></span>"
            f"<span class='ss task'>{esc(task) if task else '<i>no task reported</i>'}</span>"
            f"{where}</span><i class='chev' aria-hidden='true'></i></a>")


def pane_rows(d: dict, f: dict, items: list) -> list:
    """[(slug, name, summary, needs you)] for the parts of the old board that are not sessions."""
    pending = sum(1 for x in items if x["status"] == "pending")
    backlog = sum(1 for x in items if x["platform"] == "backlog" and x["status"] in ("pending", "waiting", "updating"))
    out = []
    if f["messages"]:
        out.append(("messages", "Messages", "Between sessions, and from you", False))
    out.append(("inbox", "Inbox", f"{pending} pending" if pending else "Nothing pending", bool(pending)))
    if f["backlog"]:
        out.append(("backlog", "Backlog", f"{backlog} open" if backlog else "Empty", False))
    n = len(other_claims(d, items))
    if n and f["claims"]:
        out.append(("claims", "Claims", f"{n} held", False))
    return out


def other_claims(d: dict, items: list) -> list:
    return [c for c in d["claims"] if c["card"] not in {x["rel"] for x in items}]


def list_html(rows: list, panes: list, cur: str) -> str:
    counts = {}
    for r in rows:
        k = "quiet" if r["quiet"] else r["st"]
        counts[k] = counts.get(k, 0) + 1
    summary = "".join(f"<span>{k}: <b>{v}</b></span>" for k, v in sorted(counts.items(), key=lambda kv: ORDER.get(kv[0], 9)))
    main = "".join(row_html(r, cur) for r in rows if not r["quiet"])
    quiet = [r for r in rows if r["quiet"]]
    out = f"<h1>Sessions</h1><div class='summary'>{summary}</div>"
    out += (f"<div class='sgrp'>{main}</div>" if main else "" if quiet else "<div class='empty'>No session has reported yet.</div>")
    if quiet:
        out += (f"<details class='quiet'{' open' if any(r['id'] == cur for r in quiet) else ''}><summary class='sgh'>Quiet ({len(quiet)})"
                f"<span> idle for over {QUIET_AFTER // 3600}h</span></summary><div class='sgrp'>{''.join(row_html(r, cur) for r in quiet)}</div></details>")
    if panes:
        out += "<h2 class='sgh'>More</h2><div class='sgrp'>" + "".join(
            f"<a class='srow' href='/board/{slug}' data-k='{slug}'{' aria-current=page' if slug == cur else ''}><span class='sx'>"
            f"<b class='sn'>{name}</b><span class='ss'>{esc(text)}</span></span>"
            + ("<i class='sdot' aria-hidden='true'></i><span class='vh'>needs you</span>" if attn else "")
            + "<i class='chev' aria-hidden='true'></i></a>" for slug, name, text, attn in panes) + "</div>"
    return f"<nav class='slist' aria-label='Sessions'>{out}</nav>"


def layout(cur: str, title: str, pane: str, home: bool, active: str = "") -> str:
    """The Sessions pages' body: the list, and beside it the pane (on a phone, one of the two: /board is the
    list, /board/<x> is the pane with a way back). `title` is empty for a session, whose page has its own header."""
    d = board_data(view_scope())
    f = load_settings()["features"]
    items = drafts()
    rows = session_rows(d)
    h2 = f"<h2 id='stitle' tabindex='-1'>{esc(title)}</h2>" if title else ""
    return (f"{_css('layout.css', 'board.css', 'session.css')}<div class='lay bd {'home' if home else 'sec'}' data-cur='{esc(cur)}'><div class='slay'>"
            + list_html(rows, pane_rows(d, f, items), cur)
            + f"<section class='spane' data-cur='{esc(cur)}' aria-label='{esc(title or 'Session')}'><div class='spt'>"
              f"<a class='back' href='/board' aria-label='Back to Sessions'>Sessions</a>{h2}</div>{pane}</section></div></div>"
            + _js("session.js"))


def pane_html(slug: str) -> tuple | None:
    """(title, html) of one of the non-session panes, or None when it is off or has nothing to show."""
    d = board_data(view_scope())
    f = load_settings()["features"]
    items = drafts()
    if slug not in {p[0] for p in pane_rows(d, f, items)}:
        return None
    claims = d["claims"]
    owner_of = card_owners(claims, stats_of(d))
    if slug == "messages":
        seen = {k: v.get("msg", 0) for k, v in polls().items()}  # how far each session has read
        msgs = "".join(message_html(m, seen) for m in recent_messages() if message_seen(m))
        msgs = msgs or "<div class='empty'>No messages yet. Sessions send them with <code>board.py send</code>.</div>"
        people = sorted(((i, sx["name"]) for i, sx in d["sessions"].items() if sx["state"] not in ("ended", "stale")),
                        key=lambda t: (t[1] or t[0], t[0]))
        return "Messages", f"<div class='tp'>{say_html(people)}<div class='msgs'>{msgs}</div></div>"
    if slug == "inbox":
        inbox = "".join(
            f"<tr><td>{chip(x['platform'])}</td><td><a href='{href(x['rel'])}'>{esc(x['name'])}</a></td>"
            f"{owner_cell(*owner_of.get(x['rel'], ('', '', ''))[::2])}<td>{ago(x['mtime'])}</td></tr>"
            for x in items if x["status"] == "pending") or "<tr><td colspan=4>Nothing pending.</td></tr>"
        return "Inbox", f"<div class='tp'><table class='cl'><tr><th></th><th>Card</th><th>Owner</th><th>Updated</th></tr>{inbox}</table></div>"
    if slug == "backlog":
        bl = "".join(
            f"<tr><td><a href='{href(x['rel'])}'>{esc(x['name'])}</a></td>"
            f"{owner_cell(*(owner_of[x['rel']][::2] if x['rel'] in owner_of else ('open', '')))}<td>{ago(x['mtime'])}</td></tr>"
            for x in items if x["platform"] == "backlog" and x["status"] in ("pending", "waiting", "updating")
        ) or "<tr><td colspan=3>Empty. Ready tasks go in backlog/.</td></tr>"
        return "Backlog", f"<div class='tp'><table class='cl'><tr><th>Task</th><th>Owner</th><th>Added</th></tr>{bl}</table></div>"
    oc = "".join(f"<tr><td>{esc(c['card'])}</td>{owner_cell(c['owner'], c.get('owner_id', ''))}<td>{datetime.fromtimestamp(c['expires']).strftime('%H:%M')}</td><td>{esc(c.get('note', ''))}</td></tr>"
                 for c in other_claims(d, items))
    return "Claims", f"<div class='tp'><table class='cl'><tr><th>Task</th><th>Owner</th><th>Until</th><th>Note</th></tr>{oc}</table></div>"


def board_page() -> bytes:
    """/board: the list, and the default session beside it."""
    from hub.pages.session import session_pane   # session.py imports this module
    cur = default_session(session_rows(board_data(view_scope())))
    rec = ids.get(ROOT, cur) if cur else None
    pane = session_pane(rec) if rec is not None else "<div class='empty'>No session has reported yet.</div>"
    return page("Sessions", layout(cur, "", pane, True), "board", "", drafts())


def pane_page(slug: str) -> bytes | None:
    got = pane_html(slug)
    return page(got[0], layout(slug, got[0], got[1], False), "board", "", drafts()) if got else None
