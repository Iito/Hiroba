# Changelog

Releases are `vX.Y.Z` tags on `main`. A hub's self-updater installs only those, never an
untagged push (see ADMIN.md, "Self-update and channels"). The version lives in `.claude-plugin/plugin.json`
and `hosts/pi/package.json`.

## Unreleased

- **A fallback bus while the hub is unreachable.** When the hub doesn't answer at all, `board.py send`, `inbox`, `wait`, `list` and `status` use this machine's fallback bus instead, after riding out a restart: a folder per hub under `~/.local/state/hiroba/bus/`, this user's only, cleared after a week; `"bus": false` in config.json turns it off. Sessions on the machine keep messaging each other there by the hub ids they already had, whatever agent runs them: the wake module, `wake-hook.py` (Codex, Gemini CLI, Vibe, and its `watch` loop) and the Pi extension deliver bus messages as they deliver the hub's. A bus message reaches this machine's sessions of the sender's own space only, is numbered `L<n>` (`--re L3` answers one), says it came by the bus, and is never sent to the hub afterwards, so nothing arrives twice. None is ever `user (verified)`, and each reader rebuilds a message from checked fields, so a line written into the file by hand can't forge a header. Every client that learns its id from the hub records it on the bus (board.py, the heartbeat hook, `wake-hook.py`, the Pi extension); a session the machine never saw meet the hub can't use it. Once the bus has been used, `board.py wait` and `inbox --wait` ask the hub at most a minute at a time, so a message a session sends on the bus while its own hub calls fail arrives within a minute.

## 0.25.1

Fixes: ended sessions no longer strand their cards, the hub stops cleanly, agents are told ids instead of names, and a dev hub can run the tests and try an updater before a release. No setting changes. **Update the hub before the plugin** to get the card hand-over.

- **Agents are told a session's id, never its name.** Message headers, notices, `board.py` output and the hub's refusals now read `k7q2`. A name is text another session chose, and could pass for something else. You still see names: on the pages, in the plugin's rows and notices, in Pi's pop-ups, in `board.py` run in a terminal, and in `board.py list`.
- **The hub no longer hangs when it is stopped in the middle of a metrics write.** The stop signal's handler waited on a lock its own thread held, so a restart or an update had to kill the process.
- **A card left by a session that ended can be handed to another.** `board.py claim` on it asks you, and the card's page and the Inbox show the request. Once you accept, signed in with the reviewer passcode, the claiming session can mark its findings and archive it, and is told of any click the old session never read. A hub with no passcode can't hand a card over. Before this only you could retire such a card.
- **A dev hub can try a branch's updater before it is released.** Deploying a `dev/` branch that changes `updater.py` offers a box to use it. The host takes it only from a commit or tag with an SSH signature by a key you list in `~/.config/hiroba-updater/maintainers`, uses it for the dev hub only, and drops it on the next deploy without the box or when the host updater is replaced. It runs outside any container, so sign only what you trust. See `ADMIN.md`; it works once the server has this release's updater.
- **A dev hub can run the tests on demand.** Settings → Hub version → **Run tests** tests the commit the hub runs and switches nothing. It names what failed, also when only the first of the two runs did. It needs the updater from this release on the server, and shows up after the dev hub's next update or branch listing.
- **The Claude Code wake module and the Pi extension read a hub url as `board.py` does.** `localhost.` and `user@localhost` now count as this machine, and `localhost:1@other.host` no longer does.
- **Only the session that posted a findings card can mark its findings** with `board.py finding`. A claim or a `status --card` used to be enough for a card nobody posted, and any session could mark such a card. A card written straight to disk is now marked by editing the file on the hub's machine.
- **The sign-in page no longer shows the side menu to a signed-out visitor.** It listed the Inbox and each platform with its pending count.

## 0.25.0

Spaces and a sealed reference store (both opt-in), card archive, and reference entries and email cards that read better. A hub with no `"spaces"` and no `"encryption"` in its config needs no setting changed. **Update the hub before the plugin:** `board.py card` and `board.py archive` need a 0.25.0 hub.

The sections below, with the three beta sections, are all part of 0.25.0.

**Use a Claude Code newer than 2.1.332** if your hub is on another machine over HTTPS and your key is of a space other than personal, or marked `https_only`. 2.1.332 and older follow a redirect even when the plugin asks them not to, so a redirect from your hub or its proxy could take the key elsewhere. The hub itself never redirects. Checked on 2.1.358.

### Email cards
- An email card previews as Gmail, Outlook or Apple Mail, picked by a switcher the browser remembers. Plain-text cards only.
- An email card has an Email button, which opens the mail app with the address and subject, and Copy body, which copies the text without the Subject line. Copying the whole card made iOS paste it as one percent-encoded link.

### Archive a card (#23)
- `board.py archive <card>` and `POST /api/archive` move a card to `.review/archive/`, text and click history kept: the owner session, or the reviewer from the card page, which offers an undo. An agent cannot archive a card with an unread click or open findings.

### Reference entries and cards: rendered for me, raw text for agents
- `board.py card <path>` (`GET /api/card`) prints a card's Markdown as it is on disk, from any paired machine, within the key's spaces.
- An entry's page draws its `mermaid` fences as diagrams; `board.py ref get` leaves them out unless `--full`.
- An entry's page renders its Markdown. Raw HTML in it shows as text.
- `board.py ref get decision/...` prints the pick, the destination, the go and publish lines and the picked options, not the whole card. `--full` prints all of it, `--json` is unchanged, and a card it can't read for sure is printed whole.

### A fallback bus while the hub is unreachable
- When the hub doesn't answer at all, `board.py send`, `inbox`, `wait`, `list` and `status` use this machine's fallback bus instead, after riding out a restart: a folder per hub under `~/.local/state/hiroba/bus/`, this user's only. Sessions on the machine keep messaging each other there by the hub ids they already had, whatever agent runs them: the wake module, `wake-hook.py` (Codex, Gemini CLI, Vibe, and its `watch` loop) and the Pi extension deliver bus messages as they deliver the hub's.
- A bus message reaches this machine's sessions of the sender's own space only, is numbered `L<n>` (`--re L3` answers one), says it came by the bus, and is never sent to the hub afterwards, so nothing arrives twice. None is ever `user (verified)`, and each reader rebuilds a message from checked fields, so a line written into the file by hand can't forge a header.
- Every client that learns its id from the hub records it on the bus (board.py, the heartbeat hook, `wake-hook.py`, the Pi extension); a session the machine never saw meet the hub can't use it.
- Once the bus has been used, `board.py wait` and `inbox --wait` ask the hub at most a minute at a time, so a message a session sends on the bus while its own hub calls fail arrives within a minute.

### 0.24.0 merged in
- Everything in 0.24.0 below is part of 0.25.0. Where its agent keys meet spaces: this machine's own key (`personal`'s) lives in the OS secret store, found as 0.24.0 finds it; a key of another space stays under `space_keys` in config.json, where `board.py pair --space` writes it (`--key-file` is for the machine's own key only). board.py, the hooks, the wake module and the Pi extension send a key from `space_keys` to the hub on their own machine only once it proved it holds the local agent key, as they do the local key; otherwise nothing is sent and they say why. `board.py doctor` checks the key those commands send.

## 0.25.0-beta.3

Encryption at rest for the reference store. Opt-in like the rest of 0.25.0: a hub with no `"encryption"` block and no space marked `"encrypted"` needs nothing from pip and behaves as in beta.2. The `"encrypted": true` refusal of beta.2 is gone.

### Sealed spaces
- A space marked `"encrypted": true` keeps a sealed reference store: ids, titles, bodies, fields, sources, link names and history are AES-256-GCM ciphertext, under a data key per space wrapped by one master key per hub in `.review/keys.json`. Kind, state, version and timestamps stay clear so the database can still select; the hub decrypts and ranks. Each ciphertext is bound to its space, row, column, version, state and times, so a row moved, swapped, flipped back to active or re-dated fails to open. Only "last checked" can change without a new version.
- Search reads the clear columns and the ciphertexts in one read, keeps decrypted rows in a bounded cache keyed by everything that authenticates them, and drops it on lock and on new keys. A decision's full body is never cached.
- `serve.py keys` makes and manages the keys: `init`, `status`, `add-space`, `add-passphrase`, `add-recovery`, `remove-slot`, `store`, `rotate --space`, `rotate --master`, `rotate --space S --reencrypt`, `retire --space S --dek N`. Passphrases (Argon2id, 256 MiB, 3 passes) come from the terminal or stdin only; the recovery key is shown once. Commands take turns on `keys.json` and never save over another's change, drop a data key still in use, or `init` over an existing file.
- `serve.py keys seal --space S` moves an existing plain store, `personal` included, to the sealed layout: it copies every entry, version and link with their times, reads every row back and compares, then swaps in one step and keeps the plain copy until `--purge-plain`. It runs with the hub stopped: a running hub holds `.review/hub.lock`, a lock per store under `~/.local/state/hiroba/stores/` and, on Postgres, an advisory lock in the database (taken again if its connection drops), so a seal or a retire is refused from any shell, user, container or machine, and a hub started during a seal waits for it, after the config marks the space encrypted; `--dry-run` works beside a running hub. Afterwards it says what sealing covers and where plaintext still is: the kept copy, backups and dumps, Postgres statistics and WAL, the updater's `.before-main` copy, a dev hub, card files, `.review/versions` and `ref_proposals.json`. A Postgres purge analyzes the sealed tables.
- `keys rotate --reencrypt` names a row that doesn't open, never rewrites it and carries on with the rest.
- A hub with encryption refuses to start when cryptography (44+) is missing, `keys.json` is missing, damaged or readable by others, a sealed space has no keys, a Keychain key is absent or wrong, or a store's layout isn't what the config says (also on a hub with no `"spaces"`). It never falls back to a plain store.

### The master key
- No key file. On Linux the key goes from your kernel keyring to the hub through a per-hub systemd user socket in the hub's config folder (`install.sh --container` sets it up; `--key-units` for a hub that exists); on a Mac it comes from the Keychain (`"encryption": {"key": "keychain:"}`); on a host with a TPM 2.0 from a sealed credential (`hiroba-key tpm-seal`, untested on real hardware). The hub checks the socket is a real socket owned by its user and reads it with one deadline.
- `hiroba-key unlock | lock | status` on the hub's host: the passphrase becomes the key in a one-shot container of the hub's running image (by id, no network, no pull, Docker logging off) and goes straight into the keyring. `lock` refuses while a TPM credential still serves the key. `install.sh --container --remove` also removes the hub's credential and its key from the keyring.
- A hub whose key isn't there yet, whose socket isn't ready or whose key is the old one starts with its sealed spaces closed instead of exiting, so a self-update never rolls back over it: sealed views answer 503 "the reference is locked", every page says what to run, agents are told the rules can't be read, and clicks wait in `.review/ref_pending.jsonl`. It opens within seconds of `hiroba-key unlock`, without a restart, and writes each waiting click on its own, in order, once, from the card as it was clicked, dated when it was clicked. A store found wrong at unlock is named in the strip, the 503, Settings and `board.py doctor`.
- `/api/settings` shows the key source and its state only to the signed-in reviewer and the hub's own machine. `board.py doctor` reports the key source, whether the reference is locked, the hub's cryptography version and disk swap on the hub's host.
- The dev hub's copy of the cards leaves out `keys.json`, `ref_pending.jsonl` and `space_sort.json`. The container asks for cryptography 44 or newer.

### HTTPS only for sealed spaces
- A key whose space is sealed, or that reads a sealed space, gets 403 "this key's space is HTTPS only: set url to the https name" on every route over plain HTTP, the hub's own LAN address included; HTTPS through the trusted proxy and loopback work. Pairing never hands such a key out, or back on a poll, over plain HTTP.
- Over plain HTTP the reviewer's pages leave sealed spaces out: their sessions, messages, clicks, cards and Reference entries, without opening their stores. Their cards and sessions at their own address answer 403 with the https name, as do uploads and attachments on a hub with a sealed space; clicks and edits on their cards are refused.
- `board.py`, the hooks, the wake module, the Pi extension and the menu bar app never send a key of a space other than personal to a url that is neither `https://` nor loopback, never through a proxy in the clear, never across a redirect to another origin, never through curl. Once `personal` is sealed the hub says `"https_only": true` in its replies; the clients record it in config.json (or you set it by hand before sealing, the only way to stop the very first request) and treat the personal key the same way. A session already running learns it on its next beat. Recording it never drops a concurrent edit of config.json. `board.py pair` files a key of another space under `space_keys`, never as the top-level key. `board.py doctor` shows a TLS line and fails a key it may not send.

### Fixes
- With spaces on, a Postgres `database_url` written as key=value conninfo is pinned to `public` like a `postgresql://` url.
- A sealed link made again after its far end moved to another space opens again.
- Clicks queued while a space was locked are written at start even when the `"encryption"` block has been removed.
- The Pi extension's package.json is valid JSON again.

## 0.25.0-beta.2

Spaces, without encryption yet. Everything here is opt-in: a hub with no `"spaces"` in its config answers byte for byte as before, except that a card name with a control character is now refused.

### Spaces
- `"spaces"` in the hub's config splits the reference store: `personal` is the base, and another space (say `work`) can read it. Each space has its own SQLite file (`reference.sqlite3.<space>`) or Postgres schema (`hiroba_<space>`). A key reads its own space and the ones it reads, and writes only to its own. To a personal key a work entry is absent: same replies, same errors, same counts, and the work store is never opened.
- The hub checks that every space's store really is its own (the same file or table under another name, a hard link, an alias url), pins the base Postgres store to `public`, and refuses to start on a shared store. A failing space's store no longer holds up the others.
- The hub refuses to start when a space asks for `"encrypted": true` or the config has an `"encryption"` block: encryption comes in a later beta, and the hub won't store in the clear what was asked to be sealed. With two spaces nobody reads, it needs `"card_space"`.
- On a hub with spaces and no reviewer passcode, the hub warns at start, on Settings → Machines and in `board.py doctor` that any process on its machine can read every space.

### Keys and pairing
- `board.py pair --space work` asks for a key of that space; Settings → Machines shows each request's and each machine's space, and the PIN form can approve another. One machine can hold a key per space.
- An agent machine lists its keys under `"space_keys"` in its config.json, with the folders each space covers. board.py, the hooks and the Pi extension pick the key by folder, else `default_space`, else the top-level token. A space other than personal uses only its own key; `HIROBA_SPACE` may narrow a folder's space but never widen it. When no key can be chosen safely, nothing is sent and the session-start note says why.

### Sessions, messages and cards
- On a hub with spaces, a key sees only the sessions of its space and the spaces it reads: the board, `board.py list`, claims, messages, inbox, waits, `/api/summary` and `/api/listening`. A session keeps the space it was registered in, even when its key is revoked or re-paired.
- Claims are kept per space, so a personal session is never told that a work session holds a name.
- Messages carry their sender's space. A message or reply from work to a personal session is refused (`"error": "down"`) until the work-vocabulary check arrives.
- A card belongs to the space of whoever posted it. Its clicks and decision go there, only that space may overwrite it or mark its findings, and a decision is saved in that space's store.
- On a hub with spaces, the board, the session pages and the Inbox are the reviewer's, and `board.py` on the hub's own machine goes through the hub's API.
- Known residual: message numbers and inbox cursors are shared, so a personal key can tell that activity happened elsewhere, never what or where.

## 0.25.0-beta.1

The first beta of 0.25.0, which will bring spaces (work and personal) and an encrypted reference store. This beta closes two leaks first. The version files stay at the last release until 0.25.0: the installer reads only plain `X.Y.Z` versions.

### Notifications
- Push notifications no longer carry any card text. The push says only "Hiroba" and "1 new card" or "3 new cards": Web Push encrypts with P-256 ECDH (RFC 8291), which a quantum computer could break later on recorded traffic.
- After a notification arrives, the browser fetches the titles from the hub over its own HTTPS connection with its sign-in (`GET /api/push/latest`, the signed-in reviewer only) and replaces the notification with the usual wording. Each push carries a random batch id, so a push delivered late never shows a later batch. If the fetch fails, or the notification was already dismissed, the generic text stays.
- Settings → Notifications has a new switch, "Show card titles in notifications", on by default. Off, the browser never asks.

### Reference store
- `POST /api/ref/search` and `POST /api/ref/get` take the words and the id in the request body, with the same replies and access rules as the GET routes. `board.py ref search` and `ref get` use them, and fall back to the GET routes once on an older hub.
- The Reference page searches by POST, so the words never appear in the address bar.
- The hub's request log no longer records query strings, or anything after `/api/ref/`, `/api/refui/` and `/ref/`. Writes (`ref set`, `ref verify`) and entry pages still carry ids in their URLs: the hub's log hides them, a proxy's log does not.

## 0.24.1

- **A hub on a slow machine installs this release.** A self-update runs the new version's tests on the hub's own host first, and 0.24.0's tests held the prod go reader, the card lint and a few CLI waits to time bounds set on a Mac. A Raspberry Pi is about 6 times slower, so 8 of them failed there and the update to 0.24.0 stopped at "docker run failed (1)", leaving the hub on 0.23.1. The bounds now scale with how fast the machine runs Python, measured at the start of the tests (`HIROBA_TEST_SLOW` sets it). Nothing else changed: update from 0.23.1 straight to 0.24.1.

## 0.24.0

Two entries are marked BREAKING (see "Agent keys"): `board.py pair` on a Linux machine with no Secret Service now refuses unless told `--key-file`, and agents on the hub's own machine no longer send `config.json`'s `token` to it. **Update the hub before the plugin.** No other setting, file or call an agent or admin used has gone away. Five behaviours do change, and each entry says so: Postgres search results, kind words in a search, a decision answer that skips a question, more cards that need Confirm prod go, and a wrong agent key sent from the hub's own machine, now refused instead of ignored.

### Reference store

- **An entry is flagged unverified on a clock that fits its kind.** Every kind used to go `[unverified]` after 30 days, so entries written together flipped on the same day. Now a machine is flagged after 30 days, a fact or a project after 90, a term after 180, and a rule or a decision never. Entries carry `checked_days`, the whole days since they were last written or verified (never negative), and `board.py ref search` and `ref get` print "checked 12d ago" for machines, projects, terms and facts. The Reference entry page has a "Still true" button for those kinds (hidden on a read-only hub) that restarts the age, and says "checked N days ago". It posts to `/api/refui/verify`, a reviewer path like the rest of `/api/refui/`; an agent key is refused. Only agent kinds can be verified.
- **Every session is told which rules bind it.** The session-start reference index now begins with "Rules that bind you: rule/a, rule/b (read them: board.py ref rules)": the ids of the active rules (at most 30, then "+N more"), never their titles. `board.py ref rules` prints each rule's ref, title and source (the user's, or a Hiroba default).
- **Search finds the fact or rule you meant, not a pile of decisions.** A query word used to match as a substring anywhere, with no regard for an entry's length, and a decision carries its whole card, so decisions crowded the facts and rules out of the top of a list. Now:
  - A word matches the start of a word, also with `s`, `es`, `ed` or `ing` taken off ("released" finds "release"), though a word as written counts for more. A Chinese, Japanese or Korean word matches inside a word ("手順" finds "リリース手順"). Stop words ("the", "of", "which") are left out.
  - A decision matches only on its id, title, picks, destination and its `Go line` and `Publish:` lines. Numbers in `fields` are no longer searched.
  - Entries with every word come first, a long entry needs more hits, and a rule weighs more and a decision less.
  - A search over every kind shows at most 3 decisions. The last one shown carries `more_decisions`, how many were left out; `board.py ref search` prints `2 more decisions: --kind decision`, and `GET /api/ref?all=1` and the Reference page show them all.
  - SQLite, Postgres and the in-memory store now rank with the same code and give the same list. About 70 ms a search over 2,000 entries on a Mac.
  - **Changed: kind words.** A kind name is no longer a word every entry of that kind contains. "rules" alone finds only entries that say "rule" (use `--kind rule` to list them), but beside other words it counts for that kind ("rules commit", "machine jerry"), and `machine/jerry` finds that entry first. A script that listed a kind by searching its name should use `--kind`.
  - **Changed: Postgres results.** Search no longer uses Postgres' text search (no English stemming beyond those endings) or `pg_trgm` similarity, so a Postgres hub's lists differ from before. The column and indexes stay and nothing migrates.

### Cards and the click path

- **A go line is read whole.** The confirm step showed a go line only up to its first inner quote or backtick, so ``Go line: "merge `next` into `main` and tag v1"`` asked to confirm "merge". It now reads everything after `Go line:` to the end of the line, drops the bold marks and full stop around it and one outer pair of quotes or backticks (cut at the last closer, so quotes inside stay), and also reads a go line with no quotes. The colon is required, so prose such as 'the go line below is "x"' is not one; a go line in code is still not the card's. A go line longer than 300 characters is cut with an ellipsis.
- **A decision that publishes to main needs Confirm prod go.** A decision card says what Go publishes, one `Publish:` line per step: `Publish: push <sha> to fix/x`. When a Publish step or the card's go line pushes, merges, fast-forwards or tags on `main` or `master`, the card is a prod go whatever its title: red at the top of the Inbox, **✓ Authorize** then **Confirm prod go** on its page, and the hub refuses a pick or Go on it without the confirm step, as for a `[go]` card. **Changed: more cards need the second click**, so a script that approved such a card in one request is now refused until it sends the confirm. It fails closed: a step counts unless it names another branch positively (after `to` or `into`, with a `/`, `-` or `_` in the name or in backticks), so `Publish: merge PR #145`, `push to origin` (a remote or HEAD is never a branch), an auto-merge and any tag push count too, as does a go line that names main at all ("land fix/x on main") unless it only opens a PR, and a lead line that starts with "Publish" in any form (`**Publish**:`, `Publish (prod):`). Opening a PR, into main or not, still takes one click.
  - A Publish line counts anywhere in the card outside code, and so do `Publishing:`, `Published:`, `Push:` and `Merge:` labels and a label with its steps in a list below it (an empty one counts as naming no branch); one in code doesn't. A step that is only deleting a branch, posting a comment or opening, closing or retargeting a PR publishes nothing; one that merely mentions a review or a comment still counts, and so does any step under a Push or Merge label. A label's own words can add a reason to confirm, never take one away.
  - Prose counts only when it says so: the template's `**Go = ...**` line and an option bullet need the confirm when they say a step pushes, merges, fast-forwards, tags or commits on main ("I fast-forward main to next"), never for "nothing merges", "off main" or "its PR into main".
  - A step is read whole, past a quoted part and with its list item's continuation lines, and in its plain form (NFKC), so `Publiſh` or a fullwidth `ｍａｉｎ` reads as `Publish` and `main`. A card built to be slow to read is still read in one pass.
  - The confirm step names the go line and every line that made the card a prod go, so it never hides why it is asked. One check decides it for the hub, the card page and the Inbox, so they can't disagree; a retry of an approval after the card is gone needs the confirm step too. Security-sensitive: the approval check in `hub/handler.py`, with its own tests.
- **The hub refuses a decision answer that skips a question.** A pick on a decision card with options reached the agent even when it left a question unanswered or named a letter the card doesn't have ("1:a" on a two-question card, "z"): only the page checked. **Changed:** the hub now answers 400 "no valid pick for question N" and logs nothing, as it already did for a report's questions. A card with no options still takes Go ("go") and any note, Accept is unchanged, and several picks on a pick-one question still pass. The Inbox shows ★ Recommended only when the recommendation answers every question, so it never sends an answer the hub refuses.
- **The log says when a prod go was confirmed.** The approval of a prod go given through Confirm prod go is logged with `"confirmed": true` in `decisions.jsonl`, only when the hub held that version to the confirm step, so an agent can check that a prod go went through the second step before it acts. Older lines and other clicks don't have the field.
- **Posting a card warns about what the hub will misread.** A `POST /api/draft` reply now carries `"warnings"`, up to 10 plain sentences, when the card is likely not what the agent meant: a bullet that looks like an option but gets no button (an upper-case letter, `*` in the title, `**(a)** Title`, a numbered item), a bold Recommendation that preselects nothing, two letters recommended on a pick-one question, question headings the parser does not read, "pick any" in the lead making the options combinable, a lead line that marks the card already resolved, a card that needs the confirm step but has no go line it can read, a Publish step that takes the second click only because its branch is a plain word, a `## ` heading inside a message draft, and a missing or bold `Destination:`. Each says what the hub will do and how to write it instead. The card is always saved exactly as sent, a failing check can never fail the post, and the field is left out when there is nothing to say. The checks are in the new `hub/lint.py` and read the same patterns as the parser and the click path.
- **`board.py post <file|-> --platform <p> --title <t> [--as <id>] [--overwrite]` posts a card through the hub** (`POST /api/draft`), with this machine's key added the way every other command adds it, on the hub's own machine or another. It prints the card's path and owner and any warnings, and exits 1 with the hub's own message on a refusal (a bad title, a card of that title that exists, a refused key). Inside Claude Code it finds the owner from the session id. There was no command for this, so an agent on another machine had to read the key out of `config.json` to make the call by hand. SKILL.md points every card to it; the raw call stays documented for clients that can't run Python.

### Agent keys

- **A machine's agent key lives in the OS secret store, not in `config.json`** (BREAKING on a headless Linux box, see below). `board.py pair` keeps the key it gets in the macOS login Keychain (through `/usr/bin/security`, the key on its stdin, never on a command line) or the Linux Secret Service (through `secret-tool`), under the service `dev.hiroba.agent-key` and the hub url as the account; `config.json` gets the url only. The account leaves room for a key per space later (`<url>#<space>`). `board.py`, the heartbeat and wake hooks, the Claude Code wake module, the Pi extension and the menu bar app all look in the same order: `HIROBA_TOKEN`, then the hub's local agent key when the hub is on this machine (below), then the store, then a `token` left in `config.json`, which still works. The menu bar app reads the Keychain through `/usr/bin/security` too, so nothing asks for the Keychain password. A hook run that needs the key reads the store once, about 15 ms on a Mac (a hook run that skips its report, as most tool calls do, reads nothing); nothing is cached on disk. Windows has no store support yet and keeps the key in `config.json` as before.
- **BREAKING: on Linux with no Secret Service, `board.py pair` refuses** before it asks the hub, and says what to install (`libsecret-tools` and a keyring, and a session bus). It never falls back to a plain file on its own. `pair --key-file` keeps the key in `agent-keys.json` next to `config.json` instead (mode 600), and `board.py doctor` warns about it.
- **`board.py key status | migrate | forget`.** `status` says where this machine's key lives and never prints it. `migrate` moves a `token` out of `config.json` into the store (or `--key-file`), rewriting the file in one step and keeping every other field; it refuses when the store already holds a different key, and in the hub's own `config.json` (no url, a hub-only setting, a root with the hub's data, or a url naming this machine), where that `token` is the hub's shared token; `forget` and `pair` leave that token alone too. `pair` writes, reads back and deletes a throwaway key before it asks the hub, so a locked keyring never costs an approved key. A store read gives up after 2 seconds. `forget` removes the key from this machine.
- **`board.py doctor` says where the key lives**, warns about one in `config.json` or a key file, and fails when the hub is on another machine and there is no key at all. A refused key now names where it came from: "the hub refused this machine's key (the macOS Keychain ...)".
- `HIROBA_KEYSTORE=off` leaves the OS store out of a process, for CI and the test suite, which never touches the machine's real Keychain.
- **The hub's own agents get a key of their own, by themselves: the local agent key.** A token or a paired machine used to make every agent carry a key, the hub's own machine's included, so on a Raspberry Pi hub with paired Macs a session on the Pi needed one too, and had none. The hub now makes a random key at start if there is none, in `<root>/.review/local-agent/key` (the folder 0700, the file 0600: only the hub's user can read it; never in `config.json`, never logged, never served). `board.py`, the hooks, the Claude Code wake module, the Pi extension and the menu bar app send it by themselves when the hub is on this machine (no `url`, or a loopback one), finding the file from the same `root` they already use. Clients send it only to 127.0.0.1 (a loopback url, `localhost` included, is rewritten to it) and only after the listener proved it holds the key with `GET /api/local-proof` (HMAC-SHA256 of a fresh nonce and the port the hub was asked at, so a program on another port can't relay the hub's answer; no client follows a redirect to or from this machine's hub), so a program squatting on the hub's port gets nothing usable: every keyed request follows a fresh proof, a failed proof sends no key at all (not the store's, not `config.json`'s token, which on the hub's machine is its shared token; `HIROBA_TOKEN` too only after a proof when a local key is there to prove with), and requests to this machine's hub never go through `HTTP(S)_PROXY`. It has a paired machine's rights only when the request comes from this machine (straight from loopback with no forwarding header, or through a trusted proxy that saw loopback); a copy used from another machine, say from a drafts folder synced to the cloud, gets 401 and never passes `allowed_ips`. It is never the reviewer (no page, no approval). `serve.py local-key rotate`, run as the hub's user, makes a new one, which the hub reads at once and `board.py` reads again after a 401. A dev hub makes none and removes one its copy of prod's cards brought along, and the updater no longer copies it to a dev hub at all. A hub in a container keeps it in its data folder, which the host mounts, so the host's agents find it with `root` in their config.
- **No address is trusted once the hub has a key to give.** A key-less request is let in by its address alone only on a hub with no token and no paired machine (a direct, non-browser connection from this machine, as before), and never from an address in `trusted_proxies`. With a token or a paired machine, a key-less request is refused from anywhere, this machine included (an untrusted nginx on the same host passing `Host: 127.0.0.1` with no forwarding header is just another request). A key that is sent and wrong is refused (401) on this machine too, where a hub with no token and no paired machine used to ignore it; so is an `Authorization` header that isn't `Bearer <key>`. The risk, plainly: any process running as the hub's user can read the local key and act as any agent session; it could already write the drafts folder. Run agents you don't trust as another user, or on another machine. Security-sensitive: `hub/handler.py` (`has_key`, `keyless_local`, `caller`, `allowed`) and `hub/pairing.py` (the local key), each with its own test.
- **BREAKING: agents on the hub's own machine no longer send `config.json`'s `token` to it.** For the hub on this machine (no `url`, or a loopback one) a client sends only the local agent key or `HIROBA_TOKEN`, and only after the hub proved it holds the local key; the `token` there is the hub's own shared token, and could reach a program on the hub's port. Agents there that relied on it get 401 when the plugin is updated before the hub (the hub makes the local key when it starts), or when they run as a user who can't read the key (a service user, a container's uid). Update the hub before the plugin; for agents that can't read the key, set `HIROBA_TOKEN` to the shared token in their environment, or run them as the hub's user. `board.py doctor` names this case. Clients never fall back to `config.json`'s token: that would send it to whatever listens on the port.

### Wait-time metrics

- **The hub logs how long cards, clicks and messages wait.** A new append-only log, `.review/metrics.jsonl`, records when a card is posted, opened, clicked and gone, when a session's poll picks up a click or a message, claim, blocker and session state changes, clicks the hub refused, and stretches with no agent listening. Ids, paths, shas and times only, never a note, message, card text or prompt. It never fails or slows a request, rotates at 20 MB keeping one old file, and Settings → Features → Wait-time metrics (on by default) turns it off. ADMIN.md lists every event and where the hub sees it.
- **`board.py metrics [--days 30] [--json]` and `GET /api/metrics?days=N` report the waits** as count, median and p90: card to first view and first click (per action too), click and message to pickup (with how many clicks were never picked up), Accept to the card gone, Ask to the answer, versions per round between final clicks and rework, refused clicks, time each session spent blocked or waiting on you, and time with no agent listening. The reviewer's alone: a signed-in browser or a program on the hub's machine, never an agent key (`admit()` in `hub/handler.py`, with its own test). Card to click covers the past from `versions.jsonl` and `decisions.jsonl`; the other numbers start with this release.

### Server

- The push watcher no longer rewrites `push.json` every 5 seconds once a device is subscribed; it writes only when the set of cards changes.
- Pages now link `marked.min.js` and `preview.js` with a `?v=` hash like the other scripts, so a browser keeps them for good instead of fetching both on every page.

### Skill

- **`board.py settings [--json]` prints what the reviewer set on the Settings page**: the voice (sender, tone, language, instructions), each platform an agent may draft for with its connection and notes (one with no connection is draft only), and the features. `--json` prints the hub's reply as it is. It reads `GET /api/settings` with this machine's key, on the hub's own machine or another, as every other command does; there was no command for it, so an agent on another machine could not read the voice without handling the key. Any value that looks like a key, token or password, or sits under a field named like one, is left out with a warning that names the field, never the value.
- **SKILL.md is now a short router, and the details live in files it points to.** It was about 8,700 words, and every agent loaded all of it whenever the skill triggered, though a turn usually needs one or two sections. It is now about 1,500 words: what Hiroba is, the rules that always apply, the default rules, which card to use, and which file to read for which job. The rest moved to `skills/hiroba/references/`, one topic each (`drafts.md`, `cards.md`, `clicks.md`, `sessions.md`, `watching.md`, `reference-store.md`, `remote.md`, `api.md`, `page.md`), and the example cards became starters to copy in `skills/hiroba/templates/` (`draft-slack.md`, `decision.md`, `go.md`, `findings.md`, `report.md`, `backlog.md`). Nothing an agent relies on changed: every rule, command, call and card format is still there, and the plugin ships the new folders with SKILL.md. Gaps a fresh agent hit are filled: how an agent on another machine checks a click (it can't read a card's text or the server log, and what it does instead), where an answer to an Ask goes and how to tell that a card already holds your go, the exact `About b:` prefix, the exact option and Recommendation forms, `owner_id` in a click line, a backlog starter for a finding marked Later, `--as` (needed everywhere but inside Claude Code), and running `board.py doctor` before posting from another machine. A test checks that every link in them resolves, that SKILL.md stays under 2,000 words, and that each template lints clean and parses as the card it starts.

## 0.23.1

- **Ask, or Not now with a reason, sets the card aside until its agent answers.** Before, an Ask left the card in Needs you while the answer was on its way, and a Not now with a reason came back as soon as the agent touched the card. Now the card waits as "waiting": the Inbox folds such cards under "Waiting for an answer", with what you asked and how long ago, and they don't count in "need you" or in the menu bar app. The agent's rewrite brings the card back; Reopen does it by hand. A card you already answered keeps your answer, and a question after a Not now no longer brings back a session's blocker. The `decisions.jsonl` lines and wake-ups are unchanged.
- **A closed card stays closed when its agent only adds a record.** Before, a card you had accepted, rejected, set aside, decided or read came back as pending when its agent added a `**Resolved:**` line, and you cleared it twice. Now a record added as one block at the very top of the card, followed by a blank line (`**Resolved:**`, `**Outcome:**`, `**Done:**` or `Sent:` lines, with no HTML), keeps it closed; on a rejected, set-aside or read card, links may also be added at the end of its Destination line. Any other change to what you saw makes it pending again: the text that gets sent, the options, the go line, or the destination shown (after an Accept or a pick, any change to it). An Accept is never given twice for one send, an Ask never undoes one, and a second Accept on a record-edited card says to Reopen it instead. Once you clear a card that was resolved before you answered it, a later record doesn't bring it back.
- A card that isn't UTF-8 can no longer take the Inbox down.
- Each Inbox fold (Older, Already resolved, Waiting) remembers on its own whether it is open.
- SKILL.md: agents answer an `asked` by rewriting the card's notes, but never rewrite a card that holds your answer; they leave a timed Not now ("tomorrow 9:30") untouched, and add records to closed cards only as a top block of Resolved, Outcome, Done or Sent lines.
- After a downgrade to 0.23.0, waiting cards show only under All, with no Reopen there; picking still works.

## 0.23.0

- **Python 3.12 or newer is required; 3.9 is no longer supported** (BREAKING). The hub, `board.py`, the plugin's hooks, the updater and `install.sh --container` all need Python 3.12 or newer. macOS's own `/usr/bin/python3` is 3.9: on a Mac, `brew install python@3.13`. Each entry point on an older Python says what to install instead of failing (the hub also suggests the Docker install, `install.sh --container`); `install.sh` picks a Python 3.12 or newer and refuses a `--python` that isn't; a hook first runs itself on a newer Python if the machine has one (Homebrew's), and otherwise tells the session at its start, never failing a turn. CI tests 3.12 and 3.13, and macOS with no optional packages on 3.12, all several tests at a time (`tests/run.py`), and cancels a pull request's older runs.
- **Every request needs a key or a sign-in; an address alone lets no one in** (BREAKING). Another machine's browser needs the reviewer's sign-in for every page, not only for approvals, and an agent needs its key for every call, the reads it shares with the pages included (`/api/settings`, `/api/board`, `/api/update`, `/api/wait`...). A key never opens a page. Signed out, a page sends the browser to `/login` and back afterwards. A hub with no passcode serves its pages to its own machine only: set one (`serve.py set-passcode`) before letting another machine's browser in; agents with a key are unaffected. The hub's own machine still needs nothing while no passcode is set. `allowed_ips` now only narrows: addresses or CIDR ranges (a VPN's, say) outside which nothing gets in but a paired machine's key, as before; an address on it no longer gets in without a key or a sign-in. `allowed_macs` is ignored, and a hub that listed only MACs lets this machine alone in until `allowed_ips` lists addresses (the log, Settings and `board.py doctor` say so); the ARP lookup is gone, so the hub no longer needs macOS Local Network permission for it. For a hub on a public address: no passcode over plain HTTP from the internet (the sign-in page points at the HTTPS name, and a passcode sent anyway is refused unread), HTTPS answers carry HSTS, a trusted proxy must send `X-Real-IP`, pairing starts only from the LAN, a VPN or `allowed_ips` (one request per address every 30 s), and Settings → Machines and `board.py doctor` say who can reach the hub and how ("Reachable from any address · sign-in: passcode and passkeys · agent keys: 2 paired machines · HTTPS through the proxy"). A dev hub now refuses its own machine's agents on the reads too.
- **A macOS menu bar app** (#11). The menu bar shows Hiroba's logo with a red badge on its corner: how many cards wait for you, one total; Settings in the menu hides the number, turns on Launch at Login, and "More…" opens the hub's Settings page. The menu has the detail (cards by kind, sessions working and blocked on you, whether an agent is listening, whether a newer release waits), and a click on any count opens the Inbox. For a hub on the same Mac it starts, stops and restarts it and opens its log. It reads the hub from `~/.config/hiroba/config.json`, as `board.py` does, so a hub on another machine works too. Its links open at `web_url` in that file when set, say the hub's HTTPS name, else at `url`. Build and install it with `apps/menubar/install.sh` (a Swift package, macOS 13 or later, signed ad hoc); "Launch at Login" stays off until you turn it on. The hub gets `GET /api/summary` for it: behind the agent key, counts only, never a card's text or title. CI builds and tests the app on macOS.
- **Cards show images.** A card showed an image only when it was embedded as base64; an image file beside it was dropped. Now an image the hub serves shows inline on the card page: a PNG, JPEG, GIF or WebP file in the drafts folder, by a path relative to the card (`![login](shots/login.png)`), or one sent with the new `board.py image <file>` (up to 5 MB, from any machine), which prints the Markdown line to paste (`![login](/images/<sha>.png)`). Uploads are checked by their bytes, kept once under their sha in `.review/images` and served at `/images/`. Web images still show as links, so opening a card loads nothing from outside the hub, and SVG stays out, since it can carry script. Security-sensitive: `hub/handler.py` (`/api/image`, the `/images/` route, the types served from the drafts folder), `hub/pairing.py` (paired machines may upload) and `static/preview.js` (`ownImage`), with their own tests.
- **Self-updates test a release several tests at a time, and the tests were audited.** A hub's update ran its tests one at a time, about 11 minutes on a Raspberry Pi; it now runs a release's own `tests/run.py`, one worker per CPU, from bytecode compiled once (a release without it runs as before). It takes effect once a release with this updater reaches a real hub. Every test was read against the code it tests: 38 that guarded nothing another test didn't were dropped, 106 that repeated another were folded into it, and ten that looked like protection but weren't now check what their names promise (an unknown branch's refusal, a release that isn't a fast-forward, the passkeys panel's reasons, the heartbeat's privacy checks without `jq`, among them). 801 tests became 678. Security-sensitive: `updater/updater.py`'s test step, with its own tests.

## 0.22.2

- **A hub that updates itself no longer fails the update in its own tests.** One test expected a fresh hub to start with "Other machines" off, but a hub in a container starts with it on, on purpose, and a hub's self-update runs the tests in a container: updating to 0.22.1 failed there every time and changed nothing. The test now expects what the machine it runs on should give. The hub itself is unchanged.
- **A hub on the Branch channel takes a branch again after a release tag moves.** The check that a branch contains the hub's oldest allowed release (`min_base`) fetched that tag only when it was missing, and a branch deploy fetches no tags, so after the history rewrite the dev hub kept the old v0.20.0 and refused every branch with "that branch doesn't contain v0.20.0". It now fetches the tag every time. It takes effect once the host runs this updater, that is, after this release reaches a real hub; until then, `git -C <the dev hub's src> fetch --force --tags origin` does it by hand. Security-sensitive: `updater/updater.py`'s `check_min_base`, with its own test.
- **The reference store's secret check no longer takes seconds on a long card.** Its pattern for a URL with a password read to the end of a long run with no spaces from every position in it: 14 s for 70,000 characters on a Mac, minutes on a Pi. 0.22.1 made it matter, by recording a decision card whole up to 64 KB: a Go on a card with a base64 image in it kept the hub's CPU busy for that long. The pattern is bounded now and takes milliseconds; it finds the same passwords. The hub's tests run about 25 s faster too.

## 0.22.1

- **Upgrading a hub that updates itself from Releases.** The history was rewritten for Conventional Commits before this release: every commit and tag has a new sha, with the same code, authors and dates. A hub that runs 0.22.0 or older therefore refuses 0.22.1 with "isn't a fast-forward of what runs (history was rewritten?): deploy by hand", and changes nothing. To let it update, point its deploy marker at the rewritten tag of the release it runs, which has the same code: `git -C <src> fetch --force --tags`, then `git -C <src> rev-parse 'v0.22.0^{commit}' > <server folder>/.deployed` (the folders named in the hub's host config, `src` and `deploy`; by default `~/hiroba-src` and `~/hiroba-server`), with the tag of the version it runs. A clone of the repository needs `git fetch --force` and a reset onto the new `main`.

### Cards

- **A card whose first options have no question number keeps the pick on them.** A card that numbers only its later questions (`**2. ...**`) and leaves its first options without a `**1. ...**` heading showed those options under a question titled ".", and a pick on them dropped out of the answer: Go sent only `2:a`. Those options are now question 1, or the first number no other question uses. Code spans in option and question titles (`` `crates/x` ``) show as code instead of as backticks.
- **Approving a card is safe to retry** (#1, by sarmientoF). A tap retried after a dropped response, a double tap or a second device logged a second `accepted` or `chose` line, waking the agent twice, and a retry that arrived after the agent had acted and removed the card got a 404. Now one version of a card takes one approval: the same Accept, pick or Go again logs nothing and answers with the first one's receipt, the card removed or not; any other click on that version (Reject, Update, Not now, another pick) gets 409 until the card is reopened, since the agent may already be acting on the approval. A question still goes through, and an edited card takes a new answer. An approval now answers with its receipt as JSON (`ts`, `path`, `action`, `note`, `sha`, `replay`). A [go] card's Confirm prod go is checked before anything else, a retry included. Security-sensitive: `hub/handler.py`'s `/api/decision` and `resolve()`, and `hub/store.py`'s `record()`, with their own tests.
- **A decision card over 8,000 characters is recorded whole in the reference store.** The decision a Go or a pick records kept only the first 8,000 characters of the card, with nothing saying so, while `fields.sha` stayed the whole card's sha: a reader that re-hashes the card text to check the Go was for that card (a publish hook) never matched, and refused it. A decision recorded from a card now keeps the whole card up to 64 KB; past that it is cut and `fields.truncated` is true. Entries agents write keep the 8,000-character limit.

### Inbox and sessions

- **Inbox, "Blocked or unanswered": fewer stale blockers.** A blocker stayed there until its agent cleared it, which agents rarely did: week-old waits, waits on other people and waits on cards already answered all showed as waiting on the user. Now a blocker leaves the Inbox once the user answers the card the session's status names (a pick, accept, reject or set-aside made after the blocker was reported, on the card's current text, or the card since removed), or once the session has gone a day without a status. The status itself is untouched: the session's page still shows the blocker, and a new one counts again. The session-start note and the skill now tell agents to clear a blocker (`--clear-blocker`) the moment the wait is over.
- **Plugin option "Questions for you": sessions ask through decision cards, not the chat.** A new install option, `asking`: `cards` (the default) adds a line to the session-start note telling the session to write a decision card when a choice is the user's or it needs a go, and to ask in the chat only for a quick clarification; `chat` leaves the note as it was. Until now only the hiroba skill said so, and a session read it only once it loaded the skill. An install that already exists gets the default; change it in `/plugin`.

### Access

- **Settings, Machines, "Other machines": a switch for letting any machine but the hub's own in.** Off, every request from another machine gets 403, pages and API alike, even from an allowlisted address, a paired key, the shared token, a trusted proxy or a signed-in reviewer; pairing and sign-in are shut too. The hub's own machine always gets in, by `localhost`, any of its own addresses and its own name. On, the existing rules (allowlist, pairing, token, proxy, passcode) apply unchanged. A fresh hub starts off. A hub that already lets others in (an allowlist, a token, trusted proxies, a paired machine, a `host` beyond loopback) or runs in a container starts on, so the update cuts nobody off. It takes effect on the next request, and with a passcode set only a signed-in reviewer can flip it; Settings recommends a passcode when it is on without one. The hub now listens on every address by default (`install.sh`'s systemd socket follows, `ListenStream=0.0.0.0:<port>`), so the hub's own machine reaches it by its LAN address; a `host` in the config still wins. Pairing a first machine no longer means setting `"host": "0.0.0.0"`. Security-sensitive: `hub/handler.py` (`other_machines_blocked`, the settings write), `hub/settings.py`, `hub/config.py` and `install.sh`, each guard with its own test.
- **The hub's own machine reaches it by its host name** on macOS (`studio`, `studio.local`), Linux (`jerry`, `jerry.local`, a full name like `jerry.lan`) and Windows (`DESKTOP-4F2K9QZ`), not only by IP address or `localhost`; it used to answer 403. By name only from one of the machine's LAN addresses, not loopback, where a proxy on the same host would pass the name on. A hub in a container sees the container's name, not the host's: list the host's name in `hostnames` there. Security-sensitive: `hub/handler.py` and `hub/net.py`, with their own test.

### Updates and install

- **A dev hub deploys without running the tests.** It is there to try code that may not pass yet, the tests took up to half an hour a try on a Pi, and a failure blocked the deploy. The health check and the automatic rollback still apply. A new host config key, `run_tests`, defaults to on for a real hub (unchanged: every deploy is tested first) and off for a dev hub; set it to `true` to test a dev hub's deploys again. It takes effect once the host runs this updater, that is, after this release reaches a real hub. Security-sensitive: `updater/updater.py`'s config check and `deploy()`, and `updater/hubctl.py`, with their own tests.
- **A hub with no reviewer passcode updates without asking for one.** Update, Roll back and a channel change used to refuse until a passcode was set; with no passcode (and so no passkey) there is no one to confirm, so the hub no longer asks. Once a passcode or passkey exists, every one of them asks again, as before. Security-sensitive: `hub/handler.py`'s update check, with its own test.
- **Settings, Hub version: the Channel row no longer has its own branch picker.** It picked only what a channel change sent along, and the host ignores a branch there, so on the Branch channel picking another branch and pressing Change channel deployed nothing. The Channel row now picks Releases, Main or Branch; which `dev/…` branch runs is picked in one place, the List branches / Deploy row.
- **`install.sh` on macOS no longer fails when re-run while the hub runs.** `launchctl bootout` returns before launchd has removed the old job, and the bootstrap right after failed with "5: Input/output error"; it now waits for the old job to go and retries.

### Also

- **`board.py doctor` tells a default config from a broken one** (#2, by sarmientoF). A config file holding `{}` was reported as invalid JSON, and one holding a JSON list or `null` crashed doctor and every other `board.py` command. Now an empty file or `{}` means defaults; invalid JSON, a value that isn't a JSON object or an unreadable file is a failure that stops doctor before it probes the hub, since the probes would test the defaults and not this setup. The other commands read such a file as no config, as they already did for invalid JSON.
- **Commit messages follow Conventional Commits** (`type(scope): description`), with the types and scopes listed in `AGENTS.md`.
- A test (`test_history_local_mode_...`) no longer fails on a Mac where a hub runs on port 8790: it used that hub instead of local mode.

## 0.22.0

### Pages

- Today and All cards are now one page, the Inbox, at `/`. It opens on "Needs you" (the lane of pending cards with their buttons, the KPIs, "Your recent clicks", the blocked-or-unanswered lane), and a status row under the search box switches to All or any status, with counts, in the same wrapping-chips layout. `/today` redirects to `/`, `/?show=pending` is "Needs you", and the menu has a single Inbox entry. The sessions column is gone from this page; the Sessions page has it, and the "Sessions on Today" setting with it.
- **Settings is a list, like the iPhone's.** On a phone, Settings shows its sections as a list under You, This hub and Agents, each row with a one-line summary of its state and a dot where something needs you (a machine waiting for a PIN, a newer release, wrong passcode tries, no passcode). Tap a row to open that section alone, with a back link; the back gesture returns to the list. On a wide screen the same list sits beside the section, and the strip of sideways-scrolling tabs is gone. Each section has its own address (`/settings/notifications`); old `/settings#sec-...` links still land in the right section, Save shows only where there is something to save, and leaving a section with unsaved edits asks first.
- **Sessions is a list with the session beside it, like Settings.** On a wide screen `/board` shows the sessions in a column (name and id, state, the task on one line, BLOCKED, and the machine when it is not this one) and the chosen session's page next to it; it opens on the first session that needs you (waiting or blocked), else the latest. `/board/<id>` is the same list with that session selected. On a phone `/board` is the list alone and a session opens by itself with a back link. Quiet sessions stay folded at the bottom, and Messages, Inbox, Backlog and Claims are rows under them (`/board/messages`, `/board/inbox`, `/board/backlog`, `/board/claims`). The page refreshes in place without losing your place, and `j`/`k` step through the list. The card's unread count is gone; a session's page still says whether it is listening.
- A dev hub's menu footer names what it runs ("Hiroba v0.22.0 · DEV · next-0.22 @ 26db94e"), with no
  link to release notes that may not exist yet.

### Cards

- **Card titles can be Japanese** (any letters, digits and marks), normalised to NFC. Control, zero-width and bidi-override characters are still refused, and the 400 names them; a title is at most 200 bytes. Two cards with different titles but the same text now get separate reference-store entries.
- Card titles accept Japanese punctuation: 「」『』【】（）［］〈〉《》・、。〜～！？：…‥ and the ideographic
  space, and may open with a Japanese bracket (「お知らせ」の件). Other symbols stay refused.
- **A card that quotes an example card** no longer grows that card's buttons. Options, question headings, `(choose any)`, a Recommendation line, an `**Outcome:**` line and a go line inside code (fenced, indented or an inline span) are ignored, so the page's inline picks stay on.
- **A card with no draft section previews its Go line in the Inbox list**, not its raw header (`Destination: https://… Go = …`).

### Self-update and channels

- **`install.sh --container` sets up a container hub and its updater**: create one (`--name`, `--port`, `--dev`, `--copy-from`), `--remove` it, `--adopt` a hand-made one and `--unadopt` it again, and `--dry-run` any of them to see what would be written and run. Each hub gets a generated unit pair and a host config (`~/.config/hiroba-updater/<name>.json`, written only by the installer) that holds its paths, port, names and allowed channels; the updater takes them from there with `--hub <name>`. Units written by hand keep working. See ADMIN.md, "Self-update and channels".
- **Update channels.** A hub on the container install can follow Releases (the default), Main or a Branch; every hub, dev or not, may use all three unless the host config's `allow_channels` restricts it, and a new hub starts on Releases; a request from the hub can only pick a channel on that list, and Releases is always allowed. Off Releases a real hub snapshots `.review`, refuses a `compose.yml` that differs from a released one (unless `allow_compose_changes`), and only deploys on a click.
- **Settings → Hub version has a Channel row.** It shows what the hub follows (Releases, Main or a branch). When the server allows more than one channel, you can change it there, with the passcode or a passkey like an update. Leaving Releases on a real hub warns you first. A channel change deploys nothing; the page then offers the update, the branch deploy, or "Switch to vX.Y.Z" when you come back from code that isn't behind the release. Update, Roll back, Check and the branch controls follow the channel.
- A real hub that runs Main or a branch shows a blue strip naming it ("MAIN · abc1234", "BRANCH name · abc1234") on every page, and its menu footer and the Hub version row say so too. A dev hub keeps its orange strip alone.
- **The Branch channel offers only `dev/…` branches.** A branch has to be named `dev/<topic>` (`dev/0.22`) to be listed, picked or deployed; `main`, release branches and everything else are never offered, and a request for one is refused by both the hub and the host updater. The host config's `branch_prefix` (or `install.sh --container --branch-prefix`) can change the prefix but never empty it.
- **The updater checks every hub against every other** before any docker call: project, container, image, ports and folders must all differ, a named hub may not use the default hub's names, and `copy_from` is honoured only on a dev hub.
- **One host copy of the updater** (`~/.local/share/hiroba-updater/updater.py`) serves every hub. It is replaced only by `install.sh` or after a healthy deploy of a verified release on a hub that is on Releases; a hub on Main or Branch never supplies host code, and a deployed `updater.py` is no longer run on the host after a switch. `install.sh --updater-rollback` puts the previous one back.
- A dev hub's branch picker no longer lists `credits` (it holds only the README's generated table),
  and the updater refuses to deploy it. `HIROBA_SKIP_BRANCHES` names others.
- The branch picker never offers `credits` or a branch the updater marks hidden, and the hub refuses to deploy them. A hub that runs as a service (not the container) now says that channels and self-update need the container install.

### Other

- `python3 serve.py --help` (or `-h`) prints a short usage text and exits; it used to start a hub.
- `python3 -m unittest tests.test_hiroba` works without `PYTHONNOUSERSITE=1` where a stray `tests` package sits in site-packages.
- README screenshots refreshed for the new Inbox, Sessions and Settings layouts; `demo/seed.py` now also seeds sessions on three machines, messages, a claim, a findings card and a report (`--hub URL`).

## 0.21.1

- **A click or message now reaches a Claude Code session as one short line**, such as `hiroba · go on "<card>"` or `hiroba · 2 messages from beta · 1 click`. The phone app drew the whole notice, a paragraph of instructions and the raw click data, every time. The agent still reads all of it, in a row you don't see. Plugin only: the hub is unchanged.

## 0.21.0

### Search

- **Search your cards** on Today and in the Inbox: a box at the top finds words in titles and text across drafts, decisions, findings and reports. Every word must match, the last one as you type, and results show a highlighted snippet with their buttons working. Sort by **Recent** or **Urgent** (prod gos, then high-severity findings, then cards of a blocked session, then pending decisions), and filter by status and type; the Inbox also filters by time. `/` jumps to the box.
- It's an in-memory index, so a search stays fast as cards pile up; only cards that changed are read again.

### Decision cards

- **Pick an option where it's described.** Each option's bullet in the card's text is tappable and stays in sync with the buttons at the bottom. On a report, only bullets under `## Questions` are picks.
- **The bar's button jumps to the choices.** With nothing picked it was disabled, so a tap did nothing; it now scrolls to the first unanswered question.
- Option titles are no longer cut at 60 characters, a decided card is read-only and shows "your pick", and the bottom bar wraps onto two rows on a phone instead of scrolling sideways.

### Settings and sign-in

- **Passkeys have their own tab,** and the signed-in browsers list no longer shows the browser you're using twice. Toggles line up in Features and Platforms, and the logo swatches no longer overlap.
- **Passkeys-only sign-in.** Once you have a passkey, Settings → Passkeys can stop the passcode from signing in or confirming updates. The passcode stays set, so the hub stays protected; other browsers that used it are signed out; you can't remove your last passkey while it's on; and `serve.py set-passcode` on the server turns passcode sign-in back on.

### Dev hub

- A dev hub always has one sample card of each kind (`SAMPLE - …`), put back to its original text at every start.

## 0.20.1

- **Updating to 0.20.0 failed on a hub's own updater.** One test lost its "skip without node" mark, and a hub's self-update runs the tests in a container that has no node, so the update stopped before switching (the running hub was untouched). The mark is back, and a new test checks every test that runs node skips without it. Nothing else changes from 0.20.0.

## 0.20.0

### Session pages

- **Every session has a page,** at `/board/<id>`. Click a session card to open it. It shows:
  - a summary, and what the session is doing now: task, points, blocker, card and claims;
  - details: agent and version, model (and how often it changed), effort, mode, machine, folder and branch;
  - a box to message it;
  - a timeline of what it did: cards posted, your clicks, messages, status changes and claims.
- **Where the details come from:** Claude Code reports model, effort, mode and its version, and a `/model` switch is recorded (`PostModelSwitch` needs Claude Code 2.1.328 or later). Codex reports version, model, effort and approval mode, from its own session file. OpenClaw can pass `--agent` and `--model`. Gemini CLI, Mistral Vibe and Pi show "not reported" for now.
- **Summaries:** agents keep one with `board.py status --summary "…"`. Otherwise the hub writes a line from the counts. It calls no model.
- **Privacy:** with a passcode set, message text on the page needs your sign-in. Like `/board`, the rest is readable by every allowed device. That now includes OS, model, mode and each session's history, with your accept and reject clicks. Your notes and prompts are never stored.

### Dev channel

- **A second, quiet hub can run beside the real one** and deploy any branch, so a PR can be tried before it's merged. ADMIN.md, "Self-update and channels", explains the setup.
- **Dev mode** answers no agent, pairs nothing and sends no notifications. It shows an orange "DEV" strip, title and icon on every page.
- **It works on a copy of the real hub's cards,** taken without the passcode, devices, push keys or tokens. The real hub's folder is only ever read. The reference store opens read-only.
- **The real hub is protected:** the updater refuses any dev deploy whose settings could reach the real hub's container, config or data. The two hubs never build at the same time, and a rollback never waits more than two minutes.

### iPhone app

- In the Home Screen app, the bottom bar (Done, Next, Edit) and the end of each page no longer sit under the iPhone's home indicator.

### Settings and the menu

- **Settings saves again, and removing a platform works.** Since 0.18.0 the page's own save function was replaced by a shared one with the same name, so Save and Remove answered "bad request". A test now checks no page reuses a name from the shared script.
- **Logo colours:** Settings → Appearance picks the logo's colour: cream (as today), white, black, orange, blue, green, purple or pink. It recolours the menu logo, the browser icon, the Home Screen icon and the browser bar. A dev hub defaults to orange. The Home Screen icon changes only after you remove the app and add it again (iOS keeps the old one).
- **The menu ends with the hub's version** ("Hiroba v0.20.0"), linked to its release notes once the updater knows the repo.

### Fixes

- An answer without a question number (a plain `a` on a one-question card) no longer crashes the page that shows it.
- One card that fails to render no longer takes the Today page down: it shows "This card couldn't be shown" with a link, and every other card still loads.

### For anyone running a hub

- The real hub's compose calls now name their project (`-p container`), which is the same project as before, so updating doesn't recreate the container. It needs Docker Compose 2.3.3 or later.

## 0.19.0

### Findings and report cards

- **Findings (`findings/`):** a card for bugs, regressions, gaps and risks to track. Each `### F<n>.` finding gets its own verdict: **Fix**, **Later**, **Won't fix** or **Ask**. A finding stays open until the agent marks it Fixed or Withdrawn, or you choose Won't fix. Editing one finding leaves your verdicts on the others alone.
- **Reports (`reports/`):** reading material with a TL;DR. Press **Done** once you've read it, or answer its `## Questions`. Only that section turns into buttons, so a report can quote an example card safely.
- **Today** has a Findings group, open findings first and the high-severity ones on top, with buttons on each row and an Undo. It also has a To read group for reports. It folds after five cards, so a long list doesn't flood the page.
- **Agents mark a finding done** with `board.py finding fixed|withdrawn|tracked <card> F3 --ref <commit or link>`. Only the session that owns the card can do it. The page says who wrote the line, and your verdict stays.
- **SKILL.md says which card to use:** `decisions/` for a choice you make now, `findings/` to track something, `reports/` to read. The default rule "put findings on a card" now points at `findings/`.

### Safer clicks

- A second verdict on the same finding is refused until you undo the first, so a double tap no longer wakes the agent twice.
- Text in a code block is code: a `# comment` or a `### F2.` inside a fence can't cut a finding short or plant a fake one.
- A card opens only by its exact file name. On a Mac's case-insensitive disk, a different capitalisation used to get past the owner check.
- Saving a card and an agent marking it fixed can't overwrite each other.

### Small fixes

- Card titles may contain commas and apostrophes, and the `[reply]`, `[comment]`, `[approval]` and `[requests]` prefixes SKILL.md names are accepted; a refused title gets a message naming the characters.
- After an update, the updater runs a fresh check with the new version, so new fields (like the release links) show without pressing Check.
- In the iPhone Home Screen app, pull down at the top of a page to refresh, and swipe from the left edge to go back (or open the menu).

### Compatibility

- A platform you'd already named `findings` or `reports` keeps working as before, with Accept and Reject.
- Older hubs show these cards as plain drafts. Older clients pass the new clicks through unchanged.

## 0.18.3

- Settings → Hub version links each released version to its release notes
  (`<repo>/releases/tag/vX.Y.Z`). The updater reports the clone's web address for it, never a
  user name or token that's in the remote URL; an address that isn't a plain https page gets no link.

- The README's "Built with" table is readable in GitHub's dark theme: CI draws a light and a
  dark image, and the README picks one by GitHub's theme. The image used to follow the computer's
  theme instead, so dark text sat on GitHub's dark page.

## 0.18.2

- Settings → Hub version names a release by its tag. v0.18.0 was tagged on a commit whose
  subject has no version, so the page showed a bare sha and the release looked like an untagged
  commit. The updater now records the tag of what's running and of the previous version too.
- AGENTS.md: tag the release commit itself.

## 0.18.1

- The README's "Built with" table is an image that CI redraws on every push to `main` and
  publishes on the `credits` branch (`credits.svg`, with the counts in `credits.json`), so it's
  always current and `main` gets no bot commits.

## 0.18.0

- `AGENTS.md`: how to change Hiroba (ground rules, tests, protocol, releases) and how commits
  say who built them: `Model:` and `Agent:` trailers naming the model and the program that ran
  it, and `Planned-by:` for a model that designed the change.
- The README's "Built with" table counts those lines per model and per agent
  (`tools/credits.py --write`). Agents are listed without their version.
- Three default rules ship with Hiroba (route a question to the session that owns its subject, check a session exists before messaging it, put findings on a card). They live in `server/default_rules.json`, are listed in SKILL.md, and are seeded into the reference store once per id with the source "Hiroba default"; editing one makes it yours, retiring one keeps it gone. Agents still can't write rules.
- `serve.py` is split up: it's now the entry point (about 180 lines), and the hub lives in
  `hub/`, one module per area (config, network, cards, messages, pairing, sign-in, update, push,
  reference store, drafts, settings, sessions, the request handler) plus `hub/pages/`. Every
  function moved unchanged; `tools/movecheck.py` checks that against 0.17. Nothing changes for
  agents, the API or the pages.
- install.sh, the Dockerfile and the updater take whole folders, so a new file needs no list. The
  updater reads its test list from the new version (`updater/tests.txt`).
- The pages' CSS and JavaScript now live in `server/static/` as files instead of strings in
  `serve.py`, linked as `/_static/<name>?v=<hash>`. A browser keeps a file for good under its
  hashed URL (`private, max-age=31536000, immutable`) and fetches a new release by its new URL;
  any other request for a static file stays `no-store`. `.css` is served as `text/css`.

## 0.17.2

- Settings on a hub with self-update loaded the passkey script twice, and the second copy threw
  "already declared", so Add passkey still didn't work after 0.17.1. It loads once per page now, and
  the test parses each page's scripts together, with self-update set up.

## 0.17.1

- Settings → Passkeys threw a SyntaxError on the signed-in HTTPS page (a stray `}`), so the
  Add passkey form didn't run its script. A test now parses every inline script on the signed-in pages.

## 0.17.0

- Notifications: Settings → Notifications turns on Web Push for a signed-in browser, and the hub
  tells that device when a new card lands (one notification for a batch; a tap opens the card).
  Encrypted for the device (RFC 8291, checked against the RFC's own example), signed with the hub's
  VAPID key (RFC 8292), sent only to the known push services. Needs the HTTPS name and the
  `cryptography` package (the container has it); on iPhone, the inbox added to the Home Screen.
- A web app manifest, so a phone can add the inbox to its Home Screen.
- Sessions kept waking after their third self-started turn: the wake module counted only prompts
  stamped "composer" as the person typing, and Claude Code 2.1.332 stamps them "human". It now takes
  both (and Remote Control's "bridge"), so typing resets the count and carries queued clicks again.
- The SQLite reference store no longer hides a failed transaction start behind a "cannot rollback" error.

## 0.16.0

- The reference store is on by default, in one SQLite file (`<root>/.review/reference.sqlite3`,
  mode 600), stdlib only: no Postgres needed. `database_url` still picks Postgres (better search, for
  a hub several machines lean on), another SQLite file (`sqlite:/path`), or `off`. A hub that already
  has a `database_url` keeps it.
- `board.py doctor` checks a machine's setup end to end (Python, the config file and its mode,
  reaching the hub, its key, the reference store, hub and plugin versions) and says what to fix.
  It never prints a key.
- SKILL.md holds only what agents need; running the hub (install, passcode, HTTPS, self-update,
  the reference store's backend, pairing) moved to ADMIN.md, so agents load less.

## 0.15.0

- The self-updater follows releases: it offers and installs the highest `vX.Y.Z` tag that `main`
  contains, never an untagged push. `HIROBA_TRACK=main` keeps the old behaviour.
- Settings → Hub version says "Newer release", "Up to date with the latest release", or "Ahead of
  the latest release" for a hub deployed by hand past it.
- CI on every push and pull request: the hub's tests on Python 3.12 and 3.13 with a throwaway
  Postgres, the stdlib-only install on macOS's own `/usr/bin/python3` (3.9), and the wake
  module under `claude plugin test`.
- Passkey tests skip, instead of failing, when the `cryptography` package isn't installed, and a
  restart test no longer depends on the machine's speed.

## 0.14.5

- Staying signed in: the reviewer cookie is `SameSite=Lax`, so opening the inbox from a link in
  another app (a notification, Slack) no longer shows "sign in" to a signed-in reviewer. Pages
  re-issue older cookies in the new form.
- Delivered notices draw as one dim line in the Claude Code transcript (`hiroba · 2 messages from
  beta · 1 click`), the full text behind ctrl+o. The row is built from the messages, and sender
  names lose line breaks and parentheses, so a name can't pose as another sender or the verified user.

## 0.14.4

- Drafts render the way GitHub, Linear, Slack and WhatsApp show them: GitHub alerts, footnotes,
  emoji shortcodes, mentions and refs, suggestion blocks, the raw-HTML subset GitHub allows
  (`<details>`, `<kbd>`, ...), Linear collapsibles and issue refs.

## 0.14.3

- Fixes from the pre-publication security review: forwarded-header and Host checks, a localhost
  default bind until something opens the hub, `[go]` decisions need the confirm step, PBKDF2 when
  scrypt is missing, a sanitized Markdown preview, claims under the id lock.

## 0.14.0 - 0.14.2

- Sessions get a stable 4-character hub id; names are labels. Browsers never count as an agent.
- The musubi-bumi mark.

## 0.13.0

- Renamed to Hiroba.

## 0.12.0 - 0.12.3

- Sessions wake by themselves: the Claude Code hooks module long-polls the hub and starts a turn on a
  click or a message, with a curl fallback when the host is cut off from the LAN.
- Settings in tabs, the Platforms page, a Sessions page in tabs.

## 0.11.0 - 0.11.3

- Card ownership, routed waits, session listening. Live update progress and a version-first update
  panel; Settings laid out for the phone.

## 0.10.0 - 0.10.3

- Mermaid diagrams, tap to zoom; security fixes and a jq-free session hook.

## 0.2.0 - 0.5.1

- The review inbox, a `[go]` confirm for production actions, the session board, platform previews,
  PIN pairing, cross-site protection, restarts that agents don't notice.
