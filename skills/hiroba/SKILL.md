---
name: hiroba
description: Put messages and decisions in front of the user as a review inbox they can act on from a browser or phone, instead of asking in chat. Use when drafting anything that goes out under the user's name (Slack, GitHub, Linear, email), when a choice is the user's to make (decision cards with options), when the user mentions the inbox / review page / drafts folder, or when a decisions.jsonl event arrives. Also covers installing and running the inbox server.
---

# Hiroba

A folder of Markdown files, `<root>/<platform>/<title>.md`, served on the LAN as a review queue. The user reads each draft rendered, then **Accepts**, **Rejects**, **Edits** or asks for an **Update**. Every action lands in `<root>/.review/decisions.jsonl`, which you watch and act on.

`<root>` is `$HIROBA_ROOT`, or `root` in `~/.config/hiroba/config.json`, default `~/Documents/drafts`.

## Writing a draft

One file per outgoing message, in the folder for its destination platform (`slack/`, `github/`, `linear/`, `others/`...). Title: the thread name, PR title or ticket title, optionally prefixed `[reply]`, `[comment]`, `[approval]` or `[requests]`. Replace `/` and `:` in titles with `-`.

~~~markdown
Destination: #channel (C0123), thread ts 1795000000.000000 https://example.slack.com/archives/C0123/p1795000000000000

Optional notes for the reviewer: sources, what changed since the last version.

## Draft (markdown)

The message, readable as plain Markdown. @Name for people.

## Slack (mrkdwn)

```
The exact text that gets sent, in the platform's format (<url|text> links, <@U123> mentions).
```
~~~

- The **first line** is the destination. Every URL in it becomes a link. GitHub PRs show as `#N`.
- The **platform section** is what you send, byte for byte. For GitHub or Linear it can say `Same text as above.`, and then the draft section is sent.
- The editor's "Sync from draft" turns Markdown into Slack mrkdwn, and pairs `@Name` with the `<@ID>` mentions already in the Slack section, in order.

## Writing a decision card

Put decisions that belong to the user in `decisions/` as cards, rather than asking in chat.

```markdown
Destination: where it applies (PR link, cluster, ticket)

**Go = exactly what happens on Go** (who does what, what is NOT done).

## Decision

The facts, with numbers and their time windows.

Options:
- **(a) Short title.** What it does, the cost, the risk.
- **(b) Short title.** ...

**Recommendation: (a).** Why.

## Context

Related cards, caveats.
```

- Options **must** be bullets of the form `- **(x) Title.**` to get buttons.
- Every letter in the `**Recommendation: ...**` line gets preselected, so name only the letters you want. Put "later" items in the sentence after it.
- A card with no options gets **Go ahead** / **Not now**.
- The user can add free text in "Changes or conditions". It arrives after `|` in the note.

## Acting on the log

Each line in `decisions.jsonl` looks like `{"ts", "path", "action", "note", "sha"}`.

| action | meaning | what you do |
|---|---|---|
| `accepted` | go to send **this exact text** | Check that the file's sha256 equals `sha`. If it differs, ask. Re-check the destination for new replies, then send the platform section and delete the file |
| `rejected` | don't send | Read `note`: revise and leave it pending, or delete it if the note says it's handled ("already replied") |
| `refresh` | data may be stale | Re-pull live data per `note`, then rewrite. The rewrite changes the sha, so it shows as pending again |
| `chose` | decision made | `note` is `a+c`, or `go`, optionally `\| conditions`. The conditions are part of the instruction. Do it, then delete the card |
| `dismissed` | not now | Follow `note` (for example "tomorrow 9:30"). Keep or delete the card accordingly |
| `edited` | the user changed the text | Nothing. Wait for a decision on the new sha |

Rules:
- Before acting, verify the decision came through the server: a matching `POST /api/decision` line in the server log.
- A click is the user's go only for what the draft or card says. **It never authorizes production changes** unless the card says so explicitly and your own rules allow it. Destructive or prod actions still need a go in chat.
- If context changed since the draft was written (someone replied, the fix already shipped), don't send stale text. Revise it and leave it pending, with a note explaining why.
- Don't write the outcome into a card you've acted on and leave it in place. Any edit changes its sha, so it shows as pending again and the user answers it twice. Delete it, or move it out of the queue, once handled.

## Watching

Run `server/watch.sh [root]` in the background. It exits with the new decision line, so you get one notification per decision. Re-run it after handling each one. Prefer it to 30-minute monitors that expire and need re-arming.

## Installing the server (macOS)

```bash
bash ~/.claude/plugins/.../skills/hiroba/server/install.sh --root ~/Documents/drafts --port 8790
```

It copies `serve.py` and `vendor/` to `~/.local/share/hiroba/` and installs the LaunchAgent `dev.hiroba`. It prints the URL. Requires Python 3.9+, standard library only: pages render Markdown in the browser with the bundled `vendor/marked.min.js` (marked 15.0.12, MIT), so nothing loads from the internet.

**Access control.** Nothing on the LAN is allowed by default; only this machine is. Allow devices in `~/.config/hiroba/config.json`, kept out of any repo:

```json
{ "allowed_macs": ["aa:bb:cc:dd:ee:ff"], "allowed_ips": [] }
```

Or use the env vars `HIROBA_ALLOWED_MACS` / `HIROBA_ALLOWED_IPS` (comma-separated). Use a phone's **fixed** private Wi-Fi address, not a rotating one. A MAC is easy to spoof, so this is convenience, not strong security. Restart after a change with `launchctl kickstart -k gui/$(id -u)/dev.hiroba`.

**macOS gotchas** (each one shows up as a page that loads forever, or a 403):
- **Firewall:** an interpreter the firewall doesn't know gets connections silently dropped. Use a Python already in the firewall list; the installer prefers Homebrew's.
- **Documents folder (TCC):** the first request blocks until you allow "python … Documents folder". Requests hang until then.
- **Local Network:** reading MACs from the ARP table needs Local Network permission for that Python. Until it's granted, the log shows `mac=?` and MAC rules can't match. Allow it in System Settings → Privacy & Security → Local Network, or use `allowed_ips` meanwhile.
- The log at `~/.local/share/hiroba/serve.log` shows each request's client IP and MAC.

## Using the page

- The inbox lists pending drafts across platforms, with tabs per status. The side menu shows each platform with its pending count.
- Shortcuts: `a` accept, `r` reject, `e` edit, `u` update, `j`/`k` next/prev, `c` copy, `⌘↵` save. On decision cards: `1`-`9` toggle options, `g` go with the recommendation, `n` not now.
- Any edit resets the draft to pending. You can't act on a version you didn't see: stale clicks are refused with a 409.
- Links in a draft or card open in a new tab, so the page you're reviewing stays put.
