"""The sealed reference store: ref.py's behaviour over rows whose content is ciphertext (design section 7).

One class, SealedStore, holds the logic once (put, get, verify, link, versions, rows, index, the 409 rules) over a small
row interface with three implementations: MemoryRows, SqliteRows and PgRows. What stays clear is what SQL selects on:
kind, state, version, the timestamps, the DEK number, and a tag (an HMAC of the kind and id under the space's index key)
in place of the id. The readable id, title, fields, source and body are sealed in two ciphertexts per entry: `head`
({id, title, fields, source}, plus a decision's first SEARCH_DECISION_CHARS as `excerpt`, which is all a search reads of
it) and `body`. A link's relation and readable ends, and every history row, are sealed whole. Keys and AEAD are
refcrypt's: this module only asks a SpaceKeys to seal, open and tag.

A store is sealed or plain as a whole. ref_meta records its space, the hub id and a key check, so opening it with
another space's keys, or a plain store as sealed (or the reverse: ref.py checks ref_schema too), is refused at open time.
"""
from __future__ import annotations

import collections
import contextlib
import copy
import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ref
from ref import MAX_BODY, READ_ONLY_MSG, SEARCH_DECISION_CHARS, SEARCH_DECISION_CAP, STATES, RefError

LAYOUT = 2  # ref_schema.version of a sealed store; a plain one is 1
CACHE_MAX = 4096  # decrypted rows kept per store, keyed (space, kind, tag, version, state, dek): see SealedStore._ckey


class LayoutRefused(ref.LayoutRefused):
    """Opened with the wrong keys, as the wrong space, or over a plain store: a configuration error, never "down"."""


def _ts(v):
    """A stored timestamp as an aware datetime (SQLite keeps ISO text; Postgres and memory keep datetimes)."""
    if v is None or isinstance(v, datetime):
        return v
    return datetime.fromisoformat(v)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _us(v) -> int:
    """A timestamp as whole microseconds since 1970 (UTC), as associated data binds it: the same for SQLite's ISO text,
    Postgres's timestamptz in any session time zone, and memory's datetime."""
    return (_ts(v) - _EPOCH) // timedelta(microseconds=1)


# ---------- the row backends ----------

# A link row's columns. Made again, a link's row is replaced whole: its ciphertext's associated data binds the far end's
# space and created_at (SealedStore._link_extra), so a column left at its old value would make the new ciphertext
# unreadable. SealedStore.link passes the first created_at again, so a link keeps the time it was first made.
LINK_COLS = ("tag", "from_kind", "from_tag", "to_space", "to_kind", "to_tag", "dek", "sealed", "created_at")


class MemoryRows:
    """Rows in this process: the tests' backend, and a sealed "memory:" space."""

    def __init__(self):
        self.lock = threading.RLock()
        self.layout_version = None
        self.meta, self.entries, self.links, self.history = {}, {}, {}, {}

    def identity(self) -> tuple:
        return ("memory", id(self))

    @contextlib.contextmanager
    def tx(self, write: bool = False):
        with self.lock:
            yield self

    # -- layout --
    def layout(self):
        return self.layout_version

    def create(self):
        self.layout_version = LAYOUT

    def get_meta(self) -> dict:
        return dict(self.meta)

    def set_meta(self, key: str, value: str):
        self.meta[key] = value

    # -- entries --
    def entry(self, kind, tag, lock=False):
        r = self.entries.get((kind, tag))
        return dict(r) if r else None

    def insert_entry(self, row):
        if (row["kind"], row["tag"]) in self.entries:
            raise _Conflict()
        self.entries[(row["kind"], row["tag"])] = dict(row)

    def update_entry(self, row):
        self.entries[(row["kind"], row["tag"])] = dict(row)

    def set_verified(self, kind, tag, at) -> bool:
        r = self.entries.get((kind, tag))
        if r:
            r["verified_at"] = at
        return r is not None

    def clear_rows(self, kind, include_retired):
        return [{k: v for k, v in r.items() if k not in ("head", "body")} for r in self.entries.values()
                if (not kind or r["kind"] == kind) and (include_retired or r["state"] == "active")]

    def blobs(self, keys, with_body):
        out = {}
        for k in keys:
            r = self.entries.get(k)
            if r:
                out[k] = {**r, "body": r["body"] if k in with_body else None}
        return out

    def counts(self):
        c = collections.Counter(r["kind"] for r in self.entries.values() if r["state"] == "active")
        return dict(c)

    def recent(self, n):
        rows = [r for r in self.entries.values() if r["state"] == "active"]
        rows.sort(key=lambda r: (r["updated_at"], r["kind"], r["tag"]), reverse=True)
        return [{k: v for k, v in r.items() if k not in ("body",)} for r in rows[:n]]

    # -- history --
    def add_history(self, row):
        self.history.setdefault((row["kind"], row["tag"]), {}).setdefault(row["version"], dict(row))

    def history_of(self, kind, tag):
        h = self.history.get((kind, tag), {})
        return [dict(h[v]) for v in sorted(h, reverse=True)]

    # -- links --
    def upsert_link(self, row):
        self.links[row["tag"]] = {c: row[c] for c in LINK_COLS}  # the whole row, as the SQL backends' upsert writes it

    def delete_link(self, tag) -> bool:
        return self.links.pop(tag, None) is not None

    def links_of(self, kind, tag):
        rows = [dict(l) for l in self.links.values()
                if (l["from_kind"], l["from_tag"]) == (kind, tag) or (l["to_kind"], l["to_tag"]) == (kind, tag)]
        return sorted(rows, key=lambda l: (l["created_at"], l["tag"]))

    # -- every row, for a copy, a check or a re-encryption (ref_seal.py) --
    def all_rows(self, table):
        if table == "ref_entries":
            return [dict(r) for _, r in sorted(self.entries.items())]
        if table == "ref_history":
            return [dict(h[v]) for k, h in sorted(self.history.items()) for v in sorted(h)]
        return [dict(l) for _, l in sorted(self.links.items())]

    def dek_use(self) -> dict:
        c = collections.Counter(r["dek"] for t in RESEALED for r in self.all_rows(t))
        return dict(c)

    def stale(self, table, current, n):
        return [r for r in self.all_rows(table) if r["dek"] != current][:n]

    def reseal(self, table, old, new) -> bool:
        where = {"ref_entries": self.entries, "ref_links": self.links}.get(table)
        if table == "ref_history":
            where = self.history.get((old["kind"], old["tag"]), {})
            key = old["version"]
        else:
            key = (old["kind"], old["tag"]) if table == "ref_entries" else old["tag"]
        cur = where.get(key)
        if not cur or any(cur[k] != old[k] for k in RESEALED[table]["match"]):
            return False
        cur.update(new)
        return True


# What a re-encryption rewrites in each table: the row is found by its key columns and must still hold what was read
# (match), so a row another writer changed meanwhile is left alone; then its DEK number and ciphertexts change.
RESEALED = {
    "ref_entries": {"key": ("kind", "tag"), "match": ("version", "state", "dek", "head", "body"), "blobs": ("head", "body"),
                    "cols": "kind, tag, state, version, verified_at, created_at, updated_at, dek, head, body"},
    "ref_history": {"key": ("kind", "tag", "version"), "match": ("dek", "sealed"), "blobs": ("sealed",),
                    "cols": "kind, tag, version, dek, sealed, changed_at"},
    "ref_links": {"key": ("tag",), "match": ("dek", "sealed"), "blobs": ("sealed",),
                  "cols": "tag, from_kind, from_tag, to_space, to_kind, to_tag, dek, sealed, created_at"},
}


class _Conflict(Exception):
    """An insert met a row of the same key: another writer created the entry first."""


SQLITE_SEALED = [
    "CREATE TABLE IF NOT EXISTS ref_schema (version integer NOT NULL)",
    "CREATE TABLE IF NOT EXISTS ref_meta (key text PRIMARY KEY, value blob NOT NULL)",
    """CREATE TABLE IF NOT EXISTS ref_entries (
        kind text NOT NULL, tag text NOT NULL, state text NOT NULL, version integer NOT NULL,
        verified_at text, created_at text NOT NULL, updated_at text NOT NULL,
        dek integer NOT NULL, head blob NOT NULL, body blob NOT NULL,
        PRIMARY KEY (kind, tag))""",
    """CREATE TABLE IF NOT EXISTS ref_links (
        tag text PRIMARY KEY,
        from_kind text NOT NULL, from_tag text NOT NULL, to_space text NOT NULL, to_kind text NOT NULL, to_tag text NOT NULL,
        dek integer NOT NULL, sealed blob NOT NULL, created_at text NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS ref_links_from ON ref_links (from_kind, from_tag)",
    "CREATE INDEX IF NOT EXISTS ref_links_to ON ref_links (to_kind, to_tag)",
    """CREATE TABLE IF NOT EXISTS ref_history (
        kind text NOT NULL, tag text NOT NULL, version integer NOT NULL,
        dek integer NOT NULL, sealed blob NOT NULL, changed_at text NOT NULL,
        PRIMARY KEY (kind, tag, version))""",
]
# Postgres: bytea and timestamptz, inside the space's own schema (hiroba_<space>); no tsvector, no trigram index.
PG_SEALED = [s.replace(" blob ", " bytea ").replace("_at text", "_at timestamptz") for s in SQLITE_SEALED]
ENTRY_CLEAR = "kind, tag, state, version, verified_at, created_at, updated_at, dek"


class _SqlTx:
    """One transaction's calls, the same SQL on SQLite and Postgres (? becomes %s for psycopg)."""

    def __init__(self, conn, rows):
        self.c, self.r = conn, rows

    def _x(self, sql, args=()):
        return self.c.execute(sql if self.r.mark == "?" else sql.replace("?", "%s"), args)

    def _row(self, r):
        if r is None:
            return None
        d = dict(r)
        for k in ("verified_at", "created_at", "updated_at", "changed_at"):
            if k in d:
                d[k] = _ts(d[k])
        for k in ("head", "body", "sealed", "value"):
            if isinstance(d.get(k), memoryview):
                d[k] = bytes(d[k])
        return d

    def _t(self, v):
        return self.r.ts_in(v)

    # -- layout --
    def layout(self):
        """2 sealed, 1 plain, None when there is no store yet. An empty ref_schema beside existing tables (a store cut
        short while it was made, or emptied by hand) is never "no store": create() would write a layout over the rows."""
        plain = self.r.has_table(self, "ref_entries")
        if not self.r.has_table(self, "ref_schema"):
            return 1 if plain else None
        r = self._x("SELECT max(version) AS version FROM ref_schema").fetchone()
        v = dict(r)["version"] if r else None
        if v is None and (plain or self.r.has_table(self, "ref_links") or self.r.has_table(self, "ref_history")):
            raise LayoutRefused(500, "this store has tables but no layout version in ref_schema: it is neither a "
                                     "sealed store nor a plain one as far as the hub can tell; restore it from a backup")
        return v

    def create(self):
        for s in self.r.ddl:
            self._x(s)
        if not self._x("SELECT 1 FROM ref_schema").fetchone():
            self._x("INSERT INTO ref_schema VALUES (?)", (LAYOUT,))

    def get_meta(self) -> dict:
        return {dict(r)["key"]: bytes(dict(r)["value"]).decode() for r in self._x("SELECT key, value FROM ref_meta").fetchall()}

    def set_meta(self, key, value):
        self._x("INSERT INTO ref_meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, value.encode()))

    # -- entries --
    def entry(self, kind, tag, lock=False):
        sql = f"SELECT {ENTRY_CLEAR}, head, body FROM ref_entries WHERE kind=? AND tag=?"
        return self._row(self._x(sql + (" FOR UPDATE" if lock and self.r.mark == "%s" else ""), (kind, tag)).fetchone())

    def insert_entry(self, row):
        try:
            self._x(f"INSERT INTO ref_entries ({ENTRY_CLEAR}, head, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (row["kind"], row["tag"], row["state"], row["version"], self._t(row["verified_at"]), self._t(row["created_at"]),
                     self._t(row["updated_at"]), row["dek"], row["head"], row["body"]))
        except self.r.conflict:
            raise _Conflict() from None

    def update_entry(self, row):
        self._x("UPDATE ref_entries SET state=?, version=?, verified_at=?, updated_at=?, dek=?, head=?, body=? WHERE kind=? AND tag=?",
                (row["state"], row["version"], self._t(row["verified_at"]), self._t(row["updated_at"]), row["dek"], row["head"],
                 row["body"], row["kind"], row["tag"]))

    def set_verified(self, kind, tag, at) -> bool:
        return self._x("UPDATE ref_entries SET verified_at=? WHERE kind=? AND tag=?", (self._t(at), kind, tag)).rowcount > 0

    def clear_rows(self, kind, include_retired):
        where, args = [], []
        if kind:
            where.append("kind = ?")
            args.append(kind)
        if not include_retired:
            where.append("state = 'active'")
        sql = f"SELECT {ENTRY_CLEAR} FROM ref_entries" + (" WHERE " + " AND ".join(where) if where else "")
        return [self._row(r) for r in self._x(sql, args).fetchall()]

    def blobs(self, keys, with_body):
        out = {}
        keys = list(keys)
        for i in range(0, len(keys), 200):
            part = keys[i:i + 200]
            tags = [t for _, t in part]
            # The body of a decision (up to 64 KB) is never fetched for a search: its head carries the excerpt.
            body_tags = [t for k, t in part if (k, t) in with_body]
            # The clear columns come in the same row read as the ciphertexts: a row another writer changed after the
            # search's first SELECT is opened with its own new values, never with the old ones (design 7.3).
            sql = (f"SELECT {ENTRY_CLEAR}, head, CASE WHEN tag IN ({','.join('?' * len(body_tags)) or 'NULL'}) THEN body END AS body "
                   f"FROM ref_entries WHERE tag IN ({','.join('?' * len(tags))})")
            for r in self._x(sql, (*body_tags, *tags)).fetchall():
                d = self._row(r)
                if (d["kind"], d["tag"]) in part:
                    out[(d["kind"], d["tag"])] = d
        return out

    def counts(self):
        return {dict(r)["kind"]: dict(r)["n"] for r in self._x(
            "SELECT kind, count(*) AS n FROM ref_entries WHERE state='active' GROUP BY kind").fetchall()}

    def recent(self, n):
        return [self._row(r) for r in self._x(
            f"SELECT {ENTRY_CLEAR}, head FROM ref_entries WHERE state='active' ORDER BY updated_at DESC, kind DESC, tag DESC LIMIT ?",
            (int(n),)).fetchall()]

    # -- history --
    def add_history(self, row):
        self._x("INSERT INTO ref_history (kind, tag, version, dek, sealed, changed_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (row["kind"], row["tag"], row["version"], row["dek"], row["sealed"], self._t(row["changed_at"])))

    def history_of(self, kind, tag):
        return [self._row(r) for r in self._x(
            "SELECT kind, tag, version, dek, sealed, changed_at FROM ref_history WHERE kind=? AND tag=? ORDER BY version DESC",
            (kind, tag)).fetchall()]

    # -- links --
    def upsert_link(self, row):
        self._x(f"INSERT INTO ref_links ({', '.join(LINK_COLS)}) VALUES ({', '.join('?' * len(LINK_COLS))}) "
                f"ON CONFLICT (tag) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in LINK_COLS[1:])}",
                tuple(self._t(row[c]) if c == "created_at" else row[c] for c in LINK_COLS))

    def delete_link(self, tag) -> bool:
        return self._x("DELETE FROM ref_links WHERE tag=?", (tag,)).rowcount > 0

    def links_of(self, kind, tag):
        return [self._row(r) for r in self._x(
            "SELECT tag, from_kind, from_tag, to_space, to_kind, to_tag, dek, sealed, created_at FROM ref_links "
            "WHERE (from_kind=? AND from_tag=?) OR (to_kind=? AND to_tag=?) ORDER BY created_at, tag",
            (kind, tag, kind, tag)).fetchall()]


    # -- every row, for a copy, a check or a re-encryption (ref_seal.py) --
    def all_rows(self, table):
        t = RESEALED[table]
        return [self._row(r) for r in self._x(f"SELECT {t['cols']} FROM {table} ORDER BY {', '.join(t['key'])}").fetchall()]

    def dek_use(self) -> dict:
        out = collections.Counter()
        for table in RESEALED:
            for r in self._x(f"SELECT dek, count(*) AS n FROM {table} GROUP BY dek").fetchall():
                out[dict(r)["dek"]] += dict(r)["n"]
        return dict(out)

    def stale(self, table, current, n):
        t = RESEALED[table]
        return [self._row(r) for r in self._x(f"SELECT {t['cols']} FROM {table} WHERE dek <> ? ORDER BY {', '.join(t['key'])} "
                                              "LIMIT ?", (current, int(n))).fetchall()]

    def reseal(self, table, old, new) -> bool:
        t = RESEALED[table]
        sets = ["dek"] + list(t["blobs"])
        where = list(t["key"]) + list(t["match"])
        sql = f"UPDATE {table} SET {', '.join(c + '=?' for c in sets)} WHERE {' AND '.join(c + '=?' for c in where)}"
        return self._x(sql, (*[new[c] for c in sets], *[old[c] for c in where])).rowcount == 1


class SqliteRows:
    """One file, as SqliteStore keeps it: private from the first byte, WAL, BEGIN IMMEDIATE for a writer."""

    mark = "?"
    ddl = SQLITE_SEALED

    def __init__(self, path, read_only: bool = False):
        import sqlite3
        self.sqlite3, self.path, self.read_only = sqlite3, str(path), read_only
        self.conflict = sqlite3.IntegrityError
        if not read_only:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
            c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
            try:
                c.execute("PRAGMA journal_mode=WAL")
            finally:
                c.close()

    def identity(self) -> tuple:
        st = os.stat(self.path)
        return ("sqlite", st.st_dev, st.st_ino)

    @staticmethod
    def ts_in(v):
        return v.isoformat() if isinstance(v, datetime) else v

    @staticmethod
    def has_table(t, name) -> bool:
        return t._x("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None

    @contextlib.contextmanager
    def tx(self, write: bool = False):
        if self.read_only:
            c = self.sqlite3.connect(Path(self.path).resolve().as_uri() + "?mode=ro", uri=True, timeout=10, isolation_level=None)
        else:
            c = self.sqlite3.connect(self.path, timeout=10, isolation_level=None)
        c.row_factory = self.sqlite3.Row
        try:
            c.execute("BEGIN IMMEDIATE" if write and not self.read_only else "BEGIN")
            yield _SqlTx(c, self)
            c.execute("COMMIT")
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()


class PgRows:
    """Postgres, in the space's own schema: every connection's search_path is that schema alone, so a table missing
    there is an error, never public's table of the same name."""

    mark = "%s"
    ddl = PG_SEALED

    def __init__(self, dsn: str, schema: str, read_only: bool = False):
        import psycopg
        from psycopg.rows import dict_row
        self.psycopg, self.dict_row, self.dsn, self.schema, self.read_only = psycopg, dict_row, dsn, schema, read_only
        self.conflict = psycopg.errors.UniqueViolation
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema or ""):
            raise RefError(500, "schema: lowercase letters, digits and _")
        if schema != "public":
            with psycopg.connect(dsn, connect_timeout=5) as c:
                if c.execute("SELECT current_user").fetchone()[0] == schema:
                    raise ref.SchemaRefused(500, f"schema {schema} is the name of the database role: pick another")
                if not read_only:
                    c.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')

    def identity(self) -> tuple:
        with self.tx() as t:
            r = dict(t._x("SELECT current_database() AS db, to_regclass('ref_entries')::oid AS t, "
                          "pg_postmaster_start_time() AS up").fetchone())
        return ("pg", str(r["up"]), r["db"], r["t"])

    @staticmethod
    def ts_in(v):
        return v

    @staticmethod
    def has_table(t, name) -> bool:
        return dict(t._x("SELECT to_regclass(%s) IS NOT NULL AS x", (name,)).fetchone())["x"]

    @contextlib.contextmanager
    def tx(self, write: bool = False):
        with self.psycopg.connect(self.dsn, row_factory=self.dict_row, connect_timeout=5,
                                  options=f"-c search_path={self.schema}") as c:
            if self.read_only:
                c.execute("SET TRANSACTION READ ONLY")
            yield _SqlTx(c, self)


# ---------- the store ----------

class SealedStore:
    """ref.py's store interface over sealed rows. keys() returns the space's refcrypt.SpaceKeys (it raises
    refcrypt.Locked while the hub has no key); vault, when given, tells the store to drop its decrypted rows on lock."""

    sealed = True

    def __init__(self, rows, space: str, keys, read_only: bool = False, cross: bool = False, vault=None):
        self.db, self.space, self._keys, self.read_only, self.cross = rows, space, keys, read_only, cross
        self._cache: collections.OrderedDict = collections.OrderedDict()
        self._cache_lock = threading.Lock()
        self._seen_keys = None
        if vault is not None:
            vault.on_forget(self.drop_cache)
        self._open()

    def identity(self) -> tuple:
        return self.db.identity()

    # -- opening: the layout and ref_meta --

    def _open(self) -> None:
        sk = self._sk()
        want = {"space": self.space, "hub": sk.hub, "check": sk.meta_check()}
        with self.db.tx(write=not self.read_only) as t:
            layout = t.layout()
            if layout is None:
                if self.read_only:
                    raise RefError(503, "the sealed store doesn't exist yet, and this hub only reads")
                t.create()
                for k, v in want.items():
                    t.set_meta(k, v)
                return
            if layout != LAYOUT:
                raise LayoutRefused(500, f"space {self.space} is configured as sealed, but its store is a plain one: "
                                         f"with the hub stopped, seal it with `serve.py keys seal --space {self.space}` "
                                         "(ADMIN.md, \"Sealing a plain store\"), or mark the space unencrypted")
            have = t.get_meta()
        if have.get("space") != self.space:
            raise LayoutRefused(500, f"this sealed store belongs to space {have.get('space')!r}, not {self.space}: "
                                     "check database_url and schema")
        if have.get("hub") != sk.hub:
            raise LayoutRefused(500, f"this sealed store was made by another hub's keys (hub {have.get('hub')!r}); "
                                     "keys.json here is hub " + sk.hub)
        if have.get("check") != want["check"]:
            raise LayoutRefused(500, f"the keys keys.json holds for space {self.space} don't open its store")

    def _sk(self):
        sk = self._keys()
        if sk is not self._seen_keys:  # keys reloaded (a rotation): what was decrypted under the old ones goes
            self.drop_cache()
            self._seen_keys = sk
        return sk

    def drop_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    def _ckey(self, r) -> tuple:
        """A decrypted row's cache key: every clear column its associated data covers (space, kind, tag, version, state,
        DEK number, created_at, updated_at). A row whose state, DEK number or times were changed in the database is a
        miss, so it is opened again and fails authentication, rather than served from the cache under clear values it
        was never sealed with."""
        return (self.space, r["kind"], r["tag"], r["version"], r["state"], r["dek"], _us(r["created_at"]), _us(r["updated_at"]))

    def _cached(self, key):
        with self._cache_lock:
            v = self._cache.get(key)
            if v is not None:
                self._cache.move_to_end(key)
            return v

    def _remember(self, key, value) -> None:
        with self._cache_lock:
            self._cache[key] = value
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_MAX:
                self._cache.popitem(last=False)

    # -- sealing a row and opening it --

    @staticmethod
    def _times(r) -> tuple:
        """What an entry's associated data binds beyond design 7.3's list: created_at and updated_at, both fixed for a
        version. verified_at is not: a verify changes it without a new version."""
        return (_us(r["created_at"]), _us(r["updated_at"]))

    def _seal_entry(self, sk, kind, tag, version, state, e) -> tuple:
        head = {"id": e["id"], "title": e["title"], "fields": e["fields"], "source": e["source"]}
        if kind == "decision":
            head["excerpt"] = e["body"][:SEARCH_DECISION_CHARS]
        times = self._times(e)
        dek, h = sk.seal(json.dumps(head, ensure_ascii=False).encode(), "ref_entries", "head", kind, tag, version, state, times)
        dek2, b = sk.seal(e["body"].encode(), "ref_entries", "body", kind, tag, version, state, times)
        assert dek == dek2
        return dek, h, b

    def _head(self, sk, r) -> dict:
        h = json.loads(sk.unseal(r["head"], r["dek"], "ref_entries", "head", r["kind"], r["tag"], r["version"], r["state"],
                                 self._times(r)))
        if sk.tag("entry", r["kind"], h["id"]) != r["tag"]:
            raise ref_crypt().CryptoError("a sealed row's id doesn't match its tag")
        return h

    def _body(self, sk, r) -> str:
        return sk.unseal(r["body"], r["dek"], "ref_entries", "body", r["kind"], r["tag"], r["version"], r["state"],
                         self._times(r)).decode()

    @staticmethod
    def _entry(r, head, body) -> dict:
        return {"kind": r["kind"], "id": head["id"], "title": head["title"], "body": body, "fields": copy.deepcopy(head["fields"]),
                "state": r["state"], "source": copy.deepcopy(head["source"]), "verified_at": _ts(r["verified_at"]),
                "created_at": _ts(r["created_at"]), "updated_at": _ts(r["updated_at"]), "version": r["version"]}

    def _full(self, sk, r) -> dict:
        key = self._ckey(r)
        c = self._cached(key)
        head = c["head"] if c else self._head(sk, r)
        body = c["body"] if c and c["body"] is not None else self._body(sk, r)
        if not c:
            self._remember(key, {"head": head, "body": body if r["kind"] != "decision" else None})
        return self._entry(r, head, body)

    def _link_extra(self, l) -> tuple:
        """A link's clear columns its sealed part depends on: its two ends, the far end's space, and when it was made."""
        return (l["from_tag"], l["to_space"], l["to_kind"], l["to_tag"], _us(l["created_at"]))

    def _link(self, sk, l) -> dict:
        d = json.loads(sk.unseal(l["sealed"], l["dek"], "ref_links", "sealed", l["from_kind"], l["tag"], 0, "", self._link_extra(l)))
        fk, _, fi = d["from"].partition("/")
        tk, _, ti = d["to"].partition("/")
        if (sk.tag("entry", fk, fi), sk.tag("entry", tk, ti), sk.tag("link", d["from"], d["rel"], d["to"])) != \
                (l["from_tag"], l["to_tag"], l["tag"]):
            raise ref_crypt().CryptoError("a sealed link doesn't match its tags")
        return {"from": d["from"], "rel": d["rel"], "to": d["to"], "source": d.get("source") or {}}

    # -- the store interface --

    def get(self, kind: str, id_: str) -> dict | None:
        sk = self._sk()
        tag = sk.tag("entry", kind, id_)
        with self.db.tx() as t:
            r = t.entry(kind, tag)
            if not r:
                return None
            links = t.links_of(kind, tag)
        out = ref.public(self._full(sk, r))
        out["links"] = [self._link(sk, l) for l in links]
        return out

    def put(self, kind: str, id_: str, title: str, body: str = "", fields=None, source=None,
            version: int | None = None, state: str = "active", force: bool = False, max_body: int = MAX_BODY) -> dict:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        fields = fields or {}
        ref.check_entry(kind, title, body, fields, max_body)
        if state not in STATES:
            raise RefError(400, "state must be active or retired")
        sk = self._sk()
        tag = sk.tag("entry", kind, id_)
        now = ref._now()
        with self.db.tx(write=True) as t:
            cur = t.entry(kind, tag, lock=True)
            if cur and not force and version != cur["version"]:
                raise RefError(409, f"{kind}/{id_} is at version {cur['version']}: get it, merge, and send that version")
            if not cur and version not in (None, 0) and not force:
                raise RefError(409, f"{kind}/{id_} doesn't exist (yet): create it without a version")
            e = {"kind": kind, "id": id_, "title": title.strip(), "body": body, "fields": fields, "state": state,
                 "source": source or {}, "verified_at": now, "created_at": _ts(cur["created_at"]) if cur else now,
                 "updated_at": now, "version": cur["version"] + 1 if cur else 1}
            if cur:
                old = json.dumps(ref.public(self._full(sk, cur)), ensure_ascii=False, default=str).encode()
                hd, sealed = sk.seal(old, "ref_history", "sealed", kind, tag, cur["version"], "", (_us(now),))
                t.add_history({"kind": kind, "tag": tag, "version": cur["version"], "dek": hd, "sealed": sealed, "changed_at": now})
            dek, h, b = self._seal_entry(sk, kind, tag, e["version"], state, e)
            row = {"kind": kind, "tag": tag, "state": state, "version": e["version"], "verified_at": now,
                   "created_at": e["created_at"], "updated_at": now, "dek": dek, "head": h, "body": b}
            if cur:
                t.update_entry(row)
            else:
                try:
                    t.insert_entry(row)
                except _Conflict:
                    raise RefError(409, f"{kind}/{id_} was just created by someone else: get it and retry") from None
        return ref.public(copy.deepcopy(e))

    def verify(self, kind: str, id_: str) -> dict:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        sk = self._sk()
        tag = sk.tag("entry", kind, id_)
        with self.db.tx(write=True) as t:
            t.set_verified(kind, tag, ref._now())
            r = t.entry(kind, tag)
        if not r:
            raise RefError(404, f"no {kind}/{id_}")
        return ref.public(self._full(sk, r))

    def link(self, frm: str, rel: str, to: str, source=None, to_space: str | None = None) -> dict:
        """Kept here, the store of `from`. to_space names the space `to` lives in when it isn't this one (SpaceView)."""
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        sk = self._sk()
        fk, _, fi = frm.partition("/")
        tk, _, ti = to.partition("/")
        ftag, ttag, ltag = sk.tag("entry", fk, fi), sk.tag("entry", tk, ti), sk.tag("link", frm, rel, to)
        to_space = to_space or self.space
        with self.db.tx(write=True) as t:
            ends = [(fk, ftag)] if self.cross else [(fk, ftag), (tk, ttag)]
            if any(t.entry(k, g) is None for k, g in ends):
                raise RefError(404, f"both ends must exist: {frm}, {to}")
            # Linked again: the new row keeps the created_at the link was first made with, and takes the far end's
            # space as it is now (it may have changed); upsert_link writes the whole row, all of it bound by the seal.
            cur = next((x for x in t.links_of(fk, ftag) if x["tag"] == ltag), None)
            l = {"tag": ltag, "from_kind": fk, "from_tag": ftag, "to_space": to_space, "to_kind": tk, "to_tag": ttag,
                 "created_at": _ts(cur["created_at"]) if cur else ref._now()}
            l["dek"], l["sealed"] = sk.seal(json.dumps({"from": frm, "rel": rel, "to": to, "source": source or {}},
                                                       ensure_ascii=False).encode(),
                                            "ref_links", "sealed", fk, ltag, 0, "", self._link_extra(l))
            t.upsert_link(l)
        return {"from": frm, "rel": rel, "to": to, "source": source or {}}

    def unlink(self, frm: str, rel: str, to: str) -> bool:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        sk = self._sk()
        with self.db.tx(write=True) as t:
            return t.delete_link(sk.tag("link", frm, rel, to))

    def versions(self, kind: str, id_: str) -> list:
        sk = self._sk()
        tag = sk.tag("entry", kind, id_)
        with self.db.tx() as t:
            rows = t.history_of(kind, tag)
        out = []
        for h in rows:
            d = json.loads(sk.unseal(h["sealed"], h["dek"], "ref_history", "sealed", kind, tag, h["version"], "",
                                     (_us(h["changed_at"]),)))
            if (d.get("kind"), d.get("id"), d.get("version")) != (kind, id_, h["version"]):
                raise ref_crypt().CryptoError("a sealed history row doesn't match its place")
            out.append(d)
        return out

    # -- the whole store at once: sealing a plain store, checking it, re-encrypting (ref_seal.py) --

    def restore(self, entries: list, history: list, links: list) -> None:
        """Write a plain store's rows into this empty one, sealed under the current data key, every clear value kept as it
        was: versions, states, the three timestamps, history rows whole with their changed_at, links with their
        created_at and the space their far end lives in. No check_entry and no 409 rules: this copies what a store
        already accepted. entries: ref.py rows (datetimes aware); history: {kind, id, version, row, changed_at};
        links: {from, rel, to, source, created_at, to_space}."""
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        sk = self._sk()
        with self.db.tx(write=True) as t:
            if t.dek_use():
                raise RefError(409, "this sealed store isn't empty: a copy goes only into a new one")
            for e in entries:
                tag = sk.tag("entry", e["kind"], e["id"])
                dek, h, b = self._seal_entry(sk, e["kind"], tag, e["version"], e["state"], e)
                t.insert_entry({"kind": e["kind"], "tag": tag, "state": e["state"], "version": e["version"],
                                "verified_at": e["verified_at"], "created_at": e["created_at"], "updated_at": e["updated_at"],
                                "dek": dek, "head": h, "body": b})
            for h in history:
                tag = sk.tag("entry", h["kind"], h["id"])
                dek, sealed = sk.seal(json.dumps(h["row"], ensure_ascii=False).encode(), "ref_history", "sealed", h["kind"], tag,
                                      h["version"], "", (_us(h["changed_at"]),))
                t.add_history({"kind": h["kind"], "tag": tag, "version": h["version"], "dek": dek, "sealed": sealed,
                               "changed_at": h["changed_at"]})
            for l in links:
                fk, _, fi = l["from"].partition("/")
                tk, _, ti = l["to"].partition("/")
                row = {"tag": sk.tag("link", l["from"], l["rel"], l["to"]), "from_kind": fk, "from_tag": sk.tag("entry", fk, fi),
                       "to_space": l["to_space"], "to_kind": tk, "to_tag": sk.tag("entry", tk, ti), "created_at": l["created_at"]}
                row["dek"], row["sealed"] = sk.seal(
                    json.dumps({"from": l["from"], "rel": l["rel"], "to": l["to"], "source": l["source"] or {}},
                               ensure_ascii=False).encode(), "ref_links", "sealed", fk, row["tag"], 0, "", self._link_extra(row))
                t.upsert_link(row)

    @staticmethod
    def where(table: str, r) -> str:
        """A row named by its clear columns only (kind, a tag's first characters, a version): safe to print."""
        if table == "ref_entries":
            return f"entry {r['kind']}/<tag {r['tag'][:12]}>"
        if table == "ref_history":
            return f"history of {r['kind']}/<tag {r['tag'][:12]}> version {r['version']}"
        return f"link from a {r['from_kind']} <tag {r['tag'][:12]}>"

    def dump(self, unreadable: list | None = None) -> dict:
        """Every row opened, nothing from the cache: {"entries": {(kind, id): entry with datetimes}, "history": {(kind, id,
        version): (row, changed_at)}, "links": {(from, rel, to): {source, created_at, to_space}}}. Each ciphertext is
        authenticated against its place, and each id against its tag, as a get, a versions and a link read do. A row that
        doesn't open raises CryptoError; with an unreadable list, it is named there (where()) and left out instead, so
        one bad row is reported with every other one rather than stopping the whole read."""
        crypto_error = ref_crypt().CryptoError
        sk = self._sk()
        with self.db.tx() as t:
            ents, hist, links = t.all_rows("ref_entries"), t.all_rows("ref_history"), t.all_rows("ref_links")
        out, ids = {"entries": {}, "history": {}, "links": {}}, {}

        def each(table, rows, open_one):
            for r in rows:
                try:
                    open_one(r)
                except crypto_error:
                    if unreadable is None:
                        raise
                    unreadable.append(self.where(table, r))

        def entry(r):
            head = self._head(sk, r)
            out["entries"][(r["kind"], head["id"])] = self._entry(r, head, self._body(sk, r))
            ids[(r["kind"], r["tag"])] = head["id"]

        def history(h):
            id_ = ids.get((h["kind"], h["tag"]))
            d = json.loads(sk.unseal(h["sealed"], h["dek"], "ref_history", "sealed", h["kind"], h["tag"], h["version"], "",
                                     (_us(h["changed_at"]),)))
            if id_ is None or (d.get("kind"), d.get("id"), d.get("version")) != (h["kind"], id_, h["version"]):
                raise crypto_error("a sealed history row doesn't match its place")
            out["history"][(h["kind"], id_, h["version"])] = (d, _ts(h["changed_at"]))

        def link(l):
            d = self._link(sk, l)
            out["links"][(d["from"], d["rel"], d["to"])] = {"source": d["source"], "created_at": _ts(l["created_at"]),
                                                            "to_space": l["to_space"]}
        each("ref_entries", ents, entry)
        each("ref_history", hist, history)
        each("ref_links", links, link)
        return out

    def dek_use(self) -> dict:
        """How many rows (entries, history rows and links together) name each data key: {dek number: rows}."""
        with self.db.tx() as t:
            return t.dek_use()

    def _reopen(self, sk, table, r) -> dict:
        """A row's plaintexts, opened under the data key it names, its place checked as a read checks it."""
        if table == "ref_entries":
            times = self._times(r)
            head = sk.unseal(r["head"], r["dek"], table, "head", r["kind"], r["tag"], r["version"], r["state"], times)
            if sk.tag("entry", r["kind"], json.loads(head)["id"]) != r["tag"]:
                raise ref_crypt().CryptoError("a sealed row's id doesn't match its tag")
            return {"head": head, "body": sk.unseal(r["body"], r["dek"], table, "body", r["kind"], r["tag"], r["version"],
                                                     r["state"], times)}
        if table == "ref_history":
            return {"sealed": sk.unseal(r["sealed"], r["dek"], table, "sealed", r["kind"], r["tag"], r["version"], "",
                                        (_us(r["changed_at"]),))}
        self._link(sk, r)  # its tags checked against what it says
        return {"sealed": sk.unseal(r["sealed"], r["dek"], table, "sealed", r["from_kind"], r["tag"], 0, "", self._link_extra(r))}

    def _reseal(self, sk, table, r, plain: dict) -> dict:
        new = {}
        for col, text in plain.items():
            if table == "ref_entries":
                n, new[col] = sk.seal(text, table, col, r["kind"], r["tag"], r["version"], r["state"], self._times(r))
            elif table == "ref_history":
                n, new[col] = sk.seal(text, table, col, r["kind"], r["tag"], r["version"], "", (_us(r["changed_at"]),))
            else:
                n, new[col] = sk.seal(text, table, col, r["from_kind"], r["tag"], 0, "", self._link_extra(r))
            new["dek"] = n
        # Opened again before it is written: a row is never replaced by one that doesn't open.
        if self._reopen(sk, table, {**r, **new}) != plain:
            raise ref_crypt().CryptoError("a re-sealed row doesn't open to what it held")
        return new

    def reencrypt(self, batch: int = 200, progress=None) -> dict:
        """Seal again, under the current data key, every row (entries, history rows, links) still sealed under an older
        one, a batch per transaction, so an interrupted run loses nothing and the next run goes on from there. A row is
        rewritten only if it still holds what was read (another writer's newer row is already under the current key and
        is left alone). A row that doesn't open under the key it names is never rewritten: it is skipped, named in
        "unreadable" (where()), and the rest go on, so one bad row doesn't stop every run; it keeps its old data key in use,
        so that key can't be retired until the row is written again or deleted. Returns {"rewritten": n, "left": rows
        still under an older key, "unreadable": [row names]}."""
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        crypto_error = ref_crypt().CryptoError
        sk = self._sk()
        done, unreadable = 0, []
        for table in RESEALED:
            skipped = set()
            key = lambda r: tuple(r[c] for c in RESEALED[table]["key"])  # noqa: E731
            while True:
                n = 0
                with self.db.tx(write=True) as t:
                    rows = [r for r in t.stale(table, sk.current, batch + len(skipped)) if key(r) not in skipped][:batch]
                    for r in rows:
                        try:
                            new = self._reseal(sk, table, r, self._reopen(sk, table, r))
                        except crypto_error:
                            skipped.add(key(r))
                            unreadable.append(self.where(table, r))
                            continue
                        n += t.reseal(table, r, new)
                done += n
                if progress:
                    progress(table, n)
                if not rows or (n == 0 and not any(key(r) in skipped for r in rows)):
                    break
        self.drop_cache()
        left = sum(v for k, v in self.dek_use().items() if k != sk.current)
        return {"rewritten": done, "left": left, "unreadable": unreadable}

    def rows_of(self, clear: list, sk, t) -> list:
        """Entries for clear rows: from the cache at their version, else fetched and opened (a decision's head only)."""
        out, missing = {}, []
        for r in clear:
            c = self._cached(self._ckey(r))
            if c:
                out[(r["kind"], r["tag"])] = (r, c)
            else:
                missing.append(r)
        if missing:
            want = {(r["kind"], r["tag"]) for r in missing if r["kind"] != "decision"}
            got = t.blobs([(r["kind"], r["tag"]) for r in missing], want)
            for r in missing:
                k = (r["kind"], r["tag"])
                full = got.get(k)
                # Gone, or changed state, between the two reads (another writer, at READ COMMITTED): left out of this
                # answer, as the first read's filter would now leave it out. Otherwise it is opened with the clear
                # columns read with its ciphertexts (a newer version, perhaps), never the first read's.
                if full is None or full["state"] != r["state"]:
                    continue
                head = self._head(sk, full)
                c = {"head": head, "body": self._body(sk, full) if r["kind"] != "decision" else None}
                r = {k2: v for k2, v in full.items() if k2 not in ("head", "body")}
                self._remember(self._ckey(r), c)
                out[k] = (r, c)
        res = []
        for r in clear:
            k = (r["kind"], r["tag"])
            if k in out:
                r, c = out[k]
                body = c["head"].get("excerpt", "") if r["kind"] == "decision" else c["body"]
                res.append(self._entry(r, c["head"], body))
        return res

    def rows(self, kind: str | None = None, include_retired: bool = False) -> list:
        """What a search ranks: the entries of that kind and state, a decision's body cut to SEARCH_DECISION_CHARS. SQL
        selects the clear columns; only rows not already decrypted at that version are fetched and opened."""
        sk = self._sk()
        with self.db.tx() as t:
            return self.rows_of(t.clear_rows(kind, include_retired), sk, t)

    def search(self, q: str = "", kind: str | None = None, limit: int = 20, include_retired: bool = False,
               decision_cap: int | None = SEARCH_DECISION_CAP) -> list:
        return ref._rank(self.rows(kind, include_retired), q, kind, limit, include_retired, decision_cap)

    def index(self, stamps: bool = False) -> dict:
        sk = self._sk()
        with self.db.tx() as t:
            counts = t.counts()
            recent = t.recent(40)
        out = []
        for r in recent:
            c = self._cached(self._ckey(r))
            head = c["head"] if c else self._head(sk, r)
            out.append({"ref": f"{r['kind']}/{head['id']}", "title": head["title"],
                        **({"updated_at": _ts(r["updated_at"]).isoformat()} if stamps else {})})
        return {"counts": counts, "entries": out}


def ref_crypt():
    import refcrypt
    return refcrypt


def open_sealed(loc: tuple, space: str, keys, read_only: bool = False, cross: bool = False, vault=None) -> SealedStore:
    """The sealed store of a space at loc (config._space_loc: ("memory", ...), ("sqlite", path), ("pg", dsn, schema))."""
    if loc[0] == "memory":
        rows = MemoryRows()
    elif loc[0] == "sqlite":
        rows = SqliteRows(loc[1], read_only)
    elif loc[0] == "pg":
        rows = PgRows(loc[1], loc[2] or "public", read_only)
    else:
        raise RuntimeError("no store for this space")
    return SealedStore(rows, space, keys, read_only, cross, vault)
