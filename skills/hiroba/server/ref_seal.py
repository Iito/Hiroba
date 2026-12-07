"""Sealing a plain reference store in place, re-encrypting a sealed one, and the check before a data key is retired
(design 7.1 and 7.6): offline maintenance behind `serve.py keys seal`, `keys rotate --reencrypt` and `keys retire`.

Sealing builds the sealed layout beside the plain one (a new file for SQLite, a schema of its own for Postgres), copies
every entry, history row and link through ref_sealed.SealedStore with every clear value kept, opens every row of the
copy again and compares it with the plain store, field by field, and only then swaps the two in one atomic step: a
rename over the old file name for SQLite, one transaction of ALTER TABLE ... SET SCHEMA for Postgres. The plain store is
kept beside it (`<file>._plain`, schema `hiroba__plain_<schema>`) until `--purge-plain` deletes it. An interrupted run
leaves either the plain store in place (and a half-built copy that the next run throws away) or the sealed one, never a
mix: the swap is the one step that changes what the hub opens.

It runs with the hub stopped. The order that keeps a hub from ever reading one layout as the other: mark the space
"encrypted" in the config first (a hub started now refuses the plain store, never reads it as sealed), then seal, then
start the hub. A running hub holds lock files (hold_running), so the seal is refused while one runs, and a hub started
during the seal waits for it; one that answers on its port is refused too. For SQLite the file is then switched out of
WAL (which fails only while another connection is in the middle of a transaction: it is no test of an idle hub) and
held under an exclusive lock to the swap; for Postgres the plain tables are locked against writers for the whole copy.

Keys come from refcrypt (the CLI unwraps them); this module only asks a SpaceKeys through SealedStore.
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import time
from datetime import datetime, timezone
from pathlib import Path

import ref
import ref_sealed

STAGE, KEPT = "._sealing", "._plain"  # beside a SQLite file; "_" never appears in a space id, so never another space's file
PG_STAGE, PG_KEPT = "hiroba__sealing_", "hiroba__plain_"  # + the schema's name; "__" is never made from a space id
PLAIN_TABLES = ("ref_schema", "ref_entries", "ref_links", "ref_history")
SEALED_TABLES = ("ref_schema", "ref_meta", "ref_entries", "ref_links", "ref_history")
LOCK_TIMEOUT = "10s"  # how long the Postgres swap waits for another session's lock before it gives up, changing nothing


class Refused(Exception):
    """Nothing was changed (or what was changed has been put back): the message says why and what to do."""


# ---------- where the copies go ----------

def sqlite_names(path) -> tuple:
    p = str(path)
    return p, p + STAGE, p + KEPT


def pg_names(schema: str) -> tuple:
    live = schema or "public"
    stage, kept = PG_STAGE + live, PG_KEPT + live
    if len(kept) > 63 or len(stage) > 63:
        raise Refused(f"schema {live}: the name is too long to make {stage} beside it (Postgres allows 63 characters)")
    return live, stage, kept


def staging_names(loc: tuple) -> set:
    """The names a seal of the store at loc uses beside it, so a config that puts a space there is refused."""
    if loc[0] == "sqlite":
        return set(sqlite_names(loc[1])[1:])
    if loc[0] == "pg":
        return set(pg_names(loc[2])[1:])
    return set()


# ---------- the hub must be stopped ----------
# A running hub holds, from its start until it exits, a shared lock on:
# - .review/hub.lock in its folder (flock);
# - one file per store it is configured with, in this user's state folder (flock): it names the store, not the
#   folder, for a shell whose HIROBA_ROOT or HIROBA_PORT aren't the service's;
# - for a Postgres store, an advisory lock in the database itself, keyed on (database, schema), held on a connection
#   of its own per database: it reaches other users, containers and other machines on the same database.
# A seal or a retire takes the same locks exclusively, so it is refused while any hub holds one, and a hub that starts
# meanwhile waits for it to end. The port probe (hub_answers) stays as a further signal, for a hub older than these.

HUB_LOCK = Path(".review") / "hub.lock"
PG_LOCK_WAIT = 5.0  # how often a hub whose advisory lock connection dropped tries again


def _store_name(loc: tuple) -> str:
    """A store's identity for its lock file: a SQLite file's real path, or a Postgres server, database and schema
    (never the password or the options), hashed."""
    import hashlib
    import urllib.parse
    if loc[0] == "sqlite":
        what = ["sqlite", os.path.realpath(loc[1])]
    else:
        u = urllib.parse.urlsplit(loc[1])
        what = ["pg", (u.hostname or "").lower(), str(u.port or 5432), u.path.strip("/"), loc[2] or "public"]
    return hashlib.sha256("\0".join(what).encode()).hexdigest()[:32]


def lock_files(root, locs) -> list:
    """The files a hub at `root` with stores at `locs` holds while it runs (see above): the folder's, and one per
    SQLite or Postgres store, wherever it lives."""
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "hiroba" / "stores"
    return [Path(root) / HUB_LOCK] + [state / f"{_store_name(loc)}.lock" for loc in locs if loc[0] in ("sqlite", "pg")]


def _flock():
    try:
        import fcntl
        return fcntl
    except ImportError:  # no flock here (Windows): the port probe and Postgres' own lock remain
        return None


def _lock_fd(path: Path):
    """(descriptor, problem). The lock file opened (made if missing, mode 600); read-only when it can't be opened for
    writing (a file another user made, a sudo run's): flock works on either. (None, "") when it is missing and can't
    be made (a folder this user can't write: nothing could hold it there either); (None, why) when it exists but
    can't be opened at all."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(path, os.O_RDWR | os.O_CREAT, 0o600), ""
    except OSError:
        pass
    try:
        return os.open(path, os.O_RDONLY), ""
    except FileNotFoundError:
        return None, ""
    except OSError as e:
        return None, f"{path} exists but can't be opened ({e.strerror or e}): give it back to this user (or delete it)"


def _pg_key(db: str, schema: str) -> int:
    import hashlib
    return int.from_bytes(hashlib.sha256(f"hiroba-store\0{db}\0{schema}".encode()).digest()[:8], "big", signed=True)


def _pg_groups(locs) -> dict:
    """{dsn: [schema, ...]}: one connection per database url, holding the lock of each of its stores."""
    out = {}
    for loc in locs:
        if loc[0] == "pg" and (loc[2] or "public") not in out.setdefault(loc[1], []):
            out[loc[1]].append(loc[2] or "public")
    return out


class PgHold:
    """The hub's advisory locks on one database: a connection of its own, kept open, holding pg_advisory_lock_shared
    for each of its stores. take() at start: waits while a seal or a retire holds one (after saying so); a database
    that can't be reached now is left to the keeper thread. keep() runs in that thread: it checks the connection every
    PG_LOCK_WAIT seconds and, when it dropped (a restart of Postgres), connects again and takes the locks again,
    waiting for a seal in progress like a start does. Until then the hub runs without them: the database was gone,
    so its stores were too, and the folder's and store's lock files still hold on this machine."""

    def __init__(self, dsn: str, schemas: list, say=print):
        self.dsn, self.schemas, self.say, self.conn = dsn, schemas, say, None

    def take(self, wait: bool = True) -> bool:
        try:
            import psycopg
        except ImportError:
            return False
        try:
            c = psycopg.connect(self.dsn, autocommit=True, connect_timeout=5, application_name="hiroba hub lock")
        except Exception:
            return False
        try:
            db = c.execute("SELECT current_database()").fetchone()[0]
            for sch in self.schemas:
                k = _pg_key(db, sch)
                if not c.execute("SELECT pg_try_advisory_lock_shared(%s)", (k,)).fetchone()[0]:
                    self.say(f"waiting: a `serve.py keys` command (seal or retire) holds the lock of schema {sch} in "
                             f"database {db}; the hub goes on once it ends")
                    c.execute("SELECT pg_advisory_lock_shared(%s)", (k,))
        except Exception:
            with contextlib.suppress(Exception):
                c.close()
            return False
        self.conn = c
        return True

    def alive(self) -> bool:
        try:
            self.conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    def keep(self, stop) -> None:
        told = False
        while not stop.wait(PG_LOCK_WAIT):
            if self.conn is not None and self.alive():
                continue
            if self.conn is not None:
                with contextlib.suppress(Exception):
                    self.conn.close()
                self.conn = None
            if self.take():
                if told:
                    self.say("reference: the hub's lock in the database is held again")
                told = False
            elif not told:
                self.say("reference: the hub can't hold its lock in the database now (unreachable?): trying again; "
                         "a `serve.py keys seal` elsewhere can't see this hub until then")
                told = True

    def close(self) -> None:
        if self.conn is not None:
            with contextlib.suppress(Exception):
                self.conn.close()
            self.conn = None


def hold_running(root, locs, say=print) -> list:
    """The hub's side, at start: a shared lock on each lock file, and the Postgres advisory locks (PgHold), all kept
    (returned, and the caller keeps them) until the process ends. One held by a `serve.py keys` command (a seal or a
    retire running) is waited for, after saying so. A lock file that exists but can't be opened, or a system without
    flock, is said in a warning: that lock is off for this hub."""
    fcntl = _flock()
    held = []
    if fcntl is None:
        say("warning: no flock on this system: `serve.py keys seal` and `retire` can't see this hub by its lock files")
    else:
        for path in lock_files(root, locs):
            fd, why = _lock_fd(path)
            if fd is None:
                if why:
                    say(f"warning: {why}; until then `serve.py keys seal` and `retire` can't see this hub by it")
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                say(f"waiting: a `serve.py keys` command (seal or retire) holds {path}; the hub starts once it ends")
                fcntl.flock(fd, fcntl.LOCK_SH)
            held.append(fd)
    for dsn, schemas in _pg_groups(locs).items():
        h = PgHold(dsn, schemas, say)
        h.take()
        held.append(h)
    return held


def keep_running(held: list, stop) -> None:
    """The hub's thread for the Postgres advisory locks hold_running took (or couldn't take yet)."""
    import threading
    for h in held:
        if isinstance(h, PgHold):
            threading.Thread(target=h.keep, args=(stop,), daemon=True).start()


def hold_stopped(paths, pg_locs=()) -> list:
    """The command's side: an exclusive lock on each file and, for each Postgres store in pg_locs, its advisory lock
    (pg_try_advisory_lock, on a connection kept open), or Refused naming the one a running hub holds, or a lock file
    that exists but can't be opened (nothing else held then). Returned; release() lets a waiting hub go on."""
    fcntl = _flock()
    held = []
    try:
        for path in paths if fcntl is not None else ():
            fd, why = _lock_fd(path)
            if fd is None:
                if why:
                    raise Refused(f"can't take the lock a running hub would hold: {why}")
                continue
            held.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused(f"a hub is running on this store (it holds {path})") from None
        for dsn, schemas in _pg_groups(pg_locs).items():
            import psycopg
            c = psycopg.connect(dsn, autocommit=True, connect_timeout=5, application_name="hiroba keys")
            held.append(c)
            db = c.execute("SELECT current_database()").fetchone()[0]
            for sch in schemas:
                if not c.execute("SELECT pg_try_advisory_lock(%s)", (_pg_key(db, sch),)).fetchone()[0]:
                    raise Refused(f"a hub is running on this store (it holds the lock of schema {sch} in database "
                                  f"{db}; it may run on another machine or in a container)")
    except BaseException:
        release(held)
        raise
    return held


def release(held: list) -> None:
    for h in held:
        with contextlib.suppress(Exception):
            h.close() if hasattr(h, "close") else os.close(h)
    held.clear()


def hub_answers(host: str, port: int) -> str:
    """The address a hub answers on, or "": a TCP connect to its port, on loopback when it listens on every address."""
    hosts = ["127.0.0.1", "::1"] if host in ("", "0.0.0.0", "::") else [host]
    for h in hosts:
        try:
            with socket.create_connection((h, int(port)), timeout=1):
                return f"{h}:{port}"
        except OSError:
            continue
    return ""


# ---------- reading the plain store ----------

def _aware(v):
    if v is None:
        return None
    if not isinstance(v, datetime):
        v = datetime.fromisoformat(v)
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def _json(v):
    if isinstance(v, (bytes, bytearray, memoryview)):
        v = bytes(v).decode()
    return json.loads(v) if isinstance(v, str) else v


def _plain(entries, history, links) -> dict:
    """ref.py's rows as the copy and the check read them: JSON decoded, every timestamp aware."""
    out = {"entries": [], "history": [], "links": []}
    for r in entries:
        r = dict(r)
        out["entries"].append({**r, "fields": _json(r["fields"]), "source": _json(r["source"]),
                               **{k: _aware(r[k]) for k in ("verified_at", "created_at", "updated_at")}})
    for r in history:
        r = dict(r)
        out["history"].append({"kind": r["kind"], "id": r["id"], "version": r["version"], "row": _json(r["row"]),
                                "changed_at": _aware(r["changed_at"])})
    for r in links:
        r = dict(r)
        out["links"].append({"from": f"{r['from_kind']}/{r['from_id']}", "rel": r["rel"], "to": f"{r['to_kind']}/{r['to_id']}",
                             "source": _json(r["source"]) or {}, "created_at": _aware(r["created_at"])})
    return out


Q_ENTRIES = "SELECT kind, id, title, body, fields, state, source, verified_at, created_at, updated_at, version FROM {}ref_entries"
Q_HISTORY = "SELECT kind, id, version, row, changed_at FROM {}ref_history"
Q_LINKS = "SELECT from_kind, from_id, rel, to_kind, to_id, source, created_at FROM {}ref_links"


def read_plain(c, prefix: str = "") -> dict:
    """Every row of a plain store, over one connection (sqlite3 with Row, or psycopg with dict_row); prefix is a
    Postgres schema's '"name".'."""
    return _plain(*(c.execute(q.format(prefix)).fetchall() for q in (Q_ENTRIES, Q_HISTORY, Q_LINKS)))


def check_plain(plain: dict) -> list:
    """What the sealed layout would refuse to read back: a history row that isn't the entry at that version, or that
    belongs to no entry. Returned as problems; a store with any is not sealed."""
    ids = {(e["kind"], e["id"]) for e in plain["entries"]}
    bad = []
    for h in plain["history"]:
        r = h["row"]
        if (h["kind"], h["id"]) not in ids:
            bad.append(f"history of {h['kind']}/{h['id']} version {h['version']}: no such entry")
        elif not isinstance(r, dict) or (r.get("kind"), r.get("id"), r.get("version")) != (h["kind"], h["id"], h["version"]):
            bad.append(f"history of {h['kind']}/{h['id']} version {h['version']}: the row inside says another entry or version")
    return bad


def place_links(plain: dict, space: str, where) -> int:
    """Give each link the space its far end lives in (the sealed layout keeps it, design 7.2): this one when the entry
    is here, else the nearest space the store's space reads that holds it (where(kind, id), None when none does); an
    end found nowhere stays with this space, as SpaceView.link records it. Returns how many were found nowhere."""
    ids = {(e["kind"], e["id"]) for e in plain["entries"]}
    lost = 0
    for l in plain["links"]:
        tk, _, ti = l["to"].partition("/")
        if (tk, ti) in ids:
            l["to_space"] = space
            continue
        sp = where(tk, ti) if where else None
        lost += sp is None
        l["to_space"] = sp or space
    return lost


# ---------- the check: every row of the copy, opened, against the plain store ----------

def _us(v):
    return None if v is None else ref_sealed._us(v)


def opened(store) -> dict:
    """A sealed store's dump(), every row that doesn't open named in "unreadable" rather than stopping the read."""
    bad = []
    d = store.dump(bad)
    d["unreadable"] = bad
    return d


def compare(plain: dict, dump: dict, newer_ok: bool = False) -> list:
    """Differences between the plain rows and a sealed store's dump(), at most 20 listed. newer_ok (the purge's check,
    after the hub has run on the sealed store): every plain entry and history row must still be there, an entry at its
    version or a later one, and nothing else is compared. A row that doesn't open (opened()) is always a difference."""
    out = [f"{w}: doesn't open with these keys" for w in dump.get("unreadable", ())]
    ents, hist, links = dump["entries"], dump["history"], dump["links"]
    for e in plain["entries"]:
        k = (e["kind"], e["id"])
        s = ents.get(k)
        if s is None:
            out.append(f"{k[0]}/{k[1]}: missing")
            continue
        if newer_ok:
            if s["version"] < e["version"]:
                out.append(f"{k[0]}/{k[1]}: version {s['version']}, the plain copy has {e['version']}")
            continue
        for f in ("title", "body", "fields", "state", "source", "version"):
            if s[f] != e[f]:
                out.append(f"{k[0]}/{k[1]}: {f} differs")
        for f in ("verified_at", "created_at", "updated_at"):
            if _us(s[f]) != _us(e[f]):
                out.append(f"{k[0]}/{k[1]}: {f} differs")
    for h in plain["history"]:
        k = (h["kind"], h["id"], h["version"])
        s = hist.get(k)
        if s is None:
            out.append(f"{k[0]}/{k[1]} version {k[2]} of its history: missing")
        elif not newer_ok and (s[0] != h["row"] or _us(s[1]) != _us(h["changed_at"])):
            out.append(f"{k[0]}/{k[1]} version {k[2]} of its history: differs")
    if not newer_ok:
        for l in plain["links"]:
            k = (l["from"], l["rel"], l["to"])
            s = links.get(k)
            if s is None:
                out.append(f"link {k[0]} {k[1]} {k[2]}: missing")
            elif (s["source"], _us(s["created_at"]), s["to_space"]) != (l["source"], _us(l["created_at"]), l["to_space"]):
                out.append(f"link {k[0]} {k[1]} {k[2]}: differs")
        for what, mine, theirs in (("entries", ents, plain["entries"]), ("history rows", hist, plain["history"]),
                                   ("links", links, plain["links"])):
            if len(mine) != len(theirs):
                out.append(f"{what}: {len(mine)} sealed, {len(theirs)} plain")
    return out[:20] + ([f"... and {len(out) - 20} more"] if len(out) > 20 else [])


def _counts(plain: dict) -> str:
    return (f"{len(plain['entries'])} entries, {len(plain['history'])} history rows, {len(plain['links'])} links")


# ---------- SQLite ----------

def _sqlite_layout(path) -> int | None:
    import sqlite3
    c = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ref_entries'").fetchone():
            return None
        return ref.SqliteStore._layout(c) or 1
    finally:
        c.close()


def _rm_sqlite(path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(str(path) + suffix)


def _fsync(path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError:
        pass  # a folder on a file system that can't sync one
    finally:
        os.close(fd)


def _same_file(a, b) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _sealed_at_sqlite(path, space, keys, read_only=True):
    return ref_sealed.SealedStore(ref_sealed.SqliteRows(path, read_only), space, lambda: keys, read_only=read_only)


def seal_sqlite(path, space: str, keys, where=None, dry_run: bool = False, _step=None) -> dict:
    """Seal the plain SQLite store at path (see the module's text). Returns what it did: {"state": "sealed",
    "already" or "dry-run", "counts", "seconds", "kept"}. Raises Refused with nothing changed."""
    import sqlite3
    step = _step or (lambda name: None)  # tests stop the run at each step, as a crash or a power cut would
    live, stage, kept = sqlite_names(path)
    if not os.path.isfile(live):
        raise Refused(f"there is no store at {live}: nothing to seal (a new sealed store is made when the hub opens it)")
    layout = _sqlite_layout(live)
    if os.path.lexists(kept) and _same_file(kept, live) and layout == 1:
        os.unlink(kept)  # a run stopped between keeping the plain file's name and the swap: the plain file is still live
    if layout == ref_sealed.LAYOUT:
        bad = opened(_sealed_at_sqlite(live, space, keys))["unreadable"]  # LayoutRefused says whose it is
        return {"state": "already", "kept": kept if os.path.lexists(kept) else "", "unreadable": bad}
    if layout is None:
        raise Refused(f"{live} holds no reference store")
    if os.path.lexists(kept):
        raise Refused(f"{kept} exists, but {live} is still the plain store: an earlier seal didn't finish as this one "
                      "expects. Look at both, move the extra one away, and run this again; nothing changed")
    t0 = time.monotonic()
    _rm_sqlite(stage)  # a copy an interrupted run left: never served, rebuilt from scratch
    c = sqlite3.connect(live, timeout=10, isolation_level=None)
    c.row_factory = sqlite3.Row
    try:
        if dry_run:
            c.execute("BEGIN")
        else:
            # Out of WAL first, so the swap leaves no -wal file behind: it fails while another connection is in a
            # transaction (an idle hub holds none, so this is no test of a running hub: the lock files are). Then an
            # exclusive lock until the swap: no one writes (or reads) the plain store meanwhile.
            try:
                mode = c.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
            except sqlite3.OperationalError:
                mode = "busy"
            if str(mode).lower() != "delete":
                raise Refused(f"{live} is busy in another process (the hub?): stop it, then run this again; nothing changed")
            c.execute("BEGIN EXCLUSIVE")
        plain = read_plain(c)
        bad = check_plain(plain)
        if bad:
            raise Refused("the plain store has rows the sealed layout can't hold; nothing changed:\n  " + "\n  ".join(bad[:20]))
        lost = place_links(plain, space, where)
        step("read")
        _sealed_at_sqlite(stage, space, keys, read_only=False).restore(plain["entries"], plain["history"], plain["links"])
        step("copied")
        s = sqlite3.connect(stage, timeout=10, isolation_level=None)
        try:
            s.execute("PRAGMA journal_mode=DELETE")  # no -wal file of its own follows it under the live name
        finally:
            s.close()
        diff = compare(plain, opened(_sealed_at_sqlite(stage, space, keys)))
        if diff:
            _rm_sqlite(stage)
            raise Refused("the sealed copy doesn't read back as the plain store; nothing changed:\n  " + "\n  ".join(diff))
        _fsync(stage)
        step("checked")
        if dry_run:
            _rm_sqlite(stage)
            return {"state": "dry-run", "counts": _counts(plain), "seconds": time.monotonic() - t0, "lost": lost}
        os.link(live, kept)  # the plain file keeps a name of its own...
        step("kept")
        os.replace(stage, live)  # ...and the sealed one takes the live name, in one step
        _fsync(os.path.dirname(os.path.abspath(live)))
        step("swapped")
    except BaseException:
        if c.in_transaction:
            c.execute("ROLLBACK")
        raise
    finally:
        c.close()
    after = compare(plain, opened(_sealed_at_sqlite(live, space, keys)))
    if after:  # never expected: the file just checked, renamed
        raise Refused("after the swap the store doesn't read back as the plain one; the plain store is at " + kept +
                      ". Put it back under the live name before starting the hub:\n  " + "\n  ".join(after))
    return {"state": "sealed", "counts": _counts(plain), "seconds": time.monotonic() - t0, "kept": kept, "lost": lost}


def purge_sqlite(path, space: str, keys) -> dict:
    live, stage, kept = sqlite_names(path)
    if not os.path.lexists(kept):
        raise Refused(f"no plain copy at {kept}: nothing to delete")
    if _sqlite_layout(live) != ref_sealed.LAYOUT or _same_file(kept, live):
        raise Refused(f"{live} isn't sealed: the plain copy is the store; nothing deleted")
    if _sqlite_layout(kept) != 1:
        raise Refused(f"{kept} isn't a plain store; nothing deleted")
    import sqlite3
    c = sqlite3.connect(Path(kept).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        plain = read_plain(c)
    finally:
        c.close()
    diff = compare(plain, opened(_sealed_at_sqlite(live, space, keys)), newer_ok=True)
    if diff:
        raise Refused("the sealed store lacks entries the plain copy has; nothing deleted:\n  " + "\n  ".join(diff))
    _rm_sqlite(kept)
    _rm_sqlite(stage)
    _fsync(os.path.dirname(os.path.abspath(live)))
    return {"deleted": kept, "counts": _counts(plain)}


# ---------- Postgres ----------

def _pg(dsn, **kw):
    import psycopg
    from psycopg.rows import dict_row
    return psycopg.connect(dsn, row_factory=dict_row, connect_timeout=5, **kw)


def _pg_layout(c, schema) -> int | None:
    if not c.execute("SELECT to_regclass(%s) IS NOT NULL AS x", (f'"{schema}".ref_entries',)).fetchone()["x"]:
        return None
    if not c.execute("SELECT to_regclass(%s) IS NOT NULL AS x", (f'"{schema}".ref_schema',)).fetchone()["x"]:
        return 1
    return c.execute(f'SELECT max(version) AS v FROM "{schema}".ref_schema').fetchone()["v"] or 1


def _pg_schema_exists(c, schema) -> bool:
    return c.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,)).fetchone() is not None


def _sealed_at_pg(dsn, schema, space, keys, read_only=True):
    return ref_sealed.SealedStore(ref_sealed.PgRows(dsn, schema, read_only), space, lambda: keys, read_only=read_only)


def seal_pg(dsn: str, schema: str, space: str, keys, where=None, dry_run: bool = False, _step=None) -> dict:
    """Seal the plain Postgres store in `schema` (see the module's text). Same answers as seal_sqlite."""
    import psycopg
    step = _step or (lambda name: None)
    live, stage, kept = pg_names(schema)
    t0 = time.monotonic()
    with _pg(dsn) as g:
        layout = _pg_layout(g, live)
        has_kept = _pg_schema_exists(g, kept)
        g.rollback()
    if layout == ref_sealed.LAYOUT:
        bad = opened(_sealed_at_pg(dsn, live, space, keys))["unreadable"]
        return {"state": "already", "kept": f"schema {kept}" if has_kept else "", "unreadable": bad}
    if layout is None:
        raise Refused(f"schema {live} holds no reference store: nothing to seal (a new sealed store is made when the hub "
                      "opens it)")
    if has_kept:
        raise Refused(f"schema {kept} exists, but {live} still holds the plain store: an earlier seal didn't finish as "
                      "this one expects. Look at both, drop or rename the extra one, and run this again; nothing changed")
    _drop_stage(dsn, stage)  # a copy an interrupted run left: never served
    g = _pg(dsn)
    if dry_run:
        g.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ  # one snapshot, and no lock on a running hub
    committed = False
    try:
        g.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
        prefix = f'"{live}".'
        if not dry_run:
            # No writer, here or on another machine, changes the plain store from here to the swap; readers go on.
            try:
                g.execute(f"LOCK TABLE {prefix}ref_entries, {prefix}ref_links, {prefix}ref_history IN SHARE MODE")
            except psycopg.errors.LockNotAvailable:
                raise Refused(f"another session holds the plain tables of schema {live} (the hub, a dev hub?): stop it, "
                              "then run this again; nothing changed") from None
        plain = read_plain(g, prefix)
        bad = check_plain(plain)
        if bad:
            raise Refused("the plain store has rows the sealed layout can't hold; nothing changed:\n  " + "\n  ".join(bad[:20]))
        lost = place_links(plain, space, where)
        step("read")
        _sealed_at_pg(dsn, stage, space, keys, read_only=False).restore(plain["entries"], plain["history"], plain["links"])
        step("copied")
        diff = compare(plain, opened(_sealed_at_pg(dsn, stage, space, keys)))
        if diff:
            raise Refused("the sealed copy doesn't read back as the plain store; nothing changed:\n  " + "\n  ".join(diff))
        step("checked")
        if dry_run:
            g.rollback()
            _drop_stage(dsn, stage)
            return {"state": "dry-run", "counts": _counts(plain), "seconds": time.monotonic() - t0, "lost": lost}
        # The swap: one transaction, so the hub finds either the plain tables or the sealed ones under the live schema.
        try:
            g.execute(f'CREATE SCHEMA "{kept}"')
            for t in PLAIN_TABLES:  # ref_schema came later than the others: a store no newer hub opened may lack it
                if g.execute("SELECT to_regclass(%s) IS NOT NULL AS x", (f'"{live}".{t}',)).fetchone()["x"]:
                    g.execute(f'ALTER TABLE "{live}".{t} SET SCHEMA "{kept}"')
            step("kept")
            for t in SEALED_TABLES:
                g.execute(f'ALTER TABLE "{stage}".{t} SET SCHEMA "{live}"')
            g.execute(f'DROP SCHEMA "{stage}"')
            step("swapped")
            g.commit()
            committed = True
        except psycopg.errors.LockNotAvailable:
            raise Refused(f"another session reads the tables of schema {live} (the hub, a dev hub?): stop it, then run "
                          "this again; nothing changed") from None
    except BaseException:
        with contextlib.suppress(Exception):
            g.rollback()
        if not committed:  # the swap rolled back (or never ran): the half-built or checked copy goes, the plain store stays
            with contextlib.suppress(Exception):
                _drop_stage(dsn, stage)
        raise
    finally:
        g.close()
    after = compare(plain, opened(_sealed_at_pg(dsn, live, space, keys)))
    if after:
        raise Refused(f"after the swap the store doesn't read back as the plain one; the plain tables are in schema {kept}. "
                      "Move them back before starting the hub:\n  " + "\n  ".join(after))
    return {"state": "sealed", "counts": _counts(plain), "seconds": time.monotonic() - t0, "kept": f"schema {kept}",
            "lost": lost}


def _drop_stage(dsn, stage) -> None:
    with _pg(dsn, autocommit=True) as c:
        c.execute(f'DROP SCHEMA IF EXISTS "{stage}" CASCADE')


def purge_pg(dsn: str, schema: str, space: str, keys) -> dict:
    live, stage, kept = pg_names(schema)
    with _pg(dsn) as c:
        has_kept, layout = _pg_schema_exists(c, kept), _pg_layout(c, live)
        kept_layout = _pg_layout(c, kept) if has_kept else None
        plain = read_plain(c, f'"{kept}".') if kept_layout == 1 else None
    if not has_kept:
        raise Refused(f"no plain copy in schema {kept}: nothing to delete")
    if layout != ref_sealed.LAYOUT:
        raise Refused(f"schema {live} isn't sealed; nothing deleted")
    if plain is None:
        raise Refused(f"schema {kept} holds no plain store; nothing deleted")
    diff = compare(plain, opened(_sealed_at_pg(dsn, live, space, keys)), newer_ok=True)
    if diff:
        raise Refused("the sealed store lacks entries the plain copy has; nothing deleted:\n  " + "\n  ".join(diff))
    with _pg(dsn, autocommit=True) as c:
        c.execute(f'DROP SCHEMA "{kept}" CASCADE')
        c.execute(f'DROP SCHEMA IF EXISTS "{stage}" CASCADE')
        # The plain tables' statistics (sample ids and titles) went with them; the sealed ones' are made fresh, so
        # pg_stats shows tags and ciphertext only. The dropped rows stay in the catalogs' pages until a VACUUM.
        for t in SEALED_TABLES:
            c.execute(f'ANALYZE "{live}".{t}')
    return {"deleted": f"schema {kept}", "counts": _counts(plain), "analyzed": True}


# ---------- where plaintext is left (design 7.6, step 3) ----------

def plaintext_left(loc: tuple, kept: str, root, space: str) -> str:
    """What the seal leaves in the clear, printed after it: sealing covers this space's reference store, nothing else."""
    sqlite = loc[0] == "sqlite"
    review = Path(root) / ".review"
    lines = [
        f"Sealing covers space {space}'s reference store, and only it. Plaintext of what that store held is still here:",
        f"- the plain copy kept beside it ({kept}), until `serve.py keys seal --space {space} --purge-plain` once the hub "
        "has run on the sealed store and you are happy with it;",
        "- every backup and dump taken before that purge, not only those from before the seal (until the purge the plain "
        "copy is part of " + ("the drafts folder's .review: Time Machine, rsync, a copied folder" if sqlite else
                              "the database: pg_dump files, a backup of the Postgres data folder")
        + "). Delete them, or keep them as safely as the key;",
    ]
    if sqlite:
        lines.append(f"- the updater's snapshot of .review made when the hub first left Releases ({Path(root).parent}/"
                     f"{Path(root).name}.before-main or -branch), and a dev hub's copy made before E3's excludes; the "
                     "updater's <server>.prev holds code only;")
    else:
        lines += [
            "- Postgres' write-ahead log (pg_wal) until its segments are recycled, any WAL archive or base backup, and a "
            "replica; a dev hub or another role that read the same database;",
            "- Postgres' statistics: ANALYZE (autovacuum's too) keeps sample values of the plain tables' columns, ids and "
            "titles among them, in pg_statistic (pg_stats shows them) until the plain copy is dropped. The purge drops "
            "them and analyzes the sealed tables afresh, but the dropped rows stay in the pages of pg_statistic and the "
            "other catalogs until a VACUUM: after the purge, as a superuser (the hub's role can't), run "
            "`VACUUM (FULL) pg_catalog.pg_statistic;` and a `VACUUM` of the database;",
        ]
    lines += [
        f"- outside the reference store, never sealed (cards stay plain files, design 16.8): the cards in the drafts "
        f"folder, a snapshot of every version of each card in {review}/versions/<sha>.md, and {review}/ref_proposals.json (the titles "
        "and bodies of proposed rules and facts);",
        "- on an SD card or SSD, deleted blocks can survive wear levelling: only re-imaging the card (or a disk "
        "encrypted from the start) removes them for certain.",
    ]
    return "\n".join(lines) + "\n"


# ---------- the commands, as serve.py keys runs them ----------

def _unreadable(rows: list) -> str:
    """What to do about rows that don't open: named, never rewritten, and why the old key stays."""
    shown = rows[:20] + ([f"... and {len(rows) - 20} more"] if len(rows) > 20 else [])
    return (f"{len(rows)} row(s) don't open with these keys and were left as they are (every other row was handled):\n  "
            + "\n  ".join(shown) + "\nEach keeps the data key it names in use, so that key can't be retired. Write the "
            "entry again (a link: make it again), or delete the row; then run this again.\n")


class Ops:
    """What `serve.py keys` needs from the hub's config to run seal, re-encrypt and retire (hub/refs.maintenance())."""

    def __init__(self, loc_of, sealed, known, where_of, host, port, root, taken=()):
        self.loc_of, self.sealed, self.known, self.where_of = loc_of, sealed, known, where_of
        self.host, self.port, self.root, self.taken = host, port, root, set(taken)
        self.held = []  # the lock files this command holds (_stopped), until release() or the process ends

    def _loc(self, space: str) -> tuple:
        if not self.known(space):
            raise Refused(f"space {space} isn't in this hub's config")
        loc = self.loc_of(space)
        if loc[0] not in ("sqlite", "pg"):
            raise Refused(f"space {space}'s store is {'off' if loc[0] == 'off' else 'in memory'}: nothing to seal or rewrite")
        clash = staging_names(loc) & self.taken
        if clash:
            raise Refused(f"another space's store is configured at {', '.join(sorted(clash))}, where sealing puts its copy")
        return loc

    STOP = ("(a container: docker compose -f container/compose.yml stop hiroba, then this command through docker compose "
            "-f container/compose.yml run --rm hiroba python3 /app/serve.py keys ..., not docker exec; a service: "
            "systemctl --user stop hiroba.socket hiroba.service, or launchctl unload the hub's agent)")

    def _stopped(self, what: str, loc: tuple) -> None:
        """Refused while a hub runs on this store: it holds the lock files (hold_running), or answers on its port.
        Otherwise the lock files are held from here on (self.held), so a hub started meanwhile waits."""
        release(self.held)
        try:
            self.held = hold_stopped(lock_files(self.root, [loc]), [loc])
        except Refused as e:
            raise Refused(f"{e}: stop it before {what} {self.STOP}, then run this again; nothing changed") from None
        at = hub_answers(self.host, self.port)
        if at:
            release(self.held)
            raise Refused(f"a hub answers on {at}: stop it before {what} {self.STOP}, then run this again; nothing changed")

    def seal(self, space, keys, keys_of, dry_run: bool, purge: bool, out) -> int:
        loc = self._loc(space)
        if purge:  # the hub may run: it never opens the plain copy
            r = (purge_sqlite(loc[1], space, keys) if loc[0] == "sqlite" else purge_pg(loc[1], loc[2], space, keys))
            out.write(f"Deleted the plain copy ({r['deleted']}: {r['counts']}); the sealed store holds every entry it "
                      "had. The space it took is freed; on flash its blocks may survive until overwritten.\n")
            if r.get("analyzed"):
                out.write("Analyzed the sealed tables afresh. The plain copy's statistics and catalog rows stay in "
                          "Postgres' pages until a VACUUM: as a superuser, run `VACUUM (FULL) pg_catalog.pg_statistic;` "
                          "and `VACUUM` the database. Its WAL segments, archives and older backups still hold it.\n")
            out.write("Still plain, by design: the cards in the drafts folder, .review/versions/<sha>.md and "
                      ".review/ref_proposals.json.\n")
            return 0
        if not dry_run:
            if not self.sealed(space):
                raise Refused(f"the config doesn't mark space {space} \"encrypted\" yet. Mark it first (for {space} on a hub "
                              f"without \"spaces\": \"spaces\": {{\"{space}\": {{\"encrypted\": true}}}} and the "
                              "\"encryption\" block), keep the hub stopped, then run this: in that order the hub never "
                              "opens the store as the wrong layout")
            self._stopped("sealing its store", loc)
        where = self.where_of(space, keys_of)
        try:
            if loc[0] == "sqlite":
                r = seal_sqlite(loc[1], space, keys, where, dry_run)
            else:
                r = seal_pg(loc[1], loc[2], space, keys, where, dry_run)
        finally:
            release(self.held)
        if r["state"] == "already":
            out.write(f"Space {space}'s store is sealed already, and opens with these keys."
                      + (f" Its plain copy is kept at {r['kept']}: `--purge-plain` deletes it.\n" if r["kept"] else "\n"))
            if r["unreadable"]:
                out.write(_unreadable(r["unreadable"]))
                return 1
            return 0
        lost = f" {r['lost']} link(s) point at an entry found in no space it reads; kept as they were." if r["lost"] else ""
        if r["state"] == "dry-run":
            out.write(f"Dry run: {r['counts']} copied into a sealed store beside the plain one, read back and compared: "
                      f"all equal, in {r['seconds']:.1f} s. The copy is deleted again; nothing changed.{lost}\n")
            return 0
        out.write(f"Sealed space {space}: {r['counts']} copied, read back and compared, then swapped in, in "
                  f"{r['seconds']:.1f} s.{lost} Start the hub.\n\n")
        out.write(plaintext_left(loc, r["kept"], self.root, space))
        return 0

    def reencrypt(self, space, keys, out) -> int:
        loc = self._loc(space)
        if not self.sealed(space):
            raise Refused(f"space {space} isn't marked \"encrypted\": its store has no sealed rows to rewrite")
        self._open_sealed(loc, space, keys, read_only=True)  # there, sealed, and these keys' (never made here)
        st = self._open_sealed(loc, space, keys, read_only=False)
        before = st.dek_use()
        t0 = time.monotonic()
        r = st.reencrypt()
        use = ", ".join(f"key {k}: {v}" for k, v in sorted(st.dek_use().items())) or "no rows"
        out.write(f"Space {space}: {r['rewritten']} row(s) sealed again under data key {keys.current} in "
                  f"{time.monotonic() - t0:.1f} s (before: {', '.join(f'key {k}: {v}' for k, v in sorted(before.items())) or 'no rows'}; "
                  f"now: {use}).\n")
        if r["unreadable"]:
            out.write(_unreadable(r["unreadable"]))
            return 1
        if r["left"]:
            out.write(f"{r['left']} row(s) are still under an older key (written meanwhile by a hub that hadn't read the "
                      "new key yet?): run this again.\n")
            return 1
        older = [k for k in keys.numbers if k != keys.current]
        if older:
            out.write(f"No row names data key{'s' if len(older) > 1 else ''} {', '.join(map(str, older))} any more. "
                      f"keys.json keeps {'them' if len(older) > 1 else 'it'}, so backups from before still open; "
                      f"`serve.py keys retire --space {space} --dek N` drops one for good.\n")
        return 0

    def dek_use(self, space, keys) -> dict:
        """For a retire: refused while a hub answers (one still writing under the old key could commit after this
        count); then how many rows name each data key."""
        loc = self._loc(space)
        self._stopped("retiring a data key", loc)  # held until the retire is saved: the command's process ends then
        return self._open_sealed(loc, space, keys, read_only=True).dek_use()

    @staticmethod
    def _open_sealed(loc, space, keys, read_only):
        if loc[0] == "sqlite" and not os.path.isfile(loc[1]):
            raise Refused(f"there is no store at {loc[1]}")
        rows = ref_sealed.SqliteRows(loc[1], read_only) if loc[0] == "sqlite" else ref_sealed.PgRows(loc[1], loc[2] or "public", read_only)
        try:
            return ref_sealed.SealedStore(rows, space, lambda: keys, read_only=read_only)
        except ref.RefError as e:
            raise Refused(str(e)) from None
