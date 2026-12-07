"""Reference store: the shared, typed facts agents look up before asking each other.

Three backends behind one interface: SqliteStore (one file, stdlib; the default), PgStore
(Postgres via psycopg, for a hub several machines lean on), and MemoryStore for tests. All three rank a
search the same way, in Python (_rank). serve.py imports this module only when the store is used.

Kinds agents may write: machine, project, term, fact. Kinds only the user makes: rule, decision
(see serve.py: decisions come from accepted cards, rules from an accepted proposal card or the
Reference page).
"""
from __future__ import annotations

import collections
import contextlib
import copy
import functools
import json
import math
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

KINDS = ("machine", "project", "term", "fact", "rule", "decision")
AGENT_KINDS = ("machine", "project", "term", "fact")
USER_KINDS = ("rule", "decision")
STATES = ("active", "retired")
# What the hub writes as the source of a seeded default rule; SKILL.md says such a rule binds like the user's.
DEFAULT_SOURCE = {"by": "hiroba", "default": True}
MAX_BODY = 8000
# A decision the hub records from a card the user approved keeps the whole card, so a reader can re-hash it
# against fields.sha; only past this is it cut, with fields.truncated set (hub/refs.py).
MAX_CARD_BODY = 65536
MAX_TITLE = 200
# Days without a write or a verify before an entry shows as unverified. A rule and a decision are the user's words
# and never go stale on a clock, so they have no entry here.
UNVERIFIED_DAYS = {"machine": 30, "fact": 90, "project": 90, "term": 180}

# Search ranking (_rank), the same on every store. Tuned on a live reference where decisions were half the entries
# and two thirds of the text, and so crowded out the facts and rules a search was after.
SEARCH_DECISION_CHARS = 2000  # how much of a decision's body a search reads; the SQL stores fetch no more
SEARCH_DECISION_LINES = ("Go line", "Publish:")  # the only lines of that body it matches: a decision's prose is the card's
SEARCH_TITLE_HIT = 3.0  # a query word in the id or the title
SEARCH_BODY_HIT = 1.0  # each token it matches in the rest of the entry...
SEARCH_BODY_HITS = 3  # ...counted at most this many times
SEARCH_EXACT_ID = 3.0  # the whole query, squashed, is the id ("m4pro" for machine/m4-pro)
SEARCH_LENGTH_PIVOT = 300  # tokens: a score is divided by sqrt(1 + tokens / pivot), so a long entry needs more hits
SEARCH_KIND_WEIGHT = {"rule": 1.5, "decision": 0.6}  # every other kind 1.0
SEARCH_DECISION_CAP = 3  # decisions in a search over every kind; kind="decision" or decision_cap=None shows them all
SEARCH_SUFFIXES = ("ing", "es", "ed", "s")  # stripped from a word and a token alike: "released" finds "release"
SEARCH_MIN_STEM = 4  # a suffix (or a final "e") comes off only if this much is left: "string" stays "string"
SEARCH_STEMMED_HIT = 0.25  # a match found only once both sides are stemmed counts this much of one as written:
# "branching" finds "branch", but an entry that says "branching" comes first
SEARCH_EVERY_WORD_IN_TITLE = 2.0  # a query of two or more words that all hit the id or the title
# Left out of the all-words test and the score, unless the query has nothing else: "which machine runs the hub".
SEARCH_STOP_WORDS = frozenset("a an and for how i in is of on or the to what which who".split())
# A word with one of these (Chinese, Japanese, Korean) matches a token that contains it anywhere: "手順" finds
# "リリース手順", since those scripts don't put spaces between words.
SEARCH_CJK = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff66-\uff9f]")

# Things that look like credentials. The store is readable by every key holder, so a match is
# refused outright instead of stored. Kept loose on purpose: a false positive costs a reworded fact.
SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "a private key"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}\b"), "a GitHub token"),
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b"), "an API key"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "a Slack token"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "an AWS key"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "a Google API key"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "a JWT"),
    # Bounded, and a scheme starts only after a non-scheme character: unbounded, a long run with no "://" in it (a base64
    # image in a card) took seconds per 10,000 characters, as each position read to the run's end.
    (re.compile(r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,31}://[^/\s:@]{1,256}:[^/\s@]{1,256}@", re.I), "a URL with a password"),
    (re.compile(r"(?i)\b(?:password|passwd|secret|api[_-]?key|token)\b\s*[:=]\s*[\"']?[^\s\"'<>]{8,}"), "a password or token"),
]


def secret_in(*texts) -> str | None:
    """What kind of secret one of the texts seems to hold, or None."""
    for t in texts:
        s = t if isinstance(t, str) else json.dumps(t, ensure_ascii=False)
        for rx, what in SECRET_PATTERNS:
            if rx.search(s):
                return what
    return None


READ_ONLY_MSG = "The reference is read-only on this hub."
# SQLSTATEs a read-only database role answers a write with: insufficient_privilege, read_only_sql_transaction.
READ_ONLY_SQLSTATES = ("42501", "25006")


class RefError(Exception):
    """A refused write. code is the HTTP status serve.py answers with."""

    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code


class SchemaRefused(RefError):
    """A schema a space's store may never use (one named like the database role): a configuration error, never "the
    database is down", so the hub refuses to start on it (hub/refs.py)."""


class LayoutRefused(RefError):
    """A store whose layout isn't what the config says: a sealed store (ref_sealed.py) configured as plain, a plain one
    configured as sealed, or a sealed one opened with another space's keys. A configuration error: the hub refuses to
    start on it, and never reads one layout as the other."""


SEALED_LAYOUT = 2  # ref_schema.version of a sealed store (ref_sealed.py); a plain store's is 1
SEALED_AS_PLAIN = ("this store is sealed (encrypted), but the config doesn't mark its space \"encrypted\": mark it, "
                   "and give the hub its key")


def _refuse_sealed(version) -> None:
    if version is not None and version >= SEALED_LAYOUT:
        raise LayoutRefused(500, SEALED_AS_PLAIN)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def check_entry(kind: str, title: str, body: str, fields, max_body: int = MAX_BODY) -> None:
    if kind not in KINDS:
        raise RefError(400, f"kind must be one of {', '.join(KINDS)}")
    if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE:
        raise RefError(400, f"title: 1-{MAX_TITLE} chars")
    if not isinstance(body, str) or len(body) > max_body:
        raise RefError(400, f"body: at most {max_body} chars")
    if not isinstance(fields, dict) or len(json.dumps(fields)) > 4000:
        raise RefError(400, "fields: a JSON object under 4000 bytes")
    what = secret_in(title, body, fields)
    if what:
        raise RefError(422, f"refused: this looks like it contains {what}. The reference store is readable by "
                            "every paired machine; describe where the secret lives instead of the secret itself.")


def public(e: dict) -> dict:
    """An entry as the API returns it: timestamps as ISO strings, and whether it is overdue a check."""
    out = dict(e)
    for k in ("verified_at", "created_at", "updated_at"):
        if isinstance(out.get(k), datetime):
            out[k] = out[k].isoformat(timespec="seconds")
    # Postgres stamps its own clock, which can run ahead of this one: an age is never negative.
    stamps = [t for t in (e.get("verified_at"), e.get("updated_at")) if isinstance(t, datetime)]
    if stamps:
        days = max(0, (_now() - max(stamps)).days)
        out["checked_days"] = days
        out["unverified"] = days >= UNVERIFIED_DAYS.get(e.get("kind"), float("inf"))
    return out


class MemoryStore:
    """In-process store with the same behaviour as PgStore."""

    def __init__(self, read_only: bool = False, cross: bool = False):
        self.read_only = read_only
        self.cross = cross  # a link's far end may live in another space's store (see SpaceView.link)
        self.lock = threading.Lock()
        self.entries: dict = {}
        self.links: dict = {}
        self.history: dict = {}

    def identity(self) -> tuple:
        return ("memory", id(self))

    def get(self, kind: str, id_: str) -> dict | None:
        with self.lock:
            e = self.entries.get((kind, id_))
            if not e:
                return None
            out = public(copy.deepcopy(e))
            out["links"] = [dict(l) for l in self.links.values() if (l["from"] == f"{kind}/{id_}" or l["to"] == f"{kind}/{id_}")]
            return out

    def put(self, kind: str, id_: str, title: str, body: str = "", fields=None, source=None,
            version: int | None = None, state: str = "active", force: bool = False, max_body: int = MAX_BODY) -> dict:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        fields = fields or {}
        check_entry(kind, title, body, fields, max_body)
        if state not in STATES:
            raise RefError(400, "state must be active or retired")
        with self.lock:
            cur = self.entries.get((kind, id_))
            if cur and not force and version != cur["version"]:
                raise RefError(409, f"{kind}/{id_} is at version {cur['version']}: get it, merge, and send that version")
            if not cur and version not in (None, 0) and not force:
                raise RefError(409, f"{kind}/{id_} doesn't exist (yet): create it without a version")
            now = _now()
            if cur:
                self.history.setdefault((kind, id_), []).append(copy.deepcopy(cur))
            e = {"kind": kind, "id": id_, "title": title.strip(), "body": body, "fields": fields, "state": state,
                 "source": source or {}, "verified_at": now, "created_at": cur["created_at"] if cur else now,
                 "updated_at": now, "version": cur["version"] + 1 if cur else 1}
            self.entries[(kind, id_)] = e
            return public(copy.deepcopy(e))

    def verify(self, kind: str, id_: str) -> dict:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        with self.lock:
            e = self.entries.get((kind, id_))
            if not e:
                raise RefError(404, f"no {kind}/{id_}")
            e["verified_at"] = _now()
            return public(copy.deepcopy(e))

    def link(self, frm: str, rel: str, to: str, source=None) -> dict:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        with self.lock:
            for ref in (frm,) if self.cross else (frm, to):
                if tuple(ref.split("/", 1)) not in self.entries:
                    raise RefError(404, f"no {ref}")
            l = {"from": frm, "rel": rel, "to": to, "source": source or {}}
            self.links[(frm, rel, to)] = l
            return dict(l)

    def unlink(self, frm: str, rel: str, to: str) -> bool:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        with self.lock:
            return self.links.pop((frm, rel, to), None) is not None

    def versions(self, kind: str, id_: str) -> list:
        with self.lock:
            return [public(copy.deepcopy(h)) for h in reversed(self.history.get((kind, id_), []))]

    def rows(self, kind: str | None = None, include_retired: bool = False) -> list:
        """What a search ranks: every entry (_rank picks by kind and state)."""
        with self.lock:
            return [copy.deepcopy(e) for e in self.entries.values()]

    def search(self, q: str = "", kind: str | None = None, limit: int = 20, include_retired: bool = False,
               decision_cap: int | None = SEARCH_DECISION_CAP) -> list:
        return _rank(self.rows(kind, include_retired), q, kind, limit, include_retired, decision_cap)

    def index(self, stamps: bool = False) -> dict:
        with self.lock:
            counts, recent = {}, []
            for e in sorted(self.entries.values(), key=lambda e: e["updated_at"], reverse=True):
                if e["state"] != "active":
                    continue
                counts[e["kind"]] = counts.get(e["kind"], 0) + 1
                recent.append({"ref": f"{e['kind']}/{e['id']}", "title": e["title"], **({"updated_at": e["updated_at"]} if stamps else {})})
            return {"counts": counts, "entries": recent[:40]}


@functools.lru_cache(maxsize=65536)
def _stem(w: str) -> str:
    """A token without its plural or tense ending: "released", "releases" and "release" all give "releas"."""
    for suf in SEARCH_SUFFIXES:
        if w.endswith(suf) and len(w) - len(suf) >= SEARCH_MIN_STEM:
            w = w[:-len(suf)]
            break
    return w[:-1] if w.endswith("e") and len(w) > SEARCH_MIN_STEM else w


def _tokens(text: str) -> list:
    return re.findall(r"\w+", text.lower())


def _strings(v):
    """The strings in a fields value, keys included; numbers and the like are left out, so that Postgres
    rewriting a jsonb number (1.50 -> 1.5) can't change what a search finds."""
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for k, x in v.items():
            yield str(k)
            yield from _strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from _strings(x)


def _searchable(e: dict) -> tuple:
    """(the id's and title's tokens, the rest's). A decision's rest is its picks, its destination, and the Go line
    and Publish: lines in the first SEARCH_DECISION_CHARS of its body: the card's prose would match nearly any query."""
    head = _tokens(e["id"] + " " + e["title"])
    f = e.get("fields") or {}
    if e["kind"] == "decision":
        lines = [l for l in (e.get("body") or "").splitlines() if l.startswith(SEARCH_DECISION_LINES)]  # _rank cut it
        rest = " ".join([*_strings(f.get("picks")), *_strings(f.get("destination")), *lines])
    else:
        rest = " ".join([e.get("body") or "", *_strings(f)])
    return head, _tokens(rest)


def _query(q: str) -> tuple:
    """(the words that count, the kind a "kind/" prefix names, the query squashed for an id match).
    "machine/jerry" is the words "machine" and "jerry", squashed to "jerry"; stop words drop out unless nothing
    else is left."""
    q = q.strip()
    m = re.fullmatch(r"(%s)s?/(\S+)" % "|".join(KINDS), q, re.I)
    named = m.group(1).lower() if m else None
    if m:
        q = m.group(2)
    own = list(dict.fromkeys(_tokens(q)))  # a repeated word counts once, in the squashed id too
    words = list(dict.fromkeys(([named] if named else []) + own))
    words = [w for w in words if w not in SEARCH_STOP_WORDS] or words
    return words, named, re.sub(r"[^a-z0-9]", "", "".join(own))


def _rank(rows: list, q: str, kind: str | None, limit: int, include_retired: bool,
          decision_cap: int | None = SEARCH_DECISION_CAP) -> list:
    """The one search ranking, done in Python so every store gives the same list. A query word matches a token it
    is a prefix of, before or after _stem ("build" finds "build-box", "released" finds "release"); a word naming a
    kind ("machine", "rules") matches every entry of that kind; and the query squashed to letters and digits
    matches an id from the start of one of its parts ("m4pro" finds machine/m4-pro). Entries that match every word
    come first; then by score, newest, ref. A search over every kind keeps decision_cap decisions, and the last one
    shown says how many it left out (more_decisions). Fine for a few thousand entries, which is what one person's
    agents keep: rows hold at most SEARCH_DECISION_CHARS of a decision's body."""
    words, named, squashed = _query(q)
    hits, parsed, vocab = [], [], set()
    for e in rows:
        if kind and e["kind"] != kind:
            continue
        if e["state"] != "active" and not include_retired:
            continue
        if e["kind"] == "decision":
            e["body"] = (e.get("body") or "")[:SEARCH_DECISION_CHARS]  # what the SQL stores fetch: the same snippet
        if not words:
            hits.append((False, 0.0, e))
            continue
        head, rest = _searchable(e)
        head_set, counts = set(head), collections.Counter(rest)
        vocab.update(head_set, counts)
        parsed.append((e, head_set, counts, len(head) + len(rest)))
    # Which tokens each word matches, as written and in all, worked out once over every distinct token rather than
    # once per entry.
    matching = []
    for w in words:
        if SEARCH_CJK.search(w):
            matching.append((w, {t for t in vocab if w in t}, set()))
        else:
            sw = _stem(w)
            written = {t for t in vocab if t.startswith(w)}
            matching.append((w, written, {t for t in vocab if t not in written and _stem(t).startswith(sw)}))
    for e, head_set, counts, length in parsed:
        id_parts = re.findall(r"[a-z0-9]+", e["id"].lower())
        by_id = len(squashed) >= 3 and any("".join(id_parts[k:]).startswith(squashed) for k in range(len(id_parts)))
        score, matched, in_title, found = 0.0, 0, 0, False
        for w, written, stemmed in matching:
            # A word naming the entry's kind ("machine jerry", "rules commit") counts for it like a title word, but
            # an entry must be found by its own text too: a kind name alone lists nothing (that is --kind).
            # The squashed id stands for the words it was made of, not for the kind a "kind/" prefix named.
            own = 1.0 if (by_id and w != named) or not head_set.isdisjoint(written) \
                else SEARCH_STEMMED_HIT if not head_set.isdisjoint(stemmed) else 0.0
            head = 1.0 if w in (e["kind"], e["kind"] + "s") else own
            n = sum(counts[t] for t in written.intersection(counts)) + SEARCH_STEMMED_HIT * sum(counts[t] for t in stemmed.intersection(counts))
            found = found or bool(own or n)
            if head or n:
                matched += 1
                in_title += head > 0
                score += SEARCH_TITLE_HIT * head + SEARCH_BODY_HIT * min(n, SEARCH_BODY_HITS)
        if not found:
            continue
        if len(words) > 1 and in_title == len(words):
            score += SEARCH_EVERY_WORD_IN_TITLE
        if squashed and squashed == "".join(id_parts):
            score += SEARCH_EXACT_ID
        score = score / math.sqrt(1 + length / SEARCH_LENGTH_PIVOT) * SEARCH_KIND_WEIGHT.get(e["kind"], 1.0)
        hits.append((matched < len(words), score, e))
    stamp = lambda e: e["updated_at"].timestamp() if e.get("updated_at") else 0.0
    hits.sort(key=lambda h: (h[0], -h[1], -stamp(h[2]), f"{h[2]['kind']}/{h[2]['id']}"))
    out, decisions = [], 0
    for _, _, e in hits:
        if e["kind"] == "decision" and words and kind is None and decision_cap is not None:
            decisions += 1
            if decisions > decision_cap:
                continue
        out.append(e)
    shown = [_hit(public(e), q) for e in out[:limit]]
    # The decision the cap stopped at says how many it left out: an optional field, so the reply stays the list
    # older clients read. Past the limit it says nothing, as the ones left out would have been past it too.
    shown_decisions = [h for h in shown if h["kind"] == "decision"]
    if shown_decisions and decision_cap is not None and decisions > decision_cap and len(shown_decisions) == decision_cap:
        shown_decisions[-1]["more_decisions"] = decisions - decision_cap
    return shown


def _hit(e: dict, q: str) -> dict:
    body = e.get("body") or ""
    snip = body.replace("\n", " ")
    words = [w for w in re.findall(r"\w+", q.lower()) if len(w) > 2]
    at = min([snip.lower().find(w) for w in words if snip.lower().find(w) >= 0] or [0])
    start = max(0, at - 40)
    snip = ("…" if start else "") + snip[start:start + 160] + ("…" if len(snip) > start + 160 else "")
    return {"ref": f"{e['kind']}/{e['id']}", "kind": e["kind"], "id": e["id"], "title": e["title"], "snippet": snip,
            "state": e["state"], "version": e["version"], "unverified": e.get("unverified", False),
            "checked_days": e.get("checked_days"), "source": e.get("source", {}),
            # Only a search through several spaces (hub/refs.py's SpaceView) tags its rows; a store's own search never does.
            **({"space": e["_space"]} if "_space" in e else {}), **({"also_in": e["_also"]} if e.get("_also") else {})}


SCHEMA = [
    "CREATE TABLE IF NOT EXISTS ref_schema (version int NOT NULL)",
    """CREATE TABLE IF NOT EXISTS ref_entries (
        kind text NOT NULL, id text NOT NULL, title text NOT NULL, body text NOT NULL DEFAULT '',
        fields jsonb NOT NULL DEFAULT '{}', state text NOT NULL DEFAULT 'active', source jsonb NOT NULL DEFAULT '{}',
        verified_at timestamptz, created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
        version int NOT NULL DEFAULT 1,
        search tsvector GENERATED ALWAYS AS (
            setweight(to_tsvector('simple', kind || ' ' || replace(id, '-', ' ') || ' ' || title), 'A')
            || setweight(to_tsvector('english', title || ' ' || body), 'B')
            || setweight(to_tsvector('simple', fields::text), 'C')) STORED,
        PRIMARY KEY (kind, id))""",
    "CREATE INDEX IF NOT EXISTS ref_entries_search ON ref_entries USING gin (search)",
    """CREATE TABLE IF NOT EXISTS ref_links (
        from_kind text NOT NULL, from_id text NOT NULL, rel text NOT NULL, to_kind text NOT NULL, to_id text NOT NULL,
        source jsonb NOT NULL DEFAULT '{}', created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (from_kind, from_id, rel, to_kind, to_id),
        FOREIGN KEY (from_kind, from_id) REFERENCES ref_entries ON DELETE CASCADE,
        FOREIGN KEY (to_kind, to_id) REFERENCES ref_entries ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS ref_history (
        kind text NOT NULL, id text NOT NULL, version int NOT NULL, row jsonb NOT NULL,
        changed_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (kind, id, version))""",
]
# Optional: a trigram index on ids and titles. pg_trgm is a trusted extension, so the database owner may create it.
# Search no longer reads it, nor the search column (since 0.24.0 every store ranks in _rank); both stay so an older
# hub on the same database keeps working, and so nothing needs migrating.
# The store of a space other than the base: a link's `to` may be an entry of a space it reads, kept in that space's own
# store, so only `from` is a foreign key. SpaceView.link checks that `to` is in the caller's view first.
CROSS_SCHEMA = [x.replace("""        FOREIGN KEY (from_kind, from_id) REFERENCES ref_entries ON DELETE CASCADE,
        FOREIGN KEY (to_kind, to_id) REFERENCES ref_entries ON DELETE CASCADE)""",
                          """        FOREIGN KEY (from_kind, from_id) REFERENCES ref_entries ON DELETE CASCADE)""") for x in SCHEMA]
TRGM = [
    "CREATE EXTENSION IF NOT EXISTS pg_trgm",
    "CREATE INDEX IF NOT EXISTS ref_entries_trgm ON ref_entries USING gin ((kind || '/' || id || ' ' || title) gin_trgm_ops)",
]
COLS = "kind, id, title, body, fields, state, source, verified_at, created_at, updated_at, version"


class PgStore:
    def __init__(self, dsn: str, read_only: bool = False, schema: str | None = None, cross: bool = False):
        import psycopg  # only here: the hub runs without it when no database is configured
        from psycopg.rows import dict_row
        from psycopg.types.json import Jsonb
        self.psycopg, self.dict_row, self.Jsonb = psycopg, dict_row, Jsonb
        self.dsn = dsn
        self.read_only = read_only
        self.trgm = False
        self.cross = cross
        # A space's own schema (hiroba_<space>): every connection searches it alone, so a table missing there is an
        # error, never the base space's table of the same name in public.
        self.schema = schema
        if schema is not None and not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise RefError(500, "schema: lowercase letters, digits and _")
        if schema is not None and schema != "public":
            with self.psycopg.connect(dsn, connect_timeout=5) as c:
                # A schema named like the role is the one Postgres searches first by default ("$user"): another store
                # without a pinned search_path would read this space's tables. Never a space's.
                if c.execute("SELECT current_user").fetchone()[0] == schema:
                    raise SchemaRefused(500, f"schema {schema} is the name of the database role: pick another")
                if not read_only:
                    c.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        if schema is not None or cross:
            # Search doesn't use pg_trgm (see TRGM); a space's schema is made without it, so the extension never lands in
            # the space's schema.
            with self._conn() as c:
                _refuse_sealed(self._layout(c))
                if not read_only:
                    for stmt in CROSS_SCHEMA if cross else SCHEMA:
                        c.execute(stmt)
                    if not c.execute("SELECT 1 FROM ref_schema").fetchone():
                        c.execute("INSERT INTO ref_schema VALUES (1)")
                else:
                    c.execute("SELECT 1 FROM ref_entries LIMIT 1").fetchall()
            return
        if read_only:
            # A SELECT-only role can't create tables or extensions: the schema is the owner's. Whether
            # fuzzy search is available is read from the catalog instead of by trying to create it.
            with self._conn() as c:
                self.trgm = c.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'").fetchone() is not None
                _refuse_sealed(self._layout(c))
            return
        with self._conn() as c:
            _refuse_sealed(self._layout(c))
            for stmt in SCHEMA:
                c.execute(stmt)
            if not c.execute("SELECT 1 FROM ref_schema").fetchone():
                c.execute("INSERT INTO ref_schema VALUES (1)")
        try:
            with self._conn() as c:
                for stmt in TRGM:
                    c.execute(stmt)
            self.trgm = True
        except psycopg.Error:
            pass

    @staticmethod
    def _layout(c):
        """ref_schema's version where this connection looks, or None before there is one."""
        r = c.execute("SELECT to_regclass('ref_schema') IS NOT NULL AS x").fetchone()
        if not r or not r["x"]:
            return None
        r = c.execute("SELECT max(version) AS v FROM ref_schema").fetchone()
        return r["v"] if r else None

    def identity(self) -> tuple:
        """What this store is, whatever url reached it: the server (its start time), the database, and the table's oid.
        Two spaces whose stores have the same identity share one table (hub/refs.py refuses that)."""
        with self._conn() as c:
            r = c.execute("SELECT current_database() AS db, to_regclass('ref_entries')::oid AS t, "
                          "pg_postmaster_start_time() AS up").fetchone()
        return ("pg", str(r["up"]), r["db"], r["t"])

    def _conn(self):
        # A connection per call: the hub's traffic is a few requests a minute, and this survives a
        # Postgres restart with no reconnect logic. `with` commits on success, rolls back on error.
        if self.schema is not None:
            return self.psycopg.connect(self.dsn, row_factory=self.dict_row, connect_timeout=5, options=f"-c search_path={self.schema}")
        return self.psycopg.connect(self.dsn, row_factory=self.dict_row, connect_timeout=5)

    def get(self, kind: str, id_: str) -> dict | None:
        with self._conn() as c:
            e = c.execute(f"SELECT {COLS} FROM ref_entries WHERE kind=%s AND id=%s", (kind, id_)).fetchone()
            if not e:
                return None
            links = c.execute(
                "SELECT from_kind||'/'||from_id AS from, rel, to_kind||'/'||to_id AS to, source FROM ref_links "
                "WHERE (from_kind=%s AND from_id=%s) OR (to_kind=%s AND to_id=%s) ORDER BY created_at",
                (kind, id_, kind, id_)).fetchall()
        out = public(e)
        out["links"] = [dict(l) for l in links]
        return out

    def put(self, kind: str, id_: str, title: str, body: str = "", fields=None, source=None,
            version: int | None = None, state: str = "active", force: bool = False, max_body: int = MAX_BODY) -> dict:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        fields = fields or {}
        check_entry(kind, title, body, fields, max_body)
        if state not in STATES:
            raise RefError(400, "state must be active or retired")
        with self._conn() as c:
            cur = c.execute(f"SELECT {COLS} FROM ref_entries WHERE kind=%s AND id=%s FOR UPDATE", (kind, id_)).fetchone()
            if cur and not force and version != cur["version"]:
                raise RefError(409, f"{kind}/{id_} is at version {cur['version']}: get it, merge, and send that version")
            if not cur and version not in (None, 0) and not force:
                raise RefError(409, f"{kind}/{id_} doesn't exist (yet): create it without a version")
            args = (title.strip(), body, self.Jsonb(fields), state, self.Jsonb(source or {}))
            if cur:
                c.execute("INSERT INTO ref_history (kind, id, version, row) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                          (kind, id_, cur["version"], self.Jsonb(json.loads(json.dumps(public(cur))))))
                e = c.execute(f"UPDATE ref_entries SET title=%s, body=%s, fields=%s, state=%s, source=%s, verified_at=now(), "
                              f"updated_at=now(), version=version+1 WHERE kind=%s AND id=%s RETURNING {COLS}",
                              (*args, kind, id_)).fetchone()
            else:
                try:
                    e = c.execute(f"INSERT INTO ref_entries (kind, id, title, body, fields, state, source, verified_at) "
                                  f"VALUES (%s, %s, %s, %s, %s, %s, %s, now()) RETURNING {COLS}", (kind, id_, *args)).fetchone()
                except self.psycopg.errors.UniqueViolation:
                    raise RefError(409, f"{kind}/{id_} was just created by someone else: get it and retry")
        return public(e)

    def verify(self, kind: str, id_: str) -> dict:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        with self._conn() as c:
            e = c.execute(f"UPDATE ref_entries SET verified_at=now() WHERE kind=%s AND id=%s RETURNING {COLS}", (kind, id_)).fetchone()
        if not e:
            raise RefError(404, f"no {kind}/{id_}")
        return public(e)

    def link(self, frm: str, rel: str, to: str, source=None) -> dict:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        fk, fi = frm.split("/", 1)
        tk, ti = to.split("/", 1)
        try:
            with self._conn() as c:
                c.execute("INSERT INTO ref_links (from_kind, from_id, rel, to_kind, to_id, source) VALUES (%s,%s,%s,%s,%s,%s) "
                          "ON CONFLICT (from_kind, from_id, rel, to_kind, to_id) DO UPDATE SET source=EXCLUDED.source",
                          (fk, fi, rel, tk, ti, self.Jsonb(source or {})))
        except self.psycopg.errors.ForeignKeyViolation:
            raise RefError(404, f"both ends must exist: {frm}, {to}")
        return {"from": frm, "rel": rel, "to": to, "source": source or {}}

    def unlink(self, frm: str, rel: str, to: str) -> bool:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        fk, fi = frm.split("/", 1)
        tk, ti = to.split("/", 1)
        with self._conn() as c:
            n = c.execute("DELETE FROM ref_links WHERE from_kind=%s AND from_id=%s AND rel=%s AND to_kind=%s AND to_id=%s",
                          (fk, fi, rel, tk, ti)).rowcount
        return n > 0

    def versions(self, kind: str, id_: str) -> list:
        with self._conn() as c:
            rows = c.execute("SELECT row FROM ref_history WHERE kind=%s AND id=%s ORDER BY version DESC", (kind, id_)).fetchall()
        return [r["row"] for r in rows]

    def search(self, q: str = "", kind: str | None = None, limit: int = 20, include_retired: bool = False,
               decision_cap: int | None = SEARCH_DECISION_CAP) -> list:
        # Ranked in Python like the other stores (_rank), so a query gives the same list everywhere; see TRGM.
        return _rank(self.rows(kind, include_retired), q, kind, limit, include_retired, decision_cap)

    def rows(self, kind: str | None = None, include_retired: bool = False) -> list:
        """What a search ranks: the entries of that kind and state, a decision's body cut to SEARCH_DECISION_CHARS."""
        where, args = [], []
        if kind:
            where.append("kind = %s")
            args.append(kind)
        if not include_retired:
            where.append("state = 'active'")
        cols = COLS.replace("body,", f"CASE WHEN kind = 'decision' THEN left(body, {int(SEARCH_DECISION_CHARS)}) ELSE body END AS body,")
        sql = f"SELECT {cols} FROM ref_entries" + (" WHERE " + " AND ".join(where) if where else "")
        with self._conn() as c:
            return c.execute(sql, args).fetchall()

    def index(self, stamps: bool = False) -> dict:
        with self._conn() as c:
            counts = {r["kind"]: r["n"] for r in c.execute(
                "SELECT kind, count(*) AS n FROM ref_entries WHERE state='active' GROUP BY kind").fetchall()}
            recent = c.execute(f"SELECT kind||'/'||id AS ref, title{', updated_at' if stamps else ''} FROM ref_entries WHERE state='active' "
                               "ORDER BY updated_at DESC LIMIT 40").fetchall()
        return {"counts": counts, "entries": [dict(r) for r in recent]}


SQLITE_SCHEMA = [
    "CREATE TABLE IF NOT EXISTS ref_schema (version integer NOT NULL)",
    """CREATE TABLE IF NOT EXISTS ref_entries (
        kind text NOT NULL, id text NOT NULL, title text NOT NULL, body text NOT NULL DEFAULT '',
        fields text NOT NULL DEFAULT '{}', state text NOT NULL DEFAULT 'active', source text NOT NULL DEFAULT '{}',
        verified_at text, created_at text NOT NULL, updated_at text NOT NULL, version integer NOT NULL DEFAULT 1,
        PRIMARY KEY (kind, id))""",
    """CREATE TABLE IF NOT EXISTS ref_links (
        from_kind text NOT NULL, from_id text NOT NULL, rel text NOT NULL, to_kind text NOT NULL, to_id text NOT NULL,
        source text NOT NULL DEFAULT '{}', created_at text NOT NULL,
        PRIMARY KEY (from_kind, from_id, rel, to_kind, to_id),
        FOREIGN KEY (from_kind, from_id) REFERENCES ref_entries ON DELETE CASCADE,
        FOREIGN KEY (to_kind, to_id) REFERENCES ref_entries ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS ref_history (
        kind text NOT NULL, id text NOT NULL, version integer NOT NULL, row text NOT NULL,
        changed_at text NOT NULL, PRIMARY KEY (kind, id, version))""",
]


SQLITE_CROSS_SCHEMA = [x.replace("""        FOREIGN KEY (from_kind, from_id) REFERENCES ref_entries ON DELETE CASCADE,
        FOREIGN KEY (to_kind, to_id) REFERENCES ref_entries ON DELETE CASCADE)""",
                                   """        FOREIGN KEY (from_kind, from_id) REFERENCES ref_entries ON DELETE CASCADE)""") for x in SQLITE_SCHEMA]


class SqliteStore:
    """One file, stdlib only: the default, so a hub has a reference store with nothing to install.
    Same behaviour as PgStore, search ranking included (_rank)."""

    def __init__(self, path, read_only: bool = False, cross: bool = False):
        import sqlite3
        self.sqlite3 = sqlite3
        self.path = str(path)
        self.read_only = read_only
        self.cross = cross
        if read_only:  # never creates the file, its folder or its schema; a missing file raises, so the store is "unavailable"
            with self._conn() as c:
                _refuse_sealed(self._layout(c))
                c.execute("SELECT 1 FROM ref_entries LIMIT 1").fetchall()
            return
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # Created private before SQLite opens it; its -wal and -shm files take the same mode.
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            c.execute("PRAGMA journal_mode=WAL")  # readers don't wait on a writer; outside a transaction
        finally:
            c.close()
        with self._conn() as c:
            _refuse_sealed(self._layout(c))
            for stmt in SQLITE_CROSS_SCHEMA if cross else SQLITE_SCHEMA:
                c.execute(stmt)
            if not c.execute("SELECT 1 FROM ref_schema").fetchone():
                c.execute("INSERT INTO ref_schema VALUES (1)")

    @contextlib.contextmanager
    def _conn(self):
        # A connection per call, as PgStore does; BEGIN IMMEDIATE so a put's read-check-write is one
        # writer at a time across the hub's threads (and any other process on the file).
        if self.read_only:
            c = self.sqlite3.connect(Path(self.path).resolve().as_uri() + "?mode=ro", uri=True, timeout=10, isolation_level=None)
        else:
            c = self.sqlite3.connect(self.path, timeout=10, isolation_level=None)
        c.row_factory = self.sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        try:
            c.execute("BEGIN" if self.read_only else "BEGIN IMMEDIATE")
            yield c
            c.execute("COMMIT")
        except BaseException:
            if c.in_transaction:  # a failed BEGIN leaves none: rolling back would hide the real error
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()

    @staticmethod
    def _layout(c):
        """ref_schema's version in this file, or None before there is one."""
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ref_schema'").fetchone() is None:
            return None
        r = c.execute("SELECT max(version) AS v FROM ref_schema").fetchone()
        return r["v"] if r else None

    def identity(self) -> tuple:
        """The file itself (device and inode), however its path was spelled: ../, a symlink, /var or /private/var."""
        st = os.stat(self.path)
        return ("sqlite", st.st_dev, st.st_ino)

    @staticmethod
    def _entry(r) -> dict:
        e = dict(r)
        e["fields"], e["source"] = json.loads(e["fields"]), json.loads(e["source"])
        for k in ("verified_at", "created_at", "updated_at"):
            e[k] = datetime.fromisoformat(e[k]) if e.get(k) else None
        return e

    def get(self, kind: str, id_: str) -> dict | None:
        with self._conn() as c:
            r = c.execute(f"SELECT {COLS} FROM ref_entries WHERE kind=? AND id=?", (kind, id_)).fetchone()
            if not r:
                return None
            links = c.execute(
                "SELECT from_kind||'/'||from_id AS \"from\", rel, to_kind||'/'||to_id AS \"to\", source FROM ref_links "
                "WHERE (from_kind=? AND from_id=?) OR (to_kind=? AND to_id=?) ORDER BY created_at",
                (kind, id_, kind, id_)).fetchall()
        out = public(self._entry(r))
        out["links"] = [{**dict(l), "source": json.loads(l["source"])} for l in links]
        return out

    def put(self, kind: str, id_: str, title: str, body: str = "", fields=None, source=None,
            version: int | None = None, state: str = "active", force: bool = False, max_body: int = MAX_BODY) -> dict:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        fields = fields or {}
        check_entry(kind, title, body, fields, max_body)
        if state not in STATES:
            raise RefError(400, "state must be active or retired")
        now = _now().isoformat()
        with self._conn() as c:
            cur = c.execute(f"SELECT {COLS} FROM ref_entries WHERE kind=? AND id=?", (kind, id_)).fetchone()
            if cur and not force and version != cur["version"]:
                raise RefError(409, f"{kind}/{id_} is at version {cur['version']}: get it, merge, and send that version")
            if not cur and version not in (None, 0) and not force:
                raise RefError(409, f"{kind}/{id_} doesn't exist (yet): create it without a version")
            args = (title.strip(), body, json.dumps(fields), state, json.dumps(source or {}))
            if cur:
                c.execute("INSERT OR IGNORE INTO ref_history (kind, id, version, row, changed_at) VALUES (?, ?, ?, ?, ?)",
                          (kind, id_, cur["version"], json.dumps(public(self._entry(cur))), now))
                c.execute("UPDATE ref_entries SET title=?, body=?, fields=?, state=?, source=?, verified_at=?, updated_at=?, "
                          "version=version+1 WHERE kind=? AND id=?", (*args, now, now, kind, id_))
            else:
                c.execute("INSERT INTO ref_entries (kind, id, title, body, fields, state, source, verified_at, created_at, updated_at) "
                          "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (kind, id_, *args, now, now, now))
            r = c.execute(f"SELECT {COLS} FROM ref_entries WHERE kind=? AND id=?", (kind, id_)).fetchone()
        return public(self._entry(r))

    def verify(self, kind: str, id_: str) -> dict:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        with self._conn() as c:
            c.execute("UPDATE ref_entries SET verified_at=? WHERE kind=? AND id=?", (_now().isoformat(), kind, id_))
            r = c.execute(f"SELECT {COLS} FROM ref_entries WHERE kind=? AND id=?", (kind, id_)).fetchone()
        if not r:
            raise RefError(404, f"no {kind}/{id_}")
        return public(self._entry(r))

    def link(self, frm: str, rel: str, to: str, source=None) -> dict:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        fk, fi = frm.split("/", 1)
        tk, ti = to.split("/", 1)
        try:
            with self._conn() as c:
                c.execute("INSERT INTO ref_links (from_kind, from_id, rel, to_kind, to_id, source, created_at) VALUES (?,?,?,?,?,?,?) "
                          "ON CONFLICT (from_kind, from_id, rel, to_kind, to_id) DO UPDATE SET source=excluded.source",
                          (fk, fi, rel, tk, ti, json.dumps(source or {}), _now().isoformat()))
        except self.sqlite3.IntegrityError:
            raise RefError(404, f"both ends must exist: {frm}, {to}")
        return {"from": frm, "rel": rel, "to": to, "source": source or {}}

    def unlink(self, frm: str, rel: str, to: str) -> bool:
        if self.read_only:
            raise RefError(403, READ_ONLY_MSG)
        fk, fi = frm.split("/", 1)
        tk, ti = to.split("/", 1)
        with self._conn() as c:
            n = c.execute("DELETE FROM ref_links WHERE from_kind=? AND from_id=? AND rel=? AND to_kind=? AND to_id=?",
                          (fk, fi, rel, tk, ti)).rowcount
        return n > 0

    def versions(self, kind: str, id_: str) -> list:
        with self._conn() as c:
            rows = c.execute("SELECT row FROM ref_history WHERE kind=? AND id=? ORDER BY version DESC", (kind, id_)).fetchall()
        return [json.loads(r["row"]) for r in rows]

    def search(self, q: str = "", kind: str | None = None, limit: int = 20, include_retired: bool = False,
               decision_cap: int | None = SEARCH_DECISION_CAP) -> list:
        return _rank(self.rows(kind, include_retired), q, kind, limit, include_retired, decision_cap)

    def rows(self, kind: str | None = None, include_retired: bool = False) -> list:
        """What a search ranks: the entries of that kind and state, a decision's body cut to SEARCH_DECISION_CHARS."""
        where, args = [], []
        if kind:
            where.append("kind = ?")
            args.append(kind)
        if not include_retired:
            where.append("state = 'active'")
        cols = COLS.replace("body,", f"CASE WHEN kind = 'decision' THEN substr(body, 1, {int(SEARCH_DECISION_CHARS)}) ELSE body END AS body,")
        sql = f"SELECT {cols} FROM ref_entries" + (" WHERE " + " AND ".join(where) if where else "")
        with self._conn() as c:
            return [self._entry(r) for r in c.execute(sql, args).fetchall()]

    def index(self, stamps: bool = False) -> dict:
        with self._conn() as c:
            counts = {r["kind"]: r["n"] for r in c.execute(
                "SELECT kind, count(*) AS n FROM ref_entries WHERE state='active' GROUP BY kind").fetchall()}
            recent = c.execute(f"SELECT kind||'/'||id AS ref, title{', updated_at' if stamps else ''} FROM ref_entries WHERE state='active' "
                               "ORDER BY updated_at DESC LIMIT 40").fetchall()
        return {"counts": counts, "entries": [dict(r) for r in recent]}


def seed_defaults(st, rules: list) -> int:
    """Create each default rule whose id has never been in the store. An entry is never deleted (retiring
    only flips its state), so "get finds nothing" means it never existed: an id the user edited, retired
    or wrote first is left alone, which is what keeps a retired default gone. Returns how many were created."""
    n = 0
    for r in rules:
        if st.get("rule", r["id"]) is not None:
            continue
        try:
            st.put("rule", r["id"], r["title"], r["body"], source=dict(DEFAULT_SOURCE))
            n += 1
        except RefError as e:
            if e.code != 409:  # 409: another hub process created it between our get and put; fine
                raise
    return n


def open_store(dsn: str | None, root=None, read_only: bool = False):
    """The configured store: Postgres for a postgres:// url, SQLite for "sqlite" (a file in the
    drafts folder's .review) or "sqlite:/path", in-memory for "memory:", else None ("" or "off")."""
    if not dsn or dsn == "off":
        return None
    if dsn == "memory:":
        return MemoryStore(read_only)
    if dsn == "sqlite" or dsn.startswith("sqlite:"):
        path = dsn[len("sqlite:"):] if dsn.startswith("sqlite:") else ""
        if not path:
            if root is None:
                raise RefError(500, "sqlite needs a path or the drafts folder")
            path = Path(root) / ".review" / "reference.sqlite3"
        return SqliteStore(Path(path).expanduser(), read_only)
    return PgStore(dsn, read_only)


def refuse_sealed_at(dsn: str | None, root=None) -> None:
    """At start, for a hub whose config marks nothing sealed: LayoutRefused when the store open_store would open is a
    sealed one, else nothing. A read-only look at ref_schema before the store opens: for SQLite a read-only open of the
    file and up to two SELECTs; for Postgres a connection of its own (up to 5 s to connect), up to two SELECTs
    (to_regclass, then max(version)), closed again, so a plain hub's start costs one more connection and two round
    trips. No table, file or schema is made, and cryptography isn't needed; a store that doesn't exist yet, or a
    database that can't be reached now, passes (opening it refuses later)."""
    if not dsn or dsn in ("off", "memory:"):
        return
    if dsn == "sqlite" or dsn.startswith("sqlite:"):
        path = dsn[len("sqlite:"):] if dsn.startswith("sqlite:") else ""
        if not path:
            if root is None:
                return
            path = Path(root) / ".review" / "reference.sqlite3"
        path = Path(path).expanduser()
        if not path.is_file():
            return
        import sqlite3
        try:
            c = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
            c.row_factory = sqlite3.Row
            try:
                v = SqliteStore._layout(c)
            finally:
                c.close()
        except sqlite3.Error:
            return
        _refuse_sealed(v)
        return
    try:
        import psycopg
        from psycopg.rows import dict_row
        with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=5) as c:
            v = PgStore._layout(c)
    except Exception:  # no driver, down, refused: the store's own open says so on first use
        return
    _refuse_sealed(v)
