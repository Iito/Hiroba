# Changelog

Releases are `vX.Y.Z` tags on `main`. A hub's self-updater installs only those, never an
untagged push (see SKILL.md, "Self-update"). The version lives in `.claude-plugin/plugin.json`
and `hosts/pi/package.json`.

## 0.15.0

- The self-updater follows releases: it offers and installs the highest `vX.Y.Z` tag that `main`
  contains, never an untagged push. `HIROBA_TRACK=main` keeps the old behaviour.
- Settings → Hub version says "Newer release", "Up to date with the latest release", or "Ahead of
  the latest release" for a hub deployed by hand past it.
- CI on every push and pull request: the hub's tests on Python 3.12 and 3.13 with a throwaway
  Postgres, the stdlib-only install on Python 3.9 (macOS's `/usr/bin/python3`), and the wake
  module under `claude plugin test`.
- Passkey tests skip, instead of failing, when the `cryptography` package isn't installed.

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
