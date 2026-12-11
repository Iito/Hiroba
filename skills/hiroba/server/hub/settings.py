"""Reviewer settings as data: load, clean and save settings.json, the forget window, features, voice and
platform tables. The pages stay in serve.py.
Layer: config -> store -> settings."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import hashlib
import json
import os
import re

import ids
from hub import config, logo
from hub.config import (AUTO_COLORS, COLOR, FALLBACK_PLATFORM, FORMATS, PLATFORM_DEFS, PLATFORM_KEY, REVIEW, ROOT,
                        LATE_FOLDERS, SYSTEM_FOLDERS)
from hub.store import visible


# Reviewer preferences, edited on /settings and read by agents from GET /api/settings. Network access
# (allowed MACs/IPs, host, port) is deliberately NOT here: it stays in the config file on this machine.
# The one exception is "other_machines" (lan_open below): whether any machine but this one may reach the hub.
SETTINGS = REVIEW / "settings.json"
FEATURES = {
    "board": ("Sessions board", "The Sessions page and menu entry: what each agent session is doing.", True),
    "feed": ("Recent clicks", "Your last clicks on the Inbox, with a tick once the card's session picked them up.", True),
    "claims": ("Card claims", "Which session holds which card, on the board and the Inbox lane.", True),
    "backlog": ("Backlog", "The ready-backlog table on the Sessions page.", True),
    "prompts": ("Show last prompts", "Each session's last prompt on the board. Off by default: every allowed device can read it.", False),
    "messages": ("Agent messages", "What sessions say to each other (board.py send), on the Sessions page. Every allowed device can read them.", True),
    "history": ("Version history", "Every version of a draft, and what changed since your last click.", True),
    "reference": ("Reference", "The Reference page: the facts, rules and decisions agents look up (needs database_url).", True),
    "listening_banner": ("No-agent banner", "The banner shown while no agent is waiting for clicks.", True),
    "metrics": ("Wait-time metrics", "Log when cards, clicks and messages are seen and picked up, to .review/metrics.jsonl: "
                "ids and times only, never text. Off stops the logging; board.py metrics still reads what is there.", True),
}
TONES = {
    "persona": "Write as me, using my voice/persona skill if there is one",
    "concise": "Short and direct, no filler",
    "friendly": "Warm and casual",
    "formal": "Polite and formal",
    "custom": "Only the instructions below",
}


FORGET_RANGE = (1, 365)


def _forget_days_of(v) -> int | None:
    """session_forget_days as a whole number of days in range, else None. A bool is not a number here."""
    if isinstance(v, bool) or not isinstance(v, int) or not FORGET_RANGE[0] <= v <= FORGET_RANGE[1]:
        return None
    return v


_FORGET: list = [None, ids.FORGET_DAYS]  # [file signature, days]: read the settings file only when it changed


def forget_days() -> int:
    """session_forget_days: a session counts as live until it ended or was silent this many days, and
    its id, name history and binding are purged after as many days with no sign of life."""
    try:
        st = SETTINGS.stat()
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        sig = None
    if _FORGET[0] != sig or sig is None:
        _FORGET[0] = sig
        got = _forget_days_of(_read_json(SETTINGS).get("session_forget_days")) if sig else None
        _FORGET[1] = got or ids.FORGET_DAYS
    return _FORGET[1]


def default_logo() -> str:
    """The logo colour nobody chose: orange on a dev hub, cream on any other."""
    return logo.DEV_DEFAULT if config.DEV else logo.DEFAULT


def logo_colour() -> str:
    """appearance.logo: the saved colour when it is in the palette, else the hub type's default."""
    got = (_read_json(SETTINGS).get("appearance") or {}).get("logo")
    return got if isinstance(got, str) and got in logo.PALETTE else default_logo()


def lan_default() -> bool:
    """Whether "Other machines" starts on for a hub that never saved a choice. On when the hub already lets
    other machines in, so the update cuts nobody off: allowed_ips (or the old allowed_macs), a shared
    token, a trusted proxy, a paired machine, a host that listens beyond this machine, or a hub in a container (its
    own machine's requests arrive from the Docker gateway, which counts as another machine). Off otherwise."""
    from hub import update
    from hub.pairing import load_devices
    if (update.in_container() or config.ALLOW_FROM or config.LEGACY_ALLOWLIST or config.TOKEN
            or config.TRUSTED_PROXIES):
        return True
    if config.HOST_EXPLICIT.lower() not in ("", "127.0.0.1", "::1", "localhost"):
        return True
    return bool(load_devices())


def lan_open() -> bool:
    """Whether machines other than this one may be admitted at all (then the allowlist, pairing, token, proxy
    and passcode rules decide). Read from settings.json on every call, so flipping it needs no restart:
    the saved choice, else lan_default()."""
    saved = _read_json(SETTINGS)
    saved = saved.get("other_machines") if isinstance(saved, dict) else None
    return saved if isinstance(saved, bool) else lan_default()


def migrate_lan() -> None:
    """At start: write the choice down once, so a hub that let other machines in keeps doing so even after
    the allowlist, token or last paired machine is later removed, and a fresh hub stays closed even after one
    of them is added to the config. Never overwrites a saved choice."""
    try:
        saved = json.loads(SETTINGS.read_text())
    except FileNotFoundError:
        saved = {}
    except (OSError, ValueError):
        return  # unreadable or damaged: never overwrite the reviewer's settings; lan_open() falls back to the default
    if isinstance(saved, dict) and not isinstance(saved.get("other_machines"), bool):
        saved["other_machines"] = lan_default()
        save_settings(saved)


def default_settings() -> dict:
    return {
        "session_forget_days": ids.FORGET_DAYS,
        "push_titles": True,
        "appearance": {"logo": default_logo()},
        "features": {k: v[2] for k, v in FEATURES.items()},
        "voice": {"sender": "", "tone": "persona", "language": "", "instructions": ""},
        "platforms": {k: {"label": v[0], "color": v[1], "format": v[2], "enabled": v[3], "connection": "", "notes": "", "custom": False}
                      for k, v in PLATFORM_DEFS.items()},
    }


def load_settings() -> dict:
    out = default_settings()
    saved = _read_json(SETTINGS)
    out["other_machines"] = lan_open()
    out["session_forget_days"] = _forget_days_of(saved.get("session_forget_days")) or ids.FORGET_DAYS
    out["appearance"]["logo"] = logo_colour()
    if isinstance(saved.get("push_titles"), bool):
        out["push_titles"] = saved["push_titles"]
    for k in out["features"]:
        if isinstance(saved.get("features", {}).get(k), bool):
            out["features"][k] = saved["features"][k]
    for k in out["voice"]:
        v = saved.get("voice", {}).get(k)
        if isinstance(v, str):
            out["voice"][k] = v
    if out["voice"]["tone"] not in TONES:
        out["voice"]["tone"] = "persona"
    for k, got in (saved.get("platforms") or {}).items():
        if not isinstance(got, dict) or not PLATFORM_KEY.match(k) or (k in SYSTEM_FOLDERS and k not in LATE_FOLDERS):
            continue
        if k in LATE_FOLDERS:
            _note_late(k)
        if got.get("removed") is True:  # a built-in the reviewer removed; the defaults would bring it back
            if k != FALLBACK_PLATFORM:
                out["platforms"].pop(k, None)
            continue
        if k not in out["platforms"]:  # one the reviewer added
            out["platforms"][k] = {"label": k.title(), "color": auto_color(k), "format": "text", "enabled": True,
                                   "connection": "", "notes": "", "custom": True}
        _apply_platform(out["platforms"][k], got, strict=False)
    return out


_LATE_LOGGED: set = set()


def _note_late(key: str) -> None:
    """A user platform keyed like a system folder added later keeps its label and color; say so once."""
    if key not in _LATE_LOGGED:
        _LATE_LOGGED.add(key)
        print(f"settings: platform '{key}' is now also a system folder; keeping its label and color", flush=True)


def auto_color(key: str) -> str:
    return AUTO_COLORS[int(hashlib.sha256(key.encode()).hexdigest(), 16) % len(AUTO_COLORS)]


def _apply_platform(cur: dict, got: dict, strict: bool) -> None:
    """Copy valid fields of `got` into a platform's settings; with strict, a bad field raises ValueError."""
    for f, val in got.items():
        ok = (
            (f == "enabled" and isinstance(val, bool))
            or (f in ("connection", "notes") and isinstance(val, str))
            or (f == "label" and isinstance(val, str) and 0 < len(val.strip()) <= 40)
            or (f == "color" and isinstance(val, str) and bool(COLOR.match(val)))
            or (f == "format" and val in FORMATS)
        )
        if ok:
            cur[f] = val.strip()[:500] if isinstance(val, str) else val
        elif strict and f not in ("custom", "remove"):
            raise ValueError(f"bad field {f}")


def platform_table(st: dict | None = None) -> dict:
    """Every folder the inbox knows: configured platforms (enabled or not), the system queues, and any
    other folder on disk. key -> {label, color, format, enabled, system}."""
    st = st or load_settings()
    out = {k: {"label": v["label"], "color": v["color"], "format": v["format"], "enabled": v["enabled"], "system": False}
           for k, v in st["platforms"].items()}
    for k, (lbl, color) in SYSTEM_FOLDERS.items():
        mine = st["platforms"].get(k) if k in LATE_FOLDERS else None
        if mine:
            lbl, color = mine["label"], mine["color"]
        out[k] = {"label": lbl, "color": color, "format": "markdown", "enabled": True, "system": True}
    try:
        on_disk = [p.name for p in ROOT.iterdir() if p.is_dir() and visible(p)]
    except OSError:
        on_disk = []
    for k in on_disk:
        out.setdefault(k, {"label": k.replace("-", " ").title(), "color": auto_color(k), "format": "text", "enabled": True, "system": False})
    return out


def card_type(folder: str) -> str:
    """"findings" or "reports" when a card's folder is that type, else "". A user platform configured under that
    key keeps its cards as plain drafts (Accept, Reject), exactly as before the type existed."""
    return folder if folder in LATE_FOLDERS and folder not in load_settings()["platforms"] else ""


def pinfo(key: str) -> tuple:
    """(label, color) for a platform folder, for chips and tabs."""
    t = platform_table().get(key)
    return (t["label"], t["color"]) if t else ((key.title() or "Other"), auto_color(key or "other"))


def feature(name: str) -> bool:
    return load_settings()["features"].get(name, True)


def clean_settings(body) -> dict:
    """Validate a settings POST: known keys only, bounded strings. Raises ValueError."""
    if not isinstance(body, dict):
        raise ValueError("settings must be an object")
    cur = load_settings()
    removed = {k for k in PLATFORM_DEFS if k not in cur["platforms"]}
    app = body.get("appearance", {})
    if not isinstance(app, dict) or set(app) - {"logo"} or ("logo" in app and not (isinstance(app["logo"], str) and app["logo"] in logo.PALETTE)):
        raise ValueError("appearance.logo must be one of: " + ", ".join(logo.PALETTE))
    if "logo" in app:
        cur["appearance"]["logo"] = app["logo"]
    if "other_machines" in body:
        if not isinstance(body["other_machines"], bool):
            raise ValueError("other_machines must be true or false")
        cur["other_machines"] = body["other_machines"]
    if "push_titles" in body:
        if not isinstance(body["push_titles"], bool):
            raise ValueError("push_titles must be true or false")
        cur["push_titles"] = body["push_titles"]
    if "session_forget_days" in body:
        days = _forget_days_of(body["session_forget_days"])
        if days is None:
            raise ValueError(f"session_forget_days must be a whole number of days from {FORGET_RANGE[0]} to {FORGET_RANGE[1]}")
        cur["session_forget_days"] = days
    for k, v in (body.get("features") or {}).items():
        if k not in FEATURES or not isinstance(v, bool):
            raise ValueError(f"unknown feature {k}")
        cur["features"][k] = v
    for k, v in (body.get("voice") or {}).items():
        if k not in cur["voice"] or not isinstance(v, str):
            raise ValueError(f"unknown voice field {k}")
        cur["voice"][k] = v[:2000]
    if cur["voice"]["tone"] not in TONES:
        raise ValueError("unknown tone")
    for k, v in (body.get("platforms") or {}).items():
        if not isinstance(v, dict) or not PLATFORM_KEY.match(k) or (k in SYSTEM_FOLDERS and not (k in LATE_FOLDERS and k in cur["platforms"])):
            raise ValueError(f"bad platform {k}")
        if v.get("remove") is True:
            if k == FALLBACK_PLATFORM:
                raise ValueError(f"{k} catches drafts with no platform: switch it off instead")
            cur["platforms"].pop(k, None)
            if k in PLATFORM_DEFS:
                removed.add(k)
            continue
        removed.discard(k)
        if k not in cur["platforms"] and k in PLATFORM_DEFS:  # adding a removed built-in back: its defaults return
            cur["platforms"][k] = dict(default_settings()["platforms"][k])
        elif k not in cur["platforms"]:  # adding one
            cur["platforms"][k] = {"label": k.title(), "color": auto_color(k), "format": "text", "enabled": True,
                                   "connection": "", "notes": "", "custom": True}
        try:
            _apply_platform(cur["platforms"][k], v, strict=True)
        except ValueError as e:
            raise ValueError(f"{k}: {e}") from None
    for k in removed:
        cur["platforms"][k] = {"removed": True}
    if "logo" not in app and "logo" not in (_read_json(SETTINGS).get("appearance") or {}):
        del cur["appearance"]  # never chosen: stays the hub type's default (a dev hub may run on a copy of prod's settings)
    return cur


def save_settings(new: dict) -> None:
    REVIEW.mkdir(exist_ok=True)
    tmp = SETTINGS.with_suffix(".tmp")
    tmp.write_text(json.dumps(new, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(SETTINGS)


def exposure() -> dict:
    """Who can reach this hub and how they prove who they are, for Settings → Machines and board.py doctor."""
    from hub import reviewer
    from hub.pairing import load_devices
    if not lan_open():
        reach = "this machine only"
    elif config.ALLOW_FROM:
        reach = "the addresses in allowed_ips"
    else:
        reach = "any address that reaches the port"
    if not reviewer.reviewer_required():
        sign_in = "no passcode set, so only this machine's browser"
    else:
        has_pk = any(reviewer.passkeys(h) for h in config.HOST_NAMES)
        sign_in = ("passkeys only" if not reviewer.passcode_login_allowed()
                   else "passcode and passkeys" if has_pk else "passcode")
    paired = 0 if config.DEV else len(load_devices())
    keys = [f"{paired} paired machine{'s' if paired != 1 else ''}"] + (["a shared token"] if config.TOKEN and not config.DEV else [])
    https = bool(config.TRUSTED_PROXIES and config.HOST_NAMES)
    line = (f"Reachable from {reach} · sign-in: {sign_in} · agent keys: {' and '.join(keys)}"
            + (" · HTTPS through the proxy" if https else " · no HTTPS proxy"))
    # Spaces keep a personal key out of work, but with no passcode the Reference page trusts any browser here, and an
    # agent here can pass for one: say so wherever exposure is shown (Settings, board.py doctor, the start log).
    spaces_open = bool(config.SPACES_CONF) and not reviewer.reviewer_required()
    return {"reach": reach, "sign_in": sign_in, "paired": paired, "shared_token": bool(config.TOKEN) and not config.DEV,
            "https": https, "ignored": list(config.LEGACY_ALLOWLIST), "line": line,
            **({"spaces_open": SPACES_OPEN} if spaces_open else {})}


SPACES_OPEN = "spaces are on and this hub has no passcode: any process on this machine can read every space"


def settings_api(encryption: bool = False) -> dict:
    """What an agent reads before writing a draft: voice, enabled platforms and how to send there; and the hub's
    exposure, for board.py doctor. `encryption`: the caller is the signed-in reviewer or on the hub's own machine, and
    also gets the key source and its state."""
    from hub import refs
    st = load_settings()
    enc = refs.lock_status() if encryption else None  # its key source and state, for doctor (never a key)
    return {
        "exposure": exposure(),
        **({"encryption": enc} if enc is not None else {}),
        **st,
        "tone_text": TONES[st["voice"]["tone"]],
        "platform_info": {k: {"label": v["label"], "color": v["color"], "format": v["format"], "folder": k + "/"}
                          for k, v in st["platforms"].items()},
        "enabled_platforms": [k for k, v in st["platforms"].items() if v["enabled"]],
    }


# Upward name (settings is below sessions, which imports feature and forget_days from here): bound at the end so
# the import cycle resolves; only called at run time, never at import.
from hub.sessions import _read_json  # noqa: E402
