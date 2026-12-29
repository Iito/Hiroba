"""The reference store pages: search list and one entry."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import json
import urllib.parse

from hub import config
from hub.refs import _ref, ref_on, ref_parse
from hub.pages.base import _asset, _css, _js, esc, href, linkify, page


REF_CSS = _asset("ref.css")


REF_JS = _asset("ref.js")


def _ref_source(src: dict) -> str:
    if not src:
        return ""
    if src.get("by") == "user":
        how = "card" if src.get("via") == "card" else "you"
        extra = f", proposed by {esc(src['proposed_by'])}" if src.get("proposed_by") else ""
        card = f" · <a href='{href(src['card'])}'>card</a>" if src.get("card") else ""
        return f"<span class='tag user'>from {how}{extra}</span>{card}"
    if src.get("by") == "hiroba" and src.get("default"):
        return "<span class='tag user'>Hiroba default</span>"
    return f"<span class='tag'>by {esc(str(src.get('by', '?')))}</span>"


READ_ONLY_NOTE = ("<div class='meta' id='rf-ro'>This hub's reference is read-only: it is a view of the real inbox's reference, "
                  "so nothing can be saved, restored or removed here. Make changes in the real inbox.</div>")


def _ref_unavailable() -> bytes:
    msg = ("The reference store is off (<code>database_url</code> is <code>off</code> in the server's config)." if not ref_on()
           else "The reference store can't be reached right now" + (f": <code>{esc(_ref['err'])}</code>" if _ref["err"] else "") + ".")
    return page("Reference", f"<h1>Reference</h1><div class='empty'>{msg}</div>", active="ref")


def _space_chip(sp: str, also=()) -> str:
    """The space an entry is in, on a hub with spaces (and the spaces holding the same id further down)."""
    return (f"<span class='tag space'>{esc(sp)}</span>"
            + "".join(f"<span class='tag' title='The same id is also in {esc(a)}'>also in {esc(a)}</span>" for a in also))


def _at(h: dict) -> str:
    """?space=<space> for a link to one space's entry (a hit or an entry from a hub with spaces), else nothing."""
    return f"?space={esc(h['space'])}" if h.get("space") else ""


def ref_rows(hits: list, q: str = "") -> str:
    return "".join(
        f"<div class='hit'><div><a href='/ref/{esc(h['ref'])}{_at(h)}'><b>{esc(h['title'])}</b></a>"
        + (_space_chip(h["space"], h.get("also_in") or ()) if h.get("space") else "")
        + ("<span class='tag'>retired</span>" if h["state"] != "active" else "")
        + ("<span class='tag warn'>unverified</span>" if h.get("unverified") else "")
        + _ref_source(h.get("source") or {})
        + f"</div><div class='r'>{esc(h['ref'])} · v{h['version']}</div>"
        + (f"<div class='s'>{esc(h['snippet'])}</div>" if h["snippet"] else "") + "</div>"
        for h in hits
    ) or "<div class='empty'>" + ("Nothing matches." if q else "Nothing here yet. Agents add facts with <code>board.py ref set</code>.") + "</div>"


def ref_page(st, q: str = "", kind: str = "", retired: bool = False, space: str = "", down=(), hidden=()) -> bytes:
    """The Reference page, from the view the handler gives (refs.view_all for the reviewer). On a hub with spaces each
    entry has its space's chip, and ?space= keeps the page to one space."""
    import ref as refmod
    if st is None:
        return _ref_unavailable()
    labelled = st.labelled
    space = space if labelled and space in st.spaces else ""
    pick = {"space": space} if space else {}
    try:
        ix = st.index(**pick)
        hits = st.search(q, kind if kind in refmod.KINDS else None, 60, include_retired=retired, decision_cap=None, **pick)
    except Exception as e:
        print(f"reference store error: {e}", flush=True)
        return _ref_unavailable()
    counts = ix["counts"]
    # A tab is a link to /ref?kind=<kind> (a kind is no secret); the words typed in the box are never put in a URL:
    # the script runs the search by POST (refSearch) and keeps them out of the address bar and the hub's log.
    sq = f"space={esc(space)}" if space else ""
    qs = lambda k: "/ref" + (f"?kind={k}" + (f"&{sq}" if sq else "") if k else (f"?{sq}" if sq else ""))
    tabs = f"<a class='{'on' if not kind else ''}' href='{qs('')}' data-kind='' onclick='return refTab(this)'>all {sum(counts.values())}</a>" + "".join(
        f"<a class='{'on' if kind == k else ''}' href='{qs(k)}' data-kind='{k}' onclick='return refTab(this)'>{k} {counts.get(k, 0)}</a>"
        for k in refmod.KINDS)
    rows = ref_rows(hits, q)
    opts = "".join(f"<option>{k}</option>" for k in refmod.KINDS)
    ro = config.read_only()
    spaces_box = ""
    if labelled:  # which space the page shows, and the reviewer's choice of space for a new entry (unlabelled ones: card_space)
        allsp = lambda: "/ref" + (f"?kind={kind}" if kind in refmod.KINDS else "")
        one = lambda sp: "/ref?" + (f"kind={kind}&" if kind in refmod.KINDS else "") + f"space={esc(sp)}"
        spaces_box = ("<div class='tabs spaces'>" + f"<a class='{'on' if not space else ''}' href='{allsp()}'>every space</a>"
                      + "".join(f"<a class='{'on' if space == sp else ''}' href='{one(sp)}'>{esc(sp)}</a>" for sp in st.spaces) + "</div>"
                      + (f"<div class='meta'>Not open right now: {esc(', '.join(down))}.</div>" if down else "")
                      + (f"<div class='meta'>Sealed, shown only over HTTPS: {esc(', '.join(hidden))}.</div>" if hidden else "")
                      + f"<input type='hidden' id='rf-space' value='{esc(space)}'>")
        dflt = space or config.SPACES_CONF["card_space"]
        space_opt = ("<select name='space' aria-label='Space'>" + "".join(
            f"<option{' selected' if sp == dflt else ''}>{esc(sp)}</option>" for sp in st.spaces) + "</select>")
    new = "" if ro else (
        "<details><summary>New entry</summary><form id='rf-new' class='rf' onsubmit='refSave(\"rf-new\");return false'>"
        + (space_opt if labelled else "")
        + f"<div class='row'><select name='kind' onchange='this.form.ref.value=this.value+\"/\"+this.form.slug.value'>{opts}</select>"
        "<input name='slug' placeholder='id, e.g. build-box' oninput='this.form.ref.value=this.form.kind.value+\"/\"+this.value'>"
        "<input type='hidden' name='ref'></div>"
        "<div class='row'><input name='title' placeholder='One-line title' style='flex:1'></div>"
        "<textarea name='body' placeholder='The details, in Markdown'></textarea>"
        "<div class='row'><button>Save</button><span class='meta'>A rule you save here binds every session.</span></div></form></details>"
    )
    body = (
        f"{_css('ref.css')}<div class='rf'><h1>Reference</h1>"
        "<div class='meta'>What agents look up before asking each other. Facts come from agents; "
        "rules and decisions only from you.</div>"
        + (READ_ONLY_NOTE if ro else "")
        + f"<form id='rf-search' class='rf-search' method='post' onsubmit='if(window.refSearch)refSearch();return false'><input name='q' value='{esc(q)}' placeholder='Search: build box, go card, release…' autofocus>"
        f"<input type='hidden' name='kind' value='{esc(kind)}'><input type='hidden' name='retired' value='{'1' if retired else ''}'>"
        + f"<button>Search</button></form>{spaces_box}<div class='tabs'>{tabs}</div><div id='rf-err' class='blk' style='display:none'></div>"
        f"<div id='rf-rows'>{rows}</div>{new}</div>{_js('ref.js')}" + (_js("refspace.js") if labelled else "")
    )
    return page("Reference", body, active="ref")



def ref_entry_page(st, raw: str, space: str = "") -> bytes:
    import ref as refmod
    if st is None:
        return _ref_unavailable()
    kind, id_ = ref_parse(raw)
    pick = {"space": space} if st.labelled and space else {}
    try:
        e = st.get(kind, id_, **pick) if kind else None
        hist = st.versions(kind, id_, **({"space": e["space"]} if st.labelled else {})) if e else []
    except Exception as ex:
        print(f"reference store error: {ex}", flush=True)
        return _ref_unavailable()
    if not e:
        return page("Not found", f"<div class='empty'>No <code>{esc(raw)}</code> in the reference. <a href='/ref'>Search</a></div>", active="ref")
    ref_ = f"{kind}/{id_}"
    fields = "".join(f"<tr><td>{esc(k)}</td><td>{linkify(json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v)}</td></tr>"
                     for k, v in (e.get("fields") or {}).items())
    ro = config.read_only()
    links = "".join(
        f"<tr><td><a href='/ref/{esc(l['from'])}'>{esc(l['from'])}</a></td><td>{esc(l['rel'])}</td>"
        f"<td><a href='/ref/{esc(l['to'])}'>{esc(l['to'])}</a></td>"
        + ("" if ro else f"<td><button class='sm' onclick=\"refUnlink('{esc(l['from'])}','{esc(l['rel'])}','{esc(l['to'])}')\">Remove</button></td>")
        + "</tr>"
        for l in e.get("links", []))
    hist_rows = "".join(
        f"<tr><td>v{h.get('version')}</td><td>{esc(str(h.get('updated_at', ''))[:16].replace('T', ' '))}</td><td>{esc(h.get('title', ''))}</td>"
        f"<td>{_ref_source(h.get('source') or {})}</td>"
        + ("" if ro else f"<td><button class='sm' onclick='refRestore(\"{esc(ref_)}\",{int(h.get('version', 0))})'>Restore</button></td>")
        + "</tr>"
        for h in hist)
    states = "".join(f"<option{' selected' if s_ == e['state'] else ''}>{s_}</option>" for s_ in refmod.STATES)
    edit = "" if ro else (
        f"<details><summary>Edit</summary><form id='rf-edit' onsubmit='refSave(\"rf-edit\");return false'>"
        f"<input type='hidden' name='ref' value='{esc(ref_)}'><input type='hidden' name='version' value='{e['version']}'>"
        f"<div class='row'><input name='title' value='{esc(e['title'])}' style='flex:1'>"
        f"<select name='state'>{states}</select></div>"
        f"<textarea name='body'>{esc(e['body'])}</textarea><div class='row'><button>Save</button></div></form></details>"
    )
    promote = ""
    if kind == "decision" and not ro:
        promote = (
            "<details><summary>Make it a rule</summary><div class='meta'>A decision covers this one case; a rule binds every session. "
            "Write the rule as narrowly as you mean it.</div>"
            f"<form id='rf-rule' onsubmit='refSave(\"rf-rule\",{{from:\"{esc(ref_)}\"}});return false'>"
            f"<div class='row'><label>rule/</label><input name='slug' value='{esc(id_)}' oninput='this.form.ref.value=\"rule/\"+this.value'>"
            f"<input type='hidden' name='ref' value='rule/{esc(id_)}'></div>"
            f"<div class='row'><input name='title' value='{esc(e['title'])}' style='flex:1'></div>"
            "<textarea name='body' placeholder='The rule, as every session should read it'></textarea>"
            "<div class='row'><button>Save rule</button></div></form></details>"
        )
    seen = str(e.get("verified_at") or "")[:16].replace("T", " ")
    n = e.get("checked_days")
    ago = "checked today" if n == 0 else f"checked {n} day{'' if n == 1 else 's'} ago" if isinstance(n, int) else f"checked {esc(seen)}"
    still = ("" if ro or kind not in refmod.AGENT_KINDS else
             f" <button class='sm' title='Say this is still true: its age starts again' onclick=\"refVerify('{esc(ref_)}')\">Still true</button>")
    body = (
        f"{_css('ref.css')}<div class='rf'><div class='meta'><a href='/ref'>Reference</a> · <a href='/ref?kind={kind}'>{kind}</a></div>"
        + (READ_ONLY_NOTE if ro else "")
        + (f"<input type='hidden' id='rf-space' value='{esc(e['space'])}'>" if e.get("space") else "") +
        f"<h1>{esc(e['title'])}</h1><div class='meta'><code>{esc(ref_)}</code>"
        + (" " + _space_chip(e["space"]) + "".join(f" <a class='tag' href='/ref/{esc(ref_)}?space={esc(a)}'>also in {esc(a)}</a>"
                                                    for a in e.get("also_in") or ()) if e.get("space") else "")
        + f" · v{e['version']} · <span title='{esc(seen)}'>{ago}</span>"
        + (" <span class='tag warn'>unverified</span>" if e.get("unverified") else "")
        + (" <span class='tag'>retired</span>" if e["state"] != "active" else "")
        + still + f" {_ref_source(e.get('source') or {})}</div><div id='rf-err' class='blk' style='display:none'></div>"
        # ref.js renders the Markdown over the plain text, which stays for a browser without scripts
        + (f"<div class='body' id='rf-body'>{linkify(e['body'])}</div><pre id='rf-src' hidden>{esc(e['body'])}</pre>" if e["body"] else "")
        + (f"<h2>Fields</h2><table>{fields}</table>" if fields else "")
        + (f"<h2>Links</h2><table>{links}</table>" if links else "")
        + edit + promote
        + (f"<details><summary>History ({len(hist)})</summary><table>{hist_rows}</table></details>" if hist else "")
        + f"</div>{_js('ref.js')}" + (_js("refspace.js") if e.get("space") else "")
    )
    return page(e["title"], body, active="ref")
