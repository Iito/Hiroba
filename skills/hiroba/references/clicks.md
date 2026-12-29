# Clicks: acting on the decision log

Read this before you act on any line of `<root>/.review/decisions.jsonl`, whether `board.py wait`, a hook or the plugin brought it to you.

## The log line

Each line in `decisions.jsonl` looks like `{"ts", "path", "action", "note", "sha"}`, plus `"confirmed": true` on the approval of a prod go given through **Confirm prod go** (act on a prod go only when it has it), plus the owner when the card belongs to a session: the one that posted it with `as`, else the one holding a live claim on it, else the one whose `board.py status --card` points at it. The owner comes as two fields: `"owner"`, the session's name, and `"owner_id"`, its id. Compare `owner_id` with your id; names change, ids don't. A line with `"owner_was"` instead belongs to a session that is gone, and goes to every listener. A line with `owner` and no `owner_id` comes from an owner recorded before ids, by name. Act on a line whose owner is another session only if that session asked you to.

A card's version gets one approval line (`accepted` or `chose`): a retried click is not logged again, and any other click on that version is refused until the card is reopened. A second line for the same card and sha comes only after a `reopened` line.

## Every action

| action | meaning | what you do |
|---|---|---|
| `accepted` | go to send **this exact text** | Check that the file's sha256 equals `sha`. If it differs, ask. From another machine, see "Checking a click from another machine" below. Re-check the destination for new replies, then send the platform section the way the platform's Settings say ([drafts.md](drafts.md#before-writing-read-the-settings)), and delete the file (to keep a record instead, see "Records on a closed card") |
| `rejected` | don't send | Read `note`: revise and leave it pending, or delete it if the note says it's handled ("already replied") |
| `refresh` | data may be stale | Re-pull live data per `note`, then rewrite. The rewrite changes the sha, so it shows as pending again |
| `chose` | decision made | `note` is `a`, `a+c` with `(choose any)`, `1:a 2:b+c` on a card with several questions (a report's `## Questions` too), or `go`, optionally `\| conditions`. The conditions are part of the instruction. Do it, then delete the card (a report stays) |
| `dismissed` | not now | Follow `note`. A time or a condition ("tomorrow 9:30", "after the release") means leave the card untouched until then: don't answer in its notes, which brings it straight back. Any other `note` is a request ("not like this, do X"): the card is set aside until you rewrite it as asked, and the rewrite brings it back to the user. With no `note`, keep or delete the card |
| `asked` | a question, not a decision (on a finding, `item` says which) | Answer `note` (it starts `About ...:` when the user had options picked; see "Answering a question" below) by rewriting the card's notes: the card is set aside until you do, and the rewrite brings it back to the user. Don't act on it as a decision. If the card already holds the user's go, Accept or pick for this text, do NOT rewrite it: a rewrite reopens that decision, and a second click could make you act or send twice. Answer where the user reads you instead. A question on a finding leaves the finding open |
| `reopened` | a set-aside or waiting card, or a finding with `item`, is back | It's pending again. Keep it, refresh it if it went stale, and wait for a decision |
| `verdict` | the user's verdict on one finding of a findings card (the line has `item`, e.g. `F2`) | `note` starts `fix`, `later` or `wontfix`, then maybe `\| conditions`. See "A verdict on a finding" below |
| `read` | a report with no questions was marked read | Nothing. Don't act on the report, and don't delete it |
| `edited` | the user changed the text | Nothing. Wait for a decision on the new sha |

## A verdict on a finding

The line is `{"path": "findings/x.md", "item": "F3", "action": "verdict", "note": "fix | conditions", "sha": <the finding's sha>}`. If you are not the owner of the card, act only if its owner asked you to. What the owning session does:

- `fix`: fix it, then `board.py finding fixed findings/x.md F3 --ref <commit, PR or card link>`. If it is outside your project, hand it to the owning session (`board.py send`) or treat it as `later`.
- `later`: write `backlog/<finding title>.md` that links `findings/x.md#F3`, then `board.py finding tracked findings/x.md F3 --ref backlog/<finding title>.md`. Start from [../templates/backlog.md](../templates/backlog.md): a Destination line with the finding's link, one line on what it is, and what to do. From another machine post it with `board.py post <file> --platform backlog --title "<finding title>" --as <your id>`, and use the path it prints in `--ref` (the title's `/` and `:` become `-`).
- `wontfix`: nothing. The finding is closed and the reason is in the note.
- `asked` with an `item`: answer it. `reopened`: the verdict was undone; wait for a new one.
- Not real after all? `board.py finding withdrawn ... --ref "<why>"`.

A fix is a go for what the finding proposes, never for a production change: that still needs a `[go]` card. A verdict is valid for that finding's text only; if you rewrite a finding, its old verdict stops counting.

A hub older than this protocol shows `findings/` and `reports/` as plain cards with Accept and Reject: `accepted` on a report means read, on a findings card it means seen (no verdicts, so keep every finding open), and a report's answers arrive in the note.

## Answering a question

An `asked` line's `note` is the user's question. When the user had options picked it starts with them: `About b: ` on a card with one question (`About a+c: ` with `(choose any)`), `About 1:b 2:a: ` on a card with several. Text the user typed under "Changes or conditions" follows after ` / `.

First, check whether the card already holds the user's go: an `accepted` or `chose` line for the same `path` whose `sha` equals this `asked` line's `sha`, with no `reopened` line for that card after it. If there is one, don't touch the card; answer in your chat with the user, or with `board.py send --as <your id> --to user "<answer>"`, which the user reads on the Sessions page.

Otherwise answer on the card. Put the answer in the card's lead, right after the `Destination:` line (and after the `**Go = ...**` line on a decision card), as a paragraph that starts `**Answer:**` and names the question in a few words. If the answer changes the options, the Recommendation or the draft text, change them too. On a draft, never put it in the platform section: that is the text that gets sent. On a finding (`item` set), put the `**Answer:**` line under that finding; this makes the finding undecided again, so if it already has a verdict, answer in chat or with `board.py send` instead. Post the rewrite with `board.py post ... --overwrite` from another machine. The new text has a new sha, so the card comes back to the user, and its page says it was revised after their question.

## Checking a click from another machine

The rules below say to compare the card's sha256 with the line's `sha` and to find the click in the server log. Both assume the hub's machine. From another machine:

- **The sha.** The hub refuses a click on any version but the one on screen (409), so `sha` is always the sha256 of the exact text the user clicked. You can't read a card's text from another machine: card pages need the reviewer's signed-in browser, and no agent call returns a card's text. Compare `sha` with the sha256 of the file you posted (`shasum -a 256 <file>`; the hub stores what you sent byte for byte, with CRLF as LF). If they match, the user clicked your text: send it. If not, the user edited the card on the page (an `edited` line came first) or someone else changed it, and you don't have that text: don't send your copy. Ask the user, or a session on the hub's machine, for the text.
- **The server log.** You can't read it from another machine, and you don't need to: `board.py wait` reads clicks through the hub, and the hub writes a click line only for a `POST /api/decision` from the reviewer's signed-in browser (an agent key gets 401). On the hub's own machine any program can append to `decisions.jsonl`, which is why the check below applies there.

## Records on a closed card

Once a card is handled, or went stale, archive it: `board.py archive <card> --reason "PR merged" --as <your id>` moves it to `.review/archive/`, text and click history kept, and the reviewer can undo it. Only the card's owner may, never with a click nobody has picked up or a findings card with open findings. If a record must stay with it (the sent message's link, what was done), add one block of lines at the very top of the card, then one blank line, then the card exactly as it was:

```markdown
Sent: https://example.slack.com/archives/C0123/p1795000000000001
**Outcome:** posted as approved, no changes.

Destination: #channel (C0123), thread ts 1795000000.000000 ...
```

Each record line starts with one of `**Resolved:**`, `**Outcome:**`, `**Done:**`, `**Moot:**`, `**Applied:**`, `**Sent:**`, `**Posted:**`, `Sent:` or `Posted:`, then your text. The full rule, and what else you may and may not change, is the last bullet under "Rules" below.

## Rules

- Before acting, verify the decision came through the server: a matching `POST /api/decision` line in the server log (from another machine, see "Checking a click from another machine" above).
- A click is the user's go only for what the draft or card says. **It never authorizes production changes** unless the card says so explicitly and your own rules allow it. Destructive or prod actions still need a go in chat.
- If context changed since the draft was written (someone replied, the fix already shipped), don't send stale text. Revise it and leave it pending, with a note explaining why.
- Don't edit a closed card (accepted, rejected, set aside with Not now, decided, read): delete it, or move it out of the queue, once handled. If a record must stay with it (the sent message's link), add it only as one block of lines at the very top of the card, followed by a blank line, each line in this exact form: `**Resolved:**`, `**Outcome:**`, `**Done:**`, `Sent:` (or `**Moot:**`, `**Applied:**`, `Posted:`), then your text, never a go line, an option, a Recommendation or HTML (no `<` or `>`). Only on a card that was rejected, set aside without a reason or read may you instead add links at the end of a `Destination:` line that already has one; after an Accept or a pick, leave the `Destination:` line as it was. The hub keeps the card closed for those. Never change a line that was there when the user clicked, and never touch its body or its platform text: any other edit makes it pending again, and the user answers it twice. (A finding's `Fixed` / `Withdrawn` / `Tracked` line doesn't change its sha either.)

What the reviewer sees when they click (Ask, Not now, Reopen, the waiting lane) is in [page.md](page.md).
