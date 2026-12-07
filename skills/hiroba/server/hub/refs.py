"""The reference store as the hub uses it: opening ref.py's store, proposals as cards, recording accepted cards.
Layer: config -> store -> refs. agent_name and resolved_line come from hub.sessions / hub.drafts (bottom imports).
Not ref.py (the store itself); this is the hub's glue around it."""
from __future__ import annotations  # "dict | None" hints on Python 3.9

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import threading
import time
from datetime import datetime
from pathlib import Path

import ids
from hub import config
from hub.config import LOCK, REVIEW, ROOT
from hub.pairing import owner_space, session_space
from hub.store import load_owners, sha




# ---------- reference store: facts agents look up before asking ----------
# On by default: the hub keeps a typed, searchable reference (ref.py) in one SQLite file,
# <root>/.review/reference.sqlite3, stdlib only. "database_url" in the config (or HIROBA_DATABASE_URL)
# picks Postgres instead (a postgres:// url, needs psycopg: the container has it), another SQLite file
# ("sqlite:/path"), or "off". Agents write facts; rules and decisions come only from the user: a
# decision when they accept a card, a rule when they accept a proposal card or save one on the
# Reference page. Off, every /api/ref route answers 503 and the rest of the hub runs as before.

_ref = {"store": None, "err": "", "tried": 0.0}
_ref_lock = threading.Lock()
REF_PROPOSALS = REVIEW / "ref_proposals.json"
REL_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")


def ref_on() -> bool:
    return bool(config.DATABASE_URL) and config.DATABASE_URL != "off"


def ref_store():
    """The base space's store, opened on first use and retried every 30 s while it fails, so the hub serves
    everything else even when Postgres is down or still starting. Only this module opens a store (a test fails the
    build otherwise): every request goes through view(), the gate."""
    return _store(config.BASE_SPACE)


_spaces_ref: dict = {}  # the other spaces' stores, as _ref is the base's: space -> {"store", "err", "tried", "same"}
_space_locks: dict = {}  # one lock per space: a store that hangs or fails while opening holds up only its own space
_locks_lock = threading.Lock()
# Identities of the stores of open spaces (hub/refs._open_space), each published under _ident_lock in the same step as
# the comparison, so two spaces that are one store can't both open even when they first open at once. The lock is never
# held while connecting: identities are read before it is taken.
_idents: dict = {}
_ident_lock = threading.Lock()
_failed = threading.local()  # the space whose store last failed on this thread, for ref_reset_failed


def spaces_on() -> bool:
    """Whether the config sets "spaces": until it does, one store, and every reply as before spaces existed."""
    return bool(config.SPACES_CONF)


def _lock(space: str):
    if space == config.BASE_SPACE:
        return _ref_lock
    with _locks_lock:
        return _space_locks.setdefault(space, threading.Lock())


class SameStore(RuntimeError):
    """A space's store turned out to be another space's: same file, same table. Never opened as the space's."""


def _store(space: str):
    """One space's store, opened (and retried) like the base's. A space the config doesn't hold is never opened."""
    if not ref_on():
        return None
    base = space == config.BASE_SPACE
    if not base and not (spaces_on() and space in config.SPACES_CONF["spaces"]):
        return None
    with _lock(space):
        slot = _ref if base else _spaces_ref.setdefault(space, {"store": None, "err": "", "tried": 0.0, "same": False})
        if slot["store"] is None and time.time() - slot["tried"] > 30:
            slot["tried"] = time.time()
            import ref as refmod
            try:
                ro = config.read_only()
                st = _open_base(refmod, ro) if base else _open_space(refmod, space, ro)
                if not ro and base:  # a read-only hub never writes, the default rules included; they bind in the base only
                    _seed_default_rules(st, refmod)
                slot["store"], slot["err"], slot["refused"] = st, "", False
            except Exception as e:  # missing driver, refused connection, bad url, no key yet: all mean "not now"
                slot["err"] = f"{type(e).__name__}: {e}"[:300]
                # A store whose layout isn't what the config says (sealed as plain, plain as sealed, another space's
                # keys): a configuration error the hub won't start on, never read as the other layout.
                slot["refused"] = isinstance(e, refmod.LayoutRefused)
                if not base:
                    slot["same"] = isinstance(e, SameStore)
                print(f"reference store{'' if base else ' of a space'} unavailable: {slot['err']}", flush=True)
        return slot["store"]


def _open_base(refmod, ro: bool):
    """The base space's store, as it always opened. With spaces on, a Postgres one is pinned to the public schema, so
    Postgres never finds its tables in another schema first (by default it searches one named like the role). Postgres
    is whatever _space_loc calls it, a key=value conninfo as much as a postgresql:// url: psycopg takes both."""
    url = config.DATABASE_URL
    loc = config._space_loc(config.BASE_SPACE, {}, url)
    if config.sealed(config.BASE_SPACE):
        return _open_sealed(config.BASE_SPACE, loc, ro, cross=False)
    if spaces_on() and loc[0] == "pg":
        return refmod.PgStore(url, ro, schema="public")
    return refmod.open_store(url, ROOT, read_only=ro)


def _open_space(refmod, space: str, ro: bool):
    """The store of a space other than the base: a file beside the base's, a schema of its own, or its own url
    (config._space_loc). The config check refuses two spaces named onto one store; this checks what the store turns
    out to be (the same file, the same table), against the base's and every other open space's, and refuses it."""
    loc = config._space_loc(space, config.SPACES_CONF["spaces"][space], config.DATABASE_URL)
    if config._same_loc(loc, config._space_loc(config.BASE_SPACE, {}, config.DATABASE_URL)):
        raise SameStore("this space would share the base space's store")
    if config.sealed(space) and loc[0] in ("memory", "sqlite", "pg"):
        try:
            st = _open_sealed(space, loc, ro, cross=True)
        except refmod.SchemaRefused as e:
            raise SameStore(str(e))
    elif loc[0] == "memory":
        st = refmod.MemoryStore(ro, cross=True)
    elif loc[0] == "sqlite":
        st = refmod.SqliteStore(Path(loc[1]), ro, cross=True)
    elif loc[0] == "pg":
        try:
            st = refmod.PgStore(loc[1], ro, schema=loc[2] or "public", cross=True)
        except refmod.SchemaRefused as e:
            raise SameStore(str(e))  # a schema Postgres searches for the role first: as good as another store's
    else:
        raise RuntimeError("no store for this space")
    base = _store(config.BASE_SPACE)  # its own lock: never one a space's opening holds
    if base is None:
        raise RuntimeError("the base space's store isn't open, so this one can't be checked against it")
    mine, base_id = st.identity(), base.identity()  # read before the lock: they may wait on the database
    with _ident_lock:  # compare and publish in one step: of two spaces that are one store, the second is refused
        _idents[config.BASE_SPACE] = base_id
        name = next((k for k, v in _idents.items() if k != space and v == mine), None)
        if name:
            raise SameStore(f"this space's store is the store of {name}: give it its own database_url or schema")
        _idents[space] = mine
    return st


def maintenance():
    """What `serve.py keys seal`, `rotate --reencrypt` and `retire` need of this hub's config (ref_seal.Ops): where each
    space's store is, whether it is marked sealed, and, for sealing a space whose links may leave it, which space of its
    view holds an entry. Run by the CLI with the hub stopped; nothing here is opened until a command asks."""
    import ref_seal
    spaces = (config.SPACES_CONF or {}).get("spaces", {})

    def loc_of(sp):
        return config._space_loc(sp, spaces.get(sp, {}), config.DATABASE_URL)

    def where_of(space, keys_of):
        if space == config.BASE_SPACE or space not in spaces:
            return None  # the base's links never leave it (both ends are foreign keys)
        opened = {}

        def where(kind, id_):
            for sp in spaces[space]["closure"][1:]:
                if sp not in opened:
                    opened[sp] = _open_for_lookup(sp, loc_of(sp), keys_of)
                if opened[sp] is not None and opened[sp].get(kind, id_) is not None:
                    return sp
            return None
        return where
    taken = set()
    for sp in spaces:
        loc = loc_of(sp)
        taken |= {loc[1]} if loc[0] == "sqlite" else {loc[2] or "public"} if loc[0] == "pg" else set()
    return ref_seal.Ops(loc_of, config.sealed, lambda sp: sp == config.BASE_SPACE or sp in spaces, where_of,
                        config.HOST, config.PORT, ROOT, taken)


_RUNNING: list = []  # the lock files this hub holds while it runs (hold_running)


def hold_running() -> None:
    """At start: hold the lock files that tell `serve.py keys seal` and `retire` this hub runs (ref_seal.hold_running),
    for the folder and for every store the config names, so a seal is refused while it runs, whichever HIROBA_ROOT or
    HIROBA_PORT its shell has. Kept until the process ends."""
    import ref_seal
    spaces = (config.SPACES_CONF or {}).get("spaces", {})
    locs = [config._space_loc(sp, spaces.get(sp, {}), config.DATABASE_URL) for sp in {config.BASE_SPACE, *spaces}]
    _RUNNING.extend(ref_seal.hold_running(ROOT, locs, say=lambda m: print(m, flush=True)))
    ref_seal.keep_running(_RUNNING, threading.Event())  # the database locks, taken again if the connection drops


def _open_for_lookup(space: str, loc: tuple, keys_of):
    """A space's store, read-only, for the seal's lookups only (never a request's): None when it isn't there."""
    import ref as refmod
    try:
        if config.sealed(space):
            import ref_sealed
            return ref_sealed.open_sealed(loc, space, lambda: keys_of(space), read_only=True,
                                          cross=space != config.BASE_SPACE)
        if loc[0] == "sqlite":
            return refmod.SqliteStore(Path(loc[1]), True, cross=space != config.BASE_SPACE)
        if loc[0] == "pg":
            return refmod.PgStore(loc[1], True, schema=loc[2] or "public", cross=space != config.BASE_SPACE)
    except Exception as e:
        print(f"note: space {space}'s store can't be read ({type(e).__name__}); links into it are kept as this space's",
              flush=True)
    return None


# ---------- sealed spaces: the hub's keys (refcrypt.py) ----------
# A space marked "encrypted" opens as a ref_sealed.SealedStore, whose keys come from the vault: keys.json (wrapped keys)
# and the key source the "encryption" block names. While the source has no key (locked), a sealed store doesn't open,
# so every view holding it is down (503), as a database that isn't up yet. That is the locked hub (design 8.5): its own
# 503 text, a strip on every page, clicks queued for the unlock, and key_watch, which asks the source every few seconds
# and opens the sealed spaces the moment the key comes, without a restart.

_vault: dict = {"v": None}
_vault_lock = threading.Lock()


def vault():
    """The hub's refcrypt.Vault, made on first use from the config (tests put one with a StaticSource here)."""
    with _vault_lock:
        if _vault["v"] is None:
            import refcrypt
            _vault["v"] = refcrypt.Vault(config.KEYS_FILE, refcrypt.source_from_spec(config.ENCRYPTION.get("key", "")))
        return _vault["v"]


def _open_sealed(space: str, loc: tuple, ro: bool, cross: bool):
    import ref_sealed
    v = vault()
    return ref_sealed.open_sealed(loc, space, lambda: v.space_keys(space), ro, cross, v)


def check_sealed() -> tuple:
    """At start, with encryption configured (design 7.7): (why the hub must not start, or "", a note to print, or "").
    Refused, as configuration the hub can't run on: cryptography missing or too old, keys.json missing, damaged or
    readable by others, a sealed space keys.json holds no keys for, and a Keychain source (a Mac) whose key is absent
    or isn't this hub's. A socket source is fed by the host while the hub runs (hiroba-key unlock), so whatever it
    answers at start, no key yet, a key that fails the check value (after `keys rotate --master`), or nothing at all
    (the socket's unit not up yet at boot, a TPM credential that doesn't decrypt), the hub starts with the sealed
    spaces closed: 503 on their views, the strip saying what to run, key_watch asking again. A self-update in that
    window then never rolls back over a key the host hasn't served yet. Nothing ever falls back to a plain store."""
    if not config.encryption_on():
        return "", ""
    import refcrypt
    why = refcrypt.available()
    if why:
        return why, ""
    try:
        v = vault()
        kf = v.keyfile()
        if not refcrypt.private(kf.path):
            return f"{kf.path} is readable by others: chmod 600 it", ""
        missing = [sp for sp in config.sealed_spaces() if sp not in kf.spaces]
        if missing:
            return (f"keys.json holds no keys for the sealed space{'s' if len(missing) > 1 else ''} {', '.join(missing)}: "
                    f"run serve.py keys add-space {missing[0]}"), ""
    except (refcrypt.CryptoError, ValueError) as e:
        return str(e), ""
    try:
        state = v.unlock()
    except (refcrypt.CryptoError, ValueError) as e:
        if not isinstance(v.source, refcrypt.SocketSource):
            return str(e), ""
        return "", (f"the reference's sealed spaces are closed: {e}. The hub serves everything else, asks "
                    f"{v.source.describe()} again every {LOCKED_POLL:g} s and opens them when it serves this hub's key")
    if state == "locked":
        return "", ("the reference's sealed spaces are locked: the hub waits for its key from "
                    f"{v.source.describe()} and opens them when it comes")
    return "", ""


# ---------- the locked hub (design 8.5) ----------

LOCKED_POLL = 5.0  # seconds between asks of the key source while locked (each ask is one short-lived unit on the host)
OPEN_POLL = 60.0  # while open: whether the host still has the key (`hiroba-key lock` makes the running hub forget it)
REF_PENDING = REVIEW / "ref_pending.jsonl"
_pending_lock = threading.Lock()
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,62}$")
LOCKED_MSG = {
    "locked": "the reference is locked: the hub restarted and waits for its key",
    "wrong": "the reference is locked: the key the host serves isn't this hub's master key (keys.json has a new one); "
             "the hub waits for the new key",
    "error": "the reference is locked: the hub can't get its key from its key source",
    "layout": "the reference is closed: a sealed space's store isn't what the hub's config says, and the hub never reads "
              "it as anything else; the hub's admin must fix the config or the store",
}


def refused_spaces() -> list:
    """The sealed spaces whose store turned out not to be what the config says (a plain store, another space's or
    hub's keys) when it opened: at start that stops the hub (check_spaces), but a hub that started locked only finds
    out at unlock. Those stay closed (never read as plain) and the hub says so: key_state "layout"."""
    return [sp for sp in config.sealed_spaces()
            if (_ref if sp == config.BASE_SPACE else _spaces_ref.get(sp, {})).get("refused")]


def key_state() -> str:
    """"" when the reference isn't locked (no encryption, or the key is in), else why: "locked" (no key yet), "wrong"
    (the source serves a key that isn't this hub's, as after `serve.py keys rotate --master`), "error" (the source
    can't be reached or sends something that isn't a key), or "layout" (the key is in, but a sealed store wasn't what
    the config says when it opened: refused_spaces)."""
    if not config.encryption_on():
        return ""
    v = _vault["v"]
    if v is not None and v.state in ("locked", "wrong", "error"):
        return v.state
    return "layout" if refused_spaces() else ""


def locked_view(space) -> str:
    """The 503 text for a caller in `space` whose view holds a sealed space while the hub has no key (or one of them
    whose store was refused at unlock), else ""."""
    st = key_state()
    if st == "layout":
        sp = config.SPACES_CONF["spaces"].get(space) if config.SPACES_CONF and isinstance(space, str) else None
        return LOCKED_MSG[st] if sp and set(sp["closure"]) & set(refused_spaces()) else ""
    return LOCKED_MSG[st] if st and config.view_sealed(space) else ""


def unlock_hint() -> str:
    """What the admin runs to give the hub its key: on the host, for a socket source; on the Mac, for the Keychain."""
    import refcrypt
    v = _vault["v"]
    if v is not None and isinstance(v.source, refcrypt.KeychainSource):
        return "On this Mac: serve.py keys store"
    host = socket.gethostname().split(".")[0]  # a container with host networking has the host's name
    host = host if HOST_RE.match(host) else "the hub's host"
    hub = config.ENCRYPTION.get("hub", "")
    cmd = "hiroba-key status" if key_state() == "error" else "hiroba-key unlock"
    return f"On {host}: {cmd}" + (f" --hub {hub}" if hub and hub != "default" else "")


def lock_line() -> str:
    """The strip every page shows while the reference is locked, or ""."""
    st = key_state()
    if not st:
        return ""
    v = _vault["v"]
    if st == "locked":
        since = "the restart" if not v.was_open else datetime.fromtimestamp(v.locked_at).strftime("%H:%M")
        head = f"Reference locked since {since}."
    elif st == "wrong":
        head = "Reference locked: the key the host serves isn't this hub's (keys.json has a new master key)."
    elif st == "layout":
        bad = ", ".join(refused_spaces())
        return (f"Reference closed: the store of {bad} isn't what the config says (a plain store where the config says "
                "encrypted, or one sealed with another space's or hub's keys). It stays closed; fix the config or the "
                "store, then restart the hub.")
    else:
        head = "Reference locked: the hub can't get its key."
    return f"{head} {unlock_hint()}"


def lock_status() -> dict | None:
    """For board.py doctor (/api/settings): the key source and its state, never a key. None without encryption."""
    if not config.encryption_on():
        return None
    import refcrypt
    v = _vault["v"]
    try:
        import cryptography
        crypto = cryptography.__version__
    except ImportError:
        crypto = ""
    return {"source": v.source.describe() if v is not None else config.ENCRYPTION.get("key", ""),
            "state": "unknown" if v is None else v.state, "reachable": v is not None and v.state in ("open", "locked", "wrong"),
            **({"error": v.last_error} if v is not None and v.state == "error" and v.last_error else {}),
            **({"refused": refused_spaces()} if refused_spaces() else {}),
            "cryptography": crypto, "cryptography_ok": refcrypt.available() == "", "swap": disk_swap(),
            **({"line": lock_line(), "pending": pending_count()} if key_state() else {})}


def disk_swap(path: str = "/proc/swaps") -> list:
    """The disk-backed swap areas the kernel reports (a container sees the host's): where memory holding a key could
    be written. zram (compressed RAM) isn't disk."""
    try:
        lines = Path(path).read_text().splitlines()[1:]
    except OSError:
        return []
    return [ln.split()[0] for ln in lines if ln.split() and not ln.split()[0].startswith("/dev/zram")]


def _sealed_reset() -> None:
    for sp in config.sealed_spaces():
        ref_reset(sp)


def _opened() -> None:
    """The key came: open every sealed space now (no 30 s wait), then write the clicks that waited for it."""
    _sealed_reset()
    for sp in config.sealed_spaces():
        _store(sp)
    bad = refused_spaces()
    if bad:
        print(f"reference: the key came, but the store of {', '.join(bad)} isn't what the config says: it stays closed "
              "(never read as plain); fix the config or the store, then restart", flush=True)
    else:
        print("reference: the key came; the sealed spaces are open", flush=True)
    replay_pending()


def watch_once(now: float | None = None, _last=[0.0]) -> str:
    """One round of key_watch: ask the vault (which asks the source only while it has no key, or when keys.json
    changed), every OPEN_POLL seconds ask the source whether the host still has the key, and act on a change."""
    import refcrypt
    v = vault()
    before = v.state
    now = time.monotonic() if now is None else now
    try:
        v.unlock()
    except (refcrypt.CryptoError, ValueError):
        pass
    if v.state == "open" and before == "open" and now - _last[0] >= OPEN_POLL:
        _last[0] = now
        v.recheck()
    if v.state == "open" and before != "open":
        _last[0] = now
        _opened()
    elif v.state != "open" and before == "open":
        print(f"reference: locked ({v.state}): {LOCKED_MSG.get(v.state, '')}", flush=True)
        _sealed_reset()
    elif v.state == "open" and REF_PENDING.exists():
        replay_pending()
    return v.state


def key_watch(stop: threading.Event) -> None:
    """The hub's thread while encryption is on: watch_once every LOCKED_POLL seconds, until stop."""
    while not stop.wait(LOCKED_POLL):
        try:
            watch_once()
        except Exception as e:  # never let the watcher die: a locked hub would then stay locked
            print(f"reference: key watch: {type(e).__name__}: {e}"[:300], flush=True)


def pending_watch(stop: threading.Event) -> None:
    """The hub's thread at start when clicks wait in .review/ref_pending.jsonl and encryption is off (key_watch, which
    otherwise writes them, runs only with encryption on): after an undo that took the "encryption" block out, say, the
    clicks queued while a space was locked are still written, now and every LOCKED_POLL seconds until none waits (a
    space whose store isn't up yet keeps its clicks waiting, as at unlock)."""
    while REF_PENDING.exists():
        try:
            replay_pending()
        except Exception as e:  # never let it die with clicks waiting
            print(f"reference: queued clicks: {type(e).__name__}: {e}"[:300], flush=True)
        if not REF_PENDING.exists() or stop.wait(LOCKED_POLL):
            return


def _pending_read() -> list:
    try:
        lines = REF_PENDING.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if isinstance(e, dict) and all(isinstance(e.get(k), str) for k in ("path", "action", "picks", "sha", "space")):
            out.append(e)
    return out


def _pending_write(entries: list) -> None:
    if not entries:
        REF_PENDING.unlink(missing_ok=True)
        return
    REVIEW.mkdir(exist_ok=True)
    tmp = REF_PENDING.with_name(f".{REF_PENDING.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
    os.replace(tmp, REF_PENDING)


def pending_count() -> int:
    return len(_pending_read())


def queue_click(rel: str, action: str, note: str, data: bytes, space: str) -> None:
    """A click whose reference entry would go to a locked space: (path, action, picks, sha, space) waits in
    .review/ref_pending.jsonl and is written at unlock from the card's snapshot, kept by sha. The click itself is in
    decisions.jsonl already, as always."""
    from hub.store import snapshot
    snapshot(rel, data)  # the card as it was clicked, by sha (kept already, unless written straight into the folder)
    with _pending_lock:
        entries = _pending_read()
        entries.append({"ts": int(time.time()), "path": rel, "action": action, "picks": note, "sha": sha(data), "space": space})
        _pending_write(entries)
    print(f"reference store: {rel} was {action}; its space is locked: written when the key comes", flush=True)


def _pending_invalid(e: dict) -> str:
    """Why a queued click can never be written ("" when it can): its space is no longer in the config."""
    if spaces_on() and e["space"] not in config.SPACES_CONF["spaces"]:
        return f"the space it was queued for ({e['space']}) is no longer in the config"
    if not spaces_on() and e["space"] != config.BASE_SPACE:
        return "the hub has no spaces any more"
    return ""


def replay_pending() -> int:
    """At unlock (and on each key_watch round while clicks wait): write the queued clicks' entries, each from its
    card's snapshot. Entries are independent: one whose space isn't open yet, or whose write fails, stays (however
    long; the file grows only with clicks), and so does every later click on the same card in the same space, so an
    older click never lands after a newer one. One that can never be written is dropped with a log line (the click
    itself stays in decisions.jsonl): its space is no longer in the config, its snapshot is gone, or the card now
    belongs to another space than the one it was queued for. A write checks first whether the entry already holds
    this click or a newer one (a crash between the write and the queue's rewrite, or a click made directly after the
    key came), and then leaves it. Returns how many were written."""
    from hub.store import VERSIONS
    done = 0
    with _pending_lock:
        entries = _pending_read()
        keep, held = [], set()
        for e in entries:
            key = (e["space"], e["path"])
            why = _pending_invalid(e)
            if not why and key not in held and view(e["space"]) is not None:
                try:
                    data = (VERSIONS / f"{e['sha']}.md").read_bytes() if re.fullmatch(r"[0-9a-f]{64}", e["sha"]) else None
                except OSError:
                    data = None
                if data is None or sha(data) != e["sha"]:
                    why = "the card's snapshot is gone"
                elif click_space(e["path"]) != e["space"]:
                    why = f"the card now belongs to the space {click_space(e['path'])}, not {e['space']}"
                else:
                    ts = e.get("ts") if isinstance(e.get("ts"), int) else None
                    got = ref_on_click(e["path"], e["action"], e["picks"], data, space=e["space"], replay=True, clicked=ts)
                    if got != "retry":
                        done += got == "written"
                        continue
            if why:
                print(f"reference store: dropped the queued {e['action']} on {e['path']}: {why}; the click stays in "
                      "decisions.jsonl but isn't written to the reference", flush=True)
                continue
            held.add(key)  # not open yet, or the write failed: it waits, and every later click on this card with it
            keep.append(e)
        if keep != entries:
            _pending_write(keep)
    if done:
        print(f"reference store: wrote {done} click(s) that waited for the key", flush=True)
    return done


def check_spaces() -> str:
    """At start: open every space's store and say which turned out to be another's, or whose layout isn't what the
    config says ("" when none; else what to print after "refusing to start: "). One that can't be reached now is not an error here; it is retried on use, and checked
    again when it opens."""
    if not ref_on():
        return ""
    if not spaces_on():
        # One store, the base's, and nothing marked sealed: a read-only look at its layout first (for Postgres a
        # connection of its own and up to two SELECTs, ref.refuse_sealed_at), so a sealed store
        # configured as plain (the spaces block dropped) stops the hub here instead of answering 503 (design 7.7).
        import ref as refmod
        try:
            refmod.refuse_sealed_at(config.DATABASE_URL, ROOT)
        except refmod.LayoutRefused as e:
            return f"a store isn't what the config says: {config.BASE_SPACE}: LayoutRefused: {e}"
        return ""
    bad = []
    if _store(config.BASE_SPACE) is None and _ref.get("refused"):
        bad.append(f"a store isn't what the config says: {config.BASE_SPACE}: {_ref['err']}")
    for sp in config.SPACES_CONF["spaces"]:
        if sp != config.BASE_SPACE and _store(sp) is None:
            slot = _spaces_ref.get(sp, {})
            if slot.get("same"):
                bad.append(f"spaces share a store: {sp}: {slot['err']}")
            elif slot.get("refused"):
                bad.append(f"a store isn't what the config says: {sp}: {slot['err']}")
            else:
                slot["tried"] = 0.0  # down now (Postgres still starting): the first request tries again at once
    if _ref["store"] is None:
        _ref["tried"] = 0.0
    return "; ".join(bad)


def ref_reset(space: str | None = None) -> None:
    """Forget an open store (every one, when no space is named), so the next call reconnects."""
    for name, slot in [(config.BASE_SPACE, _ref), *_spaces_ref.items()]:
        if space is None or name == space:
            with _lock(name):
                slot["store"], slot["tried"] = None, 0.0


def ref_reset_failed() -> None:
    """After a database error mid-request: forget only the store that failed (SpaceView records it), so a failing
    work store never drops personal's. Unknown: every store, as before spaces."""
    space, _failed.space = getattr(_failed, "space", None), None
    ref_reset(space)


class _Tracked:
    """A store as a SpaceView holds it: the same calls, and a database failure records which space's store it was."""

    def __init__(self, space: str, st):
        self._space, self._st = space, st

    def __getattr__(self, name):
        attr = getattr(self._st, name)
        if not callable(attr):
            return attr

        def call(*a, **kw):
            try:
                return attr(*a, **kw)
            except Exception as e:
                if type(e).__name__ != "RefError":  # a refusal (404, 409) is an answer, not a failure
                    _failed.space = self._space
                raise
        return call


# ---------- the gate: what one request may read and write ----------

def _stamp(t) -> float:
    if isinstance(t, datetime):
        return t.timestamp()
    try:
        return datetime.fromisoformat(str(t)).timestamp()
    except ValueError:
        return 0.0


_DEFAULT_CAP = object()  # search() called without decision_cap: the store's own default


class SpaceView:
    """The reference as one caller sees it: its home space's store, then the stores of the spaces home may read
    (nearest first). It holds only those stores, so an entry outside the view is not filtered out: it is simply not
    there, and every answer about it is the one an absent entry gets. Reads go through every store of the view;
    writes go to home only. Same methods as a store, so the handler calls it as one.

    labelled is False on a hub without spaces: then every method is the one store's own, and every reply is byte for
    byte what it was before spaces."""

    def __init__(self, home: str, spaces: tuple, stores: dict, labelled: bool):
        self.home, self.spaces, self.labelled = home, tuple(spaces), labelled
        self._stores = {sp: _Tracked(sp, st) for sp, st in stores.items()} if labelled else stores

    def _ordered(self, space: str | None = None) -> list:
        if space is not None:  # one space of the view; one outside it is as empty as one that doesn't exist
            return [(space, self._stores[space])] if space in self._stores else []
        return [(sp, self._stores[sp]) for sp in self.spaces]

    @property
    def _home(self):
        return self._stores[self.home]

    def get(self, kind: str, id_: str, space: str | None = None) -> dict | None:
        if not self.labelled:
            return self._home.get(kind, id_)
        found = [(sp, e) for sp, st in self._ordered(space) for e in [st.get(kind, id_)] if e is not None]
        if not found:
            return None
        sp, e = found[0]  # the nearest space wins: work's fact/x over personal's in a work view
        e["space"] = sp
        if found[1:]:
            e["also_in"] = [x for x, _ in found[1:]]
        return e

    def versions(self, kind: str, id_: str, space: str | None = None) -> list:
        if not self.labelled:
            return self._home.versions(kind, id_)
        return next((st.versions(kind, id_) for _, st in self._ordered(space) if st.get(kind, id_) is not None), [])

    def search(self, q: str = "", kind: str | None = None, limit: int = 20, include_retired: bool = False,
               decision_cap=_DEFAULT_CAP, space: str | None = None) -> list:
        import ref as refmod
        cap = {} if decision_cap is _DEFAULT_CAP else {"decision_cap": decision_cap}
        if not self.labelled:
            return self._home.search(q, kind, limit, include_retired, **cap)
        # One ranking over every store's rows, so the decision cap and more_decisions count across spaces. Retired
        # rows come too: a space's retired fact/x still hides a lower space's fact/x, as get() would show it.
        rows, seen = [], {}
        for sp, st in self._ordered(space):
            for e in st.rows(kind, True):
                key = (e["kind"], e["id"])
                if key in seen:
                    seen[key].setdefault("_also", []).append(sp)
                    continue
                seen[key] = e
                e["_space"] = sp
                rows.append(e)
        return refmod._rank(rows, q, kind, limit, include_retired, **cap)

    def index(self, space: str | None = None) -> dict:
        if not self.labelled:
            return self._home.index()
        counts, recent = {}, []
        for sp, st in self._ordered(space):
            ix = st.index(stamps=True)
            for k, n in ix["counts"].items():
                counts[k] = counts.get(k, 0) + n
            recent += [{"ref": e["ref"], "title": e["title"], "space": sp, "_t": _stamp(e.get("updated_at"))} for e in ix["entries"]]
        recent.sort(key=lambda e: -e["_t"])
        return {"counts": counts, "entries": [{k: v for k, v in e.items() if k != "_t"} for e in recent[:40]], "space": self.home}

    def put(self, kind: str, id_: str, title: str, body: str = "", fields=None, source=None, version: int | None = None,
            state: str = "active", force: bool = False, **kw) -> dict:
        import ref as refmod
        st = self._home
        if self.labelled and not force and version not in (None, 0) and st.get(kind, id_) is None:
            lower = next((sp for sp in self.spaces[1:] if self._stores[sp].get(kind, id_) is not None), None)
            if lower:
                a = lambda w: ("an " if w[:1] in "aeiou" else "a ") + w
                raise refmod.RefError(409, f"{kind}/{id_} is {a(lower)} entry; you can't change it from {a(self.home)} session. "
                                           f"Write {a(self.home)} entry that supersedes it (no --version).")
        e = st.put(kind, id_, title, body, fields, source, version, state, force, **kw)
        if self.labelled:
            e["space"] = self.home
        return e

    def verify(self, kind: str, id_: str) -> dict:
        if self.labelled:  # it carries no content, so an entry of a space home reads may be verified from home
            for sp, st in self._ordered():
                if st.get(kind, id_) is not None:
                    e = st.verify(kind, id_)
                    e["space"] = sp
                    return e
        return self._home.verify(kind, id_)  # absent: the store's own 404

    def link(self, frm: str, rel: str, to: str, source=None) -> dict:
        """Kept in the store of `from`, which is home: `to` may be an entry of any space in the view."""
        import ref as refmod
        if getattr(self._home, "cross", False):  # a store whose links may leave it checks `to` against the view; the
            tk, _, ti = to.partition("/")  # base's store holds no such link, and answers for itself as it always did
            end = self.get(tk, ti)
            if end is None:  # outside the view, or nowhere: the same 404
                raise refmod.RefError(404, f"both ends must exist: {frm}, {to}")
            if getattr(self._home, "sealed", False):  # a sealed store records which space `to` lives in (clear, 7.2)
                return self._home.link(frm, rel, to, source, to_space=end.get("space") or self.home)
        return self._home.link(frm, rel, to, source)

    def unlink(self, frm: str, rel: str, to: str) -> bool:
        return self._home.unlink(frm, rel, to)


def view(space: str | None) -> SpaceView | None:
    """The gate: the view of a caller in `space`. The handler passes the space of the request's key
    (pairing.device_space), never one named in a body or a query, except on the reviewer's own Reference page. None
    when the space isn't this hub's, or a store of the view is down: a partial view would drop the rules of a space it
    reads."""
    if space is None:
        return None
    if not spaces_on():
        if space != config.BASE_SPACE:
            return None
        st = _store(space)
        return SpaceView(space, (space,), {space: st}, False) if st is not None else None
    sp = config.SPACES_CONF["spaces"].get(space)
    if sp is None:
        return None
    stores = {}
    for s_ in sp["closure"]:
        st = _store(s_)
        if st is None:
            return None
        stores[s_] = st
    return SpaceView(space, sp["closure"], stores, True)


def review_order() -> list:
    """Every space, the most restricted first: what the reviewer's Reference page shows, and in which order an id kept in
    two spaces is found."""
    spaces = config.SPACES_CONF["spaces"]
    return sorted(spaces, key=lambda k: (-len(spaces[k]["closure"]), list(spaces).index(k)))


def view_all(skip=()) -> tuple:
    """(the reviewer's view of every space whose store opens, the spaces that didn't). Only the signed-in reviewer's
    pages get it. The spaces in `skip` are left out and never opened: the sealed ones, when the page came over plain
    HTTP. On a hub without spaces: the one store's view, as view() gives it."""
    if not spaces_on():
        return view(config.BASE_SPACE), []
    stores, down = {}, []
    for sp in review_order():
        if sp in skip:
            continue
        st = _store(sp)
        if st is None:
            down.append(sp)
        else:
            stores[sp] = st
    if not stores:
        return None, down
    order = tuple(stores)
    return SpaceView(config.BASE_SPACE if config.BASE_SPACE in stores else order[0], order, stores, True), down


def _seed_default_rules(st, refmod) -> None:
    """Hiroba's default rules (default_rules.json, the same text as SKILL.md's "Default rules"), added once
    per id. A failure here must not take the whole store down, so it only logs."""
    try:
        rules = json.loads((Path(__file__).resolve().parents[1] / "default_rules.json").read_text(encoding="utf-8"))
        refmod.seed_defaults(st, rules)
    except Exception as e:
        print(f"reference store: couldn't seed the default rules: {e}", flush=True)


def ref_parse(raw: str) -> tuple:
    """"kind/id" -> (kind, normalized id), or ("", "") when it can't be one."""
    import ref as refmod
    kind, _, id_ = str(raw or "").strip().partition("/")
    id_ = agent_name(id_)
    return (kind, id_) if kind in refmod.KINDS and id_ else ("", "")


def _load_props() -> dict:
    try:
        return json.loads(REF_PROPOSALS.read_text())
    except (OSError, ValueError):
        return {}


def _save_props(p: dict) -> None:
    REVIEW.mkdir(exist_ok=True)
    tmp = REF_PROPOSALS.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(p, indent=1, ensure_ascii=False))
    os.replace(tmp, REF_PROPOSALS)


TAG_KEY = REVIEW / "space_tag.key"


def _tag_key() -> bytes:
    """This hub's secret for space_tag, made on first use (mode 600, beside the hub's other state); a garbled one is
    replaced, which only gives later proposals other paths."""
    try:
        return bytes.fromhex(TAG_KEY.read_text().strip())
    except (OSError, ValueError):
        pass
    REVIEW.mkdir(exist_ok=True)
    tmp = TAG_KEY.with_name(f".{TAG_KEY.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_hex(32))
    try:
        os.link(tmp, TAG_KEY)  # the first writer wins: two at once never end with two keys
    except FileExistsError:
        try:
            bytes.fromhex(TAG_KEY.read_text().strip())
        except ValueError:
            os.replace(tmp, TAG_KEY)
    finally:
        tmp.unlink(missing_ok=True)
    return bytes.fromhex(TAG_KEY.read_text().strip())


def space_tag(space: str) -> str:
    """A stand-in for a space outside the gate (a proposal card's file name), the same each time on this hub: an HMAC of
    the space id under this hub's own secret, so no one listing the folder can work the name back from it."""
    return hmac.new(_tag_key(), f"hiroba-space:{space}".encode(), hashlib.sha256).hexdigest()[:12]


def ref_propose(who: str, ip: str, kind: str, id_: str, title: str, body: str, frm: str = "", space: str = "") -> str:
    """An agent's proposed rule or decision, as a go card. The exact entry is kept server-side with
    the card's sha: accepting that card, unchanged, is what writes it. On a hub with spaces it is pinned to `space`,
    the proposer's (the key's): it is saved there and nowhere else."""
    # A space's proposals have card paths of their own (space_tag: not the space's name, nor anything that can be worked
    # back to it, as the card's file name shows to anyone listing the folder), so a proposal in one space never overwrites or re-pins another's pending card
    # of the same id. The base keeps the paths it always had.
    tag = f" ({space_tag(space)})" if space and spaces_on() and space != config.BASE_SPACE else ""
    rel = f"decisions/GO - {kind} {id_}{tag}.md"
    what = "a rule every session follows" if kind == "rule" else "a decision"
    src = f" It comes from `{frm}`." if frm else ""
    where = f" in the space {space}" if space and spaces_on() else ""
    text = (f"Destination: reference store, {kind}/{id_}{where}\n\n"
            f"**Go = the hub saves `{kind}/{id_}` below as {what}.** Nothing else happens.\n\n"
            f"## Decision\n\n{who} proposes this {kind}.{src} Save keeps it as written, Drop discards the proposal. "
            "If you want other wording, edit it on the Reference page instead: editing this card cancels the proposal.\n\n"
            f"### {title}\n\n{body}\n\n## Context\n\nProposed by {who} from {ip} at {datetime.now().strftime('%Y-%m-%d %H:%M')}.\n")
    data = text.encode()
    target = ROOT / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    with LOCK:
        props = _load_props()
        props[rel] = {"kind": kind, "id": id_, "title": title, "body": body, "from": frm, "as": who,
                      "sha": sha(data), "ts": int(time.time()), "status": "pending", **({"space": space} if where else {})}
        _save_props(props)
    return rel


def is_proposal(rel: str) -> bool:
    """A card the hub wrote for an agent's rule or decision proposal, still waiting."""
    return _load_props().get(rel, {}).get("status") == "pending"


# Cards that only report something ("[done] ...", "FYI - ..."), as opposed to asking for a choice.
RECORD_CARD = re.compile(r"^\s*(?:\[(?:done|fyi)\]|(?:done|fyi)\b)", re.I)


def click_space(rel: str, p: dict | None = None) -> str:
    """The space a click on `rel` writes to: a proposal's own (pinned when it was proposed; one from before spaces is
    the base's), else the space of the session that posted the card."""
    if p is None:
        with LOCK:
            p = _load_props().get(rel)
    return (p.get("space") or config.BASE_SPACE) if p else card_space(rel)


def _holds_click(e: dict | None, rel: str, card_sha: str, clicked: int | None) -> bool:
    """Whether the entry `e` already holds a click on `rel` from `clicked` or later: the same queued click written before
    a crash, or a newer click made directly. A proposal's entry is the card's once its source names the card's sha."""
    if not e:
        return False
    src, fields = e.get("source") or {}, e.get("fields") or {}
    if src.get("card") != rel:
        return False
    if fields.get("card") != rel:  # a proposal: one card, one sha, written once
        return src.get("sha") == card_sha
    if clicked is None:
        return fields.get("sha") == card_sha
    if isinstance(fields.get("clicked"), int):  # written by a replay: that click's time
        return fields["clicked"] >= clicked
    return _stamp(e.get("updated_at")) >= clicked  # written directly: when it was written


def ref_on_click(rel: str, action: str, note: str, data: bytes, space: str | None = None, replay: bool = False,
                 clicked: int | None = None):
    """After the user accepts a card in decisions/ (or answers a report's questions): write the proposal it
    carries, or record the card itself as a decision. Runs off the request thread; a failure is logged, never raised.
    A click whose space is locked waits in the queue (queue_click); replay_pending passes the space recorded then and
    the click's time (`clicked`), which dates the entry and keeps an older click from overwriting a newer one.
    Returns "written", "queued", "skipped" (replay: the entry holds it already), "retry" (replay: it failed, try
    again) or None (nothing to write)."""
    report = rel.startswith("reports/")
    if report and action != "chose":
        return  # a report is recorded for the answers to its questions only
    if action not in ("accepted", "chose") or not (report or rel.startswith("decisions/")):
        return
    if config.read_only():  # the click itself is still recorded in the hub's files; the reference just isn't
        print(f"reference store: {rel} was {action}; not written to the reference: it is read-only on this hub", flush=True)
        return
    import ref as refmod
    card_sha = sha(data)
    try:
        with LOCK:
            props = _load_props()
            p = props.get(rel)
        # The space it is written to: a proposal's own (pinned when it was proposed; one from before spaces is the
        # base's), else the space of the session that posted the card.
        if space is None:
            space = click_space(rel, p)
        st = view(space)
        if st is None:
            if replay:
                return "retry"
            if locked_view(space):
                queue_click(rel, action, note, data, space)
                return "queued"
            if ref_on() and (spaces_on() or (p and p.get("space"))):
                print(f"reference store: {rel} was {action}; not written: its space isn't open", flush=True)
            return
        if p:
            mine = (lambda: st.get(p["kind"], p["id"], space=space) if st.labelled else st.get(p["kind"], p["id"]))
            if p["sha"] != card_sha:
                p["status"] = "stale: the card changed after it was proposed"
            elif replay and (p.get("status") == "applied" or _holds_click(mine(), rel, card_sha, clicked)):
                p["status"] = "applied"
                with LOCK:
                    props = _load_props()
                    props[rel] = p
                    _save_props(props)
                return "skipped"
            else:
                st.put(p["kind"], p["id"], p["title"], p["body"], {},
                       source={"by": "user", "via": "card", "card": rel, "sha": card_sha, "proposed_by": p["as"]}, force=True)
                if p.get("from"):  # a link to an entry outside the proposal's space is refused like one to nothing
                    try:
                        st.link(f"{p['kind']}/{p['id']}", "derived-from", p["from"], {"by": "user", "card": rel})
                    except refmod.RefError:
                        pass
                p["status"] = "applied"
            with LOCK:
                props = _load_props()
                props[rel] = p
                _save_props(props)
            return "written"
        text = data.decode("utf-8", errors="replace")
        stem = Path(rel).stem
        if not report and (RECORD_CARD.match(stem) or resolved_line(text)):
            return None  # a heads-up or a done record: acknowledging it decides nothing
        title = re.sub(r"^(?:\[(?:go|decision)\]\s*|GO\s*-\s*)", "", stem, flags=re.I).strip() or stem
        dest = next((l.split(":", 1)[1].strip() for l in text.splitlines()[:5] if l.lower().startswith("destination:")), "")
        picked = f"Picked: {note}" if action == "chose" else "Accepted" + (f": {note}" if note else "")
        if report:  # the picks, the TL;DR and the questions: not the whole report
            rep = parse_report(text)
            qs = questions_section(text).strip()
            keep = (f"**TL;DR:** {rep['tldr']}\n\n" if rep["tldr"] else "") + (f"## Questions\n\n{qs}" if qs else "")
            text = keep.strip() or text[:2000]
        # The whole card, not the first MAX_BODY chars: fields.sha is the whole card's sha, and a reader (a publish
        # hook, say) re-hashes the text after the first blank line to check the Go was for that card. A card past
        # MAX_CARD_BODY is cut, and says so in fields.truncated.
        when = datetime.fromtimestamp(clicked) if clicked else datetime.now()  # a replayed click: when it was made
        body = f"{picked} ({when.strftime('%Y-%m-%d %H:%M')}).\n\n{text}"
        cut = len(body) > refmod.MAX_CARD_BODY
        body = body[:refmod.MAX_CARD_BODY]
        # agent_name() drops a non-ASCII (e.g. Japanese) title to "", so fall back to the card's sha,
        # and never force-overwrite a different card already parked at this id: append the sha instead.
        cid = agent_name(title) or ("decision-" + card_sha[:8])
        existing = st.get("decision", cid, space=space) if st.labelled else st.get("decision", cid)
        if existing and (existing.get("fields") or {}).get("card") not in (rel, None):
            cid = f"{cid}-{hashlib.sha256((rel + card_sha).encode()).hexdigest()[:8]}"  # rel too: same text, other title
            existing = st.get("decision", cid, space=space) if st.labelled else st.get("decision", cid)
        if replay and _holds_click(existing, rel, card_sha, clicked):
            return "skipped"
        st.put("decision", cid, title[:refmod.MAX_TITLE], body,
               {"card": rel, "sha": card_sha, "action": action, "picks": note[:500], "destination": dest[:300],
                **({"truncated": True} if cut else {}), **({"clicked": int(clicked)} if replay and clicked else {})},
               source={"by": "user", "via": "card", "card": rel, "sha": card_sha}, force=True, max_body=refmod.MAX_CARD_BODY)
        return "written"
    except Exception as e:
        print(f"reference store: couldn't record {rel}: {e}", flush=True)
        if not replay and locked_view(space or ""):  # the key went between the view and the write: wait for it
            queue_click(rel, action, note, data, space)
            return "queued"
        return "retry" if replay else None


RULE_IDS_SHOWN = 30


def posted_space(rel: str) -> str:
    """The space of a card posted through the hub: the one recorded with its poster (owners.json), else (posted before
    spaces were recorded) its poster session's pinned space; "" for a card nobody posted. No claim changes it."""
    o = load_owners().get(rel)
    if isinstance(o, dict) and isinstance(o.get("space"), str) and o["space"]:
        return o["space"]
    oid = o.get("owner_id") if isinstance(o, dict) else ""
    rec = ids.get(ROOT, oid) if isinstance(oid, str) and oid else None
    return session_space(rec) if isinstance(rec, dict) else ""


def card_home(rel: str) -> str:
    """The space that may write to a card (overwrite it, mark its findings): its posted space, else the configured
    card_space. Unlike card_space it never looks at claims, which may be of spaces the writer can't see."""
    return posted_space(rel) or config.SPACES_CONF["card_space"]


def card_space(rel: str) -> str:
    """The space of a card, where its clicks go and its decision is recorded: the one recorded when it was posted
    (owners.json: the poster's space). A card with no recorded poster goes to card_space (by default the most
    restricted space), so an unlabelled work card can't land in personal."""
    if not spaces_on():
        return config.BASE_SPACE
    posted = posted_space(rel)
    if posted:
        return posted
    # No recorded poster (written straight into the folder): card_space, or a space that claims the card if it reads
    # card_space and every other claimant's, so a claim never takes such a card down.
    spaces, dflt = config.SPACES_CONF["spaces"], owner_space(None)
    cands = list(dict.fromkeys([*(claim_space(c) for c in live_claims(rel)), dflt]))
    top = [c for c in cands if c in spaces and all(o in spaces[c]["closure"] for o in cands)]
    return top[0] if top else dflt


def ref_index_text(st, limit: int = 15) -> str:
    """The compact index the session-start hook shows: what exists, so agents look before asking. Built from the
    caller's view (refs.view): on a hub with spaces it names the caller's space and counts nothing outside it."""
    if st is None:
        return ""
    ix = st.index()
    head = ""
    if st.labelled:
        reads = [s_ for s_ in st.spaces if s_ != st.home]
        head = f"Your space: {st.home}" + (f" (it also reads {', '.join(reads)})" if reads else "") + ". "
    if not ix["counts"]:
        return head + "The reference store is empty so far."
    counts = ", ".join(f"{n} {k}{'s' if n != 1 else ''}" for k, n in sorted(ix["counts"].items()))
    # Ids only: this text lands in every session's context, and titles are free text any key holder
    # can write. An id is lowercase-with-dashes, too narrow to carry instructions; ref get shows the rest.
    recent = ", ".join(dict.fromkeys(e["ref"] for e in ix["entries"][:limit]))  # an id in two spaces is named once
    # The rules come first: they bind every session, and a session that never reads them can't follow them.
    rules = [h["ref"] for h in st.search("", "rule", 100)]
    total = max(len(rules), ix["counts"].get("rule", 0))
    bind = ""
    if rules:
        shown = rules[:RULE_IDS_SHOWN]
        more = f", +{total - len(shown)} more" if total > len(shown) else ""
        bind = f"Rules that bind you: {', '.join(shown)}{more} (read them: board.py ref rules). "
    return f"{head}{bind}Reference store: {counts}. Recently updated: {recent}."


# Upward names (refs is below drafts/sessions): bound at the end so the import cycle resolves, only called at run time.
from hub.drafts import parse_report, questions_section, resolved_line  # noqa: E402
from hub.sessions import agent_name, claim_space, live_claims  # noqa: E402
