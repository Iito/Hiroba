# Clicks: acting on the decision log

Read this before you act on any line of `<root>/.review/decisions.jsonl`, whether `board.py wait`, a hook or the plugin brought it to you.

## The log line

Each line in `decisions.jsonl` looks like `{"ts", "path", "action", "note", "sha"}`, plus `"confirmed": true` on the approval of a prod go given through **Confirm prod go** (act on a prod go only when it has it), plus `"owner"` when the card belongs to a session: the one that posted it with `as`, else the one holding a live claim on it, else the one whose `board.py status --card` points at it. Act on a line whose `owner` is another session only if that session asked you to.

A card's version gets one approval line (`accepted` or `chose`): a retried click is not logged again, and any other click on that version is refused until the card is reopened. A second line for the same card and sha comes only after a `reopened` line.

## Every action

| action | meaning | what you do |
|---|---|---|
| `accepted` | go to send **this exact text** | Check that the file's sha256 equals `sha`. If it differs, ask. Re-check the destination for new replies, then send the platform section and delete the file |
| `rejected` | don't send | Read `note`: revise and leave it pending, or delete it if the note says it's handled ("already replied") |
| `refresh` | data may be stale | Re-pull live data per `note`, then rewrite. The rewrite changes the sha, so it shows as pending again |
| `chose` | decision made | `note` is `a`, `a+c` with `(choose any)`, `1:a 2:b+c` on a card with several questions (a report's `## Questions` too), or `go`, optionally `\| conditions`. The conditions are part of the instruction. Do it, then delete the card (a report stays) |
| `dismissed` | not now | Follow `note`. A time or a condition ("tomorrow 9:30", "after the release") means leave the card untouched until then: don't answer in its notes, which brings it straight back. Any other `note` is a request ("not like this, do X"): the card is set aside until you rewrite it as asked, and the rewrite brings it back to the user. With no `note`, keep or delete the card |
| `asked` | a question, not a decision (on a finding, `item` says which) | Answer `note` (it starts `About 1:a:` when the user had options picked) by rewriting the card's notes: the card is set aside until you do, and the rewrite brings it back to the user. Don't act on it as a decision. If the card already holds the user's go, Accept or pick for this text, do NOT rewrite it: a rewrite reopens that decision, and a second click could make you act or send twice. Answer where the user reads you instead. A question on a finding leaves the finding open |
| `reopened` | a set-aside or waiting card, or a finding with `item`, is back | It's pending again. Keep it, refresh it if it went stale, and wait for a decision |
| `verdict` | the user's verdict on one finding of a findings card (the line has `item`, e.g. `F2`) | `note` starts `fix`, `later` or `wontfix`, then maybe `\| conditions`. See "A verdict on a finding" below |
| `read` | a report with no questions was marked read | Nothing. Don't act on the report, and don't delete it |
| `edited` | the user changed the text | Nothing. Wait for a decision on the new sha |

## A verdict on a finding

The line is `{"path": "findings/x.md", "item": "F3", "action": "verdict", "note": "fix | conditions", "sha": <the finding's sha>}`. If you are not the owner of the card, act only if its owner asked you to. What the owning session does:

- `fix`: fix it, then `board.py finding fixed findings/x.md F3 --ref <commit, PR or card link>`. If it is outside your project, hand it to the owning session (`board.py send`) or treat it as `later`.
- `later`: write `backlog/<finding title>.md` that links `findings/x.md#F3`, then `board.py finding tracked findings/x.md F3 --ref backlog/<finding title>.md`.
- `wontfix`: nothing. The finding is closed and the reason is in the note.
- `asked` with an `item`: answer it. `reopened`: the verdict was undone; wait for a new one.
- Not real after all? `board.py finding withdrawn ... --ref "<why>"`.

A fix is a go for what the finding proposes, never for a production change: that still needs a `[go]` card. A verdict is valid for that finding's text only; if you rewrite a finding, its old verdict stops counting.

A hub older than this protocol shows `findings/` and `reports/` as plain cards with Accept and Reject: `accepted` on a report means read, on a findings card it means seen (no verdicts, so keep every finding open), and a report's answers arrive in the note.

## Rules

- Before acting, verify the decision came through the server: a matching `POST /api/decision` line in the server log.
- A click is the user's go only for what the draft or card says. **It never authorizes production changes** unless the card says so explicitly and your own rules allow it. Destructive or prod actions still need a go in chat.
- If context changed since the draft was written (someone replied, the fix already shipped), don't send stale text. Revise it and leave it pending, with a note explaining why.
- Don't edit a closed card (accepted, rejected, set aside with Not now, decided, read): delete it, or move it out of the queue, once handled. If a record must stay with it (the sent message's link), add it only as one block of lines at the very top of the card, followed by a blank line, each line in this exact form: `**Resolved:**`, `**Outcome:**`, `**Done:**`, `Sent:` (or `**Moot:**`, `**Applied:**`, `Posted:`), then your text, never a go line, an option, a Recommendation or HTML (no `<` or `>`). Only on a card that was rejected, set aside without a reason or read may you instead add links at the end of a `Destination:` line that already has one; after an Accept or a pick, leave the `Destination:` line as it was. The hub keeps the card closed for those. Never change a line that was there when the user clicked, and never touch its body or its platform text: any other edit makes it pending again, and the user answers it twice. (A finding's `Fixed` / `Withdrawn` / `Tracked` line doesn't change its sha either.)

What the reviewer sees when they click (Ask, Not now, Reopen, the waiting lane) is in [page.md](page.md).
