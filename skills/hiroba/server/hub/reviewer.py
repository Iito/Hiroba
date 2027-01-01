"""Reviewer sign-in: passcode, session cookies, wrong-try throttling, passkeys (WebAuthn) and reauth.
Layer: config -> net -> store -> messages -> pairing -> reviewer."""
from __future__ import annotations  # "dict | None" hints on Python 3.9

import hashlib
import hmac
import json
import os
import secrets
import threading
import time

import passkey  # passkey.py next to serve.py: WebAuthn checks
from hub import config
from hub.config import REVIEW
from hub.net import own_addresses
from hub.store import sha


# ---------- reviewer login: approvals need the reviewer, not just an allowed address ----------
# Agents run on the same machines as the reviewer's browser, so an allowed address alone would let
# an agent POST its own Accept, or save a rule on the Reference page. Once a passcode is set
# (`serve.py set-passcode`, typed on the server), every reviewer action needs a session cookie
# that only a browser that typed the passcode holds: HttpOnly, so no page script reads it, and
# SameSite=Lax. Not Strict: Strict holds the cookie back when the inbox is opened from a link in
# another app (a notification, Slack), so the page said "sign in" to a signed-in reviewer. Lax still
# keeps it off cross-site POSTs, and same_site() refuses those anyway; no GET changes anything.
# Reading stays open to allowed devices. With no passcode, nothing changes.

# "passcode_login": false is passkey-only mode: the passcode's hash stays (so reviewer_required() stays
# true and the gate stays closed) but it no longer signs in or confirms anything. set_passcode() clears it.
REVIEWER = REVIEW / "reviewer.json"  # {"passcode": "scrypt$...", "sessions": [{id, sha, label, ip, ts, seen}]}
REVIEWER_COOKIE = "di_review"
REVIEWER_TTL = 400 * 86400  # the longest a browser keeps a cookie
REVIEWER_PATHS = {"/api/decision", "/api/save", "/api/settings", "/api/say", "/api/takeover", "/api/pair/approve", "/api/pair/deny",
                  "/api/pair/revoke", "/api/reviewer/logout", "/api/reviewer/revoke", "/api/reviewer/passcode-login",
                  "/api/passkey/register/options", "/api/passkey/register", "/api/passkey/remove",
                  "/api/update/check", "/api/update/apply", "/api/update/rollback", "/api/update/branches", "/api/update/copy", "/api/update/channel", "/api/update/test",
                  "/api/push/subscribe", "/api/push/remove", "/api/push/test"}
_rev_lock = threading.Lock()
_login_fails: dict = {}  # address -> (wrong tries in a row, ts of the last one)
_login_seen = {"n": 0, "ts": 0, "ip": ""}  # every wrong try since start, for Settings: noticed, not just slowed
LOGIN_FREE, LOGIN_MAX_WAIT = 3, 900
PASSCODE_MIN = 12


def is_reviewer_path(path: str) -> bool:
    return path in REVIEWER_PATHS or path.startswith("/api/refui/")


def _hash_pass(pw: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    # macOS's /usr/bin/python3 is built on LibreSSL without scrypt: PBKDF2-SHA256 there.
    if not hasattr(hashlib, "scrypt"):
        h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 600_000, 32)
        return f"pbkdf2$600000${salt.hex()}${h.hex()}"
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${h.hex()}"


def _check_pass(pw: str, stored: str) -> bool:
    try:
        if stored.startswith("pbkdf2$"):
            _, it, salt, want = stored.split("$")
            got = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it), len(want) // 2)
        else:
            _, n, r, p, salt, want = stored.split("$")
            if not hasattr(hashlib, "scrypt"):
                return False  # set with a scrypt-capable Python; this one can't check it
            got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=len(want) // 2)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got.hex(), want)


def _rev_load() -> dict:
    try:
        d = json.loads(REVIEWER.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _rev_save(d: dict) -> None:
    REVIEW.mkdir(exist_ok=True)
    tmp = REVIEWER.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(d, indent=1))
    os.chmod(tmp, 0o600)
    os.replace(tmp, REVIEWER)


def reviewer_required() -> bool:
    """Whether a reviewer passcode is set. Only a genuinely missing file means "no passcode" (first
    run); any other problem reading it (unreadable, truncated, corrupt, not an object) fails CLOSED,
    so a damaged reviewer.json can't silently drop the gate and let approvals through unauthenticated."""
    try:
        d = json.loads(REVIEWER.read_text())
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return True if not isinstance(d, dict) else bool(d.get("passcode"))


def set_passcode(pw: str) -> None:
    """New passcode; every signed-in browser has to sign in again. Passkeys stay. Passcode sign-in turns
    back on if passkey-only mode had switched it off: the way back in when every passkey is lost."""
    with _rev_lock:
        d = _rev_load()
        _rev_save({"passcode": _hash_pass(pw), "sessions": [], "passkeys": d.get("passkeys", []),
                   **({"user_id": d["user_id"]} if d.get("user_id") else {})})


def _cookie_token(header: str) -> str:
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == REVIEWER_COOKIE:
            return v
    return ""


def reviewer_session(cookie_header: str, ip: str = "") -> dict | None:
    tok = _cookie_token(cookie_header)
    if not tok:
        return None
    want = sha(tok.encode())
    with _rev_lock:
        d = _rev_load()
        for s in d.get("sessions", []):
            if hmac.compare_digest(s.get("sha", ""), want) and time.time() - s.get("ts", 0) < REVIEWER_TTL:
                if time.time() - s.get("seen", 0) > 3600:  # last seen, without a write on every click
                    s["seen"], s["ip"] = int(time.time()), ip or s.get("ip", "")
                    _rev_save(d)
                return dict(s)
    return None


def _login_key(ip: str) -> str:
    # The server's own addresses are one sender: whatever runs on this machine.
    return "this machine" if ip in own_addresses() else ip


def login_wait(ip: str) -> int:
    """Seconds this address must wait before its next try: none for the first few wrong ones, then
    doubling up to 15 minutes, so guessing gets about 100 tries a day per address. Per address, never
    global, so nobody can lock the reviewer out from elsewhere; a try made while waiting isn't
    checked and doesn't extend the wait."""
    n, last = _login_fails.get(_login_key(ip), (0, 0.0))
    if n < LOGIN_FREE:
        return 0
    return max(0, int(last + min(2 ** (n - LOGIN_FREE), LOGIN_MAX_WAIT) - time.time() + 0.999))


def _wrong_try(ip: str, what: str = "passcode") -> None:
    k = _login_key(ip)
    _login_fails[k] = (_login_fails.get(k, (0, 0.0))[0] + 1, time.time())
    _login_seen.update(n=_login_seen["n"] + 1, ts=int(time.time()), ip=ip)
    print(f"reviewer sign-in: wrong {what} from {ip}", flush=True)


def _check_passcode(d: dict, pw: str, ip: str) -> tuple:
    """Under _rev_lock: ("ok", ""), ("wrong", ""), ("wait", seconds), ("unset", "") or ("disabled", "")."""
    if d.get("passcode") and d.get("passcode_login") is False:
        return "disabled", ""  # passkey-only: the passcode is kept as the gate but signs nothing in
    wait = login_wait(ip)
    if wait:
        return "wait", wait
    if not d.get("passcode"):
        return "unset", ""
    if not _check_pass(pw, d["passcode"]):
        _wrong_try(ip)
        return "wrong", ""
    _login_fails.pop(_login_key(ip), None)
    return "ok", ""


def _new_session(d: dict, ip: str, label: str, how: str) -> str:
    tok = secrets.token_urlsafe(32)
    now = int(time.time())
    d.setdefault("sessions", []).append({"id": secrets.token_hex(4), "sha": sha(tok.encode()), "label": label[:80],
                                         "ip": ip, "ts": now, "seen": now, "how": how})
    _rev_save(d)
    return tok


def reviewer_login(pw: str, ip: str, label: str) -> tuple:
    """(status, token or seconds to wait): "ok", "wrong", "wait", "unset" or "disabled" (passkey-only)."""
    with _rev_lock:
        d = _rev_load()
        st, extra = _check_passcode(d, pw, ip)
        return (st, extra) if st != "ok" else ("ok", _new_session(d, ip, label, "passcode"))


# ---------- passkeys: sign in with Face ID or a fingerprint instead of typing the passcode ----------
# A passkey belongs to a host name served over HTTPS (browsers refuse them on plain http or a bare IP),
# so they work only on names listed in `hostnames`, reached through a trusted proxy that says https.
# Adding one needs a signed-in browser and the passcode again, so a stolen session can't plant its own
# passkey. The passcode stays as the way back in if every device with a passkey is lost.

_challenges: dict = {}  # challenge -> (ts, purpose, host)
CHALLENGE_TTL, CHALLENGE_MAX = 300, 200


def _new_challenge(purpose: str, host: str) -> str:
    now = time.time()
    with _rev_lock:
        for k in [k for k, v in _challenges.items() if now - v[0] > CHALLENGE_TTL]:
            del _challenges[k]
        if len(_challenges) >= CHALLENGE_MAX:  # a flood of requests can't grow memory
            del _challenges[min(_challenges, key=lambda k: _challenges[k][0])]
        ch = passkey.b64u(secrets.token_bytes(32))
        _challenges[ch] = (now, purpose, host)
        return ch


def _take_challenge(client_data: bytes, purpose: str, host: str) -> str:
    """The challenge the browser signed, if this server issued it for this purpose and host; used once."""
    try:
        ch = str(json.loads(client_data).get("challenge", ""))
    except (ValueError, AttributeError):
        return ""
    with _rev_lock:
        hit = _challenges.pop(ch, None)
    if not hit or time.time() - hit[0] > CHALLENGE_TTL or hit[1] != purpose or hit[2] != host:
        return ""
    return ch


def passkey_host(host: str) -> str:
    """The host name a passkey can belong to here, or "" (an IP, an unlisted name)."""
    name = host.strip().lower().rsplit(":", 1)[0] if not host.strip().startswith("[") else ""
    return name if name in config.HOST_NAMES else ""


def passkeys(rp_id: str = "") -> list:
    return [k for k in _rev_load().get("passkeys", []) if not rp_id or k.get("rp") == rp_id]


def passkey_register_options(host: str) -> dict:
    rp = passkey_host(host)
    with _rev_lock:
        d = _rev_load()
        if not d.get("user_id"):
            d["user_id"] = passkey.b64u(secrets.token_bytes(16))
            _rev_save(d)
    return {"challenge": _new_challenge("create", rp), "rp": {"id": rp, "name": "Hiroba"},
            "user": {"id": d["user_id"], "name": "reviewer", "displayName": f"Reviewer ({rp})"},
            "pubKeyCredParams": [{"type": "public-key", "alg": passkey.ES256}, {"type": "public-key", "alg": passkey.RS256}],
            "authenticatorSelection": {"residentKey": "required", "userVerification": "required"},
            "excludeCredentials": [{"type": "public-key", "id": k["id"]} for k in passkeys(rp)],
            "attestation": "none", "timeout": CHALLENGE_TTL * 1000}


def passkey_add(host: str, body: dict, label: str) -> dict:
    rp = passkey_host(host)
    cd = passkey.unb64u(body.get("clientDataJSON", ""))
    ch = _take_challenge(cd, "create", rp)
    if not ch:
        raise passkey.PasskeyError("this request expired; try again")
    k = passkey.register(cd, passkey.unb64u(body.get("attestationObject", "")), ch, f"https://{host.strip().lower()}", rp)
    with _rev_lock:
        d = _rev_load()
        if any(x.get("id") == k["id"] for x in d.get("passkeys", [])):
            raise passkey.PasskeyError("this passkey is already added")
        k.update(rp=rp, label=label[:80], ts=int(time.time()), used=0)
        d.setdefault("passkeys", []).append(k)
        _rev_save(d)
    return k


def passkey_login_options(host: str) -> dict:
    rp = passkey_host(host)
    return {"challenge": _new_challenge("get", rp), "rpId": rp, "userVerification": "required",
            "allowCredentials": [], "timeout": CHALLENGE_TTL * 1000}


def passkey_login(host: str, body: dict, ip: str, label: str) -> tuple:
    """Like reviewer_login: (status, token or seconds or reason)."""
    st, extra = passkey_assert(host, body, ip)
    if st != "ok":
        return st, extra
    with _rev_lock:
        d = _rev_load()
        _login_fails.pop(_login_key(ip), None)
        return "ok", _new_session(d, ip, f"{label} (passkey)", "passkey")


def passkey_assert(host: str, body: dict, ip: str) -> tuple:
    """Check a passkey assertion (sign-in, or confirming an action): ("ok", key id) or a failure
    like reviewer_login's. Counts as a wrong try when it fails, and records the key's use."""
    wait = login_wait(ip)
    if wait:
        return "wait", wait
    if not reviewer_required():
        return "unset", ""
    rp = passkey_host(host)
    try:
        cd = passkey.unb64u(body.get("clientDataJSON", ""))
        ch = _take_challenge(cd, "get", rp)
        if not ch:
            return "expired", "this request expired; try again"
        cred = str(body.get("id") or "")
        stored = next((k for k in passkeys(rp) if hmac.compare_digest(k.get("id", ""), cred)), None)
        if stored is None:
            _wrong_try(ip, "passkey")
            return "wrong", "This passkey isn't registered here (it may have been removed)."
        count = passkey.verify(stored, cd, passkey.unb64u(body.get("authenticatorData", "")),
                               passkey.unb64u(body.get("signature", "")), ch, f"https://{host.strip().lower()}", rp)
    except passkey.PasskeyError as e:
        _wrong_try(ip, "passkey")
        return "wrong", f"Passkey refused: {e}."
    with _rev_lock:
        d = _rev_load()
        for k in d.get("passkeys", []):
            if k.get("id") == stored["id"]:
                k["count"], k["used"] = count, int(time.time())
        _rev_save(d)
        _login_fails.pop(_login_key(ip), None)
    return "ok", stored["id"]


def passcode_login_allowed() -> bool:
    """False only in passkey-only mode (a passcode is set and "passcode_login" is false)."""
    d = _rev_load()
    return not (d.get("passcode") and d.get("passcode_login") is False)


PASSCODE_BACK = "On the server, serve.py set-passcode turns passcode sign-in back on."


def set_passcode_login(allowed: bool, keep_id: str = "") -> None:
    """Passkey-only mode on or off. Never deletes the passcode: no passcode would mean an open hub.
    Turning passcode sign-in off needs a passkey to exist, or nothing could sign in."""
    with _rev_lock:
        d = _rev_load()
        if not d.get("passcode"):
            raise passkey.PasskeyError("no passcode is set")
        if not allowed and not d.get("passkeys"):
            raise passkey.PasskeyError("add a passkey first: without one nothing could sign in")
        if allowed:
            d.pop("passcode_login", None)
        else:
            d["passcode_login"] = False
            # A browser that got in with the passcode must not stay in once the passcode stops signing
            # in: keep passkey sign-ins, and the browser that just confirmed this switch with a passkey.
            d["sessions"] = [s for s in d.get("sessions", []) if s.get("how") == "passkey" or (keep_id and s.get("id") == keep_id)]
        _rev_save(d)


def passkey_remove(key_id: str) -> bool:
    with _rev_lock:
        d = _rev_load()
        keep = [k for k in d.get("passkeys", []) if k.get("id") != key_id]
        if len(keep) == len(d.get("passkeys", [])):
            return False
        if not keep and d.get("passcode") and d.get("passcode_login") is False:
            raise passkey.PasskeyError("this is the last passkey and passcode sign-in is off, so removing it would lock you out. "
                                       "Allow the passcode again first")
        d["passkeys"] = keep
        _rev_save(d)
        return True


def reviewer_drop(session_id: str) -> bool:
    with _rev_lock:
        d = _rev_load()
        keep = [s for s in d.get("sessions", []) if s.get("id") != session_id]
        if len(keep) == len(d.get("sessions", [])):
            return False
        d["sessions"] = keep
        _rev_save(d)
        return True


def reviewer_sessions(skip_id: str = "") -> list:
    """The signed-in browsers; skip_id leaves out one (the caller's own, shown on its own row)."""
    return [{k: s.get(k) for k in ("id", "label", "ip", "ts", "seen")} for s in _rev_load().get("sessions", [])
            if not skip_id or s.get("id") != skip_id]


def device_label(ua: str) -> str:
    ua = ua or ""
    os_ = next((n for k, n in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Mac OS X", "Mac"),
                               ("Windows", "Windows"), ("Linux", "Linux")) if k in ua), "a device")
    br = next((n for k, n in (("Edg/", "Edge"), ("Firefox/", "Firefox"), ("CriOS", "Chrome"), ("Chrome/", "Chrome"),
                              ("Safari/", "Safari")) if k in ua), "a browser")
    return f"{br} on {os_}"


def reauth(body: dict, host: str, ip: str) -> tuple:
    """The passcode again, or a fresh passkey assertion, for actions that run new code."""
    if not reviewer_required():
        return "unset", "Set a reviewer passcode first."
    if not isinstance(body.get("assertion"), dict) and not passcode_login_allowed():
        return "disabled", "Passcode sign-in is off: confirm with a passkey. " + PASSCODE_BACK
    if isinstance(body.get("assertion"), dict):
        if not passkey_host(host):
            return "wrong", "Passkeys work only on the inbox's HTTPS name."
        st, extra = passkey_assert(host, body["assertion"], ip)
        return st, extra if st != "ok" else ""
    with _rev_lock:
        st, wait = _check_passcode(_rev_load(), str(body.get("passcode") or ""), ip)
    return ("wait", wait) if st == "wait" else (st, "Wrong passcode." if st == "wrong" else "")


def passkey_required(body: dict, host: str, ip: str) -> tuple:
    """Like reauth, but only a passkey assertion counts, even when the passcode would be accepted."""
    if not isinstance(body.get("assertion"), dict):
        return "wrong", "Confirm with a passkey."
    return reauth(body, host, ip)
