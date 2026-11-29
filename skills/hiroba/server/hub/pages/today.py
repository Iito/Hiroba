"""The Today page: what needs the reviewer now, and the feed."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import ids
import json
import re
from datetime import datetime
from pathlib import Path

from hub.config import DECISIONS, REVIEW, ROOT, WATCH_CURSOR
from hub.drafts import drafts, fmt_choice, parse, parse_decision, resolved_line
from hub.messages import msg_state, polls
from hub.refs import is_proposal
from hub.sessions import board_data
from hub.settings import feature, load_settings, pinfo
from hub.store import card_owners, jsonl_lines, sha, stats_of
from hub.pages.base import (ICON_LINKS, _asset, _css, _js, ago, context_chip, dest_html, esc, href, linkify, sidebar,
                            signed_out_banner)
from hub.pages.board import is_quiet, session_state


T_CSS = _asset("today.css")


T_JS = _asset("today.js")


# The exact go a [go] card asks for: "Go line: "..."" or "Go line to type in my tab: `...`". Only the words
# "go line" count: a bare "type" also matches kubectl's --type and picked up command fragments.
GO_LINE = re.compile(r"""\bgo line\b[^"“`\n]*["“`]([^"”`\n]{6,200})["”`]""", re.I)


def go_line(text: str, title: str) -> str:
    """What the confirm step says it authorizes: the card's go line, else its title."""
    m = GO_LINE.search(text)
    return m.group(1).strip() if m else re.sub(r"^\[(go|done|decision)\]\s*", "", title, flags=re.I)


def _kind(d: dict) -> str:
    n = d["name"].lower()
    if d["platform"] == "decisions":
        try:
            if resolved_line((ROOT / d["rel"]).read_text(errors="replace")):
                return "resolved"
        except OSError:
            pass
    if n.startswith("[go]"):
        return "go"
    if n.startswith("[done]"):
        return "rec"
    if d["platform"] == "decisions":
        return "decision"
    return "draft"


def _card(d: dict, owner: tuple | None = None) -> str:
    target = ROOT / d["rel"]
    raw = target.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    k = _kind(d)
    title = re.sub(r"^\[(go|done|decision)\]\s*", "", d["name"], flags=re.I)
    label = {"go": "PROD GO", "rec": "RECORD", "decision": "DECISION", "resolved": "RESOLVED"}.get(k) or pinfo(d["platform"])[0].upper()
    attrs = f"data-path='{esc(d['rel'])}' data-sha='{sha(raw)}'"
    if k == "draft":  # a message card takes its platform's color, as in the menu
        attrs += f" style='--pc:{pinfo(d['platform'])[1]}'"
    ctx = context_chip(d.get("dest", "")) if k in ("go", "decision", "resolved", "rec") else ""
    own = ""
    if owner:  # (label, how, id) from card_owners()
        how = {"posted": "posted by", "claimed": "claimed by", "working": "status card of"}.get(owner[1], "owner")
        own = f"<span class='own' title='{how} {esc(owner[0])}{' · ' + esc(owner[2]) if owner[2] else ''}'>{esc(owner[0])}</span>"
    head = (
        f"<div class='hd'><span class='kind'>{esc(label)}</span>{ctx}{own}<span class='t'><a href='{href(d['rel'])}'>{esc(title)}</a></span>"
        f"<span class='age'>{'revised · ' if d.get('revised') else ''}{ago(d['mtime'])}</span></div>"
    )
    if d.get("dest"):
        head += f"<div class='dest'>→ {dest_html(d['dest'], links=False)}</div>"
    body, acts = "", ""
    nt = "<input class='nt' placeholder='Note, or a question then Ask (n)'>"
    if k in ("go", "decision"):
        dec = parse_decision(text)
        if k == "go":
            gl = go_line(text, d["name"])
            body += ("<div class='warn'><b>Prod change.</b> Pick or Go, then <b>Confirm prod go</b> to authorize it. Your confirmed go is relayed to the session that runs it.</div>")
            if gl:
                body += f"<div class='goline'><code>{esc(gl)}</code><button class='b' data-act='copy' data-v='{esc(gl)}'>Copy</button></div>"
            attrs += f" data-goline='{esc(gl)}'"
        qs = []
        for g in dec["groups"]:
            qs.append(g["q"] or "1")
            opts = "".join(
                f"<button class='opt{' recd' if i in g['rec_ids'] else ''}' data-q='{esc(g['q'] or '1')}' data-combine='{'1' if g['combinable'] else '0'}' data-l='{esc(l)}'><span class='k'>{esc(l)}{' ★' if i in g['rec_ids'] else ''}</span><span>{esc(t)}</span></button>"
                for i, l, t in g["ids"]
            )
            hint = "<span class='qhint2'>choose any that apply</span>" if g["combinable"] else ""
            qt = f"<div class='qt'>{esc(g['q'] + '. ' if g['q'] else '')}{esc(g['title'])}{hint}</div>" if (g["title"] or hint) else ""
            body += f"<div class='q'>{qt}<div class='opts'>{opts}</div></div>"
        rec = fmt_choice(dec["recommended"], dec["multi"]) if dec["recommended"] else ""
        attrs += f" data-multi='{'1' if dec['multi'] else '0'}' data-qs='{esc(json.dumps(qs))}' data-rec='{esc(rec)}'"
        if dec["options"]:
            acts = (
                (f"<button class='b pri' data-act='rec'>★ Recommended ({esc(rec)})</button>" if rec else "")
                + "<button class='b sendsel' data-act='sendsel' disabled>Pick an option</button>"
                + "<button class='b' data-act='dismissed'>Not now</button><button class='b' data-act='asked'>Ask</button>"
            )
        elif is_proposal(d["rel"]):
            acts = "<button class='b pri' data-act='accepted'>Save</button><button class='b' data-act='rejected'>Drop</button><button class='b' data-act='asked'>Ask</button>"
        else:
            acts = "<button class='b pri' data-act='accepted'>Authorize</button><button class='b' data-act='dismissed'>Not now</button><button class='b' data-act='asked'>Ask</button>"
    elif k == "resolved":
        m = resolved_line(text)
        line = text[m.start():].splitlines()[0] if m else ""
        body = f"<div class='dest'>{esc(re.sub(r'[*]', '', line)[:400])}</div>"
        acts = "<button class='b pri' data-act='dismissed'>Done</button>"
        nt = ""
    elif k == "rec":
        info = parse(text)
        body = f"<div class='bubble'>{esc((info['header'] or text)[:700])}</div>"
        acts = "<button class='b pri' data-act='dismissed'>Got it</button>"
        nt = ""
    else:
        info = parse(text)
        msg = info["platform"] if info["platform"] and not info["mirror"] else info["draft"] or text
        # The exact text Accept sends: links clickable, but every character shown as is.
        body = f"<div class='bubble'>{linkify(msg, short=False)}</div>"
        acts = "<button class='b pri' data-act='accepted'>Accept &amp; send</button><button class='b dng' data-act='rejected'>Reject</button><button class='b' data-act='refresh'>Ask update</button><button class='b' data-act='asked'>Ask</button>"
    return f"<article class='c {k}' tabindex='0' {attrs}>{head}{body}<div class='acts'>{nt}{acts}</div></article>"


def _feed() -> str:
    try:
        lines = jsonl_lines(DECISIONS)
    except FileNotFoundError:
        return ""
    try:
        cursor = int((REVIEW / WATCH_CURSOR).read_text().strip() or 0)
    except Exception:
        cursor = 0
    seen = {k: v.get("click", 0) for k, v in polls().items()}  # how far each named session has read
    anyone = max([0, *seen.values()])
    out = []
    for n in range(len(lines), max(0, len(lines) - 12), -1):
        try:
            e = json.loads(lines[n - 1])
        except Exception:
            continue
        owner = e.get("owner") or ""
        # Picked up: watch.sh's shared cursor passed it, or its owner did (anyone, when nobody owns it).
        # Cursors are kept by id; a click logged before ids names its owner only.
        ok = n <= cursor or n <= (seen.get(e.get("owner_id") or owner, 0) if owner else anyone)
        what = e["action"] + (f" {e['note'].split(' | ')[0]}" if e["action"] == "chose" and e.get("note") else "")
        name = re.sub(r"^\[(go|done|decision)\]\s*", "", Path(e["path"]).stem, flags=re.I)
        out.append(
            f"<div title='{esc(e.get('note', ''))}'><span class='{'ok' if ok else 'q'}'>{'✓' if ok else '…'}</span>"
            f"<span>{esc(e['ts'][11:16])}</span><b>{esc(what)}</b><span class='w'>{esc(name)}{' → ' + esc(owner) if owner else ''}</span></div>"
        )
    return "".join(out)


STUCK_AFTER = 15 * 60  # blocked, or holding an unread message, for this long: Today says so


def stuck(sessions: list, now: float) -> list:
    """(name, kind, text, since) for each session blocked for over 15 minutes ("BLOCKED"), or with a
    message addressed to it that it hasn't read for that long ("UNREAD"). `sessions` are
    (id, name, status) triples; a session with no name is shown by its id."""
    out = []
    msgs = feature("messages")
    for id_, name, s in sessions:
        n = name or id_
        since = s.get("blocker_since") or s.get("ts") or now
        if s.get("blocker") and now - since > STUCK_AFTER:
            out.append((n, "BLOCKED", s["blocker"], since))
        m = msg_state(ids.get(ROOT, id_) or id_) if msgs else {"waiting_since": 0}
        if m["waiting_since"] and now - m["waiting_since"] > STUCK_AFTER:
            k = m["unread"]
            out.append((n, "UNREAD", f"{k} message{'' if k == 1 else 's'} waiting, not picked up", m["waiting_since"]))
    return out


def today_page() -> bytes:
    items = drafts()
    pend = [d for d in items if d["status"] in ("pending",)]
    rank = {"go": 0, "decision": 1, "draft": 2, "rec": 3, "resolved": 4}
    pend.sort(key=lambda d: (rank[_kind(d)], -d["mtime"]))
    bd = board_data()
    who = card_owners(bd["claims"], stats_of(bd)) if feature("claims") else {}
    now = bd["now"]
    sess = []
    for id_, sx in bd["sessions"].items():
        b, s = sx["beat"], sx["stat"]
        st = session_state(b, s, now)
        if st == "ended" or is_quiet(st, b, s, now):
            continue
        n = sx["name"] or id_
        sess.append(({"waiting": 0, "working": 1, "idle": 2, "stale": 3}.get(st, 4), -(b.get("ts") or s.get("ts") or 0), id_, n, b, s, st))
    sess.sort()
    waiting = [x for x in sess if x[6] == "waiting"]
    working = sum(1 for x in sess if x[6] == "working")
    idle = sum(1 for x in sess if x[6] == "idle")
    lane = ""
    if waiting:
        lane += "<h2>Waiting on you in a tab</h2>" + "".join(
            f"<article class='c go' tabindex='0'><div class='hd'><span class='kind'>TAB</span><span class='t'>{esc(n)}</span><span class='age'>{ago(b['ts'])}</span></div>"
            f"<div class='dest'>{esc(b.get('detail') or 'needs your input in its terminal')}</div></article>"
            for _, _, _, n, b, s, st in waiting
        )
    stk = stuck([(x[2], bd["sessions"][x[2]]["name"], x[5]) for x in sess], now)
    if stk:
        lane += f"<h2>Blocked or unanswered over 15 min ({len(stk)})</h2>" + "".join(
            f"<article class='c go' tabindex='0'><div class='hd'><span class='kind'>{k}</span><span class='t'>{esc(n)}</span>"
            f"<span class='age'>{ago(since)}</span></div><div class='dest'>{linkify(text)}</div></article>"
            for n, k, text, since in stk
        )
    # Today means today (local time): cards last written before midnight fold away below, so an
    # old prod go isn't sitting at the top looking current.
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    older = [d for d in pend if d["mtime"] < midnight and _kind(d) != "resolved"]
    groups = [("go", "Prod gos"), ("decision", "Decisions"), ("draft", "Messages to send"), ("rec", "Records to acknowledge")]
    for k, label in groups:
        mine = [d for d in pend if _kind(d) == k and d["mtime"] >= midnight]
        if mine:
            lane += f"<h2>{label} ({len(mine)})</h2>" + "".join(_card(d, who.get(d["rel"])) for d in mine)
    if older:
        lane += (f"<details class='res'><summary><h2 style='display:inline'>Older, still pending ({len(older)})</h2></summary>"
                 "<p class='meta'>Posted before today. Check a prod go still applies before you authorize it.</p>"
                 + "".join(_card(d, who.get(d["rel"])) for d in older) + "</details>")
    done = [d for d in pend if _kind(d) == "resolved"]
    if done:
        lane += f"<details class='res'><summary><h2 style='display:inline'>Already resolved, clear when you like ({len(done)})</h2></summary>" + "".join(_card(d, who.get(d["rel"])) for d in done) + "</details>"
    pend = [d for d in pend if _kind(d) != "resolved" and d["mtime"] >= midnight]
    if not pend and not waiting and not stk:
        lane += ("<div class='empty2'>Nothing new today.</div>" if older else
                 "<div class='empty2'>Nothing needs you. Sessions will put cards here when they do.</div>")
    lane += "<div class='hint khint'><kbd>j</kbd>/<kbd>k</kbd> move · <kbd>1</kbd>-<kbd>9</kbd> pick · <kbd>s</kbd> send picks · <kbd>g</kbd> recommended · <kbd>a</kbd> accept · <kbd>r</kbd> reject · <kbd>u</kbd> update · <kbd>x</kbd> not now · <kbd>n</kbd> note · <kbd>o</kbd> open</div>"
    rail = "".join(
        f"<div class='s'><span class='d {st}'></span><div style='min-width:0'><div class='nm' title='{esc(id_)}'>{esc(n)}</div>"
        f"<div class='x'>{esc({'waiting': 'needs you', 'stale': 'stale'}.get(st, st))} · {ago(b['ts']) if b else '-'}"
        + (f" · <code>{esc(b['branch'])}</code>" if b.get("branch") and b["branch"] != "main" else "") + "</div>"
        + (f"<div class='p'>{esc(s['task'])}</div>" if s.get("task") else "")
        + (f"<div class='x'>{linkify(s['points'][-1]['text'])}</div>" if s.get("points") else "")
        + (f"<div class='x' style='color:var(--no)'>blocked: {esc(s['blocker'])}</div>" if s.get("blocker") else "")
        + "</div></div>"
        for _, _, id_, n, b, s, st in sess
    ) or "<div class='x' style='padding:10px 0'>No session has reported yet.</div>"
    def kpi(n: int, label: str, hot: bool = False) -> str:
        return f"<span class='kpi{' hot' if hot else ''}{' zero' if not n else ''}'><b>{n}</b> <span>{label}</span></span>"
    kpis = ("<div class='kpis'>" + kpi(len(pend), "need you", bool(pend))
            + (kpi(len(older), "older") if older else "")
            + kpi(working, "working") + kpi(idle, "idle") + kpi(len(waiting), "waiting in a tab") + "</div>")
    f = load_settings()["features"]
    side = ""
    if f["today_sessions"] and f["board"]:
        side += f"<h2>Sessions · <a href='/board'>board</a></h2><div class='box'>{rail}</div>"
    if f["feed"]:
        side += f"<h2>Your recent clicks</h2><div class='box feed'>{_feed()}</div><div class='hint'>✓ picked up by the agent · … not yet</div>"
    side = f"<div id='rail' class='lane rail'>{side}"
    body = (
        f"<div class='tw'>{signed_out_banner()}<div class='top'><h1>Today</h1>{kpis}</div>"
        f"<div id='lane' class='lane'>{lane}</div>"
        + side + "</div></div>"
    )
    return (
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>" + ICON_LINKS +
        f"<title>Today ({len(pend)}) · Hiroba</title>{_css('app.css', 'today.css')}</head>"
        f"<body>{sidebar('today', items)}{body}<div id='toast2'></div>{_js('today.js')}</body></html>"
    ).encode()
