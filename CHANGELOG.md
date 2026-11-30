# Changelog

Releases are `vX.Y.Z` tags on `main`. A hub's self-updater installs only those, never an
untagged push (see ADMIN.md, "Self-update"). The version lives in `.claude-plugin/plugin.json`
and `hosts/pi/package.json`.

## Unreleased

- The iPhone Home Screen app gets the two gestures iOS leaves out of a standalone web app, in the new
  `static/standalone.js` that every page loads. Pulling down from the top of a page past 70 px reloads
  it, with a small indicator; it is skipped while a text field has focus, a menu, the diagram viewer or
  the editor is open, or something typed or picked would be lost. A swipe right from the left edge
  (start within 20 px, move past 80 px, mostly horizontal) goes back, or opens the menu when there is
  no page to go back to. Neither is active in a Safari tab, so Safari keeps its own gestures.
- After an update or a rollback, the updater runs the newly deployed `updater.py` once with `--refresh`,
  so Settings shows the new version's own status fields (such as release links) without another
  click on "Check for updates". The refresh is one check: it doesn't start another, keeps the state
  the switch ended with, and an older copy that doesn't know it just does nothing.
- `POST /api/draft` accepts the `[reply]`, `[comment]`, `[approval]` and `[requests]` title prefixes that
  SKILL.md names, and commas and apostrophes in a title. A refused title now gets a 400 that names
  the refused characters and the allowed set, not a bare "bad request".
- Findings and report cards, hub side. `findings/` and `reports/` are system folders. A findings
  card holds `### F<n>. Title` sections, each with its own sha, so editing F2 leaves F1's verdict
  alone, and the card's status is derived: pending, tracking or closed. A verdict (Fix, Later,
  Won't fix) is `POST /api/decision` with `item` and the finding's sha, logged as `verdict`; Ask and
  Undo send `asked` and `reopened` with the same `item`. A report's questions are read from its
  `## Questions` section only, and Done on a report with none logs `read`. `verdict` and `read`
  wake the card's owner like any other click.
- Today has a Findings group and a To read group. Findings lists the cards with an undecided
  finding, high severity first, then oldest, one compact row per finding with Fix, Later, Won't fix
  and Ask; a verdict leaves "F2 fix · sent · Undo" and Undo reopens it. Findings that are decided but
  still open fold into one line. To read lists unread reports with their TL;DR, reading time and
  questions, which use the same option buttons as a decision card. Five cards of each show, the rest
  fold. A "findings open" KPI links to the Findings tab, "need you" counts a findings card once and
  a report only if it asks something, and Recent clicks show "F3: fix".
- A findings card's page shows each finding with its severity, state, the agent's Fixed / Withdrawn /
  Tracked line, your verdict, and its own buttons. It has no whole-card Accept or Reject. A report's
  page shows the TL;DR and the text, with buttons only for the options under `## Questions`.
  Findings and reports have tabs for their statuses (tracking, closed, read).
- A platform you had already named `findings` or `reports` keeps its label and color, and its cards
  stay plain drafts with Accept and Reject; the hub logs one line about it. A new platform can't
  take those names.
- `skills/hiroba/SKILL.md` says which card to use: `decisions/` only for a choice the user must make
  now, `findings/` for bugs, regressions, gaps and risks to track, `reports/` for reading material
  with optional questions. It gives both file formats, the `verdict`, `read` and per-report `chose`
  log lines, and what the owning session does on Fix, Later, Won't fix and Ask. The default rule
  `findings-go-on-a-card` keeps its id and now points at `findings/`; a hub that already seeded it
  keeps the old wording until the user resets it on the Reference page.
- `board.py finding fixed|withdrawn|tracked <card> F3 --ref <link>` writes the Fixed, Withdrawn or
  Tracked line under a finding through a new agent-key call, `POST /api/finding`, inside the hub's
  lock, so a session on another machine can't overwrite the file. The path must be a card in
  `findings/` (not a symbolic link), the id `F<n>`, and the ref one line of up to 300 characters,
  shown escaped. The finding's sha doesn't change, so the user's verdict stays. The call needs
  `as`, the session writing it, and only the card's owner may (403 otherwise; any session when the
  card has no owner). Who wrote the line is kept in `.review/findings.jsonl` and the page says
  "Fixed per <name>"; the click log stays the reviewer's alone.
- Code fences in a findings card or a report are code: a `# comment` or a `### F2.` inside a ``` or
  ~~~ block no longer ends or starts a finding, and `## Questions` is read outside fences only. The
  hub writes a resolution line outside the fence. A file with Windows line endings parses the same
  and is saved with LF.
- A second verdict on a finding that already has one for the same text is refused with 409 (undo it
  first), so a double tap doesn't wake the agent twice, and Today and the card page disable a
  finding's buttons while a click is on its way. Today's background refresh keeps a visible Undo and
  the finding rows you opened.
- A whole-card choice or update request on a findings card that has findings is refused, and so is a
  choice on a report with no questions or with a pick letter that isn't one of the options.
- A report's answers are saved in the reference store as `decision/<title>`: the picks, the TL;DR
  and the questions, not the whole report. Push notifications for a findings card say "Findings"
  ("Findings · 2 high") and for a report "Report" ("Report · 2 questions").
- A whole-card Accept or Reject posted to a findings card that has findings is refused with 400:
  answer each finding. The card pages' keyboard hint lists only the keys that work on a findings
  card or a report.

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
