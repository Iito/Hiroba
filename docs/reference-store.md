# Reference store (agent ontology) — spec

Status: built in 0.6.0. Design choices: the hub runs in a container, decisions become rules only when promoted on purpose, and the store can be seeded from Claude memory facts.

## Problem

Agents on the hub keep re-asking each other the same things: which machine to run heavy jobs on, how to post a go card, what the user decided about a split, what a track letter means. The answers exist, but only in messages sent to whoever was around at the time. A session that starts later can't look them up, so it asks again, or guesses.

## Goal

One shared, searchable reference that every session checks before asking, and adds to once a question is settled. Small, typed, with provenance on every entry, and with a hard line between facts agents may record and rules only the user can make.

## Model

Postgres, in its own database `hiroba`, owned by a non-superuser role `hiroba`.

**entries**

| column | notes |
|---|---|
| kind | `machine`, `project`, `term`, `fact`, `rule`, `decision` |
| id | Kubernetes-style name (the hub's `agent_name()` rules), unique per kind |
| title | one line |
| body | Markdown, at most 8,000 chars |
| fields | jsonb: kind-specific data (a machine's host, OS, GPU, RAM; a project's repo and default branch) |
| state | `active` or `retired` (retired entries stay for history but drop out of search) |
| source | jsonb: who recorded it (session name, machine), and from what (message id, card path + sha) |
| verified_at | the last time a session confirmed it still holds |
| created_at, updated_at, version | version bumps on every change, and writes must send the version they read (no lost updates) |

**links**: `(from kind/id, relation, to kind/id)`, with foreign keys that cascade on delete. Examples: `project/web-app runs-on machine/build-box`, `rule/build-box-claim applies-to machine/build-box`, `decision/release-split about project/web-app`.

**history**: every write appends the full previous row, so any entry can be shown as it was and rolled back.

**search**: one ranking, in Python (`ref._rank`), so a query gives the same list on SQLite, Postgres and the in-memory store. The stores select by kind and state only; Postgres still has its generated `tsvector` column, GIN index and `pg_trgm` index from before 0.24.0, which search no longer reads.

- **What is searched.** For a decision: its id, title, `fields.picks`, `fields.destination`, and the lines starting `Go line` or `Publish:` in the first 2,000 characters of its body (the SQL stores fetch no more of it). The rest of a decision card is prose that matches nearly anything, and a decision is the longest kind, so it would crowd the facts and rules out. Every other kind: id, title, body, and the strings in fields (keys and string values; numbers are left out, since Postgres rewrites a jsonb number). An entry's kind is not part of its text.
- **Matching.** Tokens are runs of letters, digits and `_`, lowercased. A query word matches a token it is a prefix of, as written or with `s`, `es`, `ed`, `ing` or a final `e` taken off both while at least 4 letters stay ("released" finds "release"; "string" stays "string"). A match found only that way counts a quarter of one as written. A word with Chinese, Japanese or Korean characters matches a token that contains it anywhere ("手順" finds "リリース手順"). Stop words ("the", "of", "or", "a", "an", "i", "which", "who", "is", "to", "in", "on", "for", "and", "what", "how") are dropped unless the query has nothing else, and a repeated word counts once. The query squashed to letters and digits also matches an id, from the start of one of its parts ("buildbox" finds `machine/build-box`, "uildbox" finds nothing).
- **Kind names.** A kind name is not a word an entry contains: "rules" alone finds only entries that say "rule"; list a kind with `--kind`. Beside other words, a word naming a kind or its plural counts like a title word for entries of that kind ("rules commit", "machine jerry"). A one-word query `kind/id` is read as that kind and the id ("machine/jerry" puts `machine/jerry` first).
- **Order.** Entries that match every word first, then by score, then newest, then by ref. The score adds, per word, 3 for a hit in the id or title and 1 for each other matching token (at most 3); 2 more when a query of two or more words hits the id or title with every word; 3 more when the squashed query is the whole id ("m4pro" for `machine/m4-pro`). It then divides by `sqrt(1 + tokens / 300)` so a long entry needs more hits, and weighs a rule 1.5 and a decision 0.6. The constants are named at the top of `ref.py`.
- **The decision cap.** A search over every kind shows at most 3 decisions, then the other hits. `kind=decision` and `GET /api/ref?all=1` show them all, and so does the Reference page. The last decision shown carries `more_decisions`, how many the cap left out (left out when the limit cut the list before it), and `board.py ref search` then prints `2 more decisions: --kind decision`. An older hub sends no count, and board.py prints no hint.
- **Speed.** Measured on an M-series Mac with 2,000 synthetic entries, about half of them decisions: about 70 ms a search on SQLite, 90 to 120 ms on a local Postgres.

## Who can write what

- **Agents** write `machine`, `project`, `term` and `fact` entries directly, and add links. Each write records the session and machine it came from.
- **`rule` and `decision` entries come only from the user.** An agent can propose one: the hub posts a go card to the inbox with the exact entry, and writes it only when the user accepts that card (the hub checks the card's sha, as it does for every click). The user can also add or edit anything from the Reference page.
- **Accepted decisions are recorded on their own.** When the user accepts a decision card, the hub writes a `decision` entry with the card's path, sha and the picked options, scoped to that card's project. No extra click.
- **A decision becomes a rule only when promoted.** A decision covers one case ("game-app may push without full CI tonight"); a rule covers every session ("any session may push without full CI"), and that widening is exactly what must not happen silently. The Reference page has a "Make it a rule" button on each decision that opens the rule wording for the user to edit and save, and an agent can propose a promotion (`board.py ref propose rule/... --from decision/...`), which posts a go card showing the exact rule text and its scope. Either way the rule links back to the decision it came from.
- Like messages, a fact is information, not an instruction. A rule binds agents only when its source is a user-accepted card or the user's own edit, and the hub shows that source.
- **No secrets**: the hub refuses entries that look like tokens, keys, passwords or private URLs, using the same patterns as the existing privacy checks. Agents get told why.

## Spaces

A hub may split the reference into spaces (`"spaces"` in its config; ADMIN.md, "Spaces"): `personal`, the base, and others such as `work`, each a store of its own (`reference.sqlite3.<space>`, or the Postgres schema `hiroba_<space>`) with a list of the spaces it may read. A key carries one space, set when the user approves its pairing PIN; the shared token and the hub's own machine are `personal`. The hub turns the key's space into a view (`SpaceView` in `hub/refs.py`, the one place that opens a store): its own store and the stores of the spaces it reads. Reads go through the whole view and rank in one `_rank`; writes go to the key's own space. An entry outside the view isn't filtered out, it is not there: every reply, error and count is the one an absent entry gets, and the store outside the view is never touched. Hits and entries carry `space`, and an id kept in two spaces is answered from the nearer one with `also_in`. Decisions go to the space of the key whose session posted the card (else `card_space`, by default the most restricted space), proposals to the proposer's space, and the default rules live in `personal`. Without `"spaces"` nothing of this shows: one store, and every reply as before.

A space marked `"encrypted"` is a sealed store (`ref_sealed.py`): the same behaviour over rows whose id, title, fields, source and body are AES-256-GCM ciphertext, in two parts per entry (a `head` with the id, title, fields and source, plus a decision's first 2,000 characters, which is all a search reads of one; and the `body`). Kind, state, version, the timestamps and the data key's number stay clear, with an HMAC of kind and id as the row key, so SQL still selects by kind and state and agents still type `ref get fact/readable-slug`. The associated data of each ciphertext names its space, table, column, kind, tag, version, state and data key, plus the times fixed for it (an entry's `created_at` and `updated_at`, a link's `created_at` and two ends, a history row's `changed_at`, each as microseconds since 1970 UTC), so a ciphertext moved to another row, column, version or space, a retired entry flipped active, or a row's time rewritten, fails to open. `verified_at` stays out: a verify changes it without a new version, so it is the one clear column the database can change silently (besides putting back a whole older row, or deleting one). `ref_schema` is 2 for a sealed store and `ref_meta` records its space, the hub's id and a key check: a sealed store opened as plain, a plain one as sealed, or one opened with another space's keys is refused. Keys and AEAD are `refcrypt.py`'s alone (ADMIN.md, "Encrypted spaces"). An existing plain store is moved to the sealed layout by `ref_seal.py` (`serve.py keys seal`): copied through `SealedStore.restore` with every clear value kept, read back whole with `SealedStore.dump` and compared, then swapped in by one rename (SQLite) or one transaction of `ALTER TABLE ... SET SCHEMA` (Postgres), the plain copy kept until `--purge-plain`. `keys rotate --reencrypt` seals rows under older data keys again under the current one (`SealedStore.reencrypt`, a compare-and-swap per row). The hub gets its master key from a key source (`refcrypt.KeySource`): a unix socket on Linux, which a systemd user unit on the host feeds from the kernel keyring or a TPM credential, or the macOS Keychain. While a socket has no key the sealed stores don't open: their views answer 503 "the reference is locked", clicks that would write to them wait in `.review/ref_pending.jsonl`, and `hub/refs.key_watch` opens them and writes the queue when the key comes, without a restart.

## Interface

**CLI** (`board.py`, local or over HTTP like the rest):

```bash
board.py ref search "build box claim"          # ranked hits: kind/id, title, one-line snippet; at most 3 decisions
board.py ref get machine/build-box             # full entry with its links and source
board.py ref set fact/go-card-titles --title "Go card titles start with a letter" --body - < text.md
board.py ref link project/web-app runs-on machine/build-box
board.py ref verify machine/build-box          # still true: bumps verified_at
board.py ref propose rule/... --title ... --body -   # becomes a go card for the user
```

**HTTP**, token or paired key, same as the agent API:

| method, path | does |
|---|---|
| `POST /api/ref/search` | the same search with `q`, `kind`, `limit`, `retired` and `all` in the body, so the words stay out of URLs and logs; `board.py ref search` uses it |
| `POST /api/ref/get` | one entry by `kind` and `id` in the body; `board.py ref get` uses it |
| `GET /api/ref?q=&kind=&all=` | search; `all=1` lifts the cap of 3 decisions, and the last decision shown under the cap has `more_decisions` |
| `GET /api/ref/<kind>/<id>` | one entry, its links, and its source (the GETs stay for older clients; `board.py` falls back to them, once, when the hub has no POST route) |
| `POST /api/ref/<kind>/<id>` | create or update a fact-kind entry (send `version` when updating) |
| `POST /api/ref/link` | add a link |
| `POST /api/ref/propose` | propose a rule or decision as a go card |
| `GET /api/ref/index` | compact index for the session-start hint |

**Review UI**: a Reference page next to Sessions, behind the same LAN allowlist as the other review pages: search, browse by kind, edit, retire, and history with rollback. Paired agent keys can't open it, as with every review page.

**Session start**: the hook adds a short index (kinds, counts, the recently updated ids, at most about 40 lines), led by a "Rules that bind you" line: the ids of the active rules (30 at most, then "+N more"), never their titles, and a pointer to `board.py ref rules` and one line of instruction: check `board.py ref search` before asking another session, and record the answer with `ref set` once a question is settled.

**Staleness**: an entry with no write or verify for a while shows as "unverified" in search results, so agents re-check it instead of trusting it blindly. The limit depends on the kind: a machine 30 days, a fact or a project 90, a term 180. A rule and a decision are never flagged, since they are the user's words. On a hub that may write, the Reference page's entry view has a "Still true" button for those four kinds. `checked_days` in the API says how many whole days ago the entry was last written or verified (never negative; 0 means under 24 hours, shown as "checked today").

## Deployment

- The hub runs in a container: a small image based on `python:3.12-slim` with `psycopg[binary]` from pip. Nothing is installed on the host.
- It uses `network_mode: host`, so the IP/MAC allowlist still sees real client addresses, and it reaches Postgres at `127.0.0.1:5432` (keep Postgres off the LAN).
- It mounts `~/drafts` (read-write) and `~/.config/hiroba` (read-only), and runs as uid 1000 with restart `unless-stopped`.
- The database URL, with the role's password, lives only in `~/.config/hiroba/config.json` (0600) as `database_url`, like the token.
- One-time setup: create the role and database with `psql` (for a containerized Postgres, `docker exec <container> psql`), generating the password on the server so it never leaves it.
- The schema is applied on startup with `CREATE ... IF NOT EXISTS` and a `schema_version` table.
- The reference store is optional: without `database_url` the hub runs as today, and the `/api/ref` routes answer 503 "reference store not configured". The hub stays stdlib-only and imports psycopg only when the store is on.

**Cost**: the container gives up the systemd socket handover, so a restart drops connections for about 2-3 seconds. board.py's 5-second retry covers commands, and long-polls reconnect. Passing the held socket into the container can come later if that turns out to matter.

## Tests

- The store sits behind a small interface, so the existing tests use an in-memory fake and need no database.
- A separate Postgres test class runs against a throwaway database when `HIROBA_TEST_DATABASE_URL` is set, and is skipped otherwise.
- Covered: search ranking, version conflicts, history and rollback, the rule/decision gate (an agent write is refused, a proposal makes a card, accepting the card writes the entry, a tampered card doesn't), the secret filter, retired entries leaving search, and the 503 without a database.

## Out of scope for now

- Embeddings and semantic search (needs pgvector, which a stock Postgres image may lack).
- Per-team permissions. Spaces separate what a key reads, but the session board, messages and cards are still shared by every key.
- Importing old messages automatically. A one-off pass can seed the store from past broadcasts, with any rules and decisions going through the user's approval like any other.
