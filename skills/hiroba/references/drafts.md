# Drafts: messages that go out under the user's name

Read this before writing a message for Slack, GitHub, Linear, email or any other platform. Start from [../templates/draft-slack.md](../templates/draft-slack.md).

## Before writing: read the settings

`GET http://127.0.0.1:<port>/api/settings` returns what the reviewer set on the Settings page. `board.py` has no command for it, and the call needs the machine's key, which you must not handle. On the hub's own machine with no reviewer passcode, a plain `curl -s http://127.0.0.1:<port>/api/settings` answers without one. Otherwise ask the user which voice and platform to use, or write the draft and say in its notes what you assumed. The answer holds:

- `voice`: `sender`, `tone` (with `tone_text`), `language` and free-text `instructions`. Write every draft in that voice. Tone `persona` means: use the user's own voice/persona skill if there is one.
- `enabled_platforms`, and `platform_info` (label, color, preview format, folder) for each. Write a draft into the folder of its platform; a platform the reviewer added (say `discord/`) works the same as a built-in one.
- Per platform, `connection` (how you send there: an MCP server, a CLI, an API) and `notes`. Only draft for an enabled platform. One with no connection is draft-only: say so instead of sending.
- `features`: what the pages show. They don't change the protocol.

## Writing a draft

One file per outgoing message, in the folder for its destination platform (`slack/`, `github/`, `linear/`, `others/`...). Title: the thread name, PR title or ticket title, optionally prefixed `[reply]`, `[comment]`, `[approval]` or `[requests]`. Replace `/` and `:` in titles with `-`. Commas and apostrophes are fine; any other punctuation is refused with a 400 that names it. A title is at most 200 bytes in UTF-8 (about 66 Japanese characters). These rules apply to every card, not only drafts.

On the hub's own machine you can write the file into `<root>` yourself. From any machine, post it: `python3 <skill dir>/server/board.py post <file> --platform slack --title "<title>" --as <your id>` (see [remote.md](remote.md#posting-a-card)). Every card posts the same way, with its folder as `--platform`.

The parts of [../templates/draft-slack.md](../templates/draft-slack.md):

- The **first line** is the destination. Every URL in it becomes a link. GitHub PRs show as `#N`.
- The **platform section** is what you send, byte for byte. For GitHub or Linear it can say `Same text as above.`, and then the draft section is sent.
- Fence the platform text with ``` or `~~~`. Use `~~~` when the message itself contains ``` code blocks.
- **Several messages** in one draft: put each under `### Message 1`, `### Message 2`... inside the platform section, each in its own fence. Or, in a single Slack fence, a line `--- thread reply ---` (or `--- next message ---`) starts the next message. The preview shows each one as a separate Slack message.
- A file with no `## Draft` section still works: its first `## <Platform> (<format>)` section is the text to send.
- The preview renders the platform text as the app shows it: Slack mrkdwn with mentions, channels, `<!here>`, emoji, code and quotes; WhatsApp formatting; Markdown for GitHub, Linear, Jira and Teams, with GitHub's extras (alerts like `> [!WARNING]`, `<details>`, `<kbd>`, `<sub>`/`<sup>`, footnotes, `:emoji:`, `@user` and `#123`, suggested changes) and Linear's (`+++ Title` collapsible sections, `ENG-123` issue keys); plain text for email. Mermaid fences draw as diagrams. Other raw HTML shows as text, and web images show as links (a card never loads anything from off the hub).
- **Images** show inline when the hub serves them: PNG, JPEG, GIF or WebP, never SVG. Run `board.py image <file> [--alt "<text>"]` (up to 5 MB, from any machine) and paste the line it prints, `![text](/images/<sha>.png)`, into the card. On the hub's own machine you can instead put the file in the drafts folder and use a path relative to the card (`![login](shots/login.png)` next to `decisions/x.md`). Embedded `data:image/...` images still work, but they make the card heavy.
- The editor's "Sync from draft" turns Markdown into Slack mrkdwn, and pairs `@Name` with the `<@ID>` mentions already in the Slack section, in order.

Images work the same in every kind of card, not only drafts.

What to do once the user clicks on a draft (send it, revise it, refresh it) is in [clicks.md](clicks.md).
