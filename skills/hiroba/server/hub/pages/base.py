"""Shared page pieces: static files and asset links, the HTML shell and sidebar, small HTML helpers."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import hashlib
import html
import re
import time
import urllib.parse
import json
from datetime import datetime
from pathlib import Path

import ids
from hub import config, logo
from hub.config import ROOT, SYSTEM_FOLDERS, _req
from hub.drafts import drafts
from hub.pairing import listening
from hub.refs import lock_line, ref_on
from hub.settings import feature, logo_colour, pinfo, platform_table
from hub.update import channel_label, update_status

HERE = Path(__file__).resolve().parent.parent.parent  # the server folder


# Served at /_static/<name>: whatever sits in static/ and vendor/ (flat names, so a path can't climb out).
# preview.js renders each platform's text as that app shows it (tests run it under node).
STATIC = {p.name: f"{d}/{p.name}" for d in ("vendor", "static") for p in sorted((HERE / d).iterdir())
          if p.is_file() and not p.name.startswith(".")}


STATIC_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
                ".png": "image/png"}


def _asset(name: str) -> str:
    """The text of a CSS/JS file in static/."""
    return (HERE / "static" / name).read_text(encoding="utf-8")


def _asset_url(name: str) -> str:
    """/_static/<name>?v=<hash>: the page's link to a file. The hash changes with the bytes, so the browser can
    keep the file for good (see Handler.send) and a new release is fetched by its new URL."""
    return f"/_static/{name}?v={hashlib.sha256((HERE / STATIC[name]).read_bytes()).hexdigest()[:10]}"


def _css(*names: str) -> str:
    return "".join(f"<link rel='stylesheet' href='{_asset_url(n)}'>" for n in names)


def _js(name: str) -> str:
    return f"<script src='{_asset_url(name)}'></script>"


# The mark: a musubi-bumi (結び文), a letter folded into a strip and tied, in the colour chosen under Settings,
# Appearance (hub/logo.py). Every page links the icons; each URL carries the colour and a hash of its bytes.
DEV_ORANGE = "#f97316"  # the dev strip, whatever the logo colour
CHANNEL_BLUE = "#1d4ed8"  # the strip of a real hub that runs Main or a branch


def logo_url(base: str = "logo.svg") -> str:
    return logo.url(base, logo_colour())


def manifest() -> dict:
    c = logo_colour()
    # theme_color tints the address bar and splash; cream keeps the page's own grey.
    theme = "#f6f7f9" if c == "cream" else logo.PALETTE[c]["paper"]
    name = "Hiroba DEV" if config.DEV else "Hiroba"
    return {"name": name, "short_name": name, "start_url": "/", "scope": "/", "display": "standalone",
            "background_color": "#f6f7f9", "theme_color": theme,
            "icons": [{"src": logo.url("apple-touch-icon.png", c), "sizes": "180x180", "type": "image/png"},
                      {"src": logo.url("favicon.svg", c), "sizes": "any", "type": "image/svg+xml"}]}


def icon_links() -> str:
    c = logo_colour()
    return (f"<link rel='icon' type='image/svg+xml' href='{logo.url('favicon.svg', c)}'>"
            f"<link rel='apple-touch-icon' href='{logo.url('apple-touch-icon.png', c)}'><link rel='manifest' href='/manifest.webmanifest'>"
            + ("" if c == "cream" else f"<meta name='theme-color' content='{logo.PALETTE[c]['paper']}'>"))


def site_title(title: str) -> str:
    return f"{title} · Hiroba DEV" if config.DEV else f"{title} · Hiroba"



def _hub_version() -> str:
    """The hub's own version, from version.json beside serve.py (the plugin's manifest isn't in a
    container). A test keeps it equal to .claude-plugin/plugin.json."""
    try:
        v = str(json.loads((Path(__file__).resolve().parent.parent.parent / "version.json").read_text()).get("version", ""))
    except (OSError, ValueError, AttributeError):
        return ""
    return v if re.fullmatch(r"\d+\.\d+\.\d+", v) else ""


HUB_VERSION = _hub_version()


def version_footer() -> str:
    """The menu's last line: "Hiroba vX.Y.Z", linked to its release notes when the updater has said
    where the repo is. On a dev hub: the version, then "DEV · <branch> @ <sha>", unlinked."""
    if not HUB_VERSION:
        return ""
    if config.DEV:
        # A dev hub runs a branch, often ahead of any release: name the branch and commit, and don't
        # link to release notes that may not exist yet.
        return f"<div class='sfoot'>{esc(f'Hiroba v{HUB_VERSION} · ' + dev_label())}</div>"
    off = channel_label(update_status())
    if off:
        # Off Releases (Main or a branch): name it, and don't link to release notes the running code may be past.
        return f"<div class='sfoot'>{esc(f'Hiroba v{HUB_VERSION} · ' + off)}</div>"
    label = f"Hiroba v{HUB_VERSION}"
    repo = str(update_status().get("repo") or "")
    if re.fullmatch(r"https://[\w.-]+/[\w.-]+/[\w.-]+", repo):
        label = f"<a href='{esc(repo)}/releases/tag/v{HUB_VERSION}' target='_blank' rel='noopener'>{esc(label)}</a>"
    else:
        label = esc(label)
    return f"<div class='sfoot'>{label}</div>"

def dev_label() -> str:
    """"DEV · <branch> @ <sha>" from the updater's status when it knows them, else "DEV"."""
    st = update_status()
    run = st.get("running") if isinstance(st.get("running"), dict) else {}
    branch = str(st.get("branch") or "")[:100]
    sha_ = str(run.get("sha") or st.get("sha") or "")[:7]
    where = " @ ".join(x for x in (branch, sha_) if x)
    return "DEV · " + where if where else "DEV"


def dev_strip() -> str:
    """The fixed orange strip every page of a dev hub carries, with the room it takes. A real hub that runs Main or a
    branch carries a blue one naming the channel instead; never both."""
    if not config.DEV:
        off = channel_label(update_status())
        if not off:
            return ""
        return (f"<style>html{{padding-top:22px}}.side{{top:22px!important}}#topbar{{top:22px}}"
                f"#chanstrip{{position:fixed;top:0;left:0;right:0;height:22px;line-height:22px;z-index:2147483647;background:{CHANNEL_BLUE};"
                "color:#fff;font:700 12px/22px system-ui,sans-serif;letter-spacing:.06em;text-align:center;pointer-events:none;"
                "white-space:nowrap;overflow:hidden;text-overflow:ellipsis}</style>"
                f"<div id='chanstrip' role='note'>{esc(off)}</div>")
    return (f"<style>html{{padding-top:22px}}.side{{top:22px!important}}#topbar{{top:22px}}"
            f"#devstrip{{position:fixed;top:0;left:0;right:0;height:22px;line-height:22px;z-index:2147483647;background:{DEV_ORANGE};"
            "color:#1a1100;font:700 12px/22px system-ui,sans-serif;letter-spacing:.06em;text-align:center;pointer-events:none;"
            "white-space:nowrap;overflow:hidden;text-overflow:ellipsis}</style>"
            f"<div id='devstrip' role='note'>{esc(dev_label())}</div>")


CSS = _asset("app.css")


JS = _asset("app.js")


# Browser side of the passkey ceremonies: base64url <-> bytes, then navigator.credentials.
PK_JS = _asset("passkey.js")


def esc(s: str) -> str:
    return html.escape(s, quote=True)


def esc_code(s: str) -> str:
    """`s` escaped, with its `code spans` shown as code: for one-line text such as an option or question title,
    which isn't rendered as Markdown."""
    return re.sub(r"(`+)(.+?)\1", lambda m: f"<code>{m.group(2).strip()}</code>", esc(s))


def sess_href(id_) -> str:
    """The session page of a hub id, or "" when `id_` is not shaped like one (a name, "user", "*")."""
    return f"/board/{id_}" if ids.is_id(id_) else ""


def chip(platform: str) -> str:
    name, color = pinfo(platform)
    return f"<span class='chip' style='background:{color}'>{esc(name)}</span>"


def href(rel: str) -> str:
    return "/" + urllib.parse.quote(rel)


def keys_hint(active: str, items: list) -> str:
    """The keyboard hint under the menu, with only the keys the card on this page answers to: a findings card has
    no whole-card accept, reject or update, a report only the picks of its questions (see the keydown handler in app.js)."""
    me = next((d for d in items if d["rel"] == active), {})
    nav = "<kbd>j</kbd>/<kbd>k</kbd> next/prev"
    if active == "board":   # the Sessions list: j and k step through it (see session.js)
        return "<div class='keys'><kbd>j</kbd>/<kbd>k</kbd> next/prev in the list</div>"
    if me.get("ctype") == "findings" and me.get("findings"):
        return f"<div class='keys'><kbd>e</kbd> edit<br>{nav}<br><kbd>⌘</kbd><kbd>↵</kbd> save <kbd>esc</kbd> close</div>"
    if me.get("ctype") == "reports":
        pick = "<kbd>1</kbd>-<kbd>9</kbd> pick <kbd>g</kbd> recommended <kbd>n</kbd> not now<br>" if (me.get("report") or {}).get("questions") else ""
        return f"<div class='keys'><kbd>e</kbd> edit<br>{pick}{nav}<br><kbd>⌘</kbd><kbd>↵</kbd> save <kbd>esc</kbd> close</div>"
    return (
        "<div class='keys'><kbd>a</kbd> accept <kbd>r</kbd> reject <kbd>e</kbd> edit<br><kbd>u</kbd> ask for an update<br>decisions: <kbd>1</kbd>-<kbd>9</kbd> pick <kbd>g</kbd> recommended <kbd>n</kbd> not now<br>"
        "<kbd>j</kbd>/<kbd>k</kbd> next/prev <kbd>c</kbd> copy<br><kbd>⌘</kbd><kbd>↵</kbd> save <kbd>esc</kbd> close</div>"
    )


def sidebar(active: str, items: list) -> str:
    cur = active.split("/")[0] if active else ""
    pend = sum(1 for d in items if d["status"] == "pending")
    lg = f"<img class='logo' src='{logo_url()}' alt=''>"
    out = [
        "<div id='topbar'>" + lock_strip() + deaf() + "<div id='mtop'><button class='navb' id='ho' aria-label='Show menu' title='Menu (m)'><svg width='18' height='18' viewBox='0 0 18 18' aria-hidden='true'><path d='M3 5h12M3 9h12M3 13h12' stroke='currentColor' stroke-width='1.8' stroke-linecap='round'/></svg></button>"
        "<a class='brand' href='/'>" + lg + "<span class='txt'>Hiroba</span></a></div></div><div id='scrim'></div>"
        "<script>(function(){const b=document.body,k='navClosed',wide=()=>!matchMedia('(max-width:900px)').matches;"
        "try{if(localStorage.getItem(k)==='1')b.classList.add('nav-closed')}catch(e){}"
        "function t(){if(wide()){b.classList.toggle('nav-closed');try{localStorage.setItem(k,b.classList.contains('nav-closed')?'1':'0')}catch(e){}}else b.classList.toggle('nav-open')}"
        "document.addEventListener('click',e=>{if(e.target.closest('#hb,#ho'))t();else if(e.target.id==='scrim')b.classList.remove('nav-open')});"
        "document.addEventListener('keydown',e=>{if(e.target.matches&&e.target.matches('input,textarea,[contenteditable]'))return;"
        "if(e.key==='m'&&!e.metaKey&&!e.ctrlKey){t();e.stopImmediatePropagation()}else if(e.key==='Escape')b.classList.remove('nav-open')},true)})()</script>"
        + "<aside class='side'><div class='shead'><a class='brand' href='/'>" + lg + "<span class='txt'>Hiroba</span></a>"
        "<button class='navb' id='hb' aria-label='Hide menu' title='Hide menu (m)'><svg width='18' height='18' viewBox='0 0 18 18' aria-hidden='true'><rect x='2.5' y='3.5' width='13' height='11' rx='2' fill='none' stroke='currentColor' stroke-width='1.5'/><path d='M7 3.5v11' stroke='currentColor' stroke-width='1.5'/></svg></button></div>",
        f"<a class='it{' on' if active in ('inbox', '') else ''}' href='/'><span class='lbl'>Inbox</span>"
        + (f"<span class='pill n'>{pend}</span>" if pend else "")
        + "</a>",
        (f"<a class='it{' on' if active == 'board' else ''}' href='/board'><span class='lbl'>Sessions</span></a>" if feature("board") else "")
        + (f"<a class='it{' on' if active == 'ref' else ''}' href='/ref'><span class='lbl'>Reference</span></a>" if ref_on() and feature("reference") else "")
        + f"<a class='it{' on' if active == 'settings' else ''}' href='/settings'><span class='lbl'>Settings</span></a><h6>Platforms</h6>",
    ]
    table = platform_table()
    # Queues first, then every enabled platform, ready before its first draft; a switched-off one
    # only while it still has something pending.
    keys = [k for k in SYSTEM_FOLDERS] + sorted((k for k in table if k not in SYSTEM_FOLDERS), key=lambda k: table[k]["label"].lower())
    for d in keys:
        mine = [x for x in items if x["platform"] == d]
        n = sum(1 for x in mine if x["status"] == "pending")
        t = table[d]
        if (t["system"] and not (ROOT / d).is_dir()) or (not t["enabled"] and not n):
            continue
        out.append(
            f"<a class='it{' on' if d == cur and '/' not in active else ''}' href='{href(d)}'><span class='sw' style='background:{t['color']}'></span>"
            f"<span class='lbl'>{esc(t['label'])}</span>" + (f"<span class='pill n'>{n}</span>" if n else "") + "</a>"
        )
        if d == cur and mine:
            out.append("<div class='sub'>")
            for x in mine:
                on = " on" if x["rel"] == active else ""
                out.append(f"<a class='it{on}' href='{href(x['rel'])}' title='{esc(x['name'])}'><span class='dot {x['status']}'></span><span class='lbl'>{esc(x['name'])}</span></a>")
            out.append("</div>")
    if active == "inbox":
        out.append(version_footer() + "</aside>")
        return "".join(out)
    out.append(keys_hint(active, items) + version_footer() + "</aside>")
    return "".join(out)


def page(title: str, body: str, active: str = "", attrs: str = "", items: list | None = None, banner: bool = True, menu: bool = True) -> bytes:
    """menu=False draws no side menu: its counts and card names are for whoever may read the cards."""
    items = (drafts() if items is None else items) if menu else []
    attrs = attrs if menu else "class='nav-closed'"  # no menu, so no room kept for one
    return (
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'>" + icon_links() +
        f"<title>{esc(site_title(title))}</title>{_css('app.css')}</head>"
        f"<body {attrs}>{dev_strip()}{sidebar(active, items) if menu else ''}<main>{signed_out_banner() if banner else ''}{body}</main><div id='toast'></div>"
        f"{_js('marked.min.js')}{_js('preview.js')}{_js('finding.js')}{_js('app.js')}{_js('search.js')}{_js('standalone.js')}</body></html>"
    ).encode()


def lock_strip() -> str:
    """While the reference waits for its key (design 8.5): what happened and what to run, on every page."""
    line = lock_line()
    return f"<div id='lockstrip' role='status'>{esc(line)}</div>" if line else ""


def signed_out_banner() -> str:
    if not getattr(_req, "required", False) or getattr(_req, "signed_in", True):
        return ""
    return "<div id='signin'>You can read, but approving needs the reviewer passcode in this browser: <a href='/login'>sign in</a>.</div>"


def deaf() -> str:
    if listening(scope=getattr(_req, "scope", None)) or not feature("listening_banner"):  # (the reviewer: every listener)
        return ""
    return "<div id='deaf'>No agent is listening right now. Your clicks are saved and get picked up when one is back.</div>"


def ago(ts: float) -> str:
    s = int(time.time() - ts)
    return f"{s // 60}m ago" if s < 3600 else f"{s // 3600}h ago" if s < 86400 else datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


URL = re.compile(r"https?://[^\s)>\]|]+")


def short_url(u: str) -> str:
    """github.com/.../pull/N -> '#N', linear issue -> 'ENG-123', slack -> 'Slack thread'."""
    m = re.match(r"https://github\.com/[^/]+/([^/]+)/(?:pull|issues)/(\d+)", u)
    if m:
        return f"#{m.group(2)}"
    m = re.match(r"https://linear\.app/[^/]+/issue/([A-Z]+-\d+)", u)
    if m:
        return m.group(1)
    if "slack.com/archives/" in u:
        return "Slack thread"
    return re.sub(r"^https?://(www\.)?", "", u)[:48]


def dest_html(line: str, links: bool = True) -> str:
    out, last = [], 0
    for m in URL.finditer(line):
        out.append(esc(line[last:m.start()]))
        u = m.group(0).rstrip(".,")
        out.append(f"<a href='{esc(u)}' target='_blank' onclick='event.stopPropagation()'>{esc(short_url(u))}</a>" if links else esc(short_url(u)))
        last = m.start() + len(u)
    out.append(esc(line[last:]))
    return "".join(out)


_CODE = re.compile(r"(^(```|~~~).*?^\2[ \t]*$|`[^`\n]+`)", re.S | re.M)


def autolink(text: str) -> str:
    # Bare URLs -> <url> so markdown links them; leave [x](url), <url> and code alone.
    # Fenced blocks and code spans are skipped whole: a link written into a ```mermaid
    # or ```slack fence would change the code itself.
    def link(part: str) -> str:
        return re.sub(
            r"(?<![(<`\]])(?<!\]\()(https?://[^\s)>\]`]+)",
            lambda m: f"[{short_url(m.group(1).rstrip('.,'))}]({m.group(1).rstrip('.,')})" + m.group(1)[len(m.group(1).rstrip('.,')):],
            part,
        )
    out, last = [], 0
    for m in _CODE.finditer(text):
        out += [link(text[last:m.start()]), m.group(0)]
        last = m.end()
    return "".join(out + [link(text[last:])])


def row_meta(d: dict) -> str:
    """The line a findings or report card shows in a list instead of its first words."""
    fs = d.get("findings")
    if fs:
        left = [f for f in fs if not f["closed"]]
        high = sum(1 for f in left if f["severity"] == "high")
        return f"{len(left)} of {len(fs)} open" + (f" · {high} high" if high else "") + (f" · {sum(1 for f in fs if f['undecided'])} to decide" if left else "")
    rep = d.get("report")
    if rep:
        return f"about {rep['minutes']} min" + (f" · {rep['questions']} question{'' if rep['questions'] == 1 else 's'}" if rep["questions"] else "") + (f" · {rep['tldr']}" if rep["tldr"] else "")
    return ""


def row(d: dict) -> str:
    return (
        f"<a class='row' href='{href(d['rel'])}'><div class='top'>{chip(d['platform'])}<span class='ttl'>{esc(d['name'])}</span>"
        f"<span class='status {d['status']}'>{d['status']}</span><span class='meta' style='margin:0'>{ago(d['mtime'])}</span></div>"
        + (f"<div class='meta' style='margin:0 0 4px'>→ {dest_html(d['dest'], links=False)}</div>" if d["dest"] else "")
        + f"<div class='pv'>{esc(row_meta(d) or d['preview'])}</div></a>"
    )


def tabs_js(first: str, aliases: str = "{}", after: str = "") -> str:
    """Tabs driven by the URL hash, so a reload (Save, auto-refresh) and a shared link land on the same tab.
    `after(t)` runs on every switch; `aliases` maps old anchors to their tab."""
    return ("<script>(function(){const A=" + aliases + ";"
            "function show(t){t=A[t]||t;let el=null;"
            "if(!document.querySelector('.tp[data-t=\"'+t+'\"]')){el=t&&document.getElementById(t);const p=el&&el.closest('.tp');t=p?p.dataset.t:'" + first + "'}"
            "document.querySelectorAll('.tp').forEach(p=>p.hidden=p.dataset.t!==t);"
            "document.querySelectorAll('.stab a').forEach(a=>a.classList.toggle('on',a.getAttribute('href')==='#'+t));"
            "if(el)el.scrollIntoView({block:'center'});else history.replaceState(null,'','#'+t);" + after + "}"
            "document.querySelectorAll('.stab a').forEach(a=>a.onclick=e=>{e.preventDefault();show(a.getAttribute('href').slice(1))});"
            "addEventListener('hashchange',()=>show(location.hash.slice(1)));show(location.hash.slice(1))})()</script>")


def context_chip(dest: str) -> str:
    """For a decision card: what it is about, read from its Destination line (GitHub #N, Linear ABC-1...)."""
    m = re.search(r"github\.com/[^/\s)]+/([^/\s)]+)/(?:pull|issues)/(\d+)", dest or "")
    if m:
        return f"<span class='chip' style='background:{pinfo('github')[1]}'>GitHub {esc(m.group(1))}#{m.group(2)}</span>"
    m = re.search(r"linear\.app/[^\s)]*/issue/([A-Z][A-Z0-9]*-\d+)", dest or "")
    if m:
        return f"<span class='chip' style='background:{pinfo('linear')[1]}'>Linear {esc(m.group(1))}</span>"
    m = re.search(r"atlassian\.net/browse/([A-Z][A-Z0-9]*-\d+)", dest or "")
    if m:
        return f"<span class='chip' style='background:{pinfo('jira')[1]}'>Jira {esc(m.group(1))}</span>"
    if re.search(r"slack\.com/archives/|(?<![\w-])#[a-z][\w-]+ \(C[A-Z0-9]+\)", dest or ""):
        return f"<span class='chip' style='background:{pinfo('slack')[1]}'>Slack</span>"
    return ""


# Stops at "|" so Slack's <url|label> keeps its label out of the link target.
MSG_LINK = re.compile(r"https?://[^\s<>\"'`|]+")


def linkify(text: str, short: bool = True) -> str:
    """Escaped text with its http(s) URLs as real links, for plain HTML that never goes through
    Markdown. Split first, then escape each piece: linking already-escaped text would let a URL
    swallow entities like &#x27;. short=False shows each URL in full, for text the reviewer
    accepts byte for byte."""
    out, last = [], 0
    for m in MSG_LINK.finditer(text):
        url = m.group(0).rstrip(".,;:!?)")
        out.append(esc(text[last:m.start()]))
        out.append(f"<a href='{esc(url)}' target='_blank' rel='noopener'>{esc(short_url(url) if short else url)}</a>")
        last = m.start() + len(url)
    out.append(esc(text[last:]))
    return "".join(out)
