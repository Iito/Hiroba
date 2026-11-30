"""The card page's body for a findings card: one block per finding, with its state and its own buttons.
Layer: drafts -> pages.cards -> handler."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import re
from datetime import datetime

from hub.drafts import FINDING_HEAD, mask_fences, norm_eol, strip_resolution
from hub.pages.base import ago, esc, href

FINDING_BUTTONS = (("fix", "Fix"), ("later", "Later"), ("wontfix", "Won&#39;t fix"), ("ask", "Ask"))
VERDICT_LABEL = {"fix": "fix", "later": "later", "wontfix": "won't fix"}
BACKLOG_LINK = re.compile(r"\b(backlog/[^)\n]+?\.md)")


def _when(ts: str) -> str:
    try:
        return ago(datetime.fromisoformat(ts).timestamp())
    except ValueError:
        return ""


def _link_backlog(text: str) -> str:
    """Escaped text, with a backlog/x.md path linked to its card."""
    out, last = [], 0
    for m in BACKLOG_LINK.finditer(text):
        out += [esc(text[last:m.start()]), f"<a href='{esc(href(m.group(1)))}'>{esc(m.group(1))}</a>"]
        last = m.end()
    return "".join(out + [esc(text[last:])])


def finding_block(f: dict, rel: str, state: dict, writers: dict, md) -> str:
    """One finding: id, title, severity, its state, the agent's resolution line, your verdict, buttons.
    `writers` is store.finding_writers(rel): who wrote each resolution line, "per the agent" when nobody recorded it."""
    res, verdict = f["resolution"], f["verdict"]
    if res in ("fixed", "withdrawn"):
        label, cls = res, res
    elif verdict:
        label, cls = VERDICT_LABEL[verdict], verdict
    else:
        label, cls = "open", "open"
    lines = f["body"].split("\n", 1)
    rest = strip_resolution(lines[1] if len(lines) > 1 else "").strip()
    info = ""
    if res:
        by = writers.get((f["id"], res, f["resolution_text"]))
        who = f"per {esc(by)}" if by else "per the agent"
        shown = _link_backlog(f["resolution_text"])
        info += f"<div class='fres'>{res.title()} {who}: {shown}</div>" if res != "tracked" else f"<div class='fres'>Tracked: {shown}</div>"
    if verdict:
        s = state.get(f"{rel}#{f['id']}") or {}
        cond = s.get("note", "").split("|", 1)[1].strip() if "|" in s.get("note", "") else ""
        info += f"<div class='fres'>You chose <b>{esc(VERDICT_LABEL[verdict])}</b> · {_when(s.get('ts', ''))}" + (f" · {esc(cond)}" if cond else "") + "</div>"
    sev = "<span class='sevtag'>high</span>" if f["severity"] == "high" else ""
    btns = ""
    if verdict:
        btns = "<button class='sm' data-fact='ask'>Ask</button><button class='sm' data-fact='undo'>Undo</button>"
    elif res in ("fixed", "withdrawn"):
        btns = "<button class='sm' data-fact='ask'>Ask</button>"
    else:
        btns = "".join(f"<button class='sm' data-fact='{k}'>{t}</button>" for k, t in FINDING_BUTTONS)
    return (
        f"<div class='card fnd{' closed' if f['closed'] else ''}' id='{f['id']}' data-item='{f['id']}' data-fsha='{f['sha']}'>"
        f"<h3><span class='fid'>{f['id']}</span> {esc(f['title'])}<span class='sp'></span>{sev}<span class='fst {cls}'>{esc(label)}</span></h3>"
        f"{md(rest) if rest else ''}{info}<div class='fbtn'>{btns}</div></div>"
    )


def findings_view(rel: str, text: str, fs: list, state: dict, writers: dict, md) -> str:
    """The lead and the closing sections of the file as notes, then each finding with its buttons."""
    text = norm_eol(text)
    first = FINDING_HEAD.search(mask_fences(text))
    lead = re.sub(r"^Destination:.*$", "", text[: first.start()], flags=re.M | re.I).strip() if first else ""
    tail = text[first.start():] if first else ""
    for f in fs:
        tail = tail.replace(f["body"], "", 1)
    tail = tail.strip()
    note = ("<div class='card'><h3>Your note</h3><textarea id='fnote' rows='2' placeholder='Conditions for Fix or Later (sent with it), "
                "or your question for Ask'></textarea></div>")
    return ((f"<div class='card'>{md(lead)}</div>" if lead else "") + note
            + "".join(finding_block(f, rel, state, writers, md) for f in fs)
            + (f"<div class='card'>{md(tail)}</div>" if tail else ""))
