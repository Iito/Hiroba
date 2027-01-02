#!/usr/bin/env python3
"""Session board CLI: what each agent session works on, and leases on cards/tasks.

  board.py status --as NAME --task "..." [--card PATH] [--point "..."]... [--blocker "..."] [--clear-blocker] [--summary "..."]
  board.py claim CARD --as NAME [--ttl 2h] [--note "..."]   # exit 1 if someone else holds it
  board.py release CARD --as NAME
  board.py list
  board.py send --as NAME --to NAME|* "text" [--re ID] [--urgent]   # message another session, or everyone
  board.py signal --as NAME                                 # counts only: what waits for you (pending, urgent, waking)
  board.py inbox --as NAME [--wait [SECONDS]] [--json]      # your new messages; --wait blocks until one lands
  board.py wait --as NAME [--timeout S] [--clicks-only]    # block until a click on your card or a message for you
  board.py pair --url http://HOST:8790 [--name NAME]        # get this machine its own key: enter the PIN on /settings
  board.py key status|migrate|forget                        # where that key lives (the OS secret store), never the key
  board.py image FILE [--alt TEXT]                          # an image for a card: prints the Markdown line that shows it
  board.py post FILE|- --platform P --title T [--as NAME] [--overwrite]   # post a card through the hub, with the key
  board.py metrics [--days 30] [--json]                     # wait times: card to click, click to pickup... (the reviewer's)
  board.py settings [--json]                                # the reviewer's voice, platforms (how each is sent), features

Files live under <root>/.sessions (status) and <root>/.claims (leases); the inbox's /board page
reads them together with the heartbeats hooks/session-heartbeat.sh writes. <root> comes from
HIROBA_ROOT or ~/.config/hiroba/config.json, as serve.py reads it.

Remote mode: with a url (HIROBA_URL, or "url" in config.json) and this machine's key (HIROBA_TOKEN, else the
OS secret store, see keystore.py), every command goes to that inbox over HTTP instead, so agents on other machines
share the same board. The core functions take the root explicitly so serve.py serves them too: one
implementation for local agents (files) and remote ones (HTTP).
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import stat
import sys

if sys.version_info < (3, 12):  # before anything that needs a newer Python, so an old one gets this and not a traceback
    sys.exit("board.py needs Python 3.12 or newer; this is Python %d.%d. On a Mac: brew install python@3.13, then make sure Homebrew's python3 comes first in PATH." % sys.version_info[:2])
import threading
import time
from pathlib import Path

import sessionlog  # sessionlog.py next to this file: per-session history events
import ids  # ids.py next to this file: session ids, resolved on the files when there is no hub URL
import keystore  # keystore.py next to this file: this machine's agent key, in the OS secret store
import localbus  # localbus.py next to this file: this machine's sessions message each other while the hub is unreachable
import metricslog  # metricslog.py next to this file: wait-time metrics (ids and times only)


def _config_path() -> Path:
    return Path(os.environ.get("HIROBA_CONFIG", "~/.config/hiroba/config.json")).expanduser()


def _config() -> dict:
    """The config file, or {} when it is missing, unreadable, not JSON or not a JSON object
    (`board.py doctor` tells those apart)."""
    try:
        cfg = json.loads(_config_path().read_text())
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


class _config_locked:
    """<config.json>.lock held (flock) across a read-modify-write of config.json: mark_https_only, here and in the
    hooks, takes the same lock, so neither drops the other's change. Without flock (or a folder it can't write) it
    holds nothing."""

    def __enter__(self):
        self.fd = None
        try:
            import fcntl
            p = os.path.realpath(_config_path())
            os.makedirs(os.path.dirname(p), exist_ok=True)
            self.fd = os.open(p + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX)
        except (ImportError, OSError):
            if self.fd is not None:
                os.close(self.fd)
            self.fd = None
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)


def _root() -> Path:
    return Path(os.environ.get("HIROBA_ROOT") or _config().get("root") or "~/Documents/drafts").expanduser()


# ---------- shared core (also used by serve.py) ----------

def card_id(root: Path, card: str, from_cwd: bool = True) -> str:
    """A card as a path relative to root. The CLI resolves it against the cwd; the server
    gets root-relative strings from remote agents and must not resolve against its own cwd."""
    card = card.strip()
    p = Path(card).expanduser()
    if from_cwd or p.is_absolute():
        try:
            return str(p.resolve().relative_to(root.resolve()))
        except ValueError:
            pass
    return card.lstrip("/")


CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def claim_file(root: Path, rel: str, space: str = "") -> Path:
    # Hashed name: a card string never becomes a path, so it can't escape .claims. On a hub with spaces a space other
    # than the base keeps its claims apart (the hub passes `space`), so a claim of one space can't be found from a space
    # that can't see it. Its name hashes a NUL and then the JSON of [space, card]: a card has no control character
    # (claim and release refuse one), so no card of the base, which hashes the card alone, can name another space's file.
    key = "\0" + json.dumps([space, rel], ensure_ascii=False) if space else rel
    return root / ".claims" / (hashlib.sha1(key.encode()).hexdigest()[:16] + ".json")


def card_ok(rel: str) -> str:
    """rel, or ValueError for a card with a control character (it could name another space's claim file)."""
    if CONTROL.search(rel):
        raise ValueError("a card has no control characters")
    return rel


def ttl_seconds(s: str) -> int:
    m = re.fullmatch(r"(\d+)([mh]?)", str(s))
    if not m:
        raise ValueError(f"bad ttl {s!r}, use e.g. 30m or 2h")
    return int(m[1]) * (3600 if m[2] in ("h", "") else 60)


def read(p: Path) -> dict:
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def write(p: Path, d: dict) -> None:
    # pid + thread id: the server writes from several threads of one process.
    tmp = p.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1))
    tmp.replace(p)


def _survivor(root: Path, who: str) -> str:
    """The id whose log gets the event: `who`, or the session it was folded into. "" for an id the
    registry does not know (forgotten, purged): nothing is written for it, so a log is never recreated."""
    try:
        rec = ids.get(root, who)
    except ids.IdError:
        rec = None
    return rec["id"] if rec else ""


def set_status(root: Path, who: str, task: str | None = None, card: str | None = None, points=(),
               blocker: str | None = None, clear_blocker: bool = False, from_cwd: bool = True,
               sid: str | None = None, label: str | None = None, summary: str | None = None) -> dict:
    """Save a session's status. `who` is its hub id: the file is .sessions/by-id/<who>.json."""
    d_ = root / ".sessions" / "by-id"
    d_.mkdir(parents=True, exist_ok=True)
    f = d_ / (re.sub(r"[^\w.-]", "_", who) + ".json")
    d = read(f)
    now = int(time.time())
    evs = []   # history events, written once the status file is
    if task and task != d.get("task"):
        d["task"], d["task_since"], d["points"] = task, now, []
        evs.append(("task", task))
    if card is not None:
        d["card"] = card_id(root, card, from_cwd) if card else ""
    pts = d.setdefault("points", [])
    for p in points or []:
        pts.append({"ts": now, "text": p[:300]})
        evs.append(("point", p))
    d["points"] = pts[-5:]
    was_blocked = bool(d.get("blocker"))
    if blocker:
        if blocker[:300] != d.get("blocker"):
            d["blocker_since"] = now  # when this blocker was first reported, not the last status call
            evs.append(("blocker", blocker))
        d["blocker"] = blocker[:300]
    if clear_blocker:
        if d.get("blocker"):
            evs.append(("unblock", ""))
        d.pop("blocker", None)
        d.pop("blocker_since", None)
    if sid:  # ties the status to the session's heartbeat
        d["sid"] = sid
    d.update(id=who, name=label or who, ts=now)
    write(f, d)
    if was_blocked != bool(d.get("blocker")):  # metrics: only the change, never the blocker's text
        metricslog.log(root, "session.blocker", now, session=_survivor(root, who) or who,
                       state="set" if d.get("blocker") else "cleared")
    if summary:   # meta + the `summary` event, written once here for the hub and the local CLI alike
        sessionlog.set_summary(root, _survivor(root, who), summary, now=now)
    if evs:
        sid_ = _survivor(root, who)
        for t, text in evs:
            sessionlog.append(root, sid_, t, now=now, **({"text": text} if text else {}))
    return d


def claim(root: Path, card: str, who: str, ttl: int = 7200, note: str = "", from_cwd: bool = True,
          label: str | None = None, aka=(), space: str = "", reads=()) -> tuple:
    """(True, claim) if the session `who` (its hub id) holds the card now; (False, current claim) if
    someone else does. A claim is mine when its owner_id is `who`, or, for one written before ids
    (no owner_id), when its owner is a name in `aka`. On a hub with spaces the hub passes the
    session's `space` ("" for the base) and the spaces it `reads` (the base as ""): the claim is kept
    in its space, and a live claim of any of those spaces holds the card."""
    rel = card_ok(card_id(root, card, from_cwd))
    (root / ".claims").mkdir(parents=True, exist_ok=True)
    f = claim_file(root, rel, space)
    now = int(time.time())
    new = {"card": rel, "owner": label or who, "owner_id": who, "since": now, "expires": now + ttl, "note": note or ""}
    if space:
        new["space"] = space
    # Read, decide and write under the registry's file lock (shared by the hub and every CLI on this
    # machine), and write by rename: two sessions claiming at once can't both be told they hold it.
    with ids._lock(root):
        cur = read(f) if f.exists() else {}
        if f.exists() and not cur:
            return False, {"card": rel, "owner": "?", "note": "unreadable claim file"}
        mine = bool(cur) and (cur.get("owner_id") == who if cur.get("owner_id") else cur.get("owner") in aka)
        refused = cur if cur and not mine and cur.get("expires", 0) >= now else None
        for sp in () if refused else reads:  # a space this one reads: its live claim holds the card here too, and says who
            other = read(claim_file(root, rel, sp))
            if other and other.get("owner_id") != who and other.get("expires", 0) >= now:
                refused = other
                break
        if refused is None:
            if mine:
                new["since"] = cur.get("since", now)
            if metricslog.is_card(root, rel) or (mine and cur.get("is_card") is True):
                new["is_card"] = True  # metrics: its release or expiry is named by the card even once the file is gone
            write(f, new)
    # Metrics after the lock is let go, naming a card path or else only a salted hash of the key.
    what = metricslog.claim_target(root, rel, True if new.get("is_card") else None)
    gone_what = metricslog.claim_target(root, rel, True if cur.get("is_card") is True else None)
    if refused is not None:
        metricslog.log(root, "claim.refused", now, session=who, holder=refused.get("owner_id") or "", since=refused.get("since"),
                       **(gone_what if refused is cur else metricslog.claim_target(root, rel, True if refused.get("is_card") is True else None)))
        return False, refused
    if cur and not mine and isinstance(cur.get("expires"), (int, float)):   # taken over: it ran out at its expiry
        metricslog.log(root, "claim.expired", cur["expires"], session=cur.get("owner_id") or "", since=cur.get("since"),
                       **gone_what)
    if not mine:   # a renewal of my own claim is not news
        sessionlog.append(root, _survivor(root, who), "claim", now=now, card=rel, ttl=ttl)
        metricslog.log(root, "claim.taken", now, session=who, ttl=ttl, since=now, **what)
    return True, new


def release(root: Path, card: str, who: str, from_cwd: bool = True, aka=(), space: str = "", reads=()) -> tuple:
    """("released" | "not_claimed" | "held", claim). `space` and `reads` as for claim: a session releases
    only its own space's claim, and is told "held" for a live one of a space it reads."""
    rel = card_ok(card_id(root, card, from_cwd))
    f = claim_file(root, rel, space)
    with ids._lock(root):
        cur = read(f)
        if not cur:
            now = time.time()
            other = next((c for c in (read(claim_file(root, rel, sp)) for sp in reads)
                          if c and c.get("owner_id") != who and c.get("expires", 0) >= now), None)
            return ("held", other) if other else ("not_claimed", {})
        if not (cur.get("owner_id") == who if cur.get("owner_id") else cur.get("owner") in aka):
            return "held", cur
        f.unlink()
    sessionlog.append(root, _survivor(root, who), "release", card=cur.get("card") or rel)
    metricslog.log(root, "claim.released", session=who, since=cur.get("since"), **metricslog.claim_target(root, cur.get("card") or rel, True if cur.get("is_card") is True else None))
    return "released", cur


def snapshot(root: Path) -> dict:
    """Raw board data, the shape /api/board returns: `sessions` (a flat list with ids), `beats` and
    `stats` keyed by name (the id when there is none), and live claims. Built from the files; it
    registers nothing and moves nothing, so a heartbeat or a name-keyed status the hub has not synced
    yet shows up under its name, with no id."""
    now = time.time()
    beats, stats, flat = {}, {}, []
    seen_sids = set()
    for rec in ids.load(root)["sessions"].values():
        if rec.get("merged"):
            continue
        b, s = ids.beat_of(root, rec), read(root / ".sessions" / "by-id" / f"{rec['id']}.json")
        if not b and not s:
            continue
        key = rec.get("name") or rec["id"]
        if b:
            seen_sids.add(b.get("sid"))
            if b.get("ts", 0) >= beats.get(key, {}).get("ts", 0):
                beats[key] = {**b, "id": rec["id"]}
        if s and s.get("ts", 0) >= stats.get(key, {}).get("ts", 0):
            stats[key] = {**s, "id": rec["id"]}
        pub = ids.public(root, rec, now)
        flat.append({"id": rec["id"], "name": rec.get("name", ""), "names": pub["names"], "host": rec.get("host", ""),
                     "kind": rec.get("kind", ""), "state": pub["state"], "was": pub["was"], "aka": pub["aka"],
                     "listening": None, "task": s.get("task", ""), "card": s.get("card", ""),
                     "blocker": s.get("blocker", ""), "ts": b.get("ts") or s.get("ts") or 0, "beat_ts": b.get("ts") or 0})
    for f in (root / ".sessions").glob("*.json"):  # a heartbeat the hub has not given an id yet
        d = read(f)
        key = d.get("name") or d.get("sid", "")[:8]
        if key and d.get("ts", 0) > beats.get(key, {}).get("ts", 0) and d.get("sid") not in seen_sids:
            beats[key] = d
    for f in (root / ".sessions" / "by-name").glob("*.json"):  # a status an old board.py wrote by name
        d = read(f)
        if d.get("name") and d["name"] not in stats:
            stats[d["name"]] = d
    claims = [c for c in (read(f) for f in (root / ".claims").glob("*.json")) if c.get("expires", 0) > now]
    return {"sessions": flat, "beats": beats, "stats": stats, "claims": claims, "now": now}


def format_list(data: dict) -> str:
    """One line per session, then the claims. An answer with `sessions` (a hub with ids) lists them by
    id; an answer without (a 0.13 hub) prints as 0.13 did."""
    now = time.time()
    lines = []
    if "sessions" in data:
        for x in sorted(data["sessions"], key=lambda x: (x.get("name") or x["id"], x["id"])):
            ts = x.get("ts") or 0
            if x.get("state") == "ended" or now - ts >= 86400:
                continue
            who = f"{x['id']} {x['name']}" if x.get("name") else x["id"]
            # No heartbeat (a session registered by hand or by name): its state is unknown, as in 0.13.
            beating = x.get("beat_ts") or ("beat_ts" not in x and x.get("state"))
            state = f"{x.get('state') or '?'} {int((now - ts) / 60)}m" if beating else "?"
            lines.append(f"{who}: {state} | {x.get('task') or '-'}"
                         + (f" | card {x['card']}" if x.get("card") else "")
                         + (f" | BLOCKED: {x['blocker']}" if x.get("blocker") else "")
                         + (f" | was {x['was']}" if x.get("was") else ""))
        # whatever the hub holds with no id yet prints as it always did
        data = {**data, "beats": {n: b for n, b in data.get("beats", {}).items() if not b.get("id")},
                "stats": {n: s for n, s in data.get("stats", {}).items() if not s.get("id")}}
    beats = {n: b for n, b in data.get("beats", {}).items()
             if b.get("state") != "ended" and now - b.get("ts", 0) < 86400}
    stats = data.get("stats", {})
    for n in sorted(set(beats) | set(stats)):
        b, s = beats.get(n, {}), stats.get(n, {})
        age = int((now - b["ts"]) / 60) if b else None
        lines.append(f"{n}: {b.get('state', '?')}" + (f" {age}m" if age is not None else "") + f" | {s.get('task', '-')}"
                     + (f" | card {s['card']}" if s.get("card") else "") + (f" | BLOCKED: {s['blocker']}" if s.get("blocker") else ""))
    for c in data.get("claims", []):
        if c.get("expires", 0) > now:
            lines.append(f"claim: {c['card']} -> {c['owner']}" + (f" ({c['owner_id']})" if c.get("owner_id") else "")
                         + f" until {_hhmm(c['expires'])}")
    return "\n".join(lines)


def _hhmm(ts) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def held_msg(cur: dict) -> str:
    return (f"held by {cur.get('owner')}" + (f" ({cur['owner_id']})" if cur.get("owner_id") else "")
            + f" until {_hhmm(cur.get('expires', 0))}"
            + (f" ({cur['note']})" if cur.get("note") else "") + ". Team up with them instead.")


# ---------- remote mode: the same commands over the inbox's HTTP API ----------

def remote() -> tuple:
    """(url, token). A url (HIROBA_URL, or "url" in config.json) means the inbox runs on
    another machine: every command goes over HTTP instead of touching local files. The token is the key of the
    space this session works in (space_key): one kept under space_keys, else the base space's key as
    keystore.lookup finds it (HIROBA_TOKEN, the secret store for that url, a "token" left in config.json)."""
    url, _space, token = remote_key()
    return url, token


def _space_choice() -> tuple:
    """(url, space, token, paired): the url and the space this session works in, and its key when it is one kept
    under space_keys (paired); else token is "" and the base space's key is keystore.lookup's."""
    cfg = _config()
    url = (os.environ.get("HIROBA_URL") or cfg.get("url") or "").rstrip("/")
    if not url:
        url = hub_with_spaces(_root())
    try:
        space, token, _why = space_key(cfg, sid=os.environ.get("CLAUDE_CODE_SESSION_ID"))
    except SpaceError as e:
        sys.exit(f"hiroba: {e}")
    keys = cfg.get("space_keys") if isinstance(cfg.get("space_keys"), dict) else {}
    entry = keys.get(space) if isinstance(keys.get(space), dict) else {}
    paired = bool(token) and entry.get("token") == token and token != os.environ.get("HIROBA_TOKEN")
    return url, space, token if paired else "", paired


def remote_key() -> tuple:
    """(url, space, token): remote() with the space the token is the key of ("" for the base space's key)."""
    url, space, token, paired = _space_choice()
    return url, space, token if paired else keystore.lookup(url, _config(), _config_path())[0]


# Settings only serve.py reads: a config.json with one of them is the hub's own, and its "token" is the hub's shared token.
HUB_FIELDS = ("allowed_ips", "allowed_macs", "database_read_only", "database_url", "dev", "host", "hostnames",
              "trusted_proxies", "watch_cursor")


def _own_url(url: str) -> bool:
    """Whether a url names this machine: loopback, its own host name, or a name or address that resolves to one of
    its own addresses (hub.net reads them the way the hub does)."""
    import socket
    import urllib.parse
    if _same_machine(url):
        return True
    host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    if not host:
        return False
    try:
        from hub import net
        if host in net.own_names():
            return True
        mine = net.own_addresses()
    except Exception:  # noqa: BLE001  no hub package next to this file: judge by loopback alone
        return False
    try:
        found = {a[4][0].split("%")[0] for a in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        return False
    return bool(found & mine)


def _hub_config(cfg: dict, url: str) -> str:
    """Why this config.json is the hub's own (serve.py reads its "token" as the shared token), or "" when it isn't:
    a setting only the hub reads, a root that holds the hub's data, or a url that names this machine."""
    fields = [k for k in HUB_FIELDS if k in cfg]
    if fields:
        return f"it has {', '.join(fields)}, settings only the hub reads"
    root = cfg.get("root")
    if isinstance(root, str) and root and (Path(root).expanduser() / ".review").is_dir():
        return f"its root {root} holds a hub's data (.review)"
    if url and _own_url(url):
        return f"{url} is this machine"
    return ""


def _same_machine(url: str) -> bool:
    """A url naming this machine by its loopback address: the hub runs here, and needs no key from its own agents."""
    import urllib.parse
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host == "localhost":
        return True
    import ipaddress
    try:  # an address, not a name that starts like one ("127.0.0.1.evil.example")
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False

# ---------- a key of a space other than personal goes only over HTTPS, or to this machine ----------
# A hub serves a sealed space only over HTTPS or loopback, and refuses its key over plain HTTP from the LAN: by then
# the key has crossed the LAN in the clear. So board.py never sends such a key to a plain http:// url on another
# machine, whatever the hub's config. The personal key (the top-level token, HIROBA_TOKEN) goes where it always went.
# The hooks (hooks/session-heartbeat.py, hooks/wake-hook.py) carry a copy of clear_url and hosts/pi and hooks/wake.ts
# a port: keep them the same (a test checks the copies).

def clear_url(url: str) -> bool:
    """Whether a key sent to `url` would cross a network in the clear: neither https:// nor this machine's loopback."""
    import urllib.parse
    try:
        u = urllib.parse.urlsplit(url)
        scheme, host = u.scheme.lower(), (u.hostname or "").lower()
    except ValueError:
        return True
    if scheme == "https":
        return False
    if scheme != "http":
        return True
    if host == "localhost":
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


def clear_key_problem(url: str, space: str, strict: bool = False) -> str:
    """Why the key of `space` may not go to `url`, or "": a key of a space other than personal is held back, and the
    personal key ("" or "personal") too when `strict` (the config marks it https_only)."""
    if not clear_url(url):
        return ""
    if space in ("", "personal"):
        if not strict:
            return ""
        return (f"not sending the personal key to {url}: the hub serves it only over HTTPS (\"https_only\": true in "
                f"{_config_path()}). Set \"url\" there (or HIROBA_URL) to the hub's https name")
    return (f"not sending the key of the space {space} to {url}: a key of any space but personal goes only over HTTPS "
            f"or to this machine. Set \"url\" in {_config_path()} (or HIROBA_URL) to the hub's https name")


def key_urlopen(url: str, space: str, strict: bool = False):
    """urlopen for a request to `url` carrying the key of `space`: urllib's own for the personal key (or none). A key
    of a space other than personal never goes through a proxy to a plain http:// url (loopback, the only one it may go
    to: http_proxy, HTTP_PROXY or the system's proxy would get it in the clear), and follows a redirect only to the
    same scheme, host and port, never to a url it may not go to (urllib keeps the Authorization header across a
    redirect, to any host). strict: the personal key goes as a space's key does (https_only). The hooks
    (hooks/session-heartbeat.py, hooks/wake-hook.py) carry a copy: keep them the same (a test checks the copies)."""
    import urllib.parse
    import urllib.request
    if space in ("", "personal") and not strict:
        return lambda req, timeout=None: urllib.request.urlopen(req, timeout=timeout)

    def origin(u):
        p = urllib.parse.urlsplit(u)
        return p.scheme.lower(), (p.hostname or "").lower(), p.port or {"http": 80, "https": 443}.get(p.scheme.lower())

    class SameOrigin(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            try:
                ok = origin(newurl) == origin(req.full_url) and not clear_url(newurl)
            except ValueError:
                ok = False
            return super().redirect_request(req, fp, code, msg, headers, newurl) if ok else None

    plain = urllib.parse.urlsplit(url).scheme.lower() != "https"
    return urllib.request.build_opener(SameOrigin, *([urllib.request.ProxyHandler({})] if plain else [])).open


HTTPS_ONLY_403 = b"this key's space is HTTPS only"  # the hub's 403 to a key it serves only over HTTPS


def https_only(cfg) -> bool:
    """Whether config.json marks the personal key (the top-level token, HIROBA_TOKEN, space_keys.personal) HTTPS only:
    "https_only": true, set by hand or recorded when the hub said so (mark_https_only). That key then goes only over
    HTTPS or to this machine's loopback, as every other space's key does. A copy of board.py's (the test suite checks
    the copies agree)."""
    return isinstance(cfg, dict) and cfg.get("https_only") is True


def mark_https_only(path) -> bool:
    """Record "https_only": true in the config file at `path` (the hub said it serves the personal key only over
    HTTPS: in a reply, or in its 403 to a key sent in the clear), so that key is never sent in the clear again. Every
    other setting is kept; a new file (mode 600) replaces the old one, a symlink's target in its place. Never drops a
    concurrent edit: the writers here take <path>.lock (flock) for the whole read-modify-write, as board.py pair does,
    and the file is read again just before the replace, which goes ahead only if nothing changed since the read
    (an editor or the Pi extension, which take no lock); else it starts over, a few times. False when the file isn't
    a JSON object or can't be written: nothing changes then. A copy of board.py's (the test suite checks the copies
    agree)."""
    import json
    import os
    import tempfile
    path = os.path.realpath(os.path.expanduser(str(path)))

    def read():
        try:
            with open(path, "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    lock = None
    try:
        import fcntl
        os.makedirs(os.path.dirname(path), exist_ok=True)
        lock = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
    except (ImportError, OSError):
        if lock is not None:
            os.close(lock)
        lock = None
    try:
        for _ in range(5):
            try:
                raw = read()
                cfg = json.loads(raw.decode("utf-8")) if raw and raw.strip() else {}
            except (OSError, ValueError):
                return False
            if not isinstance(cfg, dict):
                return False
            if cfg.get("https_only") is True:
                return True
            cfg["https_only"] = True
            tmp = ""
            try:
                fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".config.", suffix=".tmp")  # mode 600
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, indent=1)
                if read() != raw:  # changed since the read: start over from what is there now
                    os.unlink(tmp)
                    continue
                os.replace(tmp, path)
                return True
            except OSError:
                if tmp:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                return False
        return False
    finally:
        if lock is not None:
            os.close(lock)


SPACES_MARK = Path(".review") / "spaces.json"  # written by a hub with spaces (hub/sessions.mark_spaces): {"host", "port"}


def hub_with_spaces(root: Path) -> str:
    """The hub's own address when the inbox folder here belongs to a hub with spaces, else "". Such a hub decides what
    each key may see and act as, so board.py on its machine goes through its API like any other machine (with the
    key of its space) and never reads or writes the sessions, claims or logs in the folder itself."""
    return spaces_mark(root)[0]


def spaces_mark(root: Path) -> tuple:
    """(url, problem) from the mark a hub with spaces leaves in its folder: ("", "") with no mark. The folder is
    writable by every agent here, and board.py sends its key to this url, so the mark is believed only as far as it
    can't send the key anywhere else: its address must be a loopback one or the exact address this machine's config
    names as the hub's `host`, and only a regular file of this user's, written by no one else (the hub writes it
    0600), names an address or a port at all. Anything else falls back to this machine's loopback and the config's
    port, and `problem` says why (board.py doctor shows it)."""
    path = root / SPACES_MARK
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return "", ""
    except OSError as e:  # a symlink (O_NOFOLLOW: ELOOP), or unreadable: still a hub with spaces, at loopback
        return _loopback(), f"{path} can't be read safely ({e.strerror or e}): using this machine's loopback"
    try:
        st = os.fstat(fd)
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(4096)
    except OSError as e:
        if fd >= 0:
            os.close(fd)
        return _loopback(), f"{path} can't be read ({e.strerror or e}): using this machine's loopback"
    if path.is_symlink() or not stat.S_ISREG(st.st_mode):
        return _loopback(), f"{path} is not a regular file: using this machine's loopback"
    if hasattr(os, "getuid") and (st.st_uid != os.getuid() or st.st_mode & 0o022):
        return _loopback(), (f"{path} belongs to another user or others may write it (mode {st.st_mode & 0o777:o}): "
                             "using this machine's loopback")
    try:
        mark = json.loads(raw)
    except ValueError:
        mark = None
    if not isinstance(mark, dict):
        return _loopback(), f"{path} isn't a JSON object: using this machine's loopback"
    port = mark.get("port")
    if not (isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536):
        return _loopback(), f"{path} names no valid port: using this machine's loopback"
    host = mark.get("host") if isinstance(mark.get("host"), str) else ""
    if host in ("", "0.0.0.0"):  # every address: this machine's own
        return f"http://127.0.0.1:{port}", ""
    if host == "::":
        return f"http://[::1]:{port}", ""
    try:
        ip = ipaddress.ip_address(host)  # never a name, a port or a path: nothing a URL could be bent with
    except ValueError:
        return f"http://127.0.0.1:{port}", f"{path} names the host {host!r}, which isn't an IP address: using 127.0.0.1"
    mine = _config().get("host") if isinstance(_config().get("host"), str) else ""
    if not ip.is_loopback and str(ip) != mine.strip():
        return f"http://127.0.0.1:{port}", (f"{path} names {ip}, which is neither loopback nor the host in this machine's "
                                            "config: using 127.0.0.1")
    return f"http://{f'[{ip}]' if ip.version == 6 else ip}:{port}", ""


def _loopback() -> str:
    """This machine's hub at loopback, on the config's port: where a mark that can't be believed sends board.py."""
    port = _config().get("port")
    port = port if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536 else 8790
    return f"http://127.0.0.1:{port}"


# ---------- spaces: which of this machine's keys a session uses ----------
# A hub with spaces gives each paired key one space (personal, work, ...), and a key only reads its space and the
# ones that space may read. A machine with more than one key lists them in config.json under "space_keys" (not
# "spaces": that is the hub's own policy, and one file may serve both):
#   "token": "<the personal key>",
#   "space_keys": {"work": {"token": "<work key>", "paths": ["~/work", "~/Projects/acme-*"]}, "personal": {"paths": ["~/Projects"]}},
#   "default_space": "work"
# The folder decides: the deepest of those paths the real working folder is in, else default_space, else the top-level
# token. HIROBA_SPACE may only narrow that, from personal (or no space) to another space, never back towards personal:
# a personal session that starts an agent in a work folder must not hand it a personal key. Exported by the heartbeat
# with HIROBA_SPACE_SID, it counts only in the session that exported it. Only personal, the base, may use the
# top-level token; any other space needs a key of its own. The hooks (hooks/session-heartbeat.py, hooks/wake-hook.py)
# carry a copy of space_key and hosts/pi a port: keep them the same (a test checks the copies).
# This keeps a confused agent in its space; it is no wall against a hostile one, which can read this file.

class SpaceError(Exception):
    """A key choice config.json can't make safely (no key for the space, two spaces on one folder, a widening
    HIROBA_SPACE): nothing is sent, and the message says what to fix."""


def space_key(cfg: dict, cwd: str | None = None, env=None, sid: str | None = None) -> tuple:
    """(space, token, why) for a session working in `cwd` (default: this process's folder); `sid` is that session's
    id when known, which a HIROBA_SPACE exported with HIROBA_SPACE_SID must match. space is "" when nothing names one
    (the top-level token). Raises SpaceError instead of guessing."""
    import fnmatch
    env = os.environ if env is None else env
    if env.get("HIROBA_TOKEN"):
        return "", env["HIROBA_TOKEN"], "HIROBA_TOKEN"
    top = cfg.get("token") if isinstance(cfg.get("token"), str) else ""
    keys = cfg.get("space_keys") if isinstance(cfg.get("space_keys"), dict) else {}
    default = cfg.get("default_space") if isinstance(cfg.get("default_space"), str) else ""
    want = (env.get("HIROBA_SPACE") or "").strip()
    bound = (env.get("HIROBA_SPACE_SID") or "").strip()
    if want and bound and bound != sid:
        want = ""  # another session's choice, inherited by a process it started: the folder decides here

    def key(name: str, why: str) -> tuple:
        sp = keys.get(name)
        tok = sp.get("token") if isinstance(sp, dict) else None
        if isinstance(tok, str) and tok:
            return name, tok, why
        if name == "personal" and (sp is None or isinstance(sp, dict)):
            return name, top, why  # the base space: the top-level token is its key
        raise SpaceError(f'{why} puts this session in the space "{name}", and config.json has no key for it under '
                         f'space_keys: pair one with board.py pair --space {name}')

    try:
        here = Path(os.path.realpath(cwd or os.getcwd())).parts
    except OSError:
        here = ()
    hits = []  # (depth, space, path as written)
    for name, sp in keys.items():
        paths = sp.get("paths") if isinstance(sp, dict) else None
        for raw in [paths] if isinstance(paths, str) else paths if isinstance(paths, list) else []:
            if not isinstance(raw, str) or not raw.strip():
                continue
            parts = Path(os.path.expanduser(raw.strip())).parts
            glob = next((i for i, x in enumerate(parts) if re.search(r"[*?[]", x)), len(parts))
            # Symlinks resolved up to the first wildcard, as the working folder's are: /tmp and /private/tmp are one.
            pat = (*Path(os.path.realpath(os.path.join(*parts[:glob]))).parts, *parts[glob:]) if glob else parts
            if pat and len(here) >= len(pat) and all(fnmatch.fnmatchcase(h, q) for h, q in zip(here, pat)):
                hits.append((len(pat), name, raw.strip()))
    mapped, why = "", ""
    if hits:
        deepest = max(h[0] for h in hits)
        names = list(dict.fromkeys(h[1] for h in hits if h[0] == deepest))
        if len(names) > 1:
            pick = want if want in names else default if default in names else ""
            if not pick:
                raise SpaceError(f"this folder is in the paths of the spaces {' and '.join(names)}: list it under one")
            mapped, why = pick, "HIROBA_SPACE" if pick == want else "default_space"
        else:
            mapped, why = names[0], "the path " + next(h[2] for h in hits if h[0] == deepest)
    elif default:
        mapped, why = default, "default_space"
    if want and want != mapped:
        if mapped not in ("", "personal"):
            raise SpaceError(f'HIROBA_SPACE is "{want}", but {why} puts this folder in the space "{mapped}": a session '
                             f"may only narrow to a space, never leave {mapped} for another. Run it from a {want} folder, "
                             f"or unset HIROBA_SPACE")
        mapped, why = want, "HIROBA_SPACE"
    return key(mapped, why) if mapped else ("", top, "")

RETRY_FOR = 5.0
# Safe to send twice: the same answer, no second side effect. A message or a new draft isn't.
SAFE_TO_REPEAT = {"/api/ref", "/api/ref/index", "/api/ref/search", "/api/ref/get", "/api/status", "/api/claim", "/api/release", "/api/beat", "/api/board", "/api/inbox", "/api/pair/poll"}


def may_retry(path: str, reason) -> bool:
    """Whether a failed request can be sent again. Refused means it never reached the server, so
    always. Dropped mid-way (reset) means it may have been handled already, so only if repeating it
    is harmless. Timeouts aren't retried: they already waited."""
    if isinstance(reason, ConnectionRefusedError):
        return True
    return isinstance(reason, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)) \
        and path.split("?")[0] in SAFE_TO_REPEAT


class Unsure(str):
    """Why the hub gave no answer, when the request had already left: it may have been acted on."""


def http(method: str, path: str, body: dict | None = None, timeout: float = 15, fatal: bool = True,
         url: str | None = None, token: str | None = None) -> tuple:
    import urllib.error
    import urllib.request
    if token is None:
        # Every request proves the listener anew: the hub can stop and something else take its port between two
        # requests without this process seeing any error (a long poll that ended normally, then a new connection).
        keystore.forget_proof()
    cfg = _config()
    cfg_url = (os.environ.get("HIROBA_URL") or cfg.get("url") or "").rstrip("/")
    space_url, space, space_token, paired = _space_choice()
    given_url, looked_up = url, token is None
    # A loopback url goes to 127.0.0.1, where the hub listens: never to whatever answers on ::1 for "localhost".
    url = keystore.pin(url or space_url or f"http://127.0.0.1:{os.environ.get('HIROBA_PORT') or cfg.get('port') or 8790}")
    strict = https_only(cfg)
    paired = paired and looked_up

    def key_for_this_request() -> str:
        # proven at exactly the host and port the request goes to
        if paired:  # a key from space_keys: to this machine's hub only once the listener proved it holds the local key
            local = keystore.local_key(_config()) if keystore.here(url) else ""
            return "" if local and not keystore.proven(url, local) else space_token
        return keystore.lookup(cfg_url, _config(), _config_path(), base=url)[0]
    if looked_up:
        token = key_for_this_request()
        if paired and not token:
            why = (f"no key was sent: whatever answers at {url} didn't prove it is this machine's hub (it holds no local "
                   "agent key). Is the hub running? Another program may hold its port.")
            if not fatal:
                return None, why
            sys.exit(f"hiroba: {why}")
        problem = clear_key_problem(url, space, strict)
        if problem:  # nothing is sent, not even a retry without the key
            sys.exit(f"hiroba: {problem}")
    else:
        # Pairing sends no key, but its poll's reply carries the new one, maybe of a space: past any proxy over plain
        # http, and across no redirect to elsewhere, as a space's key goes (key_urlopen).
        space = "(pairing)" if path.startswith("/api/pair/") else ""
    from http.client import HTTPException  # a reply cut short (the hub stopped mid-answer): a connection error too
    # A hub on this machine: straight there, never through HTTP(S)_PROXY and following no redirect. Elsewhere as the
    # key of `space` may go (key_urlopen).
    urlopen = keystore.no_proxy_opener(url).open if keystore.here(url) else key_urlopen(url, space, strict)
    # A server restart is a second or two without an answer: keep trying for ~5 s (see may_retry).
    deadline, delay = time.time() + (RETRY_FOR if fatal else 0), 0.25
    while True:
        req = urllib.request.Request(url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=timeout) as r:
                code, raw = r.status, r.read()
            break
        except urllib.error.HTTPError as e:
            code, raw = e.code, e.read()
            break
        except (urllib.error.URLError, OSError, HTTPException) as e:
            reason = getattr(e, "reason", e)
            # Whatever listened may be gone (a hub restart, a crash): something else may take the port before the
            # next request, so the listener proves again before it gets a key.
            keystore.forget_proof()
            if looked_up:
                token = key_for_this_request()
            if time.time() < deadline and may_retry(path, reason):
                time.sleep(delay)
                delay = min(delay * 2, 1.0)
                continue
            if not fatal:
                # urllib wraps what failed while connecting or sending in URLError; anything else broke after the
                # request was out, so the hub may have acted on it.
                return None, str(reason) if isinstance(e, urllib.error.URLError) else Unsure(reason)
            sys.exit(f"can't reach the inbox at {url}: {reason}")
    try:
        data = json.loads(raw)
    except ValueError:
        data = raw.decode(errors="replace")
    if code == 401 and not token and url == hub_with_spaces(_root()):
        sys.exit("the inbox on this machine has spaces, so board.py talks to it with a key, as any machine does: "
                 "pair this machine (board.py pair --space <space>) or set the shared token in the config")
    if code == 401:
        if paired:
            sys.exit(f"the hub refused the key of the space {space} (space_keys.{space} in {_config_path()}): if the "
                     f"machine was revoked, the user pairs it again with board.py pair --space {space}")
        where = keystore.lookup(cfg_url, _config(), _config_path(), base=url)[1]
        if looked_up and where == "unproven":
            sys.exit(f"no key was sent: whatever answers at {url} didn't prove it is this machine's hub (it holds no local "
                     "agent key). Is the hub running? Another program may hold its port.")
        if looked_up and where == "local-key":
            # The hub may have rotated its local key since this process read it: read it again, once. A 401 comes
            # before the hub does anything, so sending the request again is safe.
            keystore.drop_local()
            fresh = key_for_this_request()
            if fresh and fresh != token:
                return http(method, path, body, timeout, fatal, url=given_url, token=fresh)
        sys.exit(f"the hub refused this machine's key ({keystore.describe(where, _config_path())}): "
                 "`board.py key status` says where it lives; if the machine was revoked, the user pairs it again" if where
                 else "the hub wants a key from this machine and it has none: the user pairs it with board.py pair")
    personal = token and space in ("", "personal") and not path.startswith("/api/pair/")
    if code == 403 and isinstance(data, str) and data.startswith(HTTPS_ONLY_403.decode()):
        # The key went in the clear this once; recorded, so it never goes that way again (and doctor fails the url).
        kept = personal and mark_https_only(_config_path())
        sys.exit(f"the inbox serves this key's space only over HTTPS: set \"url\" in {_config_path()} (or HIROBA_URL) "
                 "to the hub's https name" + ("; \"https_only\": true is now set there, so this key isn't sent over "
                                               "plain HTTP again" if kept else ""))
    if personal and isinstance(data, dict) and data.get("https_only") is True and not strict:
        mark_https_only(_config_path())  # said over a safe channel: from now on refused over plain HTTP before sending
    if code == 403 and data == "forbidden":  # the address check; other 403s explain themselves
        sys.exit("the inbox refused this machine's address: turn on Settings -> Machines -> Other machines, "
                 "and if the hub's config has allowed_ips, add this machine's address to it")
    return code, data


def _fail(code: int, data) -> None:
    # The hub explains a refusal ({"error", "message", "candidates"}): say that, and only that.
    if 400 <= code < 500 and isinstance(data, dict) and "error" in data and isinstance(data.get("message"), str):
        sys.exit(data["message"])
    sys.exit(f"inbox error {code}: {data}")


# ---------- doctor: check this machine's setup and say what to fix ----------

def _probe(url: str, path: str, token: str, timeout: float = 5) -> tuple:
    """(status, body) or (None, reason): one request, no retries, never exits."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url + path, headers={"Authorization": f"Bearer {token}"} if token else {})
    keys = _config().get("space_keys")
    space = next((n for n, sp in keys.items() if isinstance(sp, dict) and token and sp.get("token") == token),
                 "") if isinstance(keys, dict) else ""
    if token and clear_key_problem(url, space, https_only(_config())):
        return None, "not sent: " + clear_key_problem(url, space, https_only(_config()))
    try:
        opener = keystore.no_proxy_opener(url).open if keystore.here(url) else key_urlopen(url, space, https_only(_config()))
        with opener(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        return None, str(getattr(e, "reason", e))


def _plugin_version() -> str:
    try:
        return json.loads((Path(__file__).resolve().parents[3] / ".claude-plugin" / "plugin.json").read_text()).get("version", "")
    except (OSError, ValueError, IndexError):
        return ""


def old_space_map(cfg: dict) -> bool:
    """config.json still has an agent's keys under "spaces" (their name before space_keys): a token or paths there.
    (The hub's own "spaces" never has them: it refuses both.)"""
    sp = cfg.get("spaces")
    return isinstance(sp, dict) and any(isinstance(v, dict) and ("token" in v or "paths" in v) for v in sp.values())


def _doctor_spaces(say, url: str, cfg: dict, space: str, why: str, index: bytes) -> None:
    """Which space this folder works in, and the space the hub gives each key in config.json (never the key)."""
    spaces = cfg.get("space_keys") if isinstance(cfg.get("space_keys"), dict) else {}
    try:
        hub_space = json.loads(index).get("space")
    except (ValueError, AttributeError):
        hub_space = None
    if not spaces and hub_space is None:
        return  # no spaces on either side: nothing to report
    if hub_space is None:
        say("warn", "config.json lists space_keys, but the hub has no spaces: every key reads and writes the one store",
            "set \"spaces\" in the hub's config (ADMIN.md, \"Spaces\"), or drop space_keys here")
        return
    say("ok", f"this folder works in the space {hub_space}" + (" (HIROBA_TOKEN overrides space_keys)" if why == "HIROBA_TOKEN"
                                                                else f" (chosen by {why})" if why else " (the top-level key)"))
    if space and space != hub_space:
        say("fail", f"this folder maps to the space {space}, but its key is a {hub_space} key",
            f"pair a key for it: board.py pair --space {space}, saved under space_keys.{space}.token")
    # This machine's own key as the commands find it (keystore.lookup: the secret store, the key file, config.json's
    # token for a hub elsewhere; for the hub on this machine the local key, proven first), never config.json's token
    # to this machine's hub, where it is the hub's own.
    own = keystore.lookup(url, cfg, _config_path(), base=url)[0]
    keys = [("machine's own key", own)] + [(f"key of {n}", sp["token"]) for n, sp in spaces.items()
                                           if isinstance(sp, dict) and isinstance(sp.get("token"), str) and sp["token"]]
    local = keystore.local_key(cfg) if keystore.here(url) else ""
    if local and not keystore.proven(url, local):
        say("fail", f"the hub at {url} didn't prove it holds the local agent key, so no key's space was checked",
            "start the hub; if it runs, another program may be on its port")
        return
    for label, tok in keys:
        if not tok:
            continue
        if clear_key_problem(url, label[7:] if label.startswith("key of ") else "", https_only(cfg)):
            say("fail", f"the {label} isn't sent to {url}: plain HTTP to another machine",
                f"set \"url\" in the config to the hub's https name")
            continue
        code, body = _probe(url, "/api/ref/index", tok)
        try:
            got = json.loads(body).get("space") if code == 200 else None
        except (ValueError, AttributeError):
            got = None
        if got is None:
            say("warn", f"the hub didn't take the {label} ({code})", "pair this machine again for that space")
        elif label.startswith("key of ") and label[7:] != got:
            say("fail", f"the {label} is a {got} key on the hub", f"pair again: board.py pair --space {label[7:]}")
        elif not label.startswith("key of ") and got != "personal":  # sent as personal's: over plain http too
            say("fail", f"the machine's own key is a {got} key on the hub, and board.py and the hooks treat that key "
                        "as personal's", f"move it to space_keys.{got}.token in the config (a url with https), or pair "
                        f"again: board.py pair --space {got}")
        else:
            say("ok", f"the {label} works in the space {got}")


def _doctor_tls(say, url: str, cfg: dict, space: str) -> None:
    """The transport line: what a key sent to the hub's url crosses. Said for an https url, and for any url on a
    machine holding a key of a space other than personal (which goes only over HTTPS or to loopback); else nothing."""
    import socket
    import ssl
    import urllib.parse
    keys = cfg.get("space_keys") if isinstance(cfg.get("space_keys"), dict) else {}
    own = sorted({n for n, sp in keys.items() if n != "personal" and isinstance(sp, dict) and sp.get("token")}
                 | ({space} if space not in ("", "personal") else set())
                 | ({"personal (https_only)"} if https_only(cfg) else set()))
    u = urllib.parse.urlsplit(url)
    if u.scheme.lower() != "https":
        if not own:
            return
        if clear_url(url):
            say("fail", f"TLS: none, plain HTTP to {u.hostname}: the key of {', '.join(own)} is never sent there",
                "set \"url\" in the config to the hub's https name")
        else:
            say("ok", "TLS: none needed, the hub is on this machine's loopback")
        return
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((u.hostname, u.port or 443), timeout=5) as raw:
            with ctx.wrap_socket(raw, server_hostname=u.hostname) as tls:
                version, cipher = tls.version(), (tls.cipher() or ("?",))[0]
                group = tls.group() if hasattr(tls, "group") else None  # Python 3.15+: the key exchange group
    except (OSError, ssl.SSLError, ValueError) as e:
        say("fail", f"TLS to {u.hostname} failed: {getattr(e, 'reason', None) or e}",
            "check the hub's https name and its certificate")
        return
    pq = "" if not group else (f", key exchange {group}" + ("" if "MLKEM" in str(group).upper() else " (not post-quantum)"))
    say("ok", f"TLS: {version}, {cipher}{pq}, to {u.hostname}")


def _doctor_encryption(say, enc: dict) -> None:
    """A hub with sealed spaces (its /api/settings "encryption"): the key source, locked or not, the cryptography
    package, and disk swap on the hub's host. The hub never sends a key; neither does this."""
    text = lambda k: str(enc.get(k) or "")[:300]
    src, state = text("source"), text("state")
    if enc.get("reachable"):
        say("ok", f"encryption: the key source is reachable ({src})")
    else:
        say("fail", f"encryption: the hub can't get its key from {src}" + (f": {text('error')}" if enc.get("error") else ""),
            "on the hub's host: hiroba-key status (ADMIN.md, \"Encrypted spaces\")")
    refused = [str(x)[:64] for x in enc.get("refused") or [] if isinstance(x, str)]
    if refused:  # opened with the key, and found a store that isn't what the config says: closed, never read as plain
        say("fail", f"encryption: the store of {', '.join(refused)} isn't what the hub's config says; it stays closed",
            "fix the config or the store on the hub, then restart it (ADMIN.md, \"Encrypted spaces\")")
    elif state == "open":
        say("ok", "encryption: unlocked, the sealed spaces are open")
    elif state in ("locked", "wrong"):
        pend = enc.get("pending") if isinstance(enc.get("pending"), int) else 0
        say("warn" if state == "locked" else "fail", "encryption: " + (text("line") or "the reference is locked")
            + (f" ({pend} click(s) wait to be written)" if pend else ""), text("line").split(". ", 1)[-1] if text("line") else "")
    if not enc.get("cryptography_ok"):
        say("fail", "encryption: the hub's cryptography package is missing or older than 44"
            + (f" ({text('cryptography')})" if enc.get("cryptography") else ""), "pip install -U 'cryptography>=44,<47' on the hub")
    else:
        say("ok", f"encryption: cryptography {text('cryptography')}")
    swap = [str(x)[:100] for x in enc.get("swap") or [] if isinstance(x, str)]
    if swap:
        say("warn", f"encryption: the hub's host swaps to disk ({', '.join(swap)}): memory holding the key can be written there",
            "turn that swap off, or use zram (compressed memory) instead")


def cmd_doctor(a, root: Path) -> None:
    """Each check prints ok / warn / fail and, when it isn't ok, the fix. Never prints a key."""
    fails = warns = 0

    def say(level: str, what: str, fix: str = "") -> None:
        nonlocal fails, warns
        fails += level == "fail"
        warns += level == "warn"
        print(f"{level:4}  {what}" + (f"\n      -> {fix}" if fix else ""))

    v = sys.version_info
    say("ok", f"python {v.major}.{v.minor}")  # an older one never gets here: board.py refuses to start on it
    cfg_path = _config_path()
    bad = ""
    try:
        with cfg_path.open() as f:
            text = f.read()
            mode = os.fstat(f.fileno()).st_mode & 0o777
        cfg = json.loads(text) if text.strip() else {}  # an empty file means defaults, as it does for every command
    except FileNotFoundError:
        cfg = None
        say("ok", f"no config file at {cfg_path}: defaults (this machine only)")
    except ValueError:
        bad = f"{cfg_path} isn't valid JSON"
    except OSError as e:
        bad = f"can't read {cfg_path}: {e.strerror or e}"
    else:
        if not isinstance(cfg, dict):
            bad = f"{cfg_path} isn't a JSON object"
    if bad:
        # Every command reads a broken config as no config: the probes below would test the defaults, not this setup.
        say("fail", bad, "fix the file ({} means defaults); until then every setting is ignored")
        print(f"\n{fails} problem(s)")
        sys.exit(1)
    if cfg is None:
        cfg = {}
    else:
        secret = any(cfg.get(k) for k in ("token", "key", "database_url"))
        if secret and mode & 0o077:
            say("warn", f"{cfg_path} holds a key and is mode {mode:o}", f"chmod 600 {cfg_path}")
        else:
            say("ok", f"config {cfg_path}" + (f" (mode {mode:o})" if secret else ""))
    url = (os.environ.get("HIROBA_URL") or cfg.get("url") or "").rstrip("/")
    if not url:
        mark_url, mark_problem = spaces_mark(_root())
        if mark_problem:
            say("warn", f"the hub's mark: {mark_problem}",
                "the hub writes .review/spaces.json itself (mode 600) at start: delete the file and restart the hub")
        elif mark_url:
            say("ok", f"this machine's hub has spaces: board.py talks to it at {mark_url}")
    try:
        space, token, why = space_key(cfg, sid=os.environ.get("CLAUDE_CODE_SESSION_ID"))
    except SpaceError as e:
        space, token, why = "", "", ""
        say("fail", str(e), 'fix "space_keys" or "default_space" in the config, or HIROBA_SPACE')
    if old_space_map(cfg):
        say("warn", 'config.json lists keys under "spaces", which this version doesn\'t read: they are unused',
            'rename `spaces` to `space_keys` (the hub\'s own policy keeps the name "spaces")')
    if why == "HIROBA_TOKEN" and (cfg.get("space_keys") or cfg.get("default_space")):
        say("warn", "HIROBA_TOKEN overrides space_keys: every session here uses that key, whatever its folder",
            "unset HIROBA_TOKEN to let space_keys choose")
    local = not url
    if local:
        url = f"http://127.0.0.1:{os.environ.get('HIROBA_PORT') or cfg.get('port') or 8790}"
        say("ok", f"local mode: the hub on this machine, drafts in {root}")
        if not root.is_dir():
            say("warn", f"the drafts folder {root} doesn't exist yet", "it's created when the server starts")
    else:
        say("ok", f"remote mode: hub at {url}")
        url = keystore.pin(url)
    # Where the key lives. Never the key itself. A key kept under space_keys is sent as it is (to a hub on this
    # machine once it proved itself); any other is the base space's, as keystore.lookup finds it.
    keys = cfg.get("space_keys") if isinstance(cfg.get("space_keys"), dict) else {}
    entry = keys.get(space) if isinstance(keys.get(space), dict) else {}
    paired = bool(token) and entry.get("token") == token and token != os.environ.get("HIROBA_TOKEN")
    key, where = keystore.lookup("" if local else url, cfg, cfg_path)
    if not paired:
        token = key
    keyless = False  # said already that there is no key: the probe's 401 below says nothing new
    if paired:
        say("ok", f"agent key: the key of the space {space}, under space_keys.{space} in {cfg_path}")
        lk = keystore.local_key(cfg) if local or keystore.here(url) else ""
        if lk and not keystore.proven(url, lk):
            token = ""
            say("fail", f"the hub at {url} didn't prove it holds the local agent key, so the key of the space {space} "
                        "isn't sent", "start the hub; if it runs, another program may be on its port")
    elif (local or keystore.here(url)) and where not in ("keychain", "secret-service", "key-file"):
        lk = keystore.local_key_file(cfg)
        if where == "local-key":
            say("ok", "agent key: the hub's local agent key, " + str(lk))
        elif where == "env":
            say("ok", "agent key: HIROBA_TOKEN in the environment")
        elif lk.exists() and keystore.local_key(cfg):
            say("fail", f"agent key: the hub at {keystore.hub_base('' if local else url, cfg)} didn't prove it holds the local "
                        "agent key, so it isn't sent", "start the hub; if it runs, another program may be on its port")
        elif isinstance(cfg.get("token"), str) and cfg.get("token"):
            # 0.24.0: config.json's token is no longer sent to the hub on this machine (it could reach a program on the
            # hub's port). Agents that relied on it get 401 until they can read the local key, or are told the token.
            why = "can't be read by this user" if lk.exists() else "doesn't exist yet"
            say("fail", f"agent key: the hub's local agent key {lk} {why}, and config.json's \"token\" is no longer sent "
                        "to the hub on this machine: its agents get 401",
                "update the hub before the plugin (it makes the key at start); run the agents as the hub's user; "
                "or set HIROBA_TOKEN to that token for them")
        elif lk.exists():
            say("fail", f"agent key: can't read the hub's local agent key {lk}",
                "run this as the user the hub runs as: only that user can read it")
        else:
            say("warn", f"agent key: no local agent key at {lk} yet",
                "start or update the hub: it makes one. Until then only a hub with no token and no paired machine "
                "lets this machine's agents in without a key")
    elif where in ("keychain", "secret-service", "env"):
        say("ok", f"agent key: in {keystore.describe(where, cfg_path)}")
    elif where == "key-file":
        say("warn", f"agent key: in {keystore.describe(where, cfg_path)}, outside any secret store",
            "board.py key migrate, once the machine has one" if keystore.backend() is None else "board.py key migrate")
    elif where == "config":
        if keystore.backend() is not None:
            say("warn", f"agent key: in {cfg_path} as plain text", "move it into the secret store: board.py key migrate")
        else:
            say("warn" if not keystore.plaintext_config_ok() else "ok",
                f"agent key: in {cfg_path} as plain text ({keystore.missing()})",
                "" if keystore.plaintext_config_ok() else f"board.py key migrate --key-file, or set up a secret store")
    else:
        b = keystore.backend()
        err = ""
        if b is not None:
            try:
                b.get(keystore.account(url))
            except keystore.StoreError as e:
                err = f" ({e})"
        keyless = True
        say("fail", f"agent key: none for {url}{err}",
            f"the user pairs this machine: python3 {Path(__file__).resolve()} pair --url {url}  (and types the PIN in Settings -> Machines)")
    code, body = _probe(url, "/login", "")
    if code is None:
        say("fail", f"can't reach the hub at {url}: {body}",
            "start it: install.sh (ADMIN.md, \"Installing the server\"), or python3 serve.py" if local else
            "check the hub is up and this machine can reach it (firewall, VPN, macOS Local Network permission)")
        print(f"\n{fails} problem(s)")
        sys.exit(1)
    say("ok" if code == 200 else "warn", f"hub answers ({code})")
    _doctor_tls(say, url, cfg, space)
    if clear_key_problem(url, space, https_only(cfg)):  # _doctor_tls failed it: the checks below would send that key
        print(f"\n{fails} problem(s)")
        sys.exit(1)
    # /api/session checks the key and never writes; an unknown sid is a 404 behind a good key.
    code, body = _probe(url, "/api/session?sid=hiroba-doctor-probe", token)
    if code == 403 and body.startswith(HTTPS_ONLY_403):
        kept = space in ("", "personal") and token and mark_https_only(cfg_path)
        say("fail", "the hub serves this key's space only over HTTPS: the key just crossed the network in the clear"
            + (", and \"https_only\": true is now set in the config, so it isn't sent that way again" if kept else ""),
            "set \"url\" in the config to the hub's https name")
    elif code == 401 and keyless:
        pass
    elif code in (401,):
        say("fail", "the hub refused this machine's key" if token else "no key for the hub",
            f"pair this machine: python3 {Path(__file__).resolve()} pair --url {url}  (the user types the PIN in Settings -> Machines)")
    elif code == 403 and body.strip() == b"forbidden":
        say("fail", "the hub refuses this machine's address",
            "turn on Settings -> Machines -> Other machines on the hub, and add this address to allowed_ips if it has one")
    elif code in (200, 404):
        say("ok", "agent API accepts this machine's key" if token else "agent API accepts this machine, no key needed")
    else:
        say("warn", f"agent API answered {code}: {body[:120].decode(errors='replace')}")
    code, body = _probe(url, "/api/ref/index", token)
    if code == 200:
        try:
            n = sum(json.loads(body).get("counts", {}).values())
        except (ValueError, AttributeError):
            n = 0
        say("ok", f"reference store: {n} entries")
        try:
            marked = json.loads(body).get("https_only") is True
        except (ValueError, AttributeError):
            marked = False
        if marked and space in ("", "personal") and token and not https_only(cfg):
            kept = mark_https_only(cfg_path)
            say("ok" if kept else "warn", "the hub serves the personal key only over HTTPS: "
                + ("recorded (\"https_only\": true in the config), so it is never sent over plain HTTP" if kept else
                   "couldn't record it in the config"), "" if kept else f"add \"https_only\": true to {cfg_path}")
        _doctor_spaces(say, url, cfg, space, why, body)
    elif code == 503:
        say("warn", f"reference store: {body.decode(errors='replace')[:120]}", "ADMIN.md, \"Reference store setup\"")
    code, body = _probe(url, "/api/settings", token)
    if code == 200:
        try:
            ex = json.loads(body).get("exposure") or {}
        except (ValueError, AttributeError):
            ex = {}
        if ex.get("line"):
            say("warn" if ex.get("ignored") else "ok", f"hub exposure: {ex['line']}",
                "allowed_macs in the hub's config is ignored: list the machines' addresses in allowed_ips"
                if ex.get("ignored") else "")
        if isinstance(ex.get("spaces_open"), str):
            say("warn", f"hub: {ex['spaces_open']}", "set a reviewer passcode on the hub: python3 serve.py set-passcode")
        try:
            enc = json.loads(body).get("encryption")
        except (ValueError, AttributeError):
            enc = None
        if isinstance(enc, dict):
            _doctor_encryption(say, enc)
    mine = _plugin_version()
    code, body = _probe(url, "/api/update", token)
    if code == 200 and mine:
        try:
            st = json.loads(body)
        except ValueError:
            st = {}
        m = re.search(r"\b(\d+\.\d+\.\d+)\b", (st.get("running") or {}).get("subject", ""))
        if m and m.group(1) != mine:
            say("warn", f"hub runs {m.group(1)}, this plugin is {mine}",
                "update the older one: the hub from Settings -> Hub version, the plugin with /plugin marketplace update hiroba")
        elif m:
            say("ok", f"hub and plugin both {mine}")
    print(f"\n{fails} problem(s)" if fails else "\nall good" + (f" ({warns} warning(s))" if warns else ""))
    if fails:
        sys.exit(1)


# ---------- CLI ----------

def session_id() -> str | None:
    """The Claude Code session running this command: the same id its heartbeat hook reports,
    which lets the board put a status and a heartbeat under other names on one card."""
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    return sid if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sid) else None


def local_actor(root: Path, name: str) -> dict:
    """The session record `--as` names, found or registered on the files (no hub involved)."""
    try:
        return ids.actor(root, name, sid=session_id(), caller="local")
    except ids.IdError as e:
        sys.exit(e.message)


NO_WHO = "pass --as <your session id> (board.py list shows them, board.py join makes one)"


def _hint(a) -> str | None:
    """Who the command says it is without asking anyone: --as, else HIROBA_SESSION when it is an id."""
    raw = getattr(a, "name", None)
    if raw:
        return raw
    env = os.environ.get("HIROBA_SESSION", "").strip()
    return env if ids.is_id(env) else None


def _bus_space() -> str | None:
    """The space this session works in, for the fallback bus: "" for personal or none, None when config.json can't
    say (no key for the space): such a session is not on the bus at all."""
    try:
        space, _, why = space_key(_config(), sid=session_id())
    except SpaceError:
        return None
    if why == "HIROBA_TOKEN" and _config().get("space_keys"):
        return None  # that key could be any space's
    return "" if space == "personal" else space


def _bus_me(who: dict) -> dict:
    """The caller as the fallback bus knows it: {id, name, space}."""
    return {"id": who["id"], "name": who.get("name") or "", "space": _bus_space()}


BUS_NOTE = "delivered on this machine's fallback bus, never sent to the hub"


def _reach(method: str, path: str, body: dict | None = None, timeout: float = 15) -> tuple:
    """http() for a command that has the fallback bus to turn to: it rides out a hub restart as http() does (a refused
    connection, tried again for RETRY_FOR seconds), then answers (None, why) instead of exiting. Only a refused
    connection is tried again: a timeout or a reset may have reached the hub, and a message must not land twice."""
    deadline = time.time() + RETRY_FOR
    while True:
        code, d = http(method, path, body, timeout=timeout, fatal=False)
        if code is not None or time.time() >= deadline or "refused" not in str(d).lower():
            return code, d
        time.sleep(0.25)


def _msg_ref(v: str) -> str:
    """--re: a message id, a number from the hub or L<n> from the fallback bus."""
    if not re.fullmatch(r"[0-9]{1,12}|L[0-9]{1,12}", v):
        raise argparse.ArgumentTypeError("a message id: a number, or L<n> from the fallback bus")
    return v


def _bus_read(who: dict, wait: float = 0) -> list:
    """The fallback bus's messages for `who` this command hasn't shown yet (waiting up to `wait` seconds for one),
    its cursor saved after the caller prints them: call _bus_seen(who, pos) then."""
    if who.get("legacy"):
        return []
    localbus.touch(_config(), who["id"])  # still listening
    cf = _cursor_file(who["id"], "bus")
    got, pos = localbus.wait(_config(), _bus_me(who), _read_int(cf, 0), wait)
    who["_bus_pos"] = pos
    return got


def _bus_seen(who: dict) -> None:
    if "_bus_pos" in who:
        _save_int(_cursor_file(who["id"], "bus"), who["_bus_pos"])


class NoBus(SystemExit):
    """The hub is unreachable and the fallback bus has no record of this session: `wait` goes on waiting."""


def _is_bounce(d) -> bool:
    return isinstance(d, dict) and isinstance(d.get("message"), str) and "candidates" in d


def me(a, root: Path, files: bool = False) -> dict:
    """The caller as {"id", "name", ...}: asked of the hub once per command (POST /api/session), or of
    the files when there is no hub (or `files` is set: the command writes files itself). A 0.13 hub
    has no /api/session: the answer is {"id": --as, "name": --as, "legacy": True} and everything goes by name."""
    raw, sid = _hint(a), session_id()
    if not raw and not sid:
        sys.exit(NO_WHO)
    if not files:
        if raw:
            code, d = _reach("POST", "/api/session", {k: v for k, v in (("as", raw), ("sid", sid)) if v}, timeout=5)
        else:  # only the host's session id: look it up, never register a stranger
            import urllib.parse
            code, d = _reach("GET", "/api/session?sid=" + urllib.parse.quote(sid), timeout=5)
        if code == 200 and isinstance(d, dict) and d.get("id"):
            # For the fallback bus: this machine knows the id if the hub goes away. The host session id goes only on
            # the record it was looked up by: --as may name another session of this machine.
            mine = "" if raw else sid or ""
            localbus.note(_config(), d, host="claude" if sid else "board", sid=mine, space=_bus_space())
            return d
        if code is not None and _is_bounce(d):
            sys.exit(d["message"])
        if code is None and remote()[0]:
            own = localbus.find(_config(), sid=sid) if sid else None
            named = localbus.find(_config(), who=raw) if raw else None
            rec = own or named
            if rec is None:
                raise NoBus(f"can't reach the inbox ({d}), and this session isn't known on this machine yet: the fallback "
                            "bus knows the sessions that met the hub here before it went away")
            other = own and raw and raw.lower() not in (own["id"], own["name"].lower())
            if other or rec["space"] != _bus_space() or (sid and rec["sid"] and rec["sid"] != sid):
                sys.exit(f"can't reach the inbox ({d}), and {raw or rec['id']} is not this session: offline, the fallback bus "
                         "lets a session act only as itself, in its own space")
            return {**rec, "fallback": True}
    if files or (code is None and not remote()[0]):
        try:
            rec = ids.actor(root, raw, sid=sid, caller="local") if raw else ids.by_sid(root, sid)
        except ids.IdError as e:
            sys.exit(e.message)
        if rec is None:
            sys.exit("this Claude Code session has no id yet: " + NO_WHO)
        return ids.public(root, rec)
    if not raw:
        sys.exit("pass --as <name>: this hub has no session ids")
    return {"id": raw, "name": raw, "legacy": True}


def _at_terminal() -> bool:
    """A person is reading: stdout is a terminal. An agent reads through a pipe."""
    try:
        return sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def _shown(id_: str, name) -> str:
    """`k7q2`, or `alpha (k7q2)` where a person reads."""
    name = re.sub(r"[^a-z0-9-]+", "", str(name or "").lower())[:63] if _at_terminal() else ""
    return f"{name} ({id_})" if name and name not in (id_, "user", "hub") else id_


def _label(who: dict) -> str:
    """A session as agents see it: its id (`k7q2`), never its name, which another session's text could make look like
    anything; the bare name only on a hub without ids."""
    if who.get("legacy"):
        return who.get("name") or who["id"]
    return _shown(who["id"], who.get("name"))


def _sender(m: dict) -> str:
    """Who a message is from, as agents see it: the user (verified only when the hub says so), else the sender's id,
    never its name; on a hub without ids, the name as the hub normalizes it."""
    if m.get("from") == "user":
        return "user" + (" (verified)" if m.get("verified") is True else "")
    fid = m.get("from_id")
    if ids.is_id(fid):
        return _shown(fid, m.get("from"))
    return ids.norm(m.get("from")) or "?"


def _short_host() -> str:
    import socket
    return re.sub(r"[^\w.-]", "-", socket.gethostname().split(".")[0]).strip("-._") or "machine"


# A field name that may hold a credential: its string value is never printed, whatever it is.
_SECRET_FIELD = re.compile(r"(?i)token|secret|passw(?:or)?d|passcode|api[_-]?key|credential|private[_-]?key|(?:^|_)key$")


def _no_secrets(v, where: str, dropped: list):
    """`v` with every string that could be a credential left out: one under a key-like field name, or one that reads as
    a key, token or password (ref.py's patterns, the reference store's own check). `dropped` gets each field's path,
    never its value. The hub's settings reply carries none today; this keeps it so if one ever does."""
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            path = f"{where}.{k}" if where else str(k)
            if isinstance(x, str) and (_SECRET_FIELD.search(str(k)) or _looks_secret(x)):
                dropped.append(path)
                continue
            out[k] = _no_secrets(x, path, dropped)
        return out
    if isinstance(v, list):
        out = []
        for n, x in enumerate(v):
            if isinstance(x, str) and _looks_secret(x):
                dropped.append(f"{where}[{n}]")
                continue
            out.append(_no_secrets(x, f"{where}[{n}]", dropped))
        return out
    return v


def _looks_secret(text: str) -> bool:
    import ref  # ref.py next to this file: stdlib only, imported only here
    return ref.secret_in(text) is not None


def cmd_settings(a, root: Path) -> None:
    """What the reviewer set on the Settings page, read through the hub with this machine's key: the voice to write
    in, the platforms an agent may draft for and how each is sent, and the features the pages show."""
    code, d = http("GET", "/api/settings")
    if code != 200 or not isinstance(d, dict):
        _fail(code, d)
    dropped: list = []
    d = _no_secrets(d, "", dropped)
    for path in dropped:
        print(f"warning: left out {path}: it looks like a key, token or password", file=sys.stderr)
    if a.json:
        return print(json.dumps(d, ensure_ascii=False, indent=1))
    voice = d.get("voice") or {}
    tone = voice.get("tone", "")
    print("Voice")
    print(f"  sender: {voice.get('sender') or '(not set)'}")
    print(f"  tone: {tone}" + (f" ({d['tone_text']})" if d.get("tone_text") else ""))
    print(f"  language: {voice.get('language') or '(not set)'}")
    if voice.get("instructions"):
        print(f"  instructions: {voice['instructions']}")
    platforms = d.get("platforms") or {}
    enabled = d.get("enabled_platforms") or [k for k, v in platforms.items() if isinstance(v, dict) and v.get("enabled")]
    print("Platforms you may draft for")
    for k in enabled:
        p = platforms.get(k) or {}
        print(f"  {k}/  {p.get('label', k)}, previewed as {p.get('format', 'text')}")
        print(f"    connection: {p.get('connection') or '(none: draft only, do not send)'}")
        if p.get("notes"):
            print(f"    notes: {p['notes']}")
    if not enabled:
        print("  (none)")
    feats = d.get("features") or {}
    print("Features")
    print("  on: " + (", ".join(k for k, v in feats.items() if v) or "(none)"))
    print("  off: " + (", ".join(k for k, v in feats.items() if not v) or "(none)"))


def cmd_whoami(a, root: Path) -> None:
    who = me(a, root)
    if who.get("legacy"):
        sys.exit("this hub has no session ids (it runs an older version); use your name")
    if a.json:
        return print(json.dumps(who, ensure_ascii=False))
    print(f"{who['id']} {who['name']}".rstrip())


def cmd_join(a, root: Path) -> None:
    import secrets
    body = {"sid": "cli-" + secrets.token_hex(6), "kind": "cli", "host": _short_host()}
    if a.name:
        body["name"] = a.name
    code, d = http("POST", "/api/session", body, timeout=5, fatal=False)
    if code == 200 and isinstance(d, dict) and d.get("id"):
        who = d
    elif code is None and not remote()[0]:
        try:
            rec, _ = ids.ensure(root, body["sid"], host=body["host"], kind="cli", name=a.name or "", caller="local")
        except ids.IdError as e:
            sys.exit(e.message)
        who = ids.public(root, rec)
    elif code is None:
        sys.exit(f"can't reach the inbox: {d}")
    elif isinstance(d, dict) and "error" in d:
        _fail(code, d)
    else:
        sys.exit("this hub has no session ids (it runs an older version); pass --as NAME to the other commands")
    if a.json:
        return print(json.dumps(who, ensure_ascii=False))
    print(f"You are {who['id']}" + (f" ({who['name']})" if who.get("name") else "") + f". Use --as {who['id']}.")


def cmd_leave(a, root: Path) -> None:
    code, d = http("POST", "/api/session", {"as": a.name, "end": True}, timeout=5, fatal=False)
    if code == 200 and isinstance(d, dict) and d.get("id"):
        return print(f"left {d['id']}")
    if code is None and not remote()[0]:
        try:
            rec = ids.actor(root, a.name, caller="local", mint=False)
            if rec.get("kind") not in ("cli", "name"):
                sys.exit(f"{ids.label(rec)} is a {rec.get('kind')} session: it ends with its last heartbeat")
            ids.end(root, rec["id"])
        except ids.IdError as e:
            sys.exit(e.message)
        return print(f"left {rec['id']}")
    if code is None:
        sys.exit(f"can't reach the inbox: {d}")
    if isinstance(d, dict) and "error" in d:
        _fail(code, d)
    sys.exit("this hub has no session ids (it runs an older version): nothing to leave")


def cmd_status(a, root: Path) -> None:
    who = me(a, root, files=not remote()[0])
    if remote()[0]:
        st = {"as": who["id"], "task": a.task, "card": a.card, "points": a.point or [], "blocker": a.blocker,
              "clear_blocker": a.clear_blocker, "sid": session_id(), "summary": a.summary}
        code, d = (None, "the hub is unreachable") if who.get("fallback") else _reach("POST", "/api/status", st)
        if code is None:
            try:
                localbus.save_status(_config(), who["id"], st)
            except localbus.BusError as e:
                sys.exit(f"status not sent ({d}): {e}")
            print(f"status for {_label(who)} not sent ({d}): kept on this machine's fallback bus, where board.py list "
                  "shows it to this machine's sessions; report it again once the hub answers")
            return
        if code != 200:
            _fail(code, d)
        localbus.drop_status(_config(), who["id"])  # this one supersedes any kept in an outage
    else:
        set_status(root, who["id"], a.task, a.card, a.point, a.blocker, a.clear_blocker, sid=session_id(),
                   label=who["name"] or who["id"], summary=a.summary)
    print(f"status saved for {_label(who)}")


def cmd_claim(a, root: Path) -> None:
    try:
        ttl = ttl_seconds(a.ttl)
    except ValueError as e:
        sys.exit(str(e))
    who = me(a, root, files=not remote()[0])
    if remote()[0]:
        code, d = http("POST", "/api/claim", {"as": who["id"], "sid": session_id(), "card": a.card, "ttl": a.ttl,
                                              "note": a.note or ""})
        if code not in (200, 409):
            _fail(code, d)
        ok, c = code == 200, d["claim"]
    else:
        try:
            ok, c = claim(root, a.card, who["id"], ttl, a.note or "", label=who["name"] or who["id"],
                          aka=tuple(who.get("names") or ()))
        except ValueError as e:
            sys.exit(str(e))
    if ok:
        print(f"claimed {c['card']} until {_hhmm(c['expires'])}")
        if remote()[0] and d.get("takeover") == "asked":
            print(f"{d['owner']}, which posted it, has ended. The user is asked on the card's page to hand it to you: "
                  "until then it stays theirs, and a message tells you the answer.")
        elif remote()[0] and d.get("takeover") == "refused":
            print(f"{d['owner']}, which posted it, has ended, but the user did not hand the card to you.")
        return
    print(held_msg(c))
    sys.exit(1)


def cmd_finding(a, root: Path) -> None:
    """Mark a finding of a findings/ card fixed, withdrawn or tracked: the hub writes the line under it."""
    who = me(a, root)  # --as, else the host's session id: the hub records who wrote the line, and only the card's owner may
    body = {"path": a.card, "item": a.item, "kind": a.kind, "ref": a.ref, "as": who["id"]}
    if session_id():
        body["sid"] = session_id()
    code, d = http("POST", "/api/finding", body)
    if code != 200:
        sys.exit(f"{d}" if isinstance(d, str) else f"inbox error {code}: {d}")
    print(f"{d['item']} {d['resolution']} in {d['path']}")


def cmd_archive(a, root: Path) -> None:
    """Archive a card you own through the hub: it leaves the queue, its text and click history kept."""
    import urllib.parse
    who = me(a, root)
    code, d = http("GET", "/api/sha?path=" + urllib.parse.quote(a.card))
    if code != 200 or not isinstance(d, dict) or not d.get("sha"):
        sys.exit(f"{d}" if isinstance(d, str) else f"inbox error {code}: {d}")
    body = {"path": a.card, "sha": a.sha or d["sha"], "reason": a.reason or "", "as": who["id"]}
    if session_id():
        body["sid"] = session_id()
    code, d = http("POST", "/api/archive", body)
    if code != 200:
        sys.exit(f"{d}" if isinstance(d, str) else f"inbox error {code}: {d}")
    print(f"archived {d['path']}")


def cmd_image(a, root: Path) -> None:
    """Send an image to the hub for a card and print the Markdown line that shows it (PNG, JPEG, GIF or WebP, up to 5 MB).
    Through the hub on this machine too: it checks the file is an image and keeps it under its sha."""
    import base64
    f = Path(a.file).expanduser()
    try:
        data = f.read_bytes()
    except OSError as e:
        sys.exit(f"can't read {f}: {e.strerror or e}")
    if len(data) > 5 * 1024 * 1024:
        sys.exit(f"{f} is {len(data) / 1048576:.1f} MB: an image can be at most 5 MB")
    code, d = http("POST", "/api/image", {"data": base64.b64encode(data).decode(), "alt": a.alt or f.stem}, timeout=60)
    if code != 201:
        sys.exit(f"{d}" if isinstance(d, str) else f"inbox error {code}: {d}")
    print(d["markdown"])


def cmd_post(a, root: Path) -> None:
    """Post a card (a draft, a decision, findings, a report) through POST /api/draft, with this machine's key, on this
    machine or another: the hub checks the title, records the owner and lints the card. Prints its path and owner."""
    if a.file == "-":
        content = sys.stdin.read()
    else:
        f = Path(a.file).expanduser()
        try:
            content = f.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            sys.exit(f"can't read {f}: {getattr(e, 'strerror', None) or e}")
    body = {"platform": a.platform, "title": a.title, "content": content}
    sid = a.sid or session_id()
    if sid and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sid):
        sys.exit("--sid is a host session id: letters, digits, _ and -, up to 64")
    raw = _hint(a)
    if raw:
        body["as"] = raw
    elif sid:  # only the host's session id: look it up, never register a stranger, and post unowned if it is unknown
        import urllib.parse
        code, d = http("GET", "/api/session?sid=" + urllib.parse.quote(sid), timeout=5, fatal=False)
        if code == 200 and isinstance(d, dict) and d.get("id"):
            body["as"] = d["id"]
    if sid:
        body["sid"] = sid
    if a.overwrite:
        body["overwrite"] = True
    code, d = http("POST", "/api/draft", body, timeout=30)
    if code != 201 or not isinstance(d, dict) or "path" not in d:
        if 400 <= code < 500 and isinstance(d, str) and d.strip():
            sys.exit(d.strip())  # the hub's own words: a bad title, a card of that title exists (409)...
        _fail(code, d)
    owner = d.get("owner") or d.get("owner_id") or ""
    if owner and d.get("owner_id") and d["owner_id"] != owner:
        owner += f" ({d['owner_id']})"
    if not owner:  # nothing sent as the owner: an overwrite keeps the card's, a new card has none
        owner = "unchanged" if a.overwrite else "none (pass --as to own it)"
    print(f"posted {d['path']}, owner {owner}")
    for w in d.get("warnings") or []:
        print(f"warning: {w}")


def cmd_release(a, root: Path) -> None:
    who = me(a, root, files=not remote()[0])
    if remote()[0]:
        code, d = http("POST", "/api/release", {"as": who["id"], "sid": session_id(), "card": a.card})
        if code not in (200, 409):
            _fail(code, d)
        res, c = d["result"], d["claim"]
    else:
        try:
            res, c = release(root, a.card, who["id"], aka=tuple(who.get("names") or ()))
        except ValueError as e:
            sys.exit(str(e))
    if res == "not_claimed":
        print("not claimed")
    elif res == "held":
        sys.exit(f"held by {c.get('owner')}" + (f" ({c['owner_id']})" if c.get("owner_id") else "")
                 + f", not {_label(who)}")
    else:
        print(f"released {c['card']}")


def cmd_list(a, root: Path) -> None:
    if remote()[0]:
        code, d = _reach("GET", "/api/board")
        if code is None:
            return print(format_bus_list(d))
        if code == 404:
            sys.exit("the Sessions board is off on the inbox (Settings → Sessions board)")
        if code != 200:
            _fail(code, d)
    else:
        d = snapshot(root)
    out = format_list(d)
    if out:
        print(out)


def format_bus_list(why: str) -> str:
    """`list` while the hub is unreachable: the sessions this machine's fallback bus knows, of this session's space,
    with the status each kept there during the outage."""
    cfg, space = _config(), _bus_space()
    stats = localbus.statuses(cfg)
    recs = [r for r in localbus.present(cfg) if (r.get("space") or "") == space]
    out = [f"The hub is unreachable ({why}). This machine's sessions on the fallback bus"
           + (f" (space {space})" if space else "") + ":"]
    clean = localbus.one_line  # every field here was written by another session: one line each, no control characters
    for r in recs:
        st = stats.get(r["id"]) or {}
        task = f": {clean(st['task'], 300)}" if st.get("task") else ""
        out.append(f"  {r['id']}  {clean(r.get('name'), 80) or '-'} [{clean(r.get('host'), 16) or '?'}]{task}"
                   + (f" (blocked: {clean(st['blocker'], 300)})" if st.get("blocker") else ""))
    if not recs:
        out.append("  none known: a session is listed once it has met the hub on this machine")
    return "\n".join(out)


def _cursor_file(name: str, kind: str = "inbox") -> Path:
    # On the agent's own machine, so each machine/agent keeps its own place in the log:
    # inbox-<name>.cursor for messages, clicks-<name>.cursor for clicks.
    state = Path(os.environ.get("XDG_STATE_HOME") or "~/.local/state").expanduser() / "hiroba"
    return state / (f"{kind}-" + re.sub(r"[^\w.-]", "_", name) + ".cursor")


def _cursors(who: dict, raw: str | None = None) -> tuple:
    """(clicks file, inbox file) for a session: keyed by its id (by the name on a hub without ids).
    The first time an id's file is missing, the place kept under the name is adopted: the file for
    --as as given, then the session's current name, then its other names."""
    out = []
    for kind in ("clicks", "inbox"):
        f = _cursor_file(who["id"], kind)
        if not who.get("legacy") and not f.exists():
            for old in [raw, who.get("name"), *(who.get("names") or [])]:
                src = _cursor_file(old, kind) if old and old != who["id"] else None
                if src is not None and src.exists():
                    try:
                        _save_int(f, int(src.read_text().strip()))
                    except (OSError, ValueError):
                        continue
                    break
        out.append(f)
    return tuple(out)


def cmd_send(a, root: Path) -> None:
    if not a.to and not a.re:
        sys.exit("pass --to or --re: --to is a session id, a name or *; --re is the message you answer")
    who = me(a, root)
    text = sys.stdin.read() if a.text == "-" else a.text
    body = {"from": who["id"], "sid": session_id(), "body": text}
    if a.to:
        body["to"] = a.to
    local_re = bool(a.re) and not str(a.re).isdigit()  # "L3": a message of the fallback bus
    if a.re and not local_re:
        body["re"] = int(a.re)
    if a.urgent:
        body["urgent"] = True
    code, d = (None, "the message answers one of the fallback bus") if local_re else \
        (None, "the hub is unreachable") if who.get("fallback") else _reach("POST", "/api/message", body)
    if code is None and isinstance(d, Unsure):
        sys.exit(f"the hub didn't answer ({d}): the message may have been sent, so it is not repeated on the fallback "
                 "bus. Send it again only once you know it did not arrive.")
    if code is None:
        try:
            m = localbus.post(_config(), _bus_me(who), a.to, text, re_=str(a.re) if a.re else None, urgent=bool(a.urgent))
        except localbus.BusError as e:
            sys.exit(f"not sent ({d}): {e}")
        print(f"sent {m['id']} to " + (f"{m['to_name']} ({m['to']})" if m.get("to_name") else m["to"])
              + f" on this machine ({d}): {BUS_NOTE}")
        return
    if code != 201:
        _fail(code, d)
    to = d.get("to")
    if isinstance(to, dict) and to.get("id"):
        line = f"sent #{d['id']} to {_shown(to['id'], to.get('name'))}"  # an agent gets the id, never the name
        if d.get("note"):
            line += f", {d['note']}"
        if to.get("listening") is False:
            line += ", not listening"
        print(line)
    else:
        print(f"sent #{d['id']} to {to if isinstance(to, str) else a.to}")


def _msg_text(m: dict) -> str:
    head = f"#{m['id']} from {_sender(m)}" + (" to everyone" if m["to"] == "*" else "") + f" at {m['ts'][11:16]}"
    head += f" (re #{m['re']})" if m.get("re") else ""
    head += " [urgent]" if m.get("urgent") is True else ""
    head += " [this machine's fallback bus: the hub was unreachable]" if m.get("local") is True else ""
    # Indent every line of the body so nothing inside it can pose as a new "#N from user (verified)"
    # header at column zero. Collapse every line-separator variant, not just \n (\r, vertical tab,
    # form feed, the C0 file/group/record separators, NEL, U+2028/9), then drop the remaining control
    # chars that could move the cursor or smuggle a terminal escape. The real trust signal is the
    # JSON `verified` field (board.py --json); this is defence for the human-readable rendering.
    body = re.sub(r"[\r\n\x0b\x0c\x1c-\x1e\x85  ]+", "\n    ", m["body"])
    body = re.sub(r"[\x00-\x08\x1b\x7f-\x9f]", "", body)
    return head + ": " + body


def cmd_signal(a, root: Path) -> None:
    """Counts only, from this machine's own cursors: what `wait` or `inbox` would deliver next."""
    import urllib.parse
    who = me(a, root)
    cfile, mfile = _cursors(who, a.name)
    after, mafter = _read_int(cfile, -1), _read_int(mfile, 0)
    code, d = http("GET", f"/api/signal?as={urllib.parse.quote(who['id'])}&after={after}&mafter={mafter}", timeout=5)
    if code != 200:
        _fail(code, d)
    print(json.dumps(d))


def cmd_inbox(a, root: Path) -> None:
    import urllib.parse
    who = me(a, root)
    cf = _cursors(who, a.name)[1]
    try:
        after = int(cf.read_text())
    except (OSError, ValueError):
        after = 0
    # --wait: block until a message arrives (forever, or up to N seconds); without it, just check.
    end = None if a.wait is None else (float("inf") if a.wait < 0 else time.time() + a.wait)
    local = _bus_read(who)  # sent on this machine while the hub was unreachable (to us, or by us before it came back)
    d = {"messages": []}
    while not local:
        # Waiting on the hub with a fallback bus beside it: at most a minute at a time, so a message a session sends
        # on the bus (its own hub calls failing) still arrives.
        left = 0 if end is None else max(0.0, min(end - time.time(), 60))
        code, d = http("GET", f"/api/inbox?as={urllib.parse.quote(who['id'])}&after={after}&timeout={left:.0f}",
                       timeout=left + 30, fatal=False)  # even after a fallback: the hub may be back
        if code is None:  # unreachable: the fallback bus meanwhile, then the hub again, until the deadline
            why, d = d, {"messages": []}
            local = _bus_read(who, 0 if end is None else max(0.0, min(15, end - time.time())))
            if local or end is None or time.time() >= end:
                if not local:
                    print(f"no new messages (can't reach the inbox: {why}; this machine's fallback bus has none either)")
                    return
                break
            continue
        if code != 200:
            _fail(code, d)
        after = d["lines"]
        local = _bus_read(who)
        if d["messages"] or local or end is None or time.time() >= end:
            break
    for m in [*d["messages"], *local]:
        if a.json:
            print(json.dumps(m, ensure_ascii=False))
            continue
        print(_msg_text(m))
    if not d["messages"] and not local:
        print("no new messages")
    # Saved after printing: a crash re-delivers rather than drops.
    cf.parent.mkdir(parents=True, exist_ok=True)
    cf.write_text(str(after))
    _bus_seen(who)


# Actions that wake a waiting agent; the same tuple as serve.py's SIGNAL (a test compares them).
SIGNAL = ("accepted", "rejected", "refresh", "chose", "dismissed", "verdict", "read", "asked", "reopened")


def _norm(name: str) -> str:
    """A session name as the server normalizes it (serve.py's agent_name)."""
    return re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")[:63].rstrip("-")


def _out(text: str) -> None:
    # UTF-8 bytes, whatever the console's encoding: a click's note can hold any character, and
    # Windows' default code page would fail on it.
    sys.stdout.buffer.write(text.encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def _read_int(p: Path, default: int) -> int:
    try:
        return int(p.read_text().strip())
    except (OSError, ValueError):
        return default


def _save_int(p: Path, n: int) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(n))


def local_clicks(root: Path, name: str | None, after: int, ident: str | None = None, names=()) -> tuple:
    """(line count, click lines past `after`) read straight from decisions.jsonl: what `wait` falls
    back to while the inbox server on this machine is down. The server's rules: lines split on
    "\\n" only (a note can hold U+2028), a click on a card another session owns is skipped, and a
    cursor below 0 or past the end means "from now". name None means every click. A click carrying an
    owner_id is mine when it is `ident`; one without is mine when its owner is `name` or in `names`."""
    try:
        lines = (root / ".review" / "decisions.jsonl").read_bytes().decode("utf-8", errors="replace").split("\n")[:-1]
    except OSError:
        return max(after, 0), []
    if after < 0 or after > len(lines):
        return len(lines), []
    out = []
    for line in lines[after:]:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("action") not in SIGNAL:
            continue
        if name is None:
            mine = True
        elif e.get("owner_id") and ident:
            mine = e["owner_id"] == ident
        else:
            mine = e.get("owner") in (None, "", name, *names)
        if mine:
            out.append(line)
    return len(lines), out


def cmd_wait(a, root: Path) -> None:
    """Block until the user clicks one of your cards or a message lands for you; print it and exit.
    Run it in the background and start it again each time it returns."""
    import urllib.parse
    is_remote = bool(remote()[0])
    watcher = os.environ.get("HIROBA_WATCHER") or "agent"
    me_ = None
    if _hint(a) or session_id():
        try:
            me_ = me(a, root)
        except NoBus:
            if a.name:  # keep listening for the hub, as by that name
                me_ = {"id": a.name, "name": a.name, "legacy": True}
        except SystemExit:
            if a.name:
                raise  # a name that can't be resolved is an error; no name at all falls back to every click
    name = me_["id"] if me_ else None
    if name:
        cfile, mfile = _cursors(me_, a.name)
    else:  # no name is what watch.sh was: every click, no messages, one shared cursor
        cfile, mfile = (_cursor_file(watcher, "clicks") if is_remote else root / ".review" / ".watch_cursor"), None
    want_msgs = bool(name) and not a.clicks_only
    after, mafter = _read_int(cfile, -1), (_read_int(mfile, 0) if mfile else 0)
    end = float("inf") if a.timeout is None else time.time() + a.timeout
    warned = False
    while True:
        local = _bus_read(me_) if want_msgs else []
        if local:  # sent on this machine while the hub was unreachable: delivered first, the hub asked next time
            for m in local:
                _out(json.dumps(m, ensure_ascii=False) if a.json else _msg_text(m))
            _bus_seen(me_)
            return
        # At most a minute on the hub at a time when messages are wanted: one a session sends on the fallback bus (its
        # own hub calls failing) is then picked up within a minute.
        left = max(0.0, min(end - time.time(), 60 if want_msgs else 1500))
        if name:
            path = (f"/api/wait?as={urllib.parse.quote(name)}&after={after}&mafter={mafter}"
                    f"&timeout={left:.0f}&msgs={1 if want_msgs else 0}")
        else:
            path = f"/api/wait?who={urllib.parse.quote(watcher)}&after={after}&timeout={left:.0f}"
        code, d = http("GET", path, timeout=left + 30, fatal=False)
        clicks, msgs = [], []
        if code == 200:
            after, clicks = d["lines"], d["clicks"]
            if name:
                mafter, msgs = d["msg_lines"], d["messages"]
                if want_msgs and not d["msgs"] and not warned:
                    print("note: the inbox didn't get a valid key from this machine, so messages aren't included (clicks only)",
                          file=sys.stderr)
                    warned = True
        elif code is None and not is_remote:
            # The server on this machine is down: read the log directly, as watch.sh did.
            after, clicks = local_clicks(root, _norm(me_["name"] or name) if name else None, after, name,
                                     [_norm(n) for n in [a.name, *(me_.get("names") or [])] if n] if name else ())
        elif code is not None:
            _fail(code, d)
        for line in clicks:
            _out(line)
        for m in msgs:
            _out(json.dumps(m, ensure_ascii=False) if a.json else _msg_text(m))
        # Saved after printing: a crash re-delivers rather than drops.
        if after >= 0:
            _save_int(cfile, after)
        if mfile and want_msgs:
            _save_int(mfile, mafter)
        if clicks or msgs or time.time() >= end:
            return
        if code is None:  # unreachable: the fallback bus for 15 s (or just look again in 15 s, like watch.sh)
            if want_msgs and me_.get("id"):
                local = _bus_read(me_, max(0.0, min(15, end - time.time())))
                if local:
                    for m in local:
                        _out(json.dumps(m, ensure_ascii=False) if a.json else _msg_text(m))
                    _bus_seen(me_)
                    return
            else:
                time.sleep(max(0.0, min(15, end - time.time())))


def _dur(s) -> str:
    if s is None:
        return "-"
    s = int(s)
    if s < 120:
        return f"{s}s"
    if s < 7200:
        return f"{round(s / 60)}m"
    if s < 172800:
        return f"{s / 3600:.1f}h"
    return f"{s / 86400:.1f}d"


def format_metrics(d: dict) -> str:
    """GET /api/metrics as plain lines: count, median and p90 of each wait."""
    def row(label: str, st: dict, unit: str = "") -> str:
        if not st or not st.get("count"):
            return f"  {label}: none yet"
        fmt = (lambda v: f"{v}") if unit == "n" else _dur
        return f"  {label}: {st['count']}, median {fmt(st['median'])}, p90 {fmt(st['p90'])}"
    days = f"{d['days']:g} day" + ("" if d["days"] == 1 else "s")
    out = [f"Wait times, last {days} (since {d['since']})"
           + ("" if d.get("logging", True) else ". Logging is off (Settings → Wait-time metrics)")]
    if d.get("metrics_from"):
        out.append(f"Pickups, views and the rest are logged since {d['metrics_from']}; older numbers come from the click log.")
    else:
        out.append("Nothing logged yet: only card to click comes from the older logs.")
    out.append("Cards")
    out.append(row("posted to first view", d["posted_to_view"]))
    pc = d["posted_to_click"]
    out.append(row("posted to first click", pc["all"]))
    for k in sorted(pc):
        if k != "all":
            out.append(row(f"  ... {k}", pc[k]))
    out.append(row("accepted or chose to card gone (upper bound)", d["approved_to_gone"]))
    out.append(row("asked or Not now with a reason to the next version", d["asked_to_answer"]))
    r = d["rounds"]
    out.append(row("versions per round, up to a final click", r, "n")
               + (f"; rejected or update requested: {round(r['rework_share'] * 100)}%" if r.get("rework_share") is not None else ""))
    o = d["overtaken"]
    out.append(f"  overtaken: {o['stale_clicks']} clicks on a changed card, {o['refused_clicks']} on an answered one, "
               f"{o['rewritten_after_view']} views rewritten before a click")
    out.append("Agents")
    cp = d["click_to_pickup"]
    out.append(row("click to pickup", cp) + (f"; {cp['not_picked_up']} not picked up yet" if cp.get("not_picked_up") else ""))
    out.append(row("message to pickup", d["message_to_pickup"]))
    out.append(row("broadcast to each reader", d["broadcast_to_pickup"]))
    nl = d["no_listener"]
    n = nl["periods"]["count"]
    out.append(f"  no agent listening: {_dur(nl['total_s'])} in {n} stretch{'' if n == 1 else 'es'}"
               + (", now too" if nl.get("now") else ""))
    if d.get("claims"):
        out.append("  claims: " + ", ".join(f"{v} {k}" for k, v in sorted(d["claims"].items())))
    if d.get("sessions"):
        out.append("Sessions (blocked, waiting on you)")
        for sid, x in sorted(d["sessions"].items(), key=lambda kv: -(kv[1]["blocked_s"] + kv[1]["waiting_s"])):
            who = f"{x['name']} ({sid})" if x.get("name") else sid
            out.append(f"  {who}: blocked {_dur(x['blocked_s'])}{' (now)' if x.get('blocked_now') else ''}, "
                       f"waiting {_dur(x['waiting_s'])}{' (now)' if x.get('waiting_now') else ''}")
    return "\n".join(out)


def cmd_metrics(a, root: Path) -> None:
    """The reviewer's wait times, from the hub: only on the hub's own machine (or a signed-in browser), never with
    an agent key from elsewhere."""
    code, d = http("GET", f"/api/metrics?days={a.days:g}", timeout=60)
    if code != 200:
        _fail(code, d)
    if a.json:
        print(json.dumps(d, ensure_ascii=False))
    else:
        print(format_metrics(d))


def cmd_pair(a, root: Path) -> None:
    """Get this machine its own key: the inbox shows the request on /settings, the user types the PIN."""
    import socket
    url = (a.url or remote()[0]).rstrip("/")
    if not url:
        sys.exit("pass --url http://<inbox host>:8790, the inbox to pair with")
    name = a.name or re.sub(r"[^\w.-]", "-", socket.gethostname().split(".")[0]).strip("-._") or "machine"
    space = (a.space or "").strip()
    if space and not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", space):
        sys.exit("--space is a space id: lowercase letters, digits and dashes, starting with a letter")
    if clear_key_problem(url, space, https_only(_config())):  # the new key would come back in the clear
        sys.exit(f"pairing for the space {space} goes only over HTTPS or on this machine: pass --url with the hub's "
                 "https name")
    if not space or space == "personal":
        # Where the key will go, settled before the hub is asked: an approved key that can't be kept is a wasted pairing.
        if not a.key_file and keystore.backend() is None and not keystore.plaintext_config_ok():
            sys.exit(f"Nowhere safe to keep this machine's key: {keystore.missing()}.\n"
                     f"Fix that and run board.py pair again, or pass --key-file to keep it in "
                     f"{keystore.key_file(_config_path())} (plain text, mode 600; board.py doctor will warn).")
        hub_cfg = _hub_config(_config(), url)
        if hub_cfg and not a.key_file and keystore.backend() is None:
            sys.exit(f"{_config_path()} is the hub's own config ({hub_cfg}): its \"token\" is the hub's shared token, and "
                     "pairing would replace it. Pass --key-file, or point HIROBA_CONFIG at a file of this machine's own.")
        if not a.key_file and keystore.backend() is not None:
            try:
                keystore.probe(_config_path())  # a write, read and delete that really work, before the hub is asked
            except keystore.StoreError as e:
                sys.exit(f"The secret store doesn't work here: {e}.\nFix that and run board.py pair again, or pass "
                         f"--key-file to keep the key in {keystore.key_file(_config_path())} (plain text, mode 600).")
        elif a.key_file:
            try:
                keystore.probe(_config_path(), use_file=True)
            except (keystore.StoreError, OSError) as e:
                sys.exit(f"can't write {keystore.key_file(_config_path())}: {e}")
    code, d = http("POST", "/api/pair/start", {"name": name, **({"space": space} if space else {})}, url=url, token="")
    if code != 201:
        _fail(code, d)
    mins = max(1, round((d["expires"] - time.time()) / 60))
    print(f"Pairing {name} with {url}.\nOn a device allowed to open the inbox, go to {url}/settings and enter this PIN:\n\n"
          f"    {d['pin']}\n\nIt expires in {mins} minutes. Waiting for approval...", flush=True)
    while True:
        code, r = http("GET", f"/api/pair/poll?id={d['id']}&timeout=50", url=url, token="", timeout=80, fatal=False)
        if code is None:  # a network blip: keep waiting, the inbox expires the request on its own
            time.sleep(5)
            continue
        if code == 404:
            sys.exit("the pairing request is gone (it expired, or the inbox restarted): run board.py pair again")
        if code != 200:
            _fail(code, r)
        if r["status"] == "pending":
            continue
        if r["status"] != "approved":
            sys.exit(f"pairing {r['status']}")
        break
    got = r.get("space") if isinstance(r.get("space"), str) and re.fullmatch(r"[a-z][a-z0-9-]{0,30}", r["space"]) else ""
    if space and not got and space != "personal":
        # A hub that gives keys no space would hand back a base key: filed under "work", it would put work in personal.
        sys.exit(f"the inbox approved a key without a space, so it isn't saved as the key of {space}: "
                 "the hub has no spaces (or is older). Pair without --space for its one key.")
    if clear_key_problem(url, got, https_only(_config()) or r.get("https_only") is True):  # (the hub refuses it too)
        sys.exit(f"the inbox gave this machine a key of {got} over plain HTTP, so it isn't saved: revoke it in "
                 "Settings -> Machines and pair again with --url set to the hub's https name")
    cfgp = _config_path()
    asked = space
    # The hub serves this key only over HTTPS: kept in the same write as the key's url, never sent over plain HTTP.
    strict = {"https_only": True} if r.get("https_only") is True and (got or space) in ("", "personal") else {}
    if not space and got not in ("", "personal"):
        # Paired without --space, and the reviewer gave the key another space: every client sends the base key as
        # personal's (to a plain http:// url too), so the key goes under space_keys like any key of that space.
        space = got
    if space and (got or space) != "personal":
        # The key of the space the reviewer approved (it may differ from the one asked for), beside the others, in
        # config.json (mode 600) as before: the secret store keeps this machine's base key.
        named = got or space

        def put(cfg):
            keys = cfg.get("space_keys") if isinstance(cfg.get("space_keys"), dict) else {}
            entry = keys.get(named) if isinstance(keys.get(named), dict) else {}
            cfg.update(url=url, space_keys={**keys, named: {**entry, "token": r["token"]}})
        _config_edit(put)
        print(f"Paired as {r['name']}: saved the inbox url and this machine's key to {cfgp} (the key of the space "
              f"{named})")
    elif keystore.backend() is None and not a.key_file:  # Windows, as before 0.24.0: the key in config.json
        if not keystore.plaintext_config_ok():  # asked for a space, given personal: checked only now
            sys.exit(f"Paired, but the reviewer gave this key the space personal, this machine's own, and there is "
                     f"nowhere safe to keep it: {keystore.missing()}. Revoke {r['name']} in Settings -> Machines and "
                     "pair again with --key-file, or once the machine has a secret store.")
        _config_edit(lambda cfg: cfg.update(url=url, token=r["token"], **strict))
        print(f"Paired as {r['name']}: saved the inbox url and this machine's key to {cfgp} "
              f"({keystore.missing()}: the key is in that file as plain text, mode 600)")
    else:
        try:
            where = keystore.save(url, r["token"], cfgp, use_file=a.key_file)
        except keystore.StoreError as e:
            sys.exit(f"Paired, but the key couldn't be kept: {e}. Revoke {r['name']} in Settings -> Machines, "
                     "fix that, and pair again.")
        # The url, and no "token": the one config.json held was this machine's earlier key, which pair always replaced.
        # Never in the hub's own config, where "token" is the shared token serve.py uses.
        _config_edit(lambda cfg: (cfg.update(url=url, **strict), None if _hub_config(cfg, url) else cfg.pop("token", None)))
        print(f"Paired as {r['name']}: saved the inbox url to {cfgp} and this machine's key to "
              f"{keystore.describe(where, cfgp)}, under {keystore.account(url)}")
    if asked and got and got != asked:
        print(f"Note: you asked for {asked}; the reviewer gave the key the space {got}, and it is saved under that name.")
    if got and not asked and got != "personal":
        print(f"Note: the hub gave this key the space {got}, so it is saved under space_keys.{got}, not as this "
              f"machine's base key (which is personal's). Sessions use it in the folders listed under "
              f"space_keys.{got}.paths, or with \"default_space\": \"{got}\".")
    elif got and not asked:
        print(f"Note: the hub gave this key the space {got}; it is this machine's base key.")
    if os.environ.get("HIROBA_TOKEN") or os.environ.get("HIROBA_URL"):
        print("Note: HIROBA_TOKEN / HIROBA_URL are set in this environment and override the config file.")


def _config_edit(change) -> None:
    """Rewrite config.json with change(cfg) applied, under _config_locked (mark_https_only, here and in the hooks, takes
    the same lock): read just before the write, so a field another program set a moment ago stays, written to a 0600
    temporary file (never readable by others, even for a moment; UTF-8 with no BOM) and moved over the old one in one
    step."""
    with _config_locked():
        cfgp = _config_path()
        cfg = _config()
        change(cfg)
        cfgp.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfgp.with_name(f"{cfgp.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as h:
            json.dump(cfg, h, indent=1)
        os.replace(tmp, cfgp)


def cmd_key(a, root: Path) -> None:
    """Where this machine's agent key lives (never the key itself), and moving or removing it."""
    cfgp = _config_path()
    cfg = _config()
    url = (os.environ.get("HIROBA_URL") or cfg.get("url") or "").rstrip("/")
    legacy = cfg.get("token") if isinstance(cfg.get("token"), str) and cfg.get("token") else ""
    if a.key_cmd == "status":
        key, where = keystore.lookup(url, cfg, cfgp)
        if not url or keystore.here(url):
            lk = keystore.local_key_file(cfg)
            print(("no hub url" if not url else f"hub {url}") + ": the hub runs on this machine; its agents send "
                  + (f"the local agent key the hub keeps in {lk}" if where == "local-key" else
                     f"{keystore.describe(where, cfgp)}" if key else f"nothing yet (no readable {lk}: start the hub)"))
            if legacy:
                print(f"{cfgp} has a \"token\": the hub's shared token, which serve.py reads there; it is not moved"
                      if not url or _hub_config(cfg, url) else f"also: a \"token\" in {cfgp}: board.py key forget removes it")
            return
        print(f"hub {url} (account {keystore.account(url)})")
        b = keystore.backend()
        print(f"secret store: {b.title if b else 'none (' + keystore.missing() + ')'}")
        if b is not None:
            try:
                b.get(keystore.account(url))
            except keystore.StoreError as e:
                print(f"secret store error: {e}")
        print(f"key: {keystore.describe(where, cfgp)}" if key else
              "key: none: the user pairs this machine with board.py pair")
        why = _hub_config(cfg, url) if legacy else ""
        if why:
            print(f"{cfgp} is the hub's own config ({why}): its \"token\" is the hub's shared token, and stays there")
        elif legacy and where != "config":
            print(f"also: a \"token\" in {cfgp}, unused while the key above exists: board.py key migrate, or forget")
        elif where == "config" and b is not None:
            print("move it out of the plain file: board.py key migrate")
        return
    if not url:
        sys.exit("no hub url: the hub runs on this machine and its own agents need no key. A \"token\" in "
                 f"{cfgp} is the hub's shared token (serve.py reads it there): leave it")
    if a.key_cmd == "migrate":
        if not legacy:
            k, where = keystore.stored(url, cfgp)
            sys.exit(f"nothing to move: {cfgp} holds no \"token\"" + (f"; the key is in {keystore.describe(where, cfgp)}" if k else ""))
        why = _hub_config(cfg, url)
        if why:
            sys.exit(f"{cfgp} is the hub's own config ({why}): its \"token\" is the hub's shared token, which serve.py "
                     "reads there, so it stays.")
        if not a.key_file and keystore.backend() is None:
            sys.exit(f"Nowhere safe to move it: {keystore.missing()}. Fix that, or pass --key-file to keep it in "
                     f"{keystore.key_file(cfgp)} (plain text, mode 600).")
        held, where = keystore.stored(url, cfgp)
        if held and held != legacy:
            sys.exit(f"{keystore.describe(where, cfgp)} already holds a different key for {url}, the one board.py uses. "
                     f"Remove \"token\" from {cfgp} by hand, or run board.py key forget first to move this one in.")
        try:
            where = keystore.save(url, legacy, cfgp, use_file=a.key_file)
        except keystore.StoreError as e:
            sys.exit(f"the key stays in {cfgp}: {e}")
        # Only a token that is still the one just moved goes: a newer one written meanwhile stays for the next migrate.
        _config_edit(lambda c: c.pop("token", None) if c.get("token") == legacy else None)
        print(f"moved the key for {url} from {cfgp} to {keystore.describe(where, cfgp)}")
        return
    try:  # forget
        gone = keystore.forget(url, cfgp)
    except keystore.StoreError as e:
        sys.exit(str(e))
    why = _hub_config(cfg, url) if legacy else ""
    if legacy and not why:
        _config_edit(lambda c: c.pop("token", None) if c.get("token") == legacy else None)
        gone.append("config")
    elif why:
        print(f"left \"token\" in {cfgp}: it is the hub's own config ({why}), and serve.py reads it there")
    print(f"removed the key for {url} from " + ", ".join(keystore.describe(g, cfgp) for g in gone) if gone else
          f"no key for {url} was kept here")
    if gone:
        print("The hub still knows the machine: revoke it in Settings -> Machines to cut its key there too.")


def _text(v: str | None) -> str | None:
    return sys.stdin.read() if v == "-" else v


def _ref_url(r: str) -> str:
    import urllib.parse
    return "/api/ref/" + urllib.parse.quote(r.strip("/"), safe="/")


_REF_GET_ONLY = [False]  # set once a hub shows it has no POST read route: the rest of this run goes straight to GET


def _no_post_read(code: int, d) -> bool:
    """Whether an answer to POST /api/ref/search or /api/ref/get is a hub older than the route. 404 or 405 (a hub with
    the route answers 404 only as "no such entry"); 0.24 and older read the path as a write, and answer a body with no
    "as" with 400 "'as' must be...", or 403 on a read-only hub."""
    if code in (404, 405):
        return d != "no such entry"
    if code == 400 and isinstance(d, dict):
        return str(d.get("message", "")).startswith("'as' must be")
    return code == 403 and d == "The reference is read-only on this hub."


def _ref_read(post_path: str, body: dict, get_path: str) -> tuple:
    """A reference lookup with its words or id in a POST body, so they stay out of the hub's log and a proxy's. A hub
    older than the route gets the GET instead, once, and this run remembers it."""
    if not _REF_GET_ONLY[0]:
        code, d = http("POST", post_path, body)
        if not _no_post_read(code, d):
            return code, d
        _REF_GET_ONLY[0] = True
    return http("GET", get_path)


def _checked(e: dict) -> str:
    """"  checked 12d ago" for an entry an agent writes; a rule or a decision has no age worth showing."""
    days = e.get("checked_days")
    return f"  checked {days}d ago" if e.get("kind") in ("machine", "project", "term", "fact") and isinstance(days, int) else ""


_PICK_OPT = re.compile(r"^\s*[-*] \*\*\(([a-z])\)")
_PICK_Q = re.compile(r"^\s*(?:#{2,4}\s*|\*\*)(\d+)\.\s")
_PICK_STEP = re.compile(r"\*\*go\b|\bgo line\b|\bpublish\w*[^:\n]{0,40}:", re.I)
_PICK_LIST = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")


def brief_decision(body: str, picks: str) -> str | None:
    """A recorded pick without the whole card, to save an agent's tokens: the pick line, the destination, the go and
    publish lines and the options picked. None when that can't be told apart for sure (then print the whole body)."""
    head, _, card = body.partition("\n\n")
    if not head.startswith("Picked: ") or "```" in card or "~~~" in card:
        return None
    want = set()
    for tok in picks.split("|")[0].split():
        q, sep, letters = tok.rpartition(":")
        if tok != "go":
            want.update((q if sep else "", l) for l in letters.split("+"))
    multi = any(q for q, _ in want)
    named = {}  # (question, letter) -> the option's first line, for a pick that points at another ("Both, (a) first")
    q = ""
    for line in card.splitlines():
        m, o = _PICK_Q.match(line), _PICK_OPT.match(line)
        if m and not o:
            q = m.group(1)
        elif o:
            named[(q if multi else "", o.group(1))] = line
    lines, keep, found, q, qline, i = card.splitlines(), [], set(), "", "", 0
    while i < len(lines):
        line = lines[i]
        m, o = _PICK_Q.match(line), _PICK_OPT.match(line)
        if m and not o:
            q, qline = m.group(1), line
        elif o:
            key = (q if multi else "", o.group(1))
            end = i + 1
            while end < len(lines) and lines[end].startswith((" ", "\t")) and not _PICK_OPT.match(lines[end]):
                end += 1
            if key in want:
                if qline:  # what was asked: a pick's title alone rarely says it
                    keep.append(qline)
                    qline = ""
                keep += lines[i:end]
                for other in re.findall(r"\(([a-z])\)", " ".join(lines[i:end]).replace(f"({key[1]})", "")):
                    ref_ = (key[0], other)
                    if ref_ not in want and ref_ in named and f"(named above) {named[ref_].strip()}" not in keep:
                        keep.append(f"(named above) {named[ref_].strip()}")
                found.add(key)
            i = end
            continue
        elif line.lower().startswith("destination:") or _PICK_STEP.search(line):
            end = i + 1
            while end < len(lines) and lines[end].strip() and not _PICK_OPT.match(lines[end]):
                end += 1
            if lines[end - 1].rstrip(" *").endswith(":"):  # "Go = all of:" and its list after a blank line
                while end < len(lines) and (not lines[end].strip() or _PICK_LIST.match(lines[end])):
                    end += 1
            keep += [l for l in lines[i:end] if l.strip()]
            i = end
            continue
        i += 1
    said = any(_PICK_STEP.search(l) for l in keep)
    if found != want or not (want or said):
        return None
    out = head + "\n\n" + "\n".join(keep)
    return out if len(out) < len(body) else None


def cmd_card(a) -> None:
    """A card's raw Markdown, from the hub: what an agent reads in place of the page."""
    import urllib.parse
    code, d = http("GET", "/api/card?" + urllib.parse.urlencode({"path": a.path}))
    if code in (401, 403):  # a hub older than the route answers it as a page, not as an agent's call
        sys.exit("the hub refused to give the card: a hub older than 0.25 can't; else check board.py doctor")
    if code != 200:
        _fail(code, d)
    if a.json:
        return print(json.dumps(d, ensure_ascii=False))
    sys.stdout.write(d["content"])


DIAGRAM_LEFT_OUT = "(diagram left out: ref get --full)"
_DIAGRAM = re.compile(r"(?ms)^[ \t]*(`{3,}|~{3,})[ \t]*mermaid\b[^\n]*\n.*?^[ \t]*\1[`~]*[ \t]*$")


def without_diagrams(body: str) -> str:
    """An entry's body as an agent reads it: a mermaid diagram is for the page, so one line stands for it."""
    return _DIAGRAM.sub(DIAGRAM_LEFT_OUT, body)


def cmd_ref(a, root: Path) -> None:
    """The reference store on the inbox server: look things up before asking another session,
    record what got settled. Always over HTTP, like messages."""
    import urllib.parse
    op = a.ref_cmd
    if op == "search":
        words, kind = " ".join(a.query), a.kind or ""
        q = urllib.parse.urlencode({k: v for k, v in (("q", words), ("kind", kind), ("limit", a.limit)) if v})
        code, d = _ref_read("/api/ref/search", {k: v for k, v in (("q", words), ("kind", kind), ("limit", a.limit)) if v},
                            "/api/ref?" + q)
        if code != 200:
            _fail(code, d)
        if a.json:
            return print(json.dumps(d, ensure_ascii=False))
        for h in d:
            flags = "".join(f" [{f}]" for f, on in (("unverified", h.get("unverified")), ("retired", h.get("state") != "active")) if on)
            where = f" [{h['space']}]" if isinstance(h.get("space"), str) else ""  # a hub with spaces says where each lives
            print(f"{h['ref']}  {h['title']}{flags}{where}{_checked(h)}" + (f"\n    {h['snippet']}" if h.get("snippet") else ""))
        if not d:
            print("nothing found")
        more = max([h["more_decisions"] for h in d if isinstance(h.get("more_decisions"), int)] or [0])
        if more > 0:  # the hub's cap left decisions out (an older hub doesn't say, and gets no hint)
            print(f"{more} more decision{'s' if more != 1 else ''}: --kind decision")
        return
    if op == "rules":
        code, d = http("GET", "/api/ref?kind=rule&limit=100")
        if code != 200:
            _fail(code, d)
        if a.json:
            return print(json.dumps(d, ensure_ascii=False))
        for h in d:
            src = h.get("source") or {}
            print(f"{h['ref']}  {h['title']}\n    source: " + ("Hiroba default" if src.get("by") == "hiroba" and src.get("default")
                                                              else f"{src.get('by', '?')} via {src.get('via', '?')}"))
        if len(d) >= 100:
            c2, ix = http("GET", "/api/ref/index")
            total = (ix.get("counts") or {}).get("rule", len(d)) if c2 == 200 and isinstance(ix, dict) else len(d)
            if total > len(d):
                print(f"showing {len(d)} of {total}")
        print("nothing binds you yet" if not d else "Read one in full: board.py ref get rule/<id>")
        return
    if op == "index":
        code, d = http("GET", "/api/ref/index")
        if code != 200:
            _fail(code, d)
        return print(json.dumps(d, ensure_ascii=False) if a.json else d.get("text", ""))
    if op == "get":
        sp = {"space": a.space} if a.space else {}
        code, d = _ref_read("/api/ref/get", {"ref": a.ref.strip("/"), **sp},
                            _ref_url(a.ref) + ("?" + urllib.parse.urlencode(sp) if sp else ""))
        if code != 200:
            _fail(code, d)
        if a.json:
            return print(json.dumps(d, ensure_ascii=False))
        src = d.get("source") or {}
        print(f"{d['kind']}/{d['id']}  v{d['version']}  {d['title']}" + ("  [unverified]" if d.get("unverified") else "")
              + ("  [retired]" if d.get("state") != "active" else "") + _checked(d)
              + (f"  [space {d['space']}" + (f"; also in {', '.join(d['also_in'])}" if d.get("also_in") else "") + "]"
                 if isinstance(d.get("space"), str) else ""))
        if src.get("by") == "hiroba" and src.get("default"):
            print("source: Hiroba default")  # seeded from default_rules.json; binds like the user's own rules
        else:
            print(f"source: {src.get('by', '?')} via {src.get('via', '?')}" + (f" ({src['card']})" if src.get("card") else ""))
        fields = d.get("fields") or {}
        brief = brief_decision(d.get("body") or "", str(fields.get("picks") or "")) if d["kind"] == "decision" and not a.full else None
        if brief:
            print("\n" + brief + "\n\n(card text left out; the whole of it: ref get " + f"{d['kind']}/{d['id']} --full)")
        elif d.get("body"):
            print("\n" + (d["body"] if a.full else without_diagrams(d["body"])))
        for k, v in fields.items():
            shown = k in ("card", "sha", "action", "picks") or (k == "destination" and "destination:" in (brief or "").lower())
            if not (brief and shown):  # the rest is already above, or in the source line
                print(f"{k}: {v}")
        for l in d.get("links", []):
            print(f"link: {l['from']} {l['rel']} {l['to']}")
        return
    if op == "set":
        cur = None
        if a.version is not None:
            code, cur = _ref_read("/api/ref/get", {"ref": a.ref.strip("/")}, _ref_url(a.ref))
            if code != 200:
                _fail(code, cur)
        fields = dict((cur or {}).get("fields") or {})
        for f in a.field or []:
            k, sep, v = f.partition("=")
            if not sep:
                sys.exit(f"--field needs key=value: {f}")
            if v:
                fields[k] = v
            else:
                fields.pop(k, None)
        body = _text(a.body)
        if body and DIAGRAM_LEFT_OUT in body:  # the short view written back would lose the diagram
            sys.exit("that body was copied from the short view and would drop a diagram: start from ref get --full")
        d_body = {"as": me(a, root)["id"], "sid": session_id(), "title": a.title or (cur or {}).get("title") or "",
                  "body": body if body is not None else (cur or {}).get("body", ""), "fields": fields,
                  "state": "retired" if a.retire else "active", "version": a.version}
        code, d = http("POST", _ref_url(a.ref), d_body)
        if code != 200:
            _fail(code, d)
        return print(f"saved {d['kind']}/{d['id']} (v{d['version']})")
    if op == "verify":
        code, d = http("POST", _ref_url(a.ref) + "/verify", {"as": me(a, root)["id"], "sid": session_id()})
        if code != 200:
            _fail(code, d)
        return print(f"verified {d['kind']}/{d['id']}")
    if op in ("link", "unlink"):
        code, d = http("POST", f"/api/ref/{op}", {"as": me(a, root)["id"], "sid": session_id(), "from": a.src, "rel": a.rel, "to": a.dst})
        if code not in (200, 201):
            _fail(code, d)
        return print(f"{op}ed {a.src} {a.rel} {a.dst}" if op == "link" else ("removed" if d.get("removed") else "no such link"))
    if op == "propose":
        code, d = http("POST", "/api/ref/propose", {"as": me(a, root)["id"], "sid": session_id(), "ref": a.ref, "title": a.title,
                                                   "body": _text(a.body) or "", "from": a.src or ""})
        if code != 201:
            _fail(code, d)
        return print(f"proposed: the user decides on the inbox card {d['card']}")


def main() -> None:
    ap = argparse.ArgumentParser(prog="board.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status")
    s.add_argument("--as", dest="name")
    s.add_argument("--task")
    s.add_argument("--card")
    s.add_argument("--point", action="append")
    s.add_argument("--blocker")
    s.add_argument("--clear-blocker", action="store_true")
    s.add_argument("--summary", help="one line on what is done and what is left (600 characters); replaces the last one")
    c = sub.add_parser("claim")
    c.add_argument("card")
    c.add_argument("--as", dest="name")
    c.add_argument("--ttl", default="2h")
    c.add_argument("--note")
    r = sub.add_parser("release")
    r.add_argument("card")
    r.add_argument("--as", dest="name")
    fz = sub.add_parser("finding", help="write Fixed / Withdrawn / Tracked under a finding of a findings/ card, through the hub")
    fz.add_argument("kind", choices=("fixed", "withdrawn", "tracked"))
    fz.add_argument("--as", dest="name", help="your session id or name (default: this Claude Code session); must be the card's owner")
    fz.add_argument("card", help="the card, e.g. findings/Review.md")
    fz.add_argument("item", help="the finding, e.g. F3")
    fz.add_argument("--ref", required=True, help="a commit, PR or card link (fixed), why it isn't real (withdrawn), backlog/<title>.md (tracked); one line, up to 300 characters")
    ar = sub.add_parser("archive", help="take a card you own out of the queue, keeping its text and history")
    ar.add_argument("card", help="the card, e.g. decisions/Old choice.md")
    ar.add_argument("--reason", help="why, one line (\"PR merged\")")
    ar.add_argument("--sha", help="refuse unless the card still has this sha (default: its sha now)")
    ar.add_argument("--as", dest="name", help="your session id or name (default: this Claude Code session); must be the card's owner")
    im = sub.add_parser("image", help="send an image for a card to the hub and print the Markdown line that shows it")
    im.add_argument("file", help="a PNG, JPEG, GIF or WebP file, up to 5 MB")
    im.add_argument("--alt", help="the image's text for screen readers and broken loads (default: the file name)")
    po = sub.add_parser("post", help="post a card (draft, decision, findings, report) to the hub with this machine's key")
    po.add_argument("file", help='the card file (Markdown, UTF-8), or "-" to read it from stdin')
    po.add_argument("--platform", required=True, help="its folder: slack, github, decisions, findings, reports...")
    po.add_argument("--title", required=True, help="its title, the file name without .md")
    po.add_argument("--as", dest="name", help="your session id or name, the card's owner (default: this Claude Code session)")
    po.add_argument("--sid", help="your host session id (default: CLAUDE_CODE_SESSION_ID)")
    po.add_argument("--overwrite", action="store_true", help="replace the card of that title (else the hub answers 409)")
    sub.add_parser("list")
    cd = sub.add_parser("card", help="print a card's raw Markdown, e.g. decisions/x.md")
    cd.add_argument("path")
    cd.add_argument("--json", action="store_true", help="with its sha")
    st = sub.add_parser("settings", help="what the reviewer set: the voice, the platforms you may draft for and how each is sent")
    st.add_argument("--json", action="store_true", help="the hub's reply as JSON, anything key-like left out")
    sub.add_parser("doctor", help="check this machine's setup (config, reaching the hub, its key, the reference store) and say what to fix")
    m = sub.add_parser("send", help="message another session (or * for everyone); always goes through the inbox server")
    m.add_argument("--as", dest="name")
    m.add_argument("--to", help="a session id, a name or *; optional with --re, which answers its sender")
    m.add_argument("--re", type=_msg_ref, help="the id of the message this answers (L<n>: one sent on this machine's fallback bus)")
    m.add_argument("--urgent", action="store_true",
                   help="reach the recipient's running turn after its current tool call, not at the turn's end")
    m.add_argument("text", help='the message, or "-" to read it from stdin')
    g = sub.add_parser("signal", help="counts only: how many clicks and messages wait for you")
    g.add_argument("--as", dest="name")
    i = sub.add_parser("inbox", help="print messages for you since the last check")
    i.add_argument("--as", dest="name")
    i.add_argument("--wait", nargs="?", type=float, const=-1, default=None, metavar="SECONDS",
                   help="block until one arrives (no value: wait for good)")
    i.add_argument("--json", action="store_true", help="one JSON object per line")
    w = sub.add_parser("wait", help="block until the user clicks one of your cards or a message lands for you")
    w.add_argument("--as", dest="name", help="your session id or name; without it: every click and no messages, as watch.sh did")
    w.add_argument("--timeout", type=float, metavar="SECONDS", help="give up after this long (default: wait for good)")
    w.add_argument("--clicks-only", action="store_true", help="leave messages for board.py inbox")
    w.add_argument("--json", action="store_true", help="messages as one JSON object per line (clicks always are)")
    q = sub.add_parser("whoami", help="your session id and name")
    q.add_argument("--as", dest="name")
    q.add_argument("--json", action="store_true")
    j = sub.add_parser("join", help="register this shell as a session by hand and get its id")
    j.add_argument("--name")
    j.add_argument("--json", action="store_true")
    lv = sub.add_parser("leave", help="end a session you registered with join (or by name)")
    lv.add_argument("--as", dest="name", required=True)
    mt = sub.add_parser("metrics", help="wait times (card to click, click to pickup, ...): on the hub's own machine only")
    mt.add_argument("--days", type=float, default=30, help="how far back (default 30)")
    mt.add_argument("--json", action="store_true")
    p = sub.add_parser("pair", help="pair this machine with an inbox: shows a PIN to enter on its /settings page")
    p.add_argument("--url", help="the inbox, e.g. http://<host>:8790 (default: url in config.json)")
    p.add_argument("--name", help="how the machine shows on /settings (default: its host name)")
    p.add_argument("--space", help="ask for a key of this space (a hub with spaces), saved under space_keys.<space> in config.json")
    p.add_argument("--key-file", action="store_true",
                   help="keep this machine's own key (personal's) in agent-keys.json next to config.json (plain text, mode 600), "
                        "for a machine with no secret store; a key of another space goes under space_keys either way")
    k = sub.add_parser("key", help="where this machine's agent key lives (never the key), moving it out of config.json, removing it")
    ks = k.add_subparsers(dest="key_cmd", required=True)
    ks.add_parser("status", help="where the key for the hub lives: the Keychain, the Secret Service, a key file, config.json")
    x = ks.add_parser("migrate", help="move a \"token\" out of config.json into the secret store")
    x.add_argument("--key-file", action="store_true", help="into agent-keys.json instead (plain text, mode 600), with no secret store")
    ks.add_parser("forget", help="remove the key for the hub from this machine")
    rf = sub.add_parser("ref", help="the shared reference: look up before asking, record what got settled")
    rs = rf.add_subparsers(dest="ref_cmd", required=True)
    x = rs.add_parser("search", help="ranked matches: kind/id, title, snippet")
    x.add_argument("query", nargs="*")
    x.add_argument("--kind")
    x.add_argument("--limit", type=int)
    x.add_argument("--json", action="store_true")
    x = rs.add_parser("get", help="one entry with its source and links, e.g. machine/build-box")
    x.add_argument("ref")
    x.add_argument("--space", help="on a hub with spaces: that space's entry of this id (one your space reads)")
    x.add_argument("--full", action="store_true", help="the whole body: diagrams, and a decision's whole card")
    x.add_argument("--json", action="store_true")
    x = rs.add_parser("rules", help="the rules that bind every session: ref, title, source")
    x.add_argument("--json", action="store_true")
    x = rs.add_parser("index", help="counts and recently updated entries")
    x.add_argument("--json", action="store_true")
    x = rs.add_parser("set", help="create or update a machine, project, term or fact")
    x.add_argument("ref")
    x.add_argument("--as", dest="name")
    x.add_argument("--title")
    x.add_argument("--body", help='the details in Markdown, or "-" for stdin')
    x.add_argument("--field", action="append", help="key=value (key= removes it)")
    x.add_argument("--version", type=int, help="required to update: the version you read with ref get")
    x.add_argument("--retire", action="store_true", help="keep it for history but drop it from search")
    x = rs.add_parser("verify", help="confirm an entry still holds")
    x.add_argument("ref")
    x.add_argument("--as", dest="name")
    for op in ("link", "unlink"):
        x = rs.add_parser(op, help="e.g. project/web-app runs-on machine/build-box")
        x.add_argument("src")
        x.add_argument("rel")
        x.add_argument("dst")
        x.add_argument("--as", dest="name")
    x = rs.add_parser("propose", help="propose a rule or decision: it becomes an inbox card for the user")
    x.add_argument("ref", help="rule/<id> or decision/<id>")
    x.add_argument("--as", dest="name")
    x.add_argument("--title", required=True)
    x.add_argument("--body", required=True, help='the exact text, or "-" for stdin')
    x.add_argument("--from", dest="src", help="the decision it generalizes, e.g. decision/build-box-split")
    a = ap.parse_args()
    {"status": cmd_status, "claim": cmd_claim, "release": cmd_release, "list": cmd_list, "doctor": cmd_doctor,
     "whoami": cmd_whoami, "join": cmd_join, "leave": cmd_leave, "finding": cmd_finding, "archive": cmd_archive, "image": cmd_image,
     "post": cmd_post, "send": cmd_send, "signal": cmd_signal, "inbox": cmd_inbox, "wait": cmd_wait, "pair": cmd_pair, "key": cmd_key, "ref": cmd_ref,
     "metrics": cmd_metrics, "settings": cmd_settings, "card": lambda a, _: cmd_card(a)}[a.cmd](a, _root())


if __name__ == "__main__":
    main()
