"""The board page: sessions, their state, messages and the compose box."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import ids
from datetime import datetime
from pathlib import Path

from hub.config import ROOT, _req
from hub.drafts import drafts
from hub.messages import msg_state, polls, recent_messages
from hub.sessions import board_data
from hub.settings import load_settings
from hub.store import card_owners, stats_of
from hub.pages.base import _asset, _css, ago, chip, esc, href, linkify, page, sess_href, tabs_js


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


def board_page() -> bytes:
    d = board_data()
    now, sessions, claims = d["now"], d["sessions"], d["claims"]
    f = load_settings()["features"]
    order = {"waiting": 0, "working": 1, "idle": 2, "stale": 3, "quiet": 4, "ended": 5}
    rows = []
    for id_, sx in sessions.items():
        b, s = sx["beat"], sx["stat"]
        st = session_state(b, s, now)
        rows.append((order.get(st, 5), -(b.get("ts") or s.get("ts") or 0), id_, sx, b, s, st))
    rows.sort()
    counts = {}
    cards, quiet = [], []
    for _, _, id_, sx, b, s, st in rows:
        q = is_quiet(st, b, s, now)
        counts["quiet" if q else st] = counts.get("quiet" if q else st, 0) + 1
        cls = st + (" blocked" if s.get("blocker") else "")
        label = {"waiting": "needs you", "working": "working", "idle": "idle", "stale": "stale", "ended": "ended"}.get(st, st)
        since = ago(b["ts"]) if b else (ago(s["ts"]) if s.get("ts") else "")
        where = ""
        if b.get("cwd"):
            where = esc(b["cwd"].replace(str(Path.home()), "~")) + (f" @ <code>{esc(b['branch'])}</code>" if b.get("branch") else "")
        if b.get("host"):  # a session on another machine, reported over /api/beat
            where = f"<b>{esc(b['host'])}</b>" + (f": {where}" if where else "")
        name = sx["name"]
        title = (f"{esc(name)}<code class='sid' title='board.py send --to {esc(id_)}'>{esc(id_)}</code>" if name else esc(id_))
        title = f"<a class='sl' href='{sess_href(id_)}'>{title}</a>"
        names_line = " · ".join(x for x in (f"was {esc(sx['was'])}" if sx["was"] else "",
                                            f"aka {esc(', '.join(sx['aka']))}" if sx["aka"] else "") if x)
        names_line = (f"<div class='meta' title='{esc('names: ' + ', '.join(sx['names']))}'>{names_line}</div>"
                      if names_line else "")
        task = f"<div class='task'>{esc(s['task'])}</div>" if s.get("task") else "<div class='meta'>no task reported</div>"
        card = f"<div class='meta'>card: <a href='{href(s['card'])}'>{esc(Path(s['card']).stem)}</a></div>" if s.get("card") else ""
        mine = {id_, *ids.names_of(ids.get(ROOT, id_) or {})}
        held = "" if not f["claims"] else "".join(
            f"<div class='meta'>holds: <a href='{href(c['card'])}'>{esc(Path(c['card']).stem)}</a> until {datetime.fromtimestamp(c['expires']).strftime('%H:%M')}</div>"
            for c in claims if (c.get("owner_id") or c.get("owner")) in mine)
        # linkify, not autolink: these are plain <li>s, which the page doesn't run Markdown on.
        pts = "".join(f"<li>{linkify(p['text'])}</li>" for p in reversed(s.get("points", [])[-3:]))
        pts = f"<ul>{pts}</ul>" if pts else ""
        blk = f"<div class='blk'>blocked: {esc(s['blocker'])}</div>" if s.get("blocker") else ""
        wait = f"<div class='blk'>{esc(b.get('detail', ''))}</div>" if st == "waiting" and b.get("detail") else ""
        ask = f"<div class='ask' title='{esc(b['last_prompt'])}'>last ask: {esc(b['last_prompt'])}</div>" if f["prompts"] and b.get("last_prompt") else ""
        lis = listen_html(ids.get(ROOT, id_)) if f["messages"] else ""
        (quiet if q else cards).append(
            f"<div class='sc {cls}'><h3>{title}<span class='st {st}'>{label} · {esc(since)}</span></h3>"
            f"<div class='meta'>{where}</div>{names_line}{task}{card}{held}{pts}{blk}{wait}{lis}{ask}</div>"
        )
    summary = "".join(f"<span>{k}: <b>{v}</b></span>" for k, v in sorted(counts.items(), key=lambda kv: order.get(kv[0], 9)))
    items = drafts()
    pending = [x for x in items if x["status"] == "pending"]
    owner_of = card_owners(claims, stats_of(d))
    inbox = "".join(
        f"<tr><td>{chip(x['platform'])}</td><td><a href='{href(x['rel'])}'>{esc(x['name'])}</a></td>"
        f"{owner_cell(*owner_of.get(x['rel'], ('', '', ''))[::2])}<td>{ago(x['mtime'])}</td></tr>"
        for x in pending
    ) or "<tr><td colspan=4>Nothing pending.</td></tr>"
    backlog = [x for x in items if x["platform"] == "backlog" and x["status"] in ("pending", "updating")]
    bl = "".join(
        f"<tr><td><a href='{href(x['rel'])}'>{esc(x['name'])}</a></td>"
        f"{owner_cell(*(owner_of[x['rel']][::2] if x['rel'] in owner_of else ('open', '')))}<td>{ago(x['mtime'])}</td></tr>"
        for x in backlog
    ) or "<tr><td colspan=3>Empty. Ready tasks go in backlog/.</td></tr>"
    other = [c for c in claims if c["card"] not in {x["rel"] for x in items}]
    oc = "".join(f"<tr><td>{esc(c['card'])}</td>{owner_cell(c['owner'], c.get('owner_id', ''))}<td>{datetime.fromtimestamp(c['expires']).strftime('%H:%M')}</td><td>{esc(c.get('note', ''))}</td></tr>" for c in other)
    seen = {k: v.get("msg", 0) for k, v in polls().items()}  # how far each session has read
    msgs = "".join(message_html(m, seen) for m in recent_messages()) if f["messages"] else ""
    msgs = msgs or "<div class='empty'>No messages yet. Sessions send them with <code>board.py send</code>.</div>"
    people = sorted(((i, sx["name"]) for i, sx in sessions.items() if sx["state"] not in ("ended", "stale")),
                    key=lambda t: (t[1] or t[0], t[0]))
    body = (
        f"{_css('board.css')}<h1>Sessions</h1>"
        + "<nav class='stab' role='tablist'>"
        + "".join(f"<a href='#{t}' role='tab'{' class=flag' if hot else ''}>{lbl}<span class='n'>{n}</span></a>"
                  for t, lbl, n, hot, on in (
                      ("sessions", "Sessions", len(cards), counts.get("waiting", 0) > 0, True),
                      ("messages", "Messages", len(recent_messages()) if f["messages"] else 0, False, f["messages"]),
                      ("inbox", "Inbox", len(pending), bool(pending), True),
                      ("backlog", "Backlog", len(backlog), False, f["backlog"]),
                      ("claims", "Claims", len(other), False, bool(other) and f["claims"]),
                  ) if on)
        + "</nav>"
        + f"<div class='tp' data-t='sessions'><div class='summary'>{summary}</div>"
        f"<div class='grid'>{''.join(cards) or ('' if quiet else '<div class=empty>No session has reported yet.</div>')}</div>"
        + (f"<details class='quiet'><summary><h2>Quiet ({len(quiet)})</h2><span class='meta'>idle or silent for over {QUIET_AFTER // 3600}h</span></summary>"
           f"<div class='grid'>{''.join(quiet)}</div></details>" if quiet else "")
        + "</div>"
        + (f"<div class='tp' data-t='messages' hidden>{say_html(people)}<div class='msgs'>{msgs}</div></div>" if f["messages"] else "")
        + f"<div class='tp' data-t='inbox' hidden><table class='cl'><tr><th></th><th>Card</th><th>Owner</th><th>Updated</th></tr>{inbox}</table></div>"
        + (f"<div class='tp' data-t='backlog' hidden><table class='cl'><tr><th>Task</th><th>Owner</th><th>Added</th></tr>{bl}</table></div>" if f["backlog"] else "")
        + (f"<div class='tp' data-t='claims' hidden><table class='cl'><tr><th>Task</th><th>Owner</th><th>Until</th><th>Note</th></tr>{oc}</table></div>" if oc and f["claims"] else "")
        + tabs_js("sessions")
        + "<script>setInterval(()=>{const b=document.getElementById('say-body');"
          "if((b&&b.value)||(document.activeElement&&document.activeElement!==document.body))return;location.reload()},20000);"
          "const sf=document.getElementById('say');if(sf)sf.addEventListener('submit',async e=>{e.preventDefault();"
          "const b=document.getElementById('say-body'),st=document.getElementById('say-st');if(!b.value.trim())return;"
          "const r=await fetch('/api/say',{method:'POST',headers:{'Content-Type':'application/json'},"
          "body:JSON.stringify({to:document.getElementById('say-to').value,body:b.value,"
          "urgent:document.getElementById('say-urgent').checked})});"
          "if(r.ok){b.value='';location.reload()}else{const t=await r.text();let m=t;try{m=JSON.parse(t).message||t}catch(_){}st.textContent=m}});</script>"
    )
    return page("Sessions", body, "board", "", items)
