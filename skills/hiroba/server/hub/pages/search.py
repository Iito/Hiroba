"""Card search and the status/filter rows of the Inbox page: the query's parameters, the filters, the one urgency
order, the results and the chips. The index itself is hub/search.py."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import re
import time
import urllib.parse

from hub.config import ROOT
from hub.drafts import STATUS_ORDER
from hub.pages.base import ago, chip, esc, href
from hub.search import INDEX, QUERY_MAX, fold, parse_query

RESULT_MAX = 100
RANGES = {"24h": 86400, "7d": 7 * 86400}
SORTS = ("recent", "urgency")
TYPES = ("drafts", "decisions", "findings", "reports")
TIERS = ("Prod go", "High finding", "Blocked", "Decision", "")  # urgency() -> index; "" has no tag


def params(qs: dict) -> dict:
    """The search parameters of a parsed query string (urllib.parse.parse_qs). `on` is true when the page
    should show results instead of its usual lists: a query, or any filter chosen."""
    def one(k, ok, default):
        v = (qs.get(k) or [default])[0]
        return v if v in ok else default
    q = re.sub(r"\s+", " ", (qs.get("q") or [""])[0])[:QUERY_MAX].strip()
    p = {"q": q, "sort": one("sort", SORTS, "recent"), "range": one("range", (*RANGES, "all"), "all"),
         "type": one("type", ("all", *TYPES), "all"), "show": one("show", ("needs", "all", *STATUS_ORDER), "")}
    # The status: "needs" is the default view, and the old "pending" tab is that same view. A text search with
    # no status chosen looks through every card, as Today's search always did.
    p["show"] = "needs" if p["show"] == "pending" else p["show"] or ("all" if q else "needs")
    p["on"] = bool(q) or any(k in qs and one(k, (*SORTS, *RANGES, "all", *TYPES), "") for k in ("sort", "range", "type"))
    return p


def card_type(d: dict) -> str:
    if d["platform"] == "decisions":
        return "decisions"
    return {"findings": "findings", "reports": "reports"}.get(d.get("ctype"), "drafts")


def urgency(d: dict, kind: str, owner_blocked: bool = False) -> int:
    """How soon a card needs you, 0 first. Only a card still pending counts; everything else is 4.
    0 a prod go, 1 a findings card with an open high-severity finding, 2 a card whose owner session is
    blocked or has an unanswered message for over 15 minutes, 3 a pending decision, 4 the rest."""
    if d["status"] != "pending":
        return 4
    if kind == "go":
        return 0
    if kind == "findings" and any(not f["closed"] and f["severity"] == "high" for f in d.get("findings", [])):
        return 1
    if owner_blocked:
        return 2
    return 3 if kind == "decision" else 4


def find(items: list, p: dict, kind_of, who: dict | None = None, blocked: set | None = None, now: float | None = None) -> tuple:
    """(shown, total, terms): the cards for the query and filters, ordered, capped at RESULT_MAX.
    `shown` holds (card, urgency tier) pairs. `kind_of(card)` is Today's kind; `who` maps card to owner."""
    now = time.time() if now is None else now
    needs, terms = parse_query(p["q"])
    hit = None
    if p["q"]:
        INDEX.sync(items)
        hit = INDEX.match(needs)
    cutoff = now - RANGES[p["range"]] if p["range"] in RANGES else None
    out = []
    for d in items:
        if hit is not None and d["rel"] not in hit:
            continue
        if cutoff is not None and d["mtime"] < cutoff:
            continue
        if p["show"] != "all" and d["status"] != ("pending" if p["show"] == "needs" else p["show"]):
            continue
        if p["type"] != "all" and card_type(d) != p["type"]:
            continue
        out.append(d)
    if p["sort"] == "urgency":
        who, blocked = who or {}, blocked or set()
        def tier(d):
            o = who.get(d["rel"])
            return urgency(d, kind_of(d), bool(o) and (o[0] in blocked or o[2] in blocked))
        ranked = sorted(((tier(d), d) for d in out), key=lambda t: (t[0], -t[1]["mtime"]))
        shown = [(d, t) for t, d in ranked]
    else:
        shown = [(d, 4) for d in sorted(out, key=lambda d: -d["mtime"])]
    return shown[:RESULT_MAX], len(shown), terms


def _spans(folded: str, terms: list) -> list:
    if not terms:
        return []
    pat = re.compile("|".join(re.escape(t) for t in sorted(set(terms), key=len, reverse=True)))
    return [m.span() for m in pat.finditer(folded)]


def mark(text: str, terms: list) -> str:
    """`text` escaped, the words of the query wrapped in <mark>. Matching is on the folded text, which has
    the same length, so a match shows with its original spelling."""
    out, last = [], 0
    for a, b in _spans(fold(text), terms):
        out += [esc(text[last:a]), f"<mark>{esc(text[a:b])}</mark>"]
        last = b
    return "".join(out + [esc(text[last:])])


def snippet(text: str, terms: list, width: int = 150) -> str:
    """A short escaped excerpt around the first match, "" when the words are only in the title."""
    flat = re.sub(r"\s+", " ", text)
    spans = _spans(fold(flat), terms)
    if not spans:
        return ""
    start = max(0, min(a for a, _ in spans) - 50)
    end = min(len(flat), start + width)
    return ("…" if start else "") + mark(flat[start:end], terms) + ("…" if end < len(flat) else "")


def read_card(d: dict) -> str:
    try:
        return INDEX.read(ROOT / d["rel"])
    except OSError:
        return ""


def result_row(d: dict, tier: int, terms: list, snip: str) -> str:
    tag = f"<span class='tier t{tier}'>{TIERS[tier]}</span>" if tier < 4 and TIERS[tier] else ""
    return (
        f"<a class='row sr' href='{href(d['rel'])}'><div class='top'>{chip(d['platform'])}<span class='ttl'>{mark(d['name'], terms)}</span>{tag}"
        f"<span class='status {d['status']}'>{d['status']}</span><span class='meta' style='margin:0'>{ago(d['mtime'])}</span></div>"
        f"<div class='pv'>{snip or esc(d['preview'])}</div></a>"
    )


def results(shown: list, total: int, terms: list, p: dict, base: str, render_card=None, who: dict | None = None) -> str:
    """The results block. A pending card on Today comes as its own card (render_card), so its buttons work;
    every other result is a row that opens the card. Card text is read here, only for the cards shown."""
    what = f"for “{esc(p['q'])}”" if p["q"] else "newest first" if p["sort"] == "recent" else "most urgent first"
    cap = f", first {RESULT_MAX}" if total > len(shown) else ""
    head = (f"<h2>{total} card{'' if total == 1 else 's'} {what}{cap} <a class='clr' href='{esc(base)}'>Clear</a></h2>")
    if not shown:
        return head + "<div class='empty'>No card matches.</div>"
    out = []
    for d, tier in shown:
        snip = snippet(read_card(d), terms) if terms else ""
        if render_card and d["status"] == "pending":
            tag = f"<span class='tier t{tier}'>{TIERS[tier]}</span> " if tier < 4 and TIERS[tier] else ""
            out.append(f"<div class='sr'><div class='snip'>{tag}{snip}</div>{render_card(d, (who or {}).get(d['rel']))}</div>" if (snip or tag)
                       else render_card(d, (who or {}).get(d["rel"])))
        else:
            out.append(result_row(d, tier, terms, snip))
    return head + "<div class='inbox'>" + "".join(out) + "</div>"


def url(base: str, p: dict, **over) -> str:
    """base?... with p's parameters that differ from the defaults, `over` replacing some."""
    q = {**p, **over}
    keep = {"q": "", "sort": "recent", "range": "all", "type": "all", "show": "all" if q["q"] else "needs"}
    pairs = [(k, q[k]) for k in keep if q[k] and q[k] != keep[k]]
    return base + ("?" + urllib.parse.urlencode(pairs) if pairs else "")


def status_row(base: str, p: dict, counts: dict, total: int) -> str:
    """The status filter: "Needs you" (the pending cards, the default), "All", then each other status that
    has cards (and the one chosen), each with its count. Wrapping chips; the query and filters are kept."""
    def a(v, label):
        return f"<a class='{'on' if p['show'] == v else ''}' href='{esc(url(base, p, show=v))}'>{esc(label)}</a>"
    out = [a("needs", f"Needs you {counts.get('pending', 0)}"), a("all", f"All {total}")]
    out += [a(s, f"{s.title()} {counts[s]}") for s in STATUS_ORDER if s != "pending" and (counts.get(s) or p["show"] == s)]
    return "<div class='tabs'>" + "".join(out) + "</div>"


def box(base: str, p: dict, status: str = "", ranges: bool = True) -> str:
    """The search box, the status row (`status_row`, passed in) and the chip row. A plain GET form, so it works without JS. The time ranges are left
    out on the "Needs you" lane: it is about what waits now."""
    hidden = "".join(f"<input type='hidden' name='{k}' value='{esc(p[k])}'>" for k, d in
                     (("sort", "recent"), ("range", "all"), ("type", "all")) if p[k] != d)
    if p["show"] not in ("needs", "all") or (p["show"] == "needs" and p["q"]):  # a typed query alone searches All
        hidden += f"<input type='hidden' name='show' value='{esc(p['show'])}'>"
    def group(key, opts):
        return "".join(f"<a class='fc{' on' if p[key] == v else ''}' href='{esc(url(base, p, **{key: v}))}'>{esc(t)}</a>" for v, t in opts)
    chips = group("sort", (("recent", "Recent"), ("urgency", "Urgent")))
    if ranges:
        chips += "<i></i>" + group("range", (("24h", "24 h"), ("7d", "7 days"), ("all", "Any time")))
    chips += "<i></i>" + group("type", [("all", "All types")] + [(t, t.title()) for t in TYPES])
    return (f"<form class='sf' method='get' action='{esc(base)}' role='search'>"
            f"<input id='q' type='search' name='q' value='{esc(p['q'])}' placeholder='Search cards ( / )' maxlength='{QUERY_MAX}' "
            "enterkeyhint='search' autocomplete='off' autocapitalize='off' autocorrect='off' aria-label='Search cards'>"
            f"{hidden}<button type='submit'>Search</button></form>{status}<div class='fchips'>{chips}</div>")
