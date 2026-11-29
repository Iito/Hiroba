"""The sign-in page."""
from __future__ import annotations  # "list | None" hints on Python 3.9

from hub import config
from hub.reviewer import passkeys
from hub.pages.base import _js, esc, page


def login_page(signed_in: bool, required: bool, pk_host: str = "", https: bool = False) -> bytes:
    """pk_host: the passkey host name this request came in on (if any); https: whether it came over HTTPS."""
    if not required:
        body = ("<h1>Sign in</h1><div class='empty'>No reviewer passcode is set, so approvals only check the device's "
                "address. Set one on the server: <code>python3 serve.py set-passcode</code> (in the container: "
                "<code>docker exec -it hiroba python3 /app/serve.py set-passcode</code>).</div>")
    elif signed_in:
        body = "<h1>Sign in</h1><div class='empty'>This browser is signed in. <a href='/'>Back to Today</a></div>"
    else:
        pk = ""
        if pk_host and https and passkeys(pk_host):
            pk = ("<button id='pkb' style='margin:14px 0 4px'>Sign in with a passkey</button>"
                  "<div class='meta'>Or use the passcode:</div>")
        elif config.HOST_NAMES and any(passkeys(h) for h in config.HOST_NAMES):
            pk = "".join(f"<div class='meta'>Passkeys work at <a href='https://{esc(h)}/login'>https://{esc(h)}</a>.</div>"
                         for h in sorted(config.HOST_NAMES) if passkeys(h))
        body = (
            "<h1>Sign in</h1><div class='meta'>Approvals need the reviewer's passcode, once per browser.</div>" + pk +
            "<form id='lf' style='display:flex;gap:8px;margin:14px 0;max-width:420px'>"
            "<input id='pc' type='password' autocomplete='current-password' placeholder='Passcode' "
            "style='flex:1;font:inherit;padding:8px 10px;border:1px solid var(--line);border-radius:8px'>"
            "<button>Sign in</button></form><div id='lm' class='meta'></div>"
            f"{_js('passkey.js')}<script>const lm=document.getElementById('lm'),pkb=document.getElementById('pkb');"
            "if(pkb)pkb.onclick=()=>pkLogin(lm);else document.getElementById('pc').focus();"
            "document.getElementById('lf').onsubmit=async e=>{e.preventDefault();"
            "const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({passcode:document.getElementById('pc').value})});"
            "if(r.ok){location.href='/'}else{lm.textContent=await r.text();"
            "document.getElementById('pc').value=''}}</script>"
        )
    return page("Sign in", body, active="", banner=False)
