"""The Inbox page's "Needs you" view (the default): what needs the reviewer now, and the feed. The other
views are Handler.listing."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import ids
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from hub.store import answers_aside, holds  # on a line of its own, so it merges into later branches cleanly
from hub.config import DECISIONS, REVIEW, ROOT, WATCH_CURSOR
from hub.drafts import STATUS_ORDER, confirm_text, drafts, prod_go, fmt_choice, parse, parse_decision, parse_report, resolved_line
from hub.messages import msg_state, polls
from hub.refs import is_proposal
from hub.sessions import board_data
from hub.settings import feature, load_settings, pinfo
from hub.store import card_owners, click_space, jsonl_lines, load_state, sha, stats_of, take_over_requests
from hub.pages.base import (_asset, dev_strip, icon_links, site_title, _css, _js, ago, context_chip, dest_html, esc, esc_code, href, linkify, sess_href, sidebar,
                            signed_out_banner)
from hub.pages.board import is_quiet, session_state, view_scope
from hub.pages import search


T_CSS = _asset("today.css")


T_JS = _asset("today.js")


def go_line(text: str, title: str) -> str:
    """What the confirm step says it authorizes: the card's go line, else its Publish lines, else its title."""
    return confirm_text(text, title)


def _kind(d: dict) -> str:
    """The card's kind on the Inbox, worked out once per card per render (each listing builds its own dicts)."""
    if "_kind" not in d:
        d["_kind"] = _card_kind(d)
    return d["_kind"]


def _card_kind(d: dict) -> str:
    n = d["name"].lower()
    text = ""
    if d["platform"] == "decisions":
        try:  # decoded as the server's check decodes it, so the Inbox and that check read the same text
            text = (ROOT / d["rel"]).read_bytes().decode("utf-8", errors="replace")
        except OSError:
            pass
        if resolved_line(text):
            return "resolved"
    if prod_go(d["rel"], text):  # a [go] card, or a decision that publishes to main: what the server holds to the confirm step
        return "go"
    if n.startswith("[done]"):
        return "rec"
    if d["platform"] == "decisions":
        return "decision"
    if d.get("ctype") == "reports":
        return "report"
    if d.get("ctype") == "findings" and d.get("findings"):  # a findings file with no "### F<n>." section is a plain card
        return "findings"
    return "draft"


def _full_rec(dec: dict) -> str:
    """The recommendation as an answer ("b", "1:a 2:b+c"), only when it answers every question: the Recommended
    button sends it as is, and the hub refuses an answer that leaves a question without a pick."""
    return fmt_choice(dec["recommended"], dec["multi"]) if dec["groups"] and all(g["rec_ids"] for g in dec["groups"]) else ""


def _questions(dec: dict) -> tuple:
    """The question blocks of a decision (or of a report's Questions section) with their option buttons, and
    the question numbers; today.js reads the buttons' data-q / data-l / data-combine."""
    html, qs = "", []
    for g in dec["groups"]:
        qs.append(g["q"] or "1")
        opts = "".join(
            f"<button class='opt{' recd' if i in g['rec_ids'] else ''}' data-q='{esc(g['q'] or '1')}' data-combine='{'1' if g['combinable'] else '0'}' data-l='{esc(l)}'><span class='k'>{esc(l)}{' ★' if i in g['rec_ids'] else ''}</span><span>{esc_code(t)}</span></button>"
            for i, l, t in g["ids"]
        )
        hint = "<span class='qhint2'>choose any that apply</span>" if g["combinable"] else ""
        qt = f"<div class='qt'>{esc(g['q'] + '. ' if g['q'] else '')}{esc_code(g['title'])}{hint}</div>" if (g["title"] or hint) else ""
        html += f"<div class='q'>{qt}<div class='opts'>{opts}</div></div>"
    return html, qs



def _safe(render):
    """One card that fails to render must not take the whole Today page down: show a stub in its
    place, log the card's path to serve.log, and carry on with the others."""
    def wrapped(d: dict, *a, **kw) -> str:
        try:
            return render(d, *a, **kw)
        except Exception as e:  # noqa: BLE001 - any bug in one card's markup
            rel = str(d.get("rel", "?")) if isinstance(d, dict) else "?"
            print(f"card render failed: {rel}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return (f"<div class='card' data-path='{esc(rel)}'><div class='meta'>This card couldn't be shown: "
                    f"<a href='{esc(href(rel))}'>{esc(rel)}</a></div></div>")
    return wrapped


@_safe
def _card(d: dict, owner: tuple | None = None) -> str:
    if _kind(d) == "findings":
        return _findings_card(d, owner)
    if _kind(d) == "report":
        return _report_card(d, owner)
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
        own = _own_chip(owner)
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
        qhtml, qs = _questions(dec)
        body += qhtml
        rec = _full_rec(dec)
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


# How much of each group Today shows before it folds the rest, so a long review can't bury the page.
FIND_CARDS = 5  # findings cards in the group
FIND_ROWS = 6  # undecided findings on one card
READ_CARDS = 5  # reports in To read


def _own_chip(owner: tuple | None) -> str:
    if not owner:
        return ""
    how = {"posted": "posted by", "claimed": "claimed by", "working": "status card of"}.get(owner[1], "owner")
    tip = f"{how} {esc(owner[0])}{' · ' + esc(owner[2]) if owner[2] else ''}"
    to = sess_href(owner[2])
    return (f"<a class='own' href='{to}' title='{tip}'>{esc(owner[0])}</a>" if to
            else f"<span class='own' title='{tip}'>{esc(owner[0])}</span>")


def _days(ts: float) -> str:
    n = int((time.time() - ts) // 86400)
    return "today" if n < 1 else f"{n}d"


def _finding_row(d: dict, f: dict) -> str:
    """One undecided finding: id, a dot when high, its title (tap to unfold the text), and its buttons.
    static/finding.js turns data-fact into the click's body; data-fsha is the finding's own sha."""
    lines = f["body"].split("\n", 1)
    text = lines[1].strip() if len(lines) > 1 else ""
    sev = "<span class='sev high' title='high severity'></span>" if f["severity"] == "high" else ""
    trk = f" <span class='trk' title='{esc(f['resolution_text'])}'>tracked</span>" if f["resolution"] == "tracked" else ""
    return (
        f"<div class='fr' data-item='{f['id']}' data-fsha='{f['sha']}'>"
        f"<div class='fh'><b class='fid'>{f['id']}</b>{sev}<details class='ft'><summary>{esc(f['title'] or f['id'])}{trk}</summary>"
        f"<div class='bubble'>{linkify(text)}</div></details></div>"
        "<div class='fa'><button class='b sm' data-fact='fix'>Fix</button><button class='b sm' data-fact='later'>Later</button>"
        "<button class='b sm' data-fact='wontfix'>Won&#39;t fix</button><button class='b sm' data-fact='ask'>Ask</button></div></div>"
    )


@_safe
def _findings_card(d: dict, owner: tuple | None) -> str:
    fs = d["findings"]
    raw = (ROOT / d["rel"]).read_bytes()
    und = sorted((f for f in fs if f["undecided"]), key=lambda f: (f["severity"] != "high", f["n"]))
    opened = sum(1 for f in fs if not f["closed"])
    # decided but still open (a fix being made, a backlog item): one line, not a row each
    fixing = sum(1 for f in fs if f["verdict"] == "fix" and not f["closed"])
    later = sum(1 for f in fs if f["verdict"] == "later" and not f["closed"])
    parts = ([f"{fixing} being fixed"] if fixing else []) + ([f"{later} in backlog"] if later else [])
    head = (
        f"<div class='hd'><span class='kind'>FINDINGS</span>{_own_chip(owner)}<span class='t'><a href='{href(d['rel'])}'>{esc(d['name'])}</a></span>"
        f"<span class='age'>{opened} of {len(fs)} open · {ago(d['mtime'])}</span></div>"
    )
    if d.get("dest"):
        head += f"<div class='dest'>→ {dest_html(d['dest'], links=False)}</div>"
    rows = "".join(_finding_row(d, f) for f in und[:FIND_ROWS])
    if len(und) > FIND_ROWS:
        rows += (f"<details class='more'><summary>{len(und) - FIND_ROWS} more to decide</summary>"
                 + "".join(_finding_row(d, f) for f in und[FIND_ROWS:]) + "</details>")
    fold = f"<div class='dest'>{' · '.join(parts)}</div>" if parts else ""
    nt = "<input class='nt' placeholder='Conditions for Fix or Later, or a question then Ask'>"
    return (f"<article class='c findings' tabindex='0' data-path='{esc(d['rel'])}' data-sha='{sha(raw)}'>{head}{rows}{fold}"
            f"<div class='acts'>{nt}</div></article>")


@_safe
def _report_card(d: dict, owner: tuple | None) -> str:
    raw = (ROOT / d["rel"]).read_bytes()
    rep = parse_report(raw.decode("utf-8", errors="replace"))
    dec = rep["questions"]
    nq = len(dec["groups"])
    meta = f"about {rep['minutes']} min" + (f" · {nq} question{'' if nq == 1 else 's'}" if nq else "")
    head = (
        f"<div class='hd'><span class='kind'>REPORT</span>{_own_chip(owner)}<span class='t'><a href='{href(d['rel'])}'>{esc(d['name'])}</a></span>"
        f"<span class='age'>{'revised · ' if d.get('revised') else ''}{ago(d['mtime'])}</span></div><div class='dest'>{esc(meta)}</div>"
    )
    body = f"<div class='tldr'>{linkify(rep['tldr'])}</div>" if rep["tldr"] else ""
    qhtml, qs = _questions(dec)
    rec = _full_rec(dec)
    attrs = f"data-path='{esc(d['rel'])}' data-sha='{sha(raw)}' data-multi='{'1' if dec['multi'] else '0'}' data-qs='{esc(json.dumps(qs))}' data-rec='{esc(rec)}'"
    done = ((f"<button class='b pri' data-act='rec'>★ Recommended ({esc(rec)})</button>" if rec else "")
            + "<button class='b sendsel' data-act='sendsel' disabled>Pick an option</button>") if nq else "<button class='b pri' data-act='read'>Done</button>"
    acts = (f"<a class='b' href='{href(d['rel'])}'>Open</a>" + done
            + "<button class='b' data-act='asked'>Ask</button><button class='b' data-act='dismissed'>Not now</button>")
    nt = "<input class='nt' placeholder='Note, or a question then Ask (n)'>"
    return f"<article class='c report' tabindex='0' {attrs}>{head}{body}{qhtml}<div class='acts'>{nt}{acts}</div></article>"


def _findings_group(cards: list, who: dict, total_open: int, high: int, oldest: float) -> str:
    """Findings (7 open · 1 high · oldest 3d): the cards with something undecided, high first, then oldest.
    Only FIND_CARDS show; the rest fold into one line."""
    if not cards:
        return ""
    cards = sorted(cards, key=lambda d: (not any(f["undecided"] and f["severity"] == "high" for f in d["findings"]), d["mtime"]))
    head = f"<h2>Findings ({total_open} open" + (f" · {high} high" if high else "") + f" · oldest {_days(oldest)})</h2>"
    out = "".join(_findings_card(d, who.get(d["rel"])) for d in cards[:FIND_CARDS])
    if len(cards) > FIND_CARDS:
        out += (f"<details class='more'><summary>{len(cards) - FIND_CARDS} more findings cards</summary>"
                + "".join(_findings_card(d, who.get(d["rel"])) for d in cards[FIND_CARDS:]) + "</details>")
    return head + out


def _read_group(reps: list, who: dict) -> str:
    """To read (n): reports not yet read, newest first; READ_CARDS show, the rest fold."""
    if not reps:
        return ""
    out = "".join(_report_card(d, who.get(d["rel"])) for d in reps[:READ_CARDS])
    if len(reps) > READ_CARDS:
        out += (f"<details class='more'><summary>{len(reps) - READ_CARDS} more reports</summary>"
                + "".join(_report_card(d, who.get(d["rel"])) for d in reps[READ_CARDS:]) + "</details>")
    return f"<h2>To read ({len(reps)})</h2>" + out


WAIT_LABEL = {"asked": "You asked", "dismissed": "Not now"}


@_safe
def _waiting_card(d: dict, st: dict, owner: tuple | None) -> str:
    """One card set aside until its agent answers (an Ask, or a Not now with a reason): its title, what was said and
    when, and Reopen. The agent's rewrite brings it back by itself; Reopen does it by hand. "" when the card is gone
    (the agent removed it after the listing was read): nothing to show or count."""
    try:
        raw = (ROOT / d["rel"]).read_bytes()
    except FileNotFoundError:
        return ""
    when = _ts(st.get("ts"))
    head = (f"<div class='hd'><span class='kind'>WAITING</span>{_own_chip(owner)}<span class='t'><a href='{href(d['rel'])}'>{esc(d['name'])}</a></span>"
            f"<span class='age'>{'asked ' + ago(when) if when else ''}</span></div>")
    said = str(st.get("note") or "")
    body = f"<div class='dest'>{esc(WAIT_LABEL.get(st.get('action'), 'You asked'))}: {esc(said[:300])}{'…' if len(said) > 300 else ''}</div>"
    return (f"<article class='c waiting' tabindex='0' data-path='{esc(d['rel'])}' data-sha='{sha(raw)}'>{head}{body}"
            "<div class='acts'><button class='b' data-act='reopened' title='Bring it back to Needs you without an answer'>Reopen</button></div></article>")


def _ts(iso) -> float:
    try:
        return datetime.fromisoformat(str(iso or "")).timestamp()
    except ValueError:
        return 0.0


def _waiting_group(cards: list, state: dict, who: dict) -> str:
    """Waiting for an answer (n · oldest 2d): cards set aside until their agent answers, oldest first, folded.
    Not counted in "need you": the next move is the agent's. Shown so nothing waits forever unseen."""
    cards = sorted(cards, key=lambda d: _ts((state.get(d["rel"]) or {}).get("ts")) or d["mtime"])
    shown = [(d, h) for d in cards for h in [_waiting_card(d, state.get(d["rel"]) or {}, who.get(d["rel"]))] if h]  # counted as shown
    if not shown:
        return ""
    oldest = _ts((state.get(shown[0][0]["rel"]) or {}).get("ts")) or shown[0][0]["mtime"]
    return (f"<details class='res' data-key='waiting'><summary><h2 style='display:inline'>Waiting for an answer ({len(shown)} · oldest {_days(oldest)})</h2></summary>"
            "<p class='meta'>You asked, or said Not now with a reason. Each comes back here when its agent rewrites the card; Reopen brings one back now.</p>"
            + "".join(h for _, h in shown) + "</details>")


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
    scope = view_scope()  # over plain HTTP with a sealed space: none of its clicks
    out = []
    for n in range(len(lines), max(0, len(lines) - 12), -1):
        try:
            e = json.loads(lines[n - 1])
        except Exception:
            continue
        if scope is not None and click_space(e) not in scope.spaces:
            continue
        if e.get("action") in ("archived", "unarchived"):  # not a click an agent waits for
            continue
        owner = e.get("owner") or ""
        # Picked up: watch.sh's shared cursor passed it, or its owner did (anyone, when nobody owns it).
        # Cursors are kept by id; a click logged before ids names its owner only.
        ok = n <= cursor or n <= (seen.get(e.get("owner_id") or owner, 0) if owner else anyone)
        what = e["action"] + (f" {e['note'].split(' | ')[0]}" if e["action"] == "chose" and e.get("note") else "")
        if e.get("item"):  # a click on one finding: "F3: fix", "F3: asked"
            what = f"{e['item']}: " + (e.get("note", "").split("|")[0].strip() if e["action"] == "verdict" else e["action"])
        name = re.sub(r"^\[(go|done|decision)\]\s*", "", Path(e["path"]).stem, flags=re.I)
        out.append(
            f"<div title='{esc(e.get('note', ''))}'><span class='{'ok' if ok else 'q'}'>{'✓' if ok else '…'}</span>"
            f"<span>{esc(e['ts'][11:16])}</span><b>{esc(what)}</b><span class='w'>{esc(name)}{' → ' + esc(owner) if owner else ''}</span></div>"
        )
    return "".join(out)


STUCK_AFTER = 15 * 60  # blocked, or holding an unread message, for this long: Today says so
BLOCKER_STALE = 24 * 3600  # a blocker whose session hasn't reported a status for this long leaves Today
ANSWERED = frozenset(("decided", "accepted", "rejected", "dismissed", "closed", "read"))


def _answers(st: dict) -> bool:
    """Whether a card's state is an answer to a blocker: one of ANSWERED, or a waiting state that follows a Not now
    (store.answers_aside): the move is the agent's. A question on a card with no answer doesn't answer, as before."""
    return st.get("status") in ANSWERED or answers_aside(st)


def _card_rel(card: str) -> str:
    """A status's card as a path under the drafts folder ("" if it names something else)."""
    c = str(card or "").strip()
    if c.startswith("/"):
        try:
            c = Path(os.path.realpath(c)).relative_to(os.path.realpath(ROOT)).as_posix()
        except ValueError:
            return ""
    return "" if ".." in c.split("/") else c


def _answered_since(card: str, since: float, state: dict) -> bool:
    """Whether the user answered the status's card after the blocker was reported: a click that counts
    (not a question or a refresh) on the text that is there now, or on a card the agent has since removed."""
    rel = _card_rel(card)
    st = state.get(rel) if rel else None
    if not isinstance(st, dict) or not _answers(st):
        return False
    try:
        when = datetime.fromisoformat(str(st.get("ts") or "")).timestamp()
    except ValueError:
        return False
    if when < since:
        return False
    f = ROOT / rel
    if not f.is_file():
        return True  # handled and removed after the click
    try:
        return holds(st, f.read_bytes(), rel)  # edited since (beyond record lines): pending again
    except OSError:
        return False


def blocker_live(s: dict, now: float, state: dict) -> bool:
    """A blocker that still needs the user: set, reported over 15 minutes ago, its session has reported a
    status within a day, and the card the status names hasn't been answered since. The status itself is
    left alone: the session page still shows the blocker, and a new one counts again."""
    if not s.get("blocker"):
        return False
    since = s.get("blocker_since") or s.get("ts") or now
    if now - since <= STUCK_AFTER or now - (s.get("ts") or since) > BLOCKER_STALE:
        return False
    return not (s.get("card") and _answered_since(s["card"], since, state))


def stuck(sessions: list, now: float) -> list:
    """(name, kind, text, since) for each session blocked for over 15 minutes ("BLOCKED"; see
    blocker_live for when a blocker no longer counts), or with a message addressed to it that it
    hasn't read for that long ("UNREAD"). `sessions` are (id, name, status) triples; a session with
    no name is shown by its id."""
    out = []
    msgs = feature("messages")
    state = load_state() if any(s.get("blocker") and s.get("card") for _, _, s in sessions) else {}
    for id_, name, s in sessions:
        n = name or id_
        since = s.get("blocker_since") or s.get("ts") or now
        if blocker_live(s, now, state):
            out.append((n, "BLOCKED", s["blocker"], since))
        m = msg_state(ids.get(ROOT, id_) or id_) if msgs else {"waiting_since": 0}
        if m["waiting_since"] and now - m["waiting_since"] > STUCK_AFTER:
            k = m["unread"]
            out.append((n, "UNREAD", f"{k} message{'' if k == 1 else 's'} waiting, not picked up", m["waiting_since"]))
    return out


def urgency_context() -> tuple:
    """(owners, blocked) for search's urgency order outside Today: card_owners() and the names of the
    sessions in "Blocked or unanswered over 15 min"."""
    bd = board_data(view_scope())
    who = card_owners(bd["claims"], stats_of(bd)) if feature("claims") else {}
    live = []
    for id_, sx in bd["sessions"].items():
        st = session_state(sx["beat"], sx["stat"], bd["now"])
        if st != "ended" and not is_quiet(st, sx["beat"], sx["stat"], bd["now"]):
            live.append((id_, sx["name"], sx["stat"]))
    return who, {n for n, *_ in stuck(live, bd["now"])}


def today_page(qs: dict | None = None) -> bytes:
    items = drafts()
    sp = search.params(qs or {})
    pending = [d for d in items if d["status"] in ("pending",)]
    # Findings and reports have their own groups: they skip the "Older, still pending" fold, because a review
    # waits for you however old it is. A findings card counts once in "need you" (not once per finding), and
    # a report only if it asks something.
    fcards = [d for d in pending if _kind(d) == "findings"]
    reps = [d for d in pending if _kind(d) == "report"]
    pend = [d for d in pending if _kind(d) not in ("findings", "report")]
    open_cards = [d for d in items if d.get("findings") and any(not f["closed"] for f in d["findings"])]
    open_n = sum(1 for d in open_cards for f in d["findings"] if not f["closed"])
    open_high = sum(1 for d in open_cards for f in d["findings"] if not f["closed"] and f["severity"] == "high")
    rank = {"go": 0, "decision": 1, "draft": 2, "rec": 3, "resolved": 4}
    pend.sort(key=lambda d: (rank[_kind(d)], -d["mtime"]))
    bd = board_data(view_scope())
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
    asks = take_over_requests(view_scope())
    if asks:
        lane += f"<h2>Cards a session asks to take over ({len(asks)})</h2>" + "".join(
            f"<div class='card'><a href='{href(rel)}'>{esc(rel)}</a> · {esc(r['name'])} ({esc(r['id'])}), from {esc(r['old'])}</div>"
            for rel, r in asks)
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
    for k, label in ([] if sp["on"] else groups):  # a search shows its results instead
        if k == "rec":
            lane += _read_group(reps, who)
        mine = [d for d in pend if _kind(d) == k and d["mtime"] >= midnight]
        if mine:
            lane += f"<h2>{label} ({len(mine)})</h2>" + "".join(_card(d, who.get(d["rel"])) for d in mine)
        if k == "draft":
            lane += _findings_group(fcards, who, open_n, open_high, min((d["mtime"] for d in open_cards), default=time.time()))
    if older and not sp["on"]:
        lane += (f"<details class='res' data-key='older'><summary><h2 style='display:inline'>Older, still pending ({len(older)})</h2></summary>"
                 "<p class='meta'>Posted before today. Check a prod go still applies before you authorize it.</p>"
                 + "".join(_card(d, who.get(d["rel"])) for d in older) + "</details>")
    done = [d for d in pend if _kind(d) == "resolved"]
    if done and not sp["on"]:
        lane += f"<details class='res' data-key='resolved'><summary><h2 style='display:inline'>Already resolved, clear when you like ({len(done)})</h2></summary>" + "".join(_card(d, who.get(d["rel"])) for d in done) + "</details>"
    pend = [d for d in pend if _kind(d) != "resolved" and d["mtime"] >= midnight]
    need = len(pend) + len(fcards) + sum(1 for d in reps if d["report"]["questions"])
    if not pend and not waiting and not stk and not fcards and not reps:
        lane += ("<div class='empty2'>Nothing new today.</div>" if older else
                 "<div class='empty2'>Nothing needs you. Sessions will put cards here when they do.</div>")
    asked = [d for d in items if d["status"] == "waiting"]
    if asked and not sp["on"]:
        lane += _waiting_group(asked, load_state(), who)
    lane += "<div class='hint khint'><kbd>j</kbd>/<kbd>k</kbd> move · <kbd>1</kbd>-<kbd>9</kbd> pick · <kbd>s</kbd> send picks · <kbd>g</kbd> recommended · <kbd>a</kbd> accept · <kbd>r</kbd> reject · <kbd>u</kbd> update · <kbd>x</kbd> not now · <kbd>n</kbd> note · <kbd>o</kbd> open</div>"
    if sp["on"]:
        shown, total, terms = search.find(items, sp, _kind, who, {n for n, *_ in stk}, now)
        lane = search.results(shown, total, terms, sp, "/", _card, who)
    def kpi(n: int, label: str, hot: bool = False) -> str:
        return f"<span class='kpi{' hot' if hot else ''}{' zero' if not n else ''}'><b>{n}</b> <span>{label}</span></span>"
    kpis = ("<div class='kpis'>" + kpi(need, "need you", bool(need))
            + (f"<a class='kpi' href='/findings'><b>{open_n}</b> <span>findings open</span></a>" if open_n else "")
            + (kpi(len(older), "older") if older else "")
            + kpi(working, "working") + kpi(idle, "idle") + kpi(len(waiting), "waiting in a tab") + "</div>")
    f = load_settings()["features"]
    side = ""
    if f["feed"]:
        side += f"<h2>Your recent clicks</h2><div class='box feed'>{_feed()}</div><div class='hint'>✓ picked up by the agent · … not yet</div>"
    side = f"<div id='rail' class='lane rail'>{side}"
    counts = {s_: sum(1 for d in items if d["status"] == s_) for s_ in STATUS_ORDER}
    body = (
        f"<div class='tw'>{signed_out_banner()}<div class='top'><h1>Inbox</h1>{kpis}</div>"
        f"{search.box('/', sp, search.status_row('/', sp, counts, len(items)), ranges=sp['show'] != 'needs')}"
        f"<div id='lane' class='lane'>{lane}</div>"
        + side + "</div></div>"
    )
    return (
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'>" + icon_links() +
        f"<title>{esc(site_title(f'Inbox ({need})'))}</title>{_css('app.css', 'today.css')}</head>"
        f"<body>{dev_strip()}{sidebar('inbox', items)}{body}<div id='toast2'></div>{_js('finding.js')}{_js('today.js')}{_js('search.js')}{_js('standalone.js')}</body></html>"
    ).encode()


def summary(scope=None) -> dict:
    """What the macOS menu bar app shows, in one call (GET /api/summary): the hub's version and whether a newer one
    waits, what needs you, counted as the Inbox counts it, the sessions, and whether any agent listens. Counts only,
    never a card's text or title. With a scope (a key's, on a hub with spaces) the sessions and listeners counted are
    those it sees."""
    from hub import config
    from hub.pages.base import HUB_VERSION
    from hub.pages.settings import _ver_label
    from hub.pairing import listening
    from hub.update import status_view, update_channel, update_status
    items = drafts()
    pending = [d for d in items if d["status"] == "pending"]
    fcards = [d for d in pending if _kind(d) == "findings"]
    reps = [d for d in pending if _kind(d) == "report"]
    pend = [d for d in pending if _kind(d) not in ("findings", "report", "resolved")]
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    today = [d for d in pend if d["mtime"] >= midnight]
    asks = sum(1 for d in reps if d["report"]["questions"])
    bd = board_data(scope)
    now = bd["now"]
    live = []
    for id_, sx in bd["sessions"].items():
        st = session_state(sx["beat"], sx["stat"], now)
        if st != "ended" and not is_quiet(st, sx["beat"], sx["stat"], now):
            live.append((id_, sx["name"], sx["stat"], st))
    blocked = stuck([(i, n, s) for i, n, s, _ in live], now)
    update = None
    us = status_view(update_status())
    if us:
        run, lat = us["running"], us["latest"]
        newer = bool(lat.get("sha")) and lat.get("sha") != run.get("sha") \
            and not (update_channel(us) == "releases" and lat.get("fast_forward") is False)
        update = {"channel": update_channel(us), "available": newer, "to": _ver_label(lat) if newer else ""}
    return {
        "hub": {"version": HUB_VERSION, "dev": bool(config.DEV), "update": update},
        "inbox": {"need_you": len(today) + len(fcards) + asks, "go": sum(1 for d in today if _kind(d) == "go"),
                  "decisions": sum(1 for d in today if _kind(d) == "decision"),
                  "drafts": sum(1 for d in today if _kind(d) == "draft"),
                  "records": sum(1 for d in today if _kind(d) == "rec"),
                  "findings": len(fcards), "reports": asks, "older": len(pend) - len(today)},
        "sessions": {"live": len(live), "working": sum(1 for x in live if x[3] == "working"),
                     "idle": sum(1 for x in live if x[3] == "idle"), "waiting": sum(1 for x in live if x[3] == "waiting"),
                     "blocked": len(blocked)},
        "listening": listening(scope=scope),
    }
