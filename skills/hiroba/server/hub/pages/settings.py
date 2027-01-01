"""The Settings page: hub version, reviewer, passkeys, notifications, machines."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import json
import re
import passkey
import webpush
from datetime import datetime

from hub import config
from hub.config import FALLBACK_PLATFORM, FORMATS, PORT, _req
from hub.drafts import drafts
from hub.pairing import load_devices, pending_pairs
from hub.push import push_subs
from hub.reviewer import PASSCODE_BACK, _login_seen, passcode_login_allowed, passkeys, reviewer_required, reviewer_sessions
from hub.settings import FEATURES, FORGET_RANGE, TONES, exposure, lan_open, load_settings
from hub.update import (CHANNEL_NAMES, allowed_channels, branch_prefix, channel_branch, copy_allowed, in_container, offered_branches, status_view, test_allowed, update_busy,
                        update_channel, update_status, valid_branch)
from hub import logo
from hub.pages.base import _asset, _css, _js, ago, esc, page


_UPDATE_VER_RE = re.compile(r"hiroba\s+(\d+\.\d+\.\d+)\b")


def _ver_of(subject: str, tag: str = "") -> str:
    """The version: from the release tag when the updater knows it ("v0.18.0"), else from a commit
    subject like "hiroba 0.11.1: ...", else "". The tag comes first: a release can be tagged on a
    commit whose subject names no version."""
    t = str(tag or "")
    if t[:1] == "v" and all(p.isdigit() for p in t[1:].split(".")) and t.count(".") == 2:
        return t[1:]
    m = _UPDATE_VER_RE.search(str(subject or ""))
    return m.group(1) if m else ""


_REPO_RE = re.compile(r"^https://[\w.-]+/[\w.-]+/[\w.-]+$")
_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")


def _release_url(obj: dict, repo: str = "") -> str:
    """The release page of a tagged version (repo/releases/tag/vX.Y.Z, as GitHub and Gitea name it),
    or "" when the updater reported no repo or the version has no release tag."""
    tag = str(obj.get("tag") or "")
    repo = str(repo or "")
    return f"{repo}/releases/tag/{tag}" if _REPO_RE.match(repo) and _TAG_RE.match(tag) else ""


def _ver_badge(obj: dict, repo: str = "") -> str:
    """vX.Y.Z big and bold with the short sha muted beside it, or the short sha alone when no version
    parses from the subject. A tagged release links to its release page. obj is a status.json
    running/latest/previous dict; repo is status.json's repo."""
    sha7 = esc((obj.get("sha") or "")[:7])
    ver = _ver_of(obj.get("subject") or "", obj.get("tag") or "")
    if not ver:
        return f"<span class='us'>{sha7}</span>"
    url = _release_url(obj, repo)
    v = (f"<a href='{esc(url)}' target='_blank' rel='noopener' title='Release notes'>v{esc(ver)}</a>"
         if url else f"v{esc(ver)}")
    return f"<b class='uv'>{v}</b> <span class='us'>({sha7})</span>"


def _ver_label(obj: dict) -> str:
    """Plain (no-markup) "vX.Y.Z" or short sha, for button text and overlay titles."""
    ver = _ver_of(obj.get("subject") or "", obj.get("tag") or "")
    return f"v{ver}" if ver else (obj.get("sha") or "")[:7]


def _branch_controls(st: dict) -> str:
    """The Branch channel: list the repo's branches, pick one, deploy it. (Copying prod's cards is separate.)"""
    names = offered_branches(st)
    cur = st.get("branch") or ""
    first = next((b["name"] for b in names if b["name"] == cur), names[0]["name"] if names else "")
    hint = f"<span class='meta'>Only branches named {esc(branch_prefix(st))}… are offered.</span>"
    out = "<button class='sm' onclick=\"updAct('branches')\">List branches</button>"
    if names:
        offer = config.DEV and "dev_updater_ready" in st
        opts = "".join(f"<option value='{esc(b['name'])}' data-sha='{esc(b['sha'])}'{' selected' if b['name'] == first else ''}"
                       f"{' data-updater=1' if offer and b['updater'] else ''}>"
                       f"{esc(b['name'])} ({esc(b['sha'][:7])})</option>" for b in names)
        out += (f"<select id='upbr' onchange='updBr()' aria-label='Branch'>{opts}</select>"
                f"<button class='sm pri' id='updeploy' onclick='updDeploy()'>Deploy {esc(first)}</button>")
    if st.get("dev_updater"):
        hint += f"<span class='meta'>This hub uses the updater of commit {esc(str(st['dev_updater'])[:7])}.</span>"
    return out + hint


CHANNEL_WARN = ("This hub will run code that hasn't been released, on your real cards, with your agents connected. "
                "Tests still run first and you can roll back.")
_CHANNEL_HINT = {"releases": "Tagged versions only.", "main": "The tip of main, not yet released."}


def _channel_row(st: dict, busy: bool) -> str:
    """Settings → Hub version → Channel: what the hub follows, and (when the host allows more than one) the control
    to change it. The host decides what is allowed; this only offers what status.json says it allows."""
    cur = update_channel(st)
    allowed = allowed_channels(st)
    br = channel_branch(st)
    hint = (f"Branch {esc(br)}: code under test." if br else "A branch: code under test.") if cur == "branch" else _CHANNEL_HINT[cur]
    if allowed and len(allowed) < 2:
        hint += " Fixed on this server."
    ctl = ""
    if len(allowed) > 1:
        opts = "".join(f"<option value='{c}'{' selected' if c == cur else ''}>{CHANNEL_NAMES[c]}</option>" for c in allowed)
        # No branch picker here: a channel change deploys nothing, and the host ignores a branch sent with it.
        # Which dev/... branch runs is picked in one place, the Deploy row that the Branch channel shows.
        brsel = (f"<span id='upchnb' class='meta' hidden>After the switch, pick a branch to deploy. "
                 f"Only branches named {esc(branch_prefix(st))}… are offered.</span>")
        warn = "" if config.DEV else esc(CHANNEL_WARN)
        hide = ' style="display:none"' if busy else ""
        ctl = (f"<div class='inl' id='upchctl' data-cur='{cur}' data-warn='{warn}'{hide}>"
               f"<select id='upch' aria-label='Channel'>{opts}</select>{brsel}"
               "<button class='sm' id='upchgo' type='button'>Change channel</button></div>"
               "<div id='upchw' class='meta' hidden></div>")
    return (f"<div class='row2' id='upchan'><div class='t'><div class='uhead'>Channel <b class='uv'>{CHANNEL_NAMES[cur]}</b></div>"
            f"<span>{hint}</span>{ctl}</div></div>")


def update_html() -> str:
    """Settings → Hub version."""
    st = status_view(update_status())
    if not st:
        if in_container():
            why = "Install the updater on the server (ADMIN.md, \"Self-update\") to update the hub from this page."
        else:
            why = ("This hub runs as a service. Channels and self-update need the container install: "
                   "update with <code>git pull</code> and <code>install.sh</code>.")
        return ("<h2 id='sec-update'>Hub version</h2><div class='card'><div class='row2 none'><div class='t'><b>Self-update isn't set up here</b>"
                f"<span>{why}</span></div></div></div>")
    run, lat, prev = st["running"], st["latest"], st["previous"]
    busy = update_busy(st)
    chan = update_channel(st)
    on_branch = chan == "branch"
    # The name comes from status.json, which the updater writes; show it only if the hub would accept it.
    shown_branch = st.get("branch") if valid_branch(st.get("branch")) else ""
    shown_branch = shown_branch or "a branch"
    running = (f"<b class='uv'>{esc(shown_branch)}</b> <span class='us'>({esc(run.get('sha', '')[:7])})</span>"
               if on_branch else
               f"<b class='uv'>main</b> <span class='us'>({esc(run.get('sha', '')[:7])})</span>" if chan == "main" else
               _ver_badge(run, st.get("repo")))
    rows = (f"<div class='row2'><div class='t'><div class='uhead'>Running {running}</div>"
            f"<span>{esc(run.get('subject') or '')}</span></div></div>")
    rows += _channel_row(st, busy)
    newer = bool(lat.get("sha")) and lat.get("sha") != run.get("sha")
    non_ff_back = chan == "releases" and lat.get("fast_forward") is False and bool(lat.get("tag"))
    if lat:
        cs = ""
        for c in lat.get("commits", [])[:15]:
            csha = esc(c["sha"][:7])
            cver = _ver_of(c["subject"])
            head = f"<b>v{esc(cver)}</b> <span class='us'>({csha})</span>" if cver else f"<span class='us'>({csha})</span>"
            cs += f"<div class='uc'>{head} — {esc(c['subject'])}</div>"
        rel = chan == "releases" and "releases" in (st.get("channel"), st.get("track"))  # no word from the updater: as before
        if non_ff_back:
            head = "Latest release: " + _ver_badge(lat, st.get('repo'))
        elif newer:
            head = ("Newer release: " if rel else "Newer on main: ") + _ver_badge(lat, st.get('repo'))
        elif lat.get("ahead"):
            head = f"Ahead of the latest release ({esc(lat.get('tag') or '')})"
        elif rel and not lat.get("tag"):
            head = "No release tagged yet"
        else:
            head = "Up to date with the latest release" if rel else "Up to date with main"
        note = ""
        if lat.get("fast_forward", True) is False:
            note = (" · What runs isn't behind this release, so switching is a one-off jump, and newer code may have changed your data."
                    if non_ff_back else
                    " · <b style='color:var(--no)'>not a fast-forward of what runs: deploy by hand</b>")
        rows += (f"<div class='row2'><div class='t'><div class='uhead'>{head}</div>"
                 f"<span>checked {esc(ago(lat.get('checked') or 0))}{note}</span>"
                 + (f"<div class='ucommits'>{cs}</div>" if newer and cs else "") + "</div></div>")
    # Last outcome, at rest. While an update runs, the live progress view below shows this instead.
    if st.get("state") and not busy:
        color = "var(--no)" if st["state"] in ("failed", "rolled-back") else "var(--muted)"
        rows += (f"<div class='row2'><div class='t'><b style='color:{color}'>{esc(st['state'])}</b><span>{esc(st.get('message') or '')} · "
                 f"{esc(ago(st.get('updated') or 0))}</span>"
                 + (f"<details><summary class='meta'>Log</summary><pre>{esc(chr(10).join(st['log'][-40:]))}</pre></details>" if st.get("log") else "")
                 + "</div></div>")
    pk = bool(getattr(_req, "pk_host", "")) and bool(passkeys(_req.pk_host))
    # Action row: "Check" needs no auth (plain inline button); apply/rollback open the confirm overlay.
    # The update itself leads when there is one; checking again is the fallback.
    btns = ""
    if on_branch:
        btns += _branch_controls(st)
    elif non_ff_back:
        lbl = esc(_ver_label(lat))
        btns += (f"<button class='sm pri' data-upshow='apply' data-sha='{esc(lat['sha'])}' data-nonff='1' "
                 f"data-title='Switch to {lbl}'>Switch to {lbl}</button>")
    elif newer and lat.get("fast_forward", True):
        lbl = esc(_ver_label(lat))
        btns += f"<button class='sm pri' onclick=\"updShow('apply','{esc(lat['sha'])}','Update to {lbl}')\">Update to {lbl}</button>"
    if not on_branch:
        btns += "<button class='sm' onclick=\"updAct('check')\">Check for updates</button>"
    if copy_allowed(st, config.DEV):
        btns += "<button class='sm' onclick=\"updShow('copy','','Copy the cards from prod again')\">Copy prod's cards again</button>"
    testing = ""
    if test_allowed(st, config.DEV):
        btns += "<button class='sm' onclick=\"updShow('test','','Run the tests on what runs now')\">Run tests</button>"
        testing = " So does running the tests, which can take half an hour and changes nothing."
    if prev.get("sha"):
        lbl = esc(_ver_label(prev))
        btns += f"<button class='sm' onclick=\"updShow('rollback','','Roll back to {lbl}')\">Roll back to {lbl}</button>"
    acts_hidden = " style='display:none'" if busy else ""
    rows += (f"<div class='row2' id='upacts'{acts_hidden}><div class='t'>"
             f"<div class='inl' style='margin-top:0'>{btns}</div>"
             f"<span class='hint'>Updating, rolling back or changing channel asks for the passcode{' or a passkey' if pk else ''} again.{testing}</span>"
             "<div id='upm' class='meta'></div></div></div>")
    # Live progress, seeded server-side so a reload mid-update (or a second tab) shows real state at once.
    seed = esc(st.get("state") or "") + ((" — " + esc(st.get("message"))) if st.get("message") else "")
    rows += (f"<div class='row2 uprog{' open' if busy else ''}' id='upprog'><div class='t' style='width:100%'>"
             "<div class='uprog-track'><div class='uprog-bar' id='upbar'></div></div>"
             f"<b id='upstate'>{seed}</b>"
             f"<pre class='ulog' id='uplog'>{esc(chr(10).join(st['log'][-12:]))}</pre>"
             "<div id='updone' class='meta'></div></div></div>")
    pk_opt = "<label class='meta'><input type='checkbox' id='uppk'> use my passkey</label>" if pk else ""
    overlay = ("<div class='ovl' id='upov'><div class='ovl-box'>"
               "<h3 id='uptitle'>Confirm</h3>"
               "<div class='meta' id='upwarn' hidden></div>"
               + ("<label class='meta' id='updevl' hidden><input type='checkbox' id='updev'> Also use this branch's updater. "
                  "It runs on the host, outside the hub's container, so the host takes it only from a commit a listed "
                  "maintainer signed.</label>" if st.get("dev_updater_ready") is True else
                  "<div class='meta' id='updevl' hidden>This branch changes the updater. To use it here, list a maintainer's "
                  "signing key in ~/.config/hiroba-updater/maintainers on the host.</div>")
               + (f"<div class='meta'>Enter the reviewer passcode{' or tick your passkey' if pk else ''} to continue.</div>"
                  "<input id='upp' type='password' autocomplete='current-password' placeholder='Passcode'>" + pk_opt
                  if reviewer_required() else
                  "<div class='meta'>No reviewer passcode is set on this hub, so nothing more is asked.</div>")
               + "<div id='upovm' class='meta'></div>"
               "<div class='ovl-row'><button class='sm' onclick='updHide()'>Cancel</button>"
               "<button class='sm ok' onclick='updConfirm()'>Confirm</button></div></div></div>")
    js = _js("update.js") + ("<script>upT0=Date.now();upPoll();</script>" if busy else "")
    return f"<h2 id='sec-update'>Hub version</h2><div class='card{' attn' if newer and not non_ff_back else ''}'>{rows}{overlay}</div>{js}"


_UPDATE_JS = _asset("update.js")


SET_CSS = _asset("settings.css")


def _switch(name: str, on: bool, disabled: bool = False) -> str:
    return (f"<label class='sw2'><input type='checkbox' data-k='{esc(name)}'{' checked' if on else ''}{' disabled' if disabled else ''}>"
            "<span></span></label>")


def reviewer_html() -> str:
    """The Reviewer block on /settings: whether approvals need the passcode, and the signed-in browsers."""
    if not reviewer_required():
        return ("<h2 id='sec-reviewer'>Reviewer</h2><div class='card attn'><div class='row2'><div class='t'><b>Approvals aren't protected</b>"
                "<span>Any program on an allowed device, agents included, can click Accept or save a rule. Set a passcode on the "
                "server and sign in once per browser: <code>python3 serve.py set-passcode</code>, or in the container "
                "<code>docker exec -it hiroba python3 /app/serve.py set-passcode</code>.</span></div></div></div>")
    rows = "".join(
        f"<div class='row2'><div class='t'><b>{esc(x.get('label') or 'a browser')}</b><span>{esc(x.get('ip') or '')} · "
        f"signed in {esc(ago(x.get('ts') or 0))} · seen {esc(ago(x.get('seen') or 0))}</span></div>"
        f"<button class='sm danger' onclick=\"revAct('revoke','{esc(x.get('id') or '')}')\">Sign out</button></div>"
        for x in reviewer_sessions(getattr(_req, "sess_id", ""))
    ) or "<div class='row2 none'><div class='t'><span>No other browser is signed in.</span></div></div>"
    return (
        "<h2 id='sec-reviewer'>Reviewer</h2><p class='meta'>Approvals need the passcode once per browser. Agents can read the pages but can't act.</p>"
        f"<div class='card'><div class='sub'>Other signed-in browsers</div>{rows}"
        "<div class='row2'><div class='t'><b>This browser</b><span>Signing out here sends you to the sign-in page.</span></div>"
        "<button class='sm' onclick=\"revAct('logout','')\">Sign out here</button></div></div>"
    )


REV_JS = (
    "<script>async function revAct(a,id){if(a==='pkdel'&&!confirm('Remove this passkey? It can no longer sign in or confirm an update.'))return;"
    "const r=await fetch(a==='pkdel'?'/api/passkey/remove':'/api/reviewer/'+a,{method:'POST',"
    "headers:{'Content-Type':'application/json'},body:JSON.stringify({id})});"
    "if(a==='logout')location.href='/login';else if(r.ok)location.reload()}</script>"
)


def login_tries_html() -> str:
    """Wrong passcode tries since the server started, shown at the top of /settings: it may need acting on."""
    if not reviewer_required() or not _login_seen["n"]:
        return ""
    return (f"<div class='card bad'><div class='row2'><div class='t'><b style='color:var(--no)'>{_login_seen['n']} wrong passcode "
            f"tr{'y' if _login_seen['n'] == 1 else 'ies'} since the server started</b><span>last from "
            f"{esc(_login_seen['ip'])} · {esc(ago(_login_seen['ts']))}. If that wasn't you, something on that "
            "device is guessing.</span></div></div></div>")


def passkeys_html() -> str:
    """Passkeys on /settings: the registered ones, and adding one from this browser when it can."""
    rows = "".join(
        f"<div class='row2'><div class='t'><b>{esc(k.get('label') or 'a passkey')}</b><span>{esc(k.get('rp') or '')} · "
        f"added {esc(ago(k.get('ts') or 0))} · {'used ' + esc(ago(k['used'])) if k.get('used') else 'not used yet'}</span></div>"
        f"<button class='sm danger' onclick=\"revAct('pkdel','{esc(k.get('id') or '')}')\">Remove</button></div>"
        for k in passkeys()
    ) or "<div class='row2 none'><div class='t'><span>No passkeys yet.</span></div></div>"
    host = getattr(_req, "pk_host", "")
    only = not passcode_login_allowed()
    if not passkey.available():
        add = ("<div class='row2 none'><div class='t'><span>Passkeys need the cryptography package on the server "
               "(the container has it). Until then the passcode is the only way in.</span></div></div>")
    elif host:
        if only:  # the passcode signs nothing in: an existing passkey confirms the new one
            add = ("<div class='row2'><div class='t'><b>Add a passkey from this device</b><span>Confirm with a passkey you already "
                   "have, then with this device's Face ID, fingerprint or PIN.</span><form id='pkf' class='inl'>"
                   "<button class='sm pri'>Add passkey</button></form><div id='pkm' class='meta'></div></div></div>"
                   "<script>document.getElementById('pkf').onsubmit=e=>{e.preventDefault();"
                   "pkAdd(null,document.getElementById('pkm'))}</script>")
        else:
            add = ("<div class='row2'><div class='t'><b>Add a passkey from this device</b><span>Enter the passcode, then confirm with "
                   "Face ID, a fingerprint or the device PIN.</span><form id='pkf' class='inl'>"
                   "<input id='pkp' type='password' autocomplete='current-password' placeholder='Passcode'>"
                   "<button class='sm pri'>Add passkey</button></form><div id='pkm' class='meta'></div></div></div>"
                   "<script>document.getElementById('pkf').onsubmit=e=>{e.preventDefault();"
                   "pkAdd(document.getElementById('pkp').value,document.getElementById('pkm'))}</script>")
    elif config.HOST_NAMES:
        links = ", ".join(f"<a href='https://{esc(h)}/settings'>https://{esc(h)}</a>" for h in sorted(config.HOST_NAMES))
        add = f"<div class='row2 none'><div class='t'><span>To add a passkey, open Settings at {links}.</span></div></div>"
    else:
        add = ("<div class='row2 none'><div class='t'><span>Passkeys need this inbox on an HTTPS name: put it behind a proxy, "
               "then list the name in <code>hostnames</code> and the proxy in <code>trusted_proxies</code>.</span></div></div>")
    mode = ""
    if reviewer_required() and passkeys():
        if only:
            mode = ("<div class='row2'><div class='t'><b>Sign in with passkeys only</b><span>Passcode sign-in is off: signing in, "
                    f"updating and rolling back need a passkey. The passcode is kept, so the hub stays protected. {esc(PASSCODE_BACK)}</span>"
                    "<div id='pkmm' class='meta'></div></div>"
                    + ("<button class='sm' onclick=\"pkMode(true,document.getElementById('pkmm'))\">Allow the passcode too</button>"
                       if host else "") + "</div>")
        else:
            mode = ("<div class='row2'><div class='t'><b>Sign in with the passcode or a passkey</b><span>Switch to passkeys only and "
                    "the passcode stops signing in or confirming updates (it stays set, so the hub stays protected). A passkey "
                    f"confirms the switch. {esc(PASSCODE_BACK)}</span><div id='pkmm' class='meta'></div></div>"
                    + ("<button class='sm' onclick=\"pkMode(false,document.getElementById('pkmm'))\">Sign in with passkeys only</button>"
                       if host else "") + "</div>")
        if not host:
            mode = mode.replace("<div id='pkmm'", "<span class='hint'>Open Settings on the HTTPS name to change this.</span><div id='pkmm'")
    return ("<h2 id='sec-passkeys'>Passkeys</h2><p class='meta'>Sign in, or confirm an update, with Face ID or a fingerprint "
            f"instead of typing the passcode.</p><div class='card'>{rows}{add}</div>"
            + (f"<h2>Sign-in mode</h2><div class='card'>{mode}</div>" if mode else ""))


def notify_html() -> str:
    """Settings -> Notifications: the devices that get a push when a card lands, and turning it on here."""
    head = ("<h2 id='sec-notify'>Notifications</h2><p class='meta'>A notification on your phone or computer when an agent "
            "puts a new card in the inbox. The push itself says only \"Hiroba, 1 new card\", because Web Push encryption "
            "is not safe against a quantum computer later.</p>")
    if config.DEV:
        return head + ("<div class='card'><div class='row2 none'><div class='t'><span>This is a dev hub: it sends no "
                       "notifications. The real inbox does.</span></div></div></div>")
    if not webpush.available():
        return head + ("<div class='card'><div class='row2 none'><div class='t'><span>Notifications need the "
                       "<code>cryptography</code> package on the server (the container has it).</span></div></div></div>")
    rows = "".join(
        f"<div class='row2'><div class='t'><b>{esc(x.get('label') or 'a device')}</b><span>on since {esc(ago(x.get('ts') or 0))} · "
        f"{'last sent ' + esc(ago(x['sent'])) if x.get('sent') else 'nothing sent yet'}"
        f"{' · ' + str(x['fails']) + ' failed' if x.get('fails') else ''}</span></div>"
        f"<button class='sm' onclick=\"pushAct('test','{esc(x.get('id') or '')}')\">Test</button>"
        f"<button class='sm danger' onclick=\"pushAct('remove','{esc(x.get('id') or '')}')\">Remove</button></div>"
        for x in push_subs()
    ) or "<div class='row2 none'><div class='t'><span>No device gets notifications yet.</span></div></div>"
    titles = ("<div class='row2'><div class='t'><b>Show card titles in notifications</b><span>After the notification arrives, "
              "this device fetches the card's title from the hub over HTTPS and shows it. Off: the notification stays generic "
              "and the hub gives no titles.</span></div>" + "<label class='sw2'><input type='checkbox' id='pusht' onchange='pushTitles(this)'"
              + (" checked" if load_settings()["push_titles"] else "") + "><span></span></label></div>")
    https = ", ".join(f"<a href='https://{esc(h)}/settings#sec-notify'>https://{esc(h)}</a>" for h in sorted(config.HOST_NAMES))
    where = (f"Open Settings at {https} to turn them on." if https else
             "They need this inbox on an HTTPS name (a proxy; ADMIN.md, \"Behind an HTTPS proxy\") or opened as localhost.")
    add = ("<div class='row2'><div class='t'><b>This device</b><span id='pushm'>Checking…</span></div>"
           "<button class='sm pri' id='pushon' hidden onclick='pushOn()'>Turn on here</button></div>")
    js = ("<script>const PJ={method:'POST',headers:{'Content-Type':'application/json'}};"
          "async function pushTitles(e){const m=document.getElementById('pushm');const r=await fetch('/api/settings',{...PJ,body:JSON.stringify({push_titles:e.checked})});"
          "if(!r.ok){e.checked=!e.checked;m.textContent='Not saved: '+await r.text()}}"
          "async function pushAct(a,id){if(a==='remove'&&!confirm('Stop notifications on this device?'))return;"
          "const r=await fetch('/api/push/'+a,{...PJ,body:JSON.stringify({id})});"
          "if(a==='test'){const o=r.ok?await r.json():{};document.getElementById('pushm').textContent=r.ok?(o.sent?'Test sent':'Not sent: the push service refused it'):await r.text()}else if(r.ok)location.reload()}"
          "function b64(s){s=s.replace(/-/g,'+').replace(/_/g,'/');s+='='.repeat((4-s.length%4)%4);return Uint8Array.from(atob(s),c=>c.charCodeAt(0))}"
          "async function pushOn(){const m=document.getElementById('pushm');try{"
          "const kr=await fetch('/api/push/key');if(!kr.ok){m.textContent=await kr.text();return}const key=(await kr.json()).key;"
          "const reg=await navigator.serviceWorker.register('/sw.js');await navigator.serviceWorker.ready;"
          "if(await Notification.requestPermission()!=='granted'){m.textContent='Notifications are blocked for this site: allow them in the browser or system settings.';return}"
          "let sub=await reg.pushManager.getSubscription();if(!sub)sub=await reg.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:b64(key)});"
          "const r=await fetch('/api/push/subscribe',{...PJ,body:JSON.stringify({subscription:sub.toJSON()})});"
          "m.textContent=r.ok?'On for this device':await r.text();if(r.ok)setTimeout(()=>location.reload(),700)}catch(e){m.textContent='Could not turn them on: '+e.message}}"
          "(async function(){const m=document.getElementById('pushm'),b=document.getElementById('pushon');"
          "const ios=/iPhone|iPad/.test(navigator.userAgent),app=matchMedia('(display-mode: standalone)').matches||navigator.standalone;"
          f"if(!window.isSecureContext){{m.innerHTML={json.dumps(where)};return}}"
          "if(!('serviceWorker' in navigator)||!('PushManager' in window)){m.textContent=ios&&!app?"
          "'On iPhone and iPad: Share, then Add to Home Screen, open Hiroba from there and turn them on.':'This browser has no Web Push.';return}"
          "const reg=await navigator.serviceWorker.getRegistration('/');const sub=reg&&await reg.pushManager.getSubscription();"
          "if(sub&&Notification.permission==='granted'){m.textContent='On for this device.';return}"
          "m.textContent='Off on this device.';b.hidden=false})()</script>")
    return head + f"<div class='card'>{titles}{rows}{add}</div>" + js


def lan_html() -> str:
    """The Other machines switch on Settings -> Machines: whether any machine but this one may reach the hub.
    The script (static/lan.js) posts the change; data-here says whether this page came from the hub's own machine."""
    on, here = lan_open(), bool(getattr(_req, "here", False))
    unset = not reviewer_required()
    notes = []
    if in_container():
        notes.append("This hub runs in a container: its own machine's browser and agents reach it from Docker's gateway, "
                     "which counts as another machine, so leave this on.")
    if on:
        notes.append("Another machine gets in only with an agent key (paired, or the shared token) or a browser signed in "
                     "with the reviewer's passcode or a passkey; allowed_ips in the config can narrow it to some addresses.")
        if unset:
            notes.append("<strong>Set a reviewer passcode:</strong> with none, no other machine's browser can open these pages; "
                         "agents with a key still work. See Settings, Reviewer.")
        if not here:
            notes.append("You are on another machine: turning this off cuts this browser off too, and only the hub's own "
                         "machine can turn it back on.")
    else:
        notes.append("Off: only this machine reaches the hub, by localhost, its own addresses and its own name. Every other "
                     "request gets 403, even with a paired key, the shared token or a sign-in.")
    ex = exposure()
    ignored = ("<span class='meta'><strong>allowed_macs in the config is ignored</strong> since 0.23.0: MACs aren't "
               "checked any more. List the machines' addresses in allowed_ips.</span>" if ex["ignored"] else "")
    if ex.get("spaces_open"):
        ignored += (f"<span class='meta'><strong>Warning: {esc(ex['spaces_open'])}.</strong> Set a reviewer passcode "
                    "(Settings → Reviewer) so only you read them.</span>")
    return (
        "<div id='lan'><div class='card'><div class='sub'>Other machines</div>"
        "<div class='row2'><div class='t'><b>Let other machines in</b>"
        "<span>Your phone, a second computer, another agent machine. This machine always reaches its own hub.</span>"
        f"<span class='meta'>{' '.join(notes)}</span><span id='lan-msg' class='meta' role='status'></span></div>"
        f"<label class='sw2'><input type='checkbox' id='lan-sw' data-here='{1 if here else 0}'{' checked' if on else ''}"
        " aria-label='Let other machines in'><span></span></label></div>"
        f"<div class='row2'><div class='t'><b>Exposure</b><span id='exposure'>{esc(ex['line'])}</span>{ignored}</div></div>"
        "</div></div>"
    )


def machines_html() -> str:
    """The Machines block on /settings: pending pairing requests, the PIN box, paired machines."""
    if config.DEV:
        return ("<div id='machines'><h2>Machines</h2><div class='card'><div class='row2 none'><div class='t'><span>This is a dev hub: "
                "agents talk to the real inbox, so nothing pairs here and no agent key works.</span></div></div></div></div>")
    spaces = (config.SPACES_CONF or {}).get("spaces") or {}
    # On a hub with spaces a key carries one: the machine asks for one, the reviewer approves it or picks another.
    asks = lambda p: (" · asks for " + (esc(p["space"]) if p.get("space") in spaces else f"{esc(p['space'])} (not a space here)" if p.get("space")
                                         else f"no space ({config.BASE_SPACE})")) if spaces else ""
    reqs = "".join(
        f"<div class='row2'><div class='t'><b>{esc(p['name'])}</b><span>wants to pair · {esc(p['ip'])}{asks(p)} · {esc(ago(p['ts']))}</span></div>"
        f"<button class='sm' onclick=\"pairAct('deny','{esc(p['id'])}','')\">Deny</button></div>"
        for p in pending_pairs()
    )
    waiting = (f"<div class='sub'>Waiting for your PIN</div>{reqs}" if reqs else
               "<div class='row2 none'><div class='t'><span>No machine is asking to pair right now.</span></div></div>")
    approve = (
        "<div class='row2'><div class='t'><b>Approve with the PIN</b><span>The machine shows it after <code>board.py pair</code>. "
        "Only approve a request you started yourself.</span>"
        "<form class='inl' onsubmit='pairApprove();return false'>"
        "<input type='text' id='pair-pin' inputmode='numeric' autocomplete='off' placeholder='123-456' aria-label='Pairing PIN'>"
        + ("<select id='pair-space' aria-label='Space of the new key'><option value=''>the space it asks for</option>"
           + "".join(f"<option value='{esc(k)}'>{esc(v['name'])} ({esc(k)})</option>" for k, v in spaces.items()) + "</select>"
           if spaces else "")
        + "<button class='sm pri'>Approve</button></form>"
        "<div id='pair-msg' class='meta'></div></div></div>"
    )
    rows = []
    for d in load_devices():
        seen = ("last seen " + ago(d["last_seen"])) if d.get("last_seen") else "not seen yet"
        paired = datetime.fromtimestamp(d.get("created", 0)).strftime("%Y-%m-%d")
        rows.append(
            f"<div class='row2'><div class='t'><b>{esc(d.get('name', ''))}</b><span>{esc(d.get('ip', ''))}"
            + (f" · space {esc(d.get('space') or config.BASE_SPACE)}" if spaces else "") + f" · paired {paired} · {esc(seen)}</span></div>"
            f"<button class='sm danger' onclick=\"pairAct('revoke','{esc(d.get('id', ''))}','{esc(d.get('name', ''))}')\">Revoke</button></div>"
        )
    devs = "".join(rows) or "<div class='row2 none'><div class='t'><span>No paired machines yet.</span></div></div>"
    shared = "is set" if config.TOKEN else "isn't set"
    # Pending requests and the PIN box come first on the page: they are the one thing here with a clock on it.
    return (
        "<div id='machines'><h2>Machines</h2><p class='meta'>To add an agent machine, turn on Other machines above, run "
        f"<code>board.py pair --url http://&lt;this inbox&gt;:{PORT}</code> on it, then type the PIN it shows here.</p>"
        f"<div class='card{' attn' if reqs else ''}'>{waiting}{approve}</div>"
        f"<div class='card'><div class='sub'>Paired machines</div>{devs}</div>"
        "<p class='meta'>A paired machine gets a key of its own (stored here only as a hash) and access from its address. "
        f"Revoking a machine cuts only its key. The shared token in the config file {shared}; it keeps working alongside paired keys.</p></div>"
    )


def features_html(st: dict) -> str:
    """Settings -> Features: the switches."""
    feats = "".join(
        f"<div class='row2'><div class='t'><b>{esc(lbl)}</b><span>{esc(help_)}</span></div>{_switch('features.' + k, st['features'][k])}</div>"
        for k, (lbl, help_, _) in FEATURES.items()
    ) + (
        "<div class='row2'><div class='t'><b>Prod go confirmation</b><span>A [go] card, and a decision whose Publish or go line pushes, merges or tags on main, needs Go, then Confirm prod go. "
        "Always on: agents treat only a confirmed go as authorization.</span></div>"
        + _switch("locked", True, True) + "</div>"
        + "<div class='row2'><div class='t'><b>Forget a session after N days without activity</b>"
        "<span>A session counts as live until it ends or stays silent this long. Then its id, name history and "
        "machine binding are dropped; the id is never reissued. 1 to 365 days.</span></div>"
        f"<input type='number' min='{FORGET_RANGE[0]}' max='{FORGET_RANGE[1]}' step='1' style='width:90px' "
        f"data-k='session_forget_days' value='{st['session_forget_days']}' aria-label='Days without activity'></div>"
    )
    return f"<h2 id='sec-features'>Features</h2><div class='card'>{feats}</div>"


def appearance_html(st: dict) -> str:
    """Settings -> Appearance: the logo colour."""
    cur_logo = st["appearance"]["logo"]
    swatches = "".join(
        f"<label class='swatch{' on' if c == cur_logo else ''}'><input type='radio' class='vh' name='logo' value='{c}'{' checked' if c == cur_logo else ''}>"
        f"<span class='tile' style='background:{p['paper']}'><img src='{logo.url('logo.svg', c)}' alt=''></span>"
        f"<b>{esc(p['label'])}</b></label>"
        for c, p in logo.PALETTE.items()
    )
    appearance = (
        "<h2 id='sec-appearance'>Appearance</h2><p class='meta'>The logo's colour: the menu logo, the browser tab icon, the "
        "Home Screen icon and the app's theme colour. A hub on the dev channel starts orange, any other cream.</p>"
        f"<div class='card'><div class='swatches' role='radiogroup' aria-label='Logo colour'>{swatches}</div></div>"
        "<p class='meta'>The menu logo and the tab icon change as soon as you save. iOS keeps a Home Screen app's icon "
        "until the app is removed: to see the new colour there, remove Hiroba from the Home Screen and add it again.</p>"
    )
    return appearance


def voice_html(st: dict) -> str:
    """Settings -> Voice."""
    v = st["voice"]
    tones = "".join(f"<option value='{k}'{' selected' if v['tone'] == k else ''}>{esc(t)}</option>" for k, t in TONES.items())
    voice = (
        "<label class='f'>Sender name in previews</label>"
        f"<input type='text' data-k='voice.sender' value='{esc(v['sender'])}' placeholder='e.g. your name as it shows in Slack'>"
        f"<label class='f'>Tone</label><select data-k='voice.tone'>{tones}</select>"
        "<label class='f'>Language</label>"
        f"<input type='text' data-k='voice.language' value='{esc(v['language'])}' placeholder='Default: the language of the conversation'>"
        "<label class='f'>Instructions for agents</label>"
        f"<textarea data-k='voice.instructions' rows='4' placeholder='e.g. no em dashes, no sign-off, link PRs, keep it under 3 lines'>{esc(v['instructions'])}</textarea>"
    )
    return f"<h2 id='sec-voice'>Voice</h2><div class='card' style='padding:6px 16px 14px'>{voice}</div>"


def platforms_html(st: dict) -> str:
    """Settings -> Platforms."""
    fmt_opts = lambda cur: "".join(f"<option value='{f}'{' selected' if f == cur else ''}>{f}</option>" for f in FORMATS)
    plats = ""
    for k, p in st["platforms"].items():
        ek = esc(k)
        plats += (
            f"<div class='plat{'' if p['enabled'] else ' off'}' data-p='{ek}'>"
            "<div class='ph'>"
            f"<input type='color' class='pc' data-k='platforms.{ek}.color' value='{esc(p['color'])}' title='Tab and chip color' aria-label='Color'>"
            f"<input type='text' class='pn' data-k='platforms.{ek}.label' value='{esc(p['label'])}' title='Name shown on the tab' aria-label='Name'>"
            f"<code class='pf' title='Folder agents write drafts in'>{ek}/</code>"
            f"{_switch('platforms.' + k + '.enabled', p['enabled'])}"
            + (f"<button class='pdel' onclick=\"removePlat('{ek}')\" title='Remove platform' aria-label='Remove {esc(p['label'])}'><svg width='15' height='15' viewBox='0 0 16 16' aria-hidden='true'><path d='M2.5 4h11M6 4V2.5h4V4M4 4l.7 9.5h6.6L12 4M6.8 6.5v4.5M9.2 6.5v4.5' fill='none' stroke='currentColor' stroke-width='1.4' stroke-linecap='round' stroke-linejoin='round'/></svg></button>"
               if k != FALLBACK_PLATFORM else "<span class='pdel'></span>")
            + "</div>"
            "<div class='pg'>"
            f"<label><span>Preview</span><select data-k='platforms.{ek}.format'>{fmt_opts(p['format'])}</select></label>"
            f"<label><span>Sends through</span><input type='text' data-k='platforms.{ek}.connection' value='{esc(p['connection'])}' "
            "placeholder='e.g. Slack MCP, gh CLI, SMTP'></label>"
            f"<label class='wide'><span>Notes for agents</span><input type='text' data-k='platforms.{ek}.notes' value='{esc(p['notes'])}' "
            "placeholder='Channels, recipients, formatting rules'></label></div>"
            + "</div>"
        )
    plats += (
        "<div class='plat add' id='addp'><div class='sub'>Add a platform</div><div class='ph'>"
        "<input type='color' class='pc' id='np-color' value='#0e7490' aria-label='Color'>"
        "<input type='text' class='pn' id='np-label' placeholder='Name, e.g. Discord' aria-label='Name'>"
        "<input type='text' class='pk' id='np-key' placeholder='folder' aria-label='Folder'>"
        f"<select id='np-format' aria-label='Preview'>{fmt_opts('markdown')}</select>"
        "<button class='sm pri' onclick='addPlat()'>Add</button></div></div>"
    )
    return ("<h2 id='sec-platforms'>Platforms</h2><p class='meta'>Every platform switched on gets its tab, name and color in the menu, ready before its first draft. "
            "Agents write its drafts in its folder. The inbox only reviews: the agent sends through the connection you name here, "
            "so a platform with no connection stays draft-only.</p>"
            f"<div class='card'>{plats}</div>"
            "<p class='meta'>Saved in <code>.review/settings.json</code>. Agents read it from <code>/api/settings</code> before writing a draft. "
            "Access rules (allowed devices, port) stay in the config file on this machine.</p>")


# The sections, grouped as the list shows them. Each is its own page, /settings/<slug>: a plain link, so the
# list works without JavaScript, the back gesture returns to it, and a reload stays in the section.
SET_GROUPS = (
    ("You", (("reviewer", "Reviewer"), ("passkeys", "Passkeys"), ("notifications", "Notifications"), ("appearance", "Appearance"))),
    ("This hub", (("machines", "Machines"), ("version", "Hub version"), ("features", "Features"))),
    ("Agents", (("voice", "Voice"), ("platforms", "Platforms"))),
)
SET_NAMES = {slug: name for _, rows in SET_GROUPS for slug, name in rows}
# The anchors of the old one-page tabs: /settings#sec-notify (the HTTPS-name hints, push taps, bookmarks) still lands there.
SET_ANCHORS = {"machines": "machines", "sec-update": "version", "sec-reviewer": "reviewer", "sec-passkeys": "passkeys",
               "sec-notify": "notifications", "sec-features": "features", "sec-voice": "voice",
               "sec-platforms": "platforms", "sec-appearance": "appearance"}
SET_SAVES = ("features", "voice", "platforms", "appearance")  # the sections the Save bar belongs to
SET_DEFAULT = "machines"


def _n(n: int, one: str, many: str = "") -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def section_summaries(st: dict) -> dict:
    """slug -> (one line about the section's state, whether it needs the reviewer). Cheap reads only."""
    out = {}
    # Machines
    if config.DEV:
        out["machines"] = (("Others in" if lan_open() else "Others out") + " · none pair on a dev hub", False)
    else:
        wait = len(pending_pairs())
        out["machines"] = (("Others in · " if lan_open() else "Others out · ") + _n(len(load_devices()), "machine")
                           + (f" · {wait} waiting for a PIN" if wait else ""), bool(wait))
    # Hub version
    us = status_view(update_status())
    if not us:
        out["version"] = ("Self-update isn't set up", False)
    else:
        run, lat = us["running"], us["latest"]
        ch = update_channel(us)
        sha7 = run.get("sha", "")[:7]
        newer = bool(lat.get("sha")) and lat.get("sha") != run.get("sha") and not (ch == "releases" and lat.get("fast_forward") is False)
        if ch == "releases":
            ver = _ver_label(run)
            tail = (" · updating…" if update_busy(us) else " · newer release" if newer else " · up to date" if lat else "")
        else:
            name = ("branch " + (us["branch"] if valid_branch(us.get("branch")) else "a branch")) if ch == "branch" else "main"
            ver = name + (f" @ {sha7}" if sha7 else "")
            tail = " · updating…" if update_busy(us) else " · newer on main" if newer and ch == "main" else " · newer on the branch" if newer else ""
        out["version"] = (ver + tail, newer)
    # Reviewer
    tries = _login_seen["n"] if reviewer_required() else 0
    if not reviewer_required():
        out["reviewer"] = ("Approvals aren't protected", True)
    else:
        out["reviewer"] = (_n(len(reviewer_sessions()), "browser") + " signed in" + (f" · {_n(tries, 'wrong try', 'wrong tries')}" if tries else ""), bool(tries))
    # Passkeys
    k = len(passkeys())
    pk = _n(k, "passkey") if k else "No passkeys"
    if reviewer_required() and k:
        pk += " · passcode on" if passcode_login_allowed() else " · passkeys only"
    out["passkeys"] = (pk, False)
    # Notifications
    if config.DEV:
        out["notifications"] = ("Off on a dev hub", False)
    elif not webpush.available():
        out["notifications"] = ("Needs the cryptography package", False)
    else:
        n = len(push_subs())
        out["notifications"] = ((f"On for {_n(n, 'device')}" if n else "Off"), False)
    out["features"] = (f"{sum(1 for v in st['features'].values() if v)} on", False)
    out["voice"] = (st["voice"]["tone"].title(), False)
    on = sum(1 for p in st["platforms"].values() if p["enabled"])
    total = len(st["platforms"])
    out["platforms"] = (_n(total, "platform") if on == total else f"{on} of {total} on", False)
    out["appearance"] = (logo.PALETTE.get(st["appearance"]["logo"], {}).get("label", ""), False)
    return out


def settings_list(current: str, sums: dict) -> str:
    """The grouped list of sections: a nav of links, a dot on those that need the reviewer, a chevron."""
    groups = ""
    for title, rows in SET_GROUPS:
        items = ""
        for slug, name in rows:
            text, attn = sums[slug]
            cur = " aria-current='page'" if slug == current else ""
            items += (f"<a class='srow{' attn' if attn else ''}' href='/settings/{slug}'{cur}>"
                      f"<span class='sx'><b class='sn'>{esc(name)}</b><span class='ss'>{esc(text)}</span></span>"
                      + ("<i class='sdot' aria-hidden='true'></i><span class='vh'>needs you</span>" if attn else "")
                      + "<i class='chev' aria-hidden='true'></i></a>")
        groups += f"<h2 class='sgh'>{esc(title)}</h2><div class='sgrp'>{items}</div>"
    return f"<nav class='slist' aria-label='Settings sections'><h1>Settings</h1>{groups}</nav>"


def _section_html(slug: str, st: dict) -> str:
    return {
        "machines": lambda: lan_html() + machines_html(), "version": update_html, "reviewer": lambda: reviewer_html() + REV_JS,
        "passkeys": lambda: passkeys_html() + REV_JS, "notifications": notify_html,
        "features": lambda: features_html(st), "voice": lambda: voice_html(st),
        "platforms": lambda: platforms_html(st), "appearance": lambda: appearance_html(st),
    }[slug]()


# The script every section carries (inside a function: nothing here may redeclare what app.js defines).
# A link with the old #sec-… hash goes to its section's page; the section's title takes focus; a section with
# unsaved edits asks before a link or the browser leaves it.
SET_JS = (
    "<script>(function(){const A=" + json.dumps(SET_ANCHORS) + ",CUR=document.querySelector('.set').dataset.sec||'';"
    "function jump(){const s=A[location.hash.slice(1)];if(s&&s!==CUR)location.replace('/settings/'+s)}"
    "jump();addEventListener('hashchange',jump);"
    "const t=CUR&&document.getElementById('stitle');if(t)t.focus({preventScroll:true});"
    "document.addEventListener('click',e=>{const a=e.target.closest&&e.target.closest('a[href]');"
    "if(!a||!window.SDIRTY||a.target||a.getAttribute('href')[0]==='#'||e.defaultPrevented)return;"
    "if(confirm('You have unsaved changes. Leave without saving?'))window.SDIRTY=false;else e.preventDefault()});"
    "addEventListener('beforeunload',e=>{if(window.SDIRTY){e.preventDefault();e.returnValue=''}})})()</script>"
)

# Only the sections with something to save carry these (and the Save bar).
SAVE_JS = (
    "<script>"
    "window.SDIRTY=false;function unsaved(){window.SDIRTY=true;document.getElementById('saved').textContent='Unsaved changes'}"
    "function collect(){const out={features:{},voice:{},platforms:{}};"
    "document.querySelectorAll('.set [data-k]').forEach(e=>{if(e.disabled)return;const k=e.dataset.k.split('.');"
    "const v=e.type==='checkbox'?e.checked:e.type==='number'?parseInt(e.value,10):e.value;if(k[0]==='platforms'){(out.platforms[k[1]]=out.platforms[k[1]]||{})[k[2]]=v}"
    "else if(k.length===1)out[k[0]]=v;else if(out[k[0]])out[k[0]][k[1]]=v});"
    "const lg=document.querySelector('input[name=logo]:checked');if(lg&&lg.dataset.changed)out.appearance={logo:lg.value};return out}"
    "async function saveOut(out){const r=await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(out)});"
    "document.getElementById('saved').textContent=r.ok?'Saved':'Error: '+await r.text();if(r.ok){window.SDIRTY=false;setTimeout(()=>location.reload(),500)}return r.ok}"
    "document.getElementById('save').addEventListener('click',()=>saveOut(collect()));"
    "document.querySelector('.set').addEventListener('input',e=>{if(e.target.dataset&&e.target.dataset.k)unsaved()});"
    "document.querySelectorAll('input[name=logo]').forEach(r=>r.addEventListener('change',()=>{r.dataset.changed='1';"
    "document.querySelectorAll('.swatch').forEach(l=>l.classList.toggle('on',l.contains(r)&&r.checked));unsaved()}));"
    "function addPlat(){const np=document.getElementById('np-label'),key=document.getElementById('np-key').value.trim().toLowerCase(),label=np.value.trim();"
    "if(!key||!label){document.getElementById('saved').textContent='Give the new platform a name and a folder';return}"
    "const out=collect();out.platforms[key]={label,color:document.getElementById('np-color').value,format:document.getElementById('np-format').value,enabled:true};saveOut(out)}"
    "const np=document.getElementById('np-label');if(np){"
    "np.addEventListener('input',e=>{const k=document.getElementById('np-key');"
    "if(!k.dataset.touched)k.value=e.target.value.toLowerCase().replace(/[^a-z0-9]+/g,'-').replace(/^-|-$/g,'')});"
    "document.getElementById('np-key').addEventListener('input',e=>e.target.dataset.touched='1')}"
    "function removePlat(k){if(!confirm('Remove this platform? Drafts already in its folder stay there. Add it back with the same folder to restore it.'))return;const out=collect();out.platforms[k]={remove:true};saveOut(out)}"
    "</script>"
)

def machines_js() -> str:
    """MACHINES_JS; on a hub with spaces the PIN form also sends the space picked for the key."""
    if not config.SPACES_CONF:
        return MACHINES_JS
    return MACHINES_JS.replace("JSON.stringify({pin})", "JSON.stringify({pin,space:document.getElementById('pair-space').value})", 1)


MACHINES_JS = (
    "<script>const J={method:'POST',headers:{'Content-Type':'application/json'}};"
    "async function pairApprove(){const pin=document.getElementById('pair-pin').value.trim();if(!pin)return;"
    "const r=await fetch('/api/pair/approve',{...J,body:JSON.stringify({pin})});const m=document.getElementById('pair-msg');"
    "if(r.ok){m.textContent='Paired '+(await r.json()).name;setTimeout(()=>location.reload(),800)}else m.textContent=await r.text()}"
    "async function pairAct(a,id,name){if(a==='revoke'&&!confirm('Revoke '+name+'? Its key stops working right away.'))return;"
    "const r=await fetch('/api/pair/'+a,{...J,body:JSON.stringify({id})});if(r.ok)location.reload()}"
    # New requests show up without a reload: swap only the Machines block and the list (its dot and count).
    "setInterval(async()=>{const p=document.getElementById('pair-pin');if(!p||document.activeElement===p||p.value)return;"
    "const d=new DOMParser().parseFromString(await (await fetch('/settings/machines')).text(),'text/html');"
    "for(const q of ['#machines','.slist']){const n=d.querySelector(q),o=document.querySelector(q);if(n&&o&&n.innerHTML!==o.innerHTML)o.replaceWith(n)}},5000);"
    "</script>"
)


def settings_page(slug: str = "") -> bytes:
    """/settings: the list of sections (and, on a wide screen, the default one beside it). /settings/<slug>: that section."""
    st = load_settings()
    here = slug or SET_DEFAULT  # what the pane shows; on a phone the bare /settings shows the list alone
    savebar = ("<div class='savebar'><button class='ok' id='save'>Save</button><span id='saved' class='meta'>"
               "Changes in this section save together.</span></div>") if here in SET_SAVES else ""
    body = (
        f"{_css('layout.css', 'settings.css')}{_js('passkey.js')}<div class='set lay {'sec' if slug else 'home'}' data-sec='{slug}'>"
        # An alert that needs acting on stays above the list.
        f"<div class='sattn'>{login_tries_html()}</div><div class='slay'>"
        + settings_list(here, section_summaries(st))
        + f"<section class='spane' aria-labelledby='stitle'><div class='spt'><a class='back' href='/settings' aria-label='Back to Settings'>Settings</a>"
        f"<h2 id='stitle' tabindex='-1'>{esc(SET_NAMES[here])}</h2></div>"
        f"<div class='tp' data-t='{here}'>{_section_html(here, st)}</div>{savebar}</section></div></div>"
        + SET_JS + (SAVE_JS if savebar else "") + (machines_js() + _js("lan.js") if here == "machines" else "")
    )
    return page("Settings", body, "settings", "", drafts())
