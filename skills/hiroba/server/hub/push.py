"""Web Push: VAPID keys, subscriptions, sending, and the watcher that announces new cards.
Layer: config -> store -> push. card_notice reads load_settings from hub.settings and the card parsers from hub.drafts (bottom imports)."""
from __future__ import annotations  # "dict | None" hints on Python 3.9

import json
import os
import secrets
import threading
import time
import urllib.parse
from pathlib import Path

import webpush  # webpush.py next to serve.py: the same module object serve.py and the tests see
from hub import config
from hub.config import REVIEW, ROOT, STOPPING, _set, _setting
from hub.store import visible




# ---------- notifications: tell the reviewer's phone a card is waiting ----------
# Web Push (webpush.py): a browser that signed in turns it on in Settings -> Notifications, which
# registers /sw.js and hands the hub a push subscription. A watcher notices new cards and sends one
# encrypted message per batch; the push service sees only ciphertext. Needs `cryptography` and a
# secure origin (the HTTPS name, or localhost): what passkeys need too.

PUSH = REVIEW / "push.json"  # {"subs": [{id, endpoint, p256dh, auth, label, ts, sent, fails}], "seen": [rel, ...]}
VAPID = REVIEW / "vapid.json"  # the hub's own push key pair, made on first use, mode 600
PUSH_HOSTS = tuple(_set(_setting("push_hosts", [])))  # push services beyond webpush.PUSH_HOSTS
PUSH_SUBJECT = _setting("push_subject", "https://github.com/Iito/Hiroba")  # who to contact about our pushes
PUSH_EVERY = 5.0
PUSH_SKIP = ("backlog/",)  # task notes, not something waiting on the reviewer
_push_lock = threading.Lock()


def _json_load(path: Path, default):
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, type(default)) else default
    except (OSError, ValueError):
        return default


def _json_save_private(path: Path, d) -> None:
    REVIEW.mkdir(exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(d, indent=1))
    os.replace(tmp, path)


def push_keys() -> dict:
    if config.DEV:  # never make vapid.json on a dev hub
        raise RuntimeError("dev hub: notifications are off")
    with _push_lock:
        k = _json_load(VAPID, {})
        if not (k.get("private") and k.get("public")):
            k = webpush.new_keys()
            _json_save_private(VAPID, k)
        return k


def push_subs() -> list:
    return _json_load(PUSH, {}).get("subs", [])


def push_subscribe(sub: dict, label: str) -> dict:
    clean = webpush.check_subscription(sub, PUSH_HOSTS)
    with _push_lock:
        d = _json_load(PUSH, {})
        subs = [x for x in d.get("subs", []) if x.get("endpoint") != clean["endpoint"]][-19:]  # at most 20 devices
        rec = {"id": secrets.token_hex(4), **clean, "label": label[:80], "ts": int(time.time()), "sent": 0, "fails": 0}
        d["subs"] = subs + [rec]
        if "seen" not in d:  # the first device: what's waiting now isn't news
            d["seen"] = sorted(_card_paths())
        _json_save_private(PUSH, d)
        return rec


def push_remove(sub_id: str) -> bool:
    with _push_lock:
        d = _json_load(PUSH, {})
        keep = [x for x in d.get("subs", []) if x.get("id") != sub_id]
        if len(keep) == len(d.get("subs", [])):
            return False
        d["subs"] = keep
        _json_save_private(PUSH, d)
        return True


def push_send(message: dict, only: str = "") -> dict:
    """Send to every subscribed device (or one): {"sent": n, "gone": n, "failed": n}. A device the push
    service says is gone (404/410) is dropped; one that fails 10 times in a row too."""
    if config.DEV:
        return {"sent": 0, "gone": 0, "failed": 0}
    keys, out = push_keys(), {"sent": 0, "gone": 0, "failed": 0}
    results = {}
    for sub in push_subs():
        if only and sub.get("id") != only:
            continue
        try:
            results[sub["id"]] = webpush.send(sub, message, keys, PUSH_SUBJECT, extra_hosts=PUSH_HOSTS)
        except (webpush.PushError, KeyError, ValueError) as e:
            print(f"push: not sent to {sub.get('label')}: {e}", flush=True)
            results[sub.get("id")] = -1
    with _push_lock:
        d = _json_load(PUSH, {})
        keep = []
        for sub in d.get("subs", []):
            code = results.get(sub.get("id"))
            if code is None:
                keep.append(sub)
            elif 200 <= code < 300:
                sub.update(sent=int(time.time()), fails=0)
                out["sent"] += 1
                keep.append(sub)
            elif code in (404, 410):
                out["gone"] += 1
                print(f"push: {sub.get('label')} unsubscribed (push service said {code}); dropped", flush=True)
            else:
                sub["fails"] = sub.get("fails", 0) + 1
                out["failed"] += 1
                print(f"push: {sub.get('label')} failed ({code or 'unreachable'})", flush=True)
                if sub["fails"] < 10:
                    keep.append(sub)
        d["subs"] = keep
        _json_save_private(PUSH, d)
    return out


def _card_paths() -> set:
    return {f.relative_to(ROOT).as_posix() for f in ROOT.rglob("*.md")
            if visible(f) and not f.relative_to(ROOT).as_posix().startswith(PUSH_SKIP)}


def _card_label(plat: str, rel: str) -> str:
    """"Findings · 2 high" or "Report · 1 question": what a findings card or report is, and what in it needs a look."""
    try:
        text = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    if plat == "findings":
        high = sum(1 for f in parse_findings(text) if f["severity"] == "high")
        return "Findings" + (f" · {high} high" if high else "")
    n = len(parse_report(text)["questions"]["groups"])
    return "Report" + (f" · {n} question{'s' if n != 1 else ''}" if n else "")


def card_notice(new: list, batch: str = "") -> dict:
    """What goes through the push service: a count and generic words, nothing from a card. Web Push's
    payload encryption (RFC 8291) is P-256 ECDH, which a quantum attacker could break after the fact, so no
    title, path or label may ride in it. The service worker fetches the details over the hub's own TLS.
    "more" tells the worker whether to ask (the titles setting); "id" is a random batch id the worker hands back,
    so a late push never shows a later batch's titles. Neither is derived from a card."""
    n = len(new)
    return {"title": "Hiroba", "body": f"{n} new card{'s' if n != 1 else ''}", "url": "/", "tag": "hiroba-card",
            "more": bool(load_settings().get("push_titles", True)), "id": batch}


def card_detail(new: list, total: int = 0) -> dict:
    """What the notification says once the worker has the details: the card's title for one, a count and the first few for several."""
    names = [Path(r).stem for r in sorted(new)]
    total = max(total, len(new))  # the batch may have been longer than the paths kept
    if total == 1:
        plat = Path(new[0]).parts[0] if len(Path(new[0]).parts) > 1 else ""
        label = "Decision" if plat == "decisions" else (load_settings()["platforms"].get(plat, {}).get("label") or plat or "Draft")
        if card_type(plat):
            label = _card_label(plat, new[0])
        return {"title": f"Hiroba · {label}", "body": names[0][:180], "url": "/" + urllib.parse.quote(new[0]), "tag": "hiroba-card"}
    return {"title": f"Hiroba · {total} new cards", "body": ", ".join(names[:4])[:180] + ("…" if total > 4 else ""),
            "url": "/", "tag": "hiroba-card"}


def push_latest(batch: str = "", keep=None) -> dict:
    """What the service worker fetches after a push: the details of the cards last announced, over the hub's own
    connection. {} when the reviewer chose never to show titles, when the batch id is not the latest (a late push must
    not show a later batch), or when nothing is left to show. `keep`, when given, says which cards the asking browser may
    see (over plain HTTP, none of a sealed space's: hub/handler's card_sealed)."""
    if not load_settings().get("push_titles", True):
        return {}
    rec = _json_load(PUSH, {}).get("last", {})
    if not isinstance(rec, dict) or not batch or rec.get("id") != batch:
        return {}
    last = [r for r in rec.get("paths", []) if isinstance(r, str) and (ROOT / r).is_file() and (keep is None or keep(r))]
    return card_detail(last, int(rec.get("total") or 0)) if last else {}


def push_watch_once() -> list:
    """One pass of the watcher: the new cards it announced (and now counts as seen)."""
    if config.DEV or not push_subs():
        return []
    now = _card_paths()
    batch = secrets.token_hex(8)
    with _push_lock:
        d = _json_load(PUSH, {})
        seen = set(d.get("seen", []))
        new = sorted(now - seen)
        if sorted(now) != d.get("seen"):  # write only on a change: an idle pass every 5 s must not touch the disk
            d["seen"] = sorted(now)  # deleted cards drop out, so the list never grows past what exists
            if new:  # what /api/push/latest answers with; saved in the write this pass makes anyway
                d["last"] = {"id": batch, "total": len(new), "paths": new[:20]}
            _json_save_private(PUSH, d)
    if new:
        push_send(card_notice(new, batch))
    return new


def push_watcher() -> None:
    if config.DEV:
        return
    while not STOPPING.is_set():
        try:
            push_watch_once()
        except Exception as e:  # a full disk or an odd file must not stop the watcher
            print(f"push watcher: {type(e).__name__}: {e}", flush=True)
        STOPPING.wait(PUSH_EVERY)


# Upward name (push is below settings): bound at the end so the import cycle resolves, only called at run time.
from hub.drafts import parse_findings, parse_report  # noqa: E402
from hub.settings import card_type, load_settings  # noqa: E402
