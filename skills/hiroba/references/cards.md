# Cards: decisions, go cards, findings and reports

Read this before writing a card in `decisions/`, `findings/` or `reports/`. Which card fits what you have is the "Which card" table in [../SKILL.md](../SKILL.md#which-card). Every card posts like a draft: `board.py post <file> --platform <folder> --title "<title>" --as <your id>` ([remote.md](remote.md#posting-a-card)). A card's title follows the same rules as a draft's ([drafts.md](drafts.md#writing-a-draft)): `/` and `:` become `-`, commas and apostrophes are fine, other punctuation is refused, at most 200 bytes.

## Decision cards

Put decisions that belong to the user in `decisions/` as cards, rather than asking in chat. From another machine, `board.py post <file> --platform decisions --title "[decision] ..." --as <your id>`. Start from [../templates/decision.md](../templates/decision.md).

- Options **must** be bullets of the form `- **(x) Title.**` to get buttons: a `-` or `*`, one space, then in bold a lowercase letter in parentheses, the title and a full stop. The title can't hold a `*`. Text after the bold is the option's description.
- The `Options:` line above them is optional plain text; it does nothing.
- The Recommendation is a bold line with the colon inside the bold, `**Recommendation: (b).**`, then why. Put it in its own paragraph after the options (with several questions, after that question's options). Only the first Recommendation line of a question is read.
- Options are **mutually exclusive** by default: the user picks one. If they're meant to be combined, put `(choose any)` in the text before the options.
- Every letter in the `**Recommendation: ...**` line gets preselected, so name only the letters you want. Letters after a clause break ("(b), changed from (a)") don't count. Put "later" items in the sentence after it.
- A card with no options gets **Go ahead** / **Not now**.
- The Destination line's link shows as a chip on the card (`GitHub repo#123`, `Linear ABC-1`, `Jira ABC-1`, `Slack`), so the reviewer sees what a decision is about.
- The user can add free text in "Changes or conditions". It arrives after `|` in the note.

### Several questions on one card

A card can ask several questions. Open each one with `**1. Question.**` on its own line, followed by its own options and its own Recommendation line:

```markdown
**1. Which fix.**

- **(a) Patch.** ...
- **(b) Rewrite.** ...

**Recommendation: (b).** Why.

**2. What else (choose any).**

- **(a) Docs.** ...
- **(b) Tests.** ...

**Recommendation: (a) and (b).** Why.
```

- `(choose any)` goes in that question's title, and makes only that question's options combinable.
- The page says "Answer each question, then Go." and refuses a Go until every question has a pick; the hub refuses one too.
- The answer arrives as `1:b 2:a+b`.

## Go cards: production changes

A `[go]` card is for a change to production itself: a deploy, a restart, a migration, a change to prod config or data. A plan, a PR to open, or a choice between approaches is a `[decision]` card; a decision that publishes to main becomes a prod go by itself (see "Publishing" below).

**Production changes** get a go card: a file in `decisions/` named `[go] <title>.md` with a line `Go line: "<the exact change, in one line>"` (everything after the colon is read, to the end of the line; the quotes are optional). Start from [../templates/go.md](../templates/go.md). The page shows it in red at the top of the Inbox, and a pick or Go needs a second click, **Confirm prod go**, which names that line (the card's title if there is none). The hub refuses the approval without it, and the log marks it (see [clicks.md](clicks.md)).

## Publishing from a decision card

Say what Go publishes, one `Publish:` line per step (or a `Publish:` label over a list), and name each branch after `to` or `into`, in backticks unless the name has a `/`, `-` or `_`: `Publish: push <sha> to fix/x`, ``Publish: merge PR #12 into `next` ``, `Publish: open PR fix/x into main`.

A decision card is a prod go too, whatever its title, when a Publish step (`Publishing:`, `Push:` and `Merge:` count; anywhere outside code) or its go line pushes, merges, fast-forwards or tags on `main` or `master`, or publishes without naming another branch (`Publish: merge PR #145`, `push to origin`); any tag push and a go line that names `main` at all count too, unless it only opens a PR. Deleting a branch, posting a comment and opening, closing or retargeting a PR publish nothing and take one click. The `**Go = ...**` line and the options count only when they say a step pushes, merges, fast-forwards, tags or commits on main (`Go = I fast-forward main to next`), not for "nothing merges" or "its PR into main". The confirm step names the go line and every line that made the card a prod go.

## Records and resolved cards

A `[done] <title>.md` file is a record the reviewer only acknowledges. A card whose lead has `**Outcome:**` / `**Resolved:**` / `**Done:**` is listed as already resolved.

## Findings cards

One file in `findings/` per review pass (about ten findings at most; start a new card instead of growing one). Start from [../templates/findings.md](../templates/findings.md), and post it from any machine with `board.py post <file> --platform findings --title "<what was reviewed>" --as <your id>`. Each finding is a `### F<n>. Title` section. You pick the ids: never renumber or reuse one. Text inside a code fence (``` or ~~~) is never read as a heading or a resolution line, so a `# comment` or a `### F2.` in a code block stays part of its finding.

- `Severity: high|low` is optional (default normal). Say what you found, where, how to check it, and what you'd do.
- The user answers each finding on its own: **Fix**, **Later**, **Won't fix** or **Ask**. There is no whole-card Accept or Reject. Editing one finding keeps the verdicts on the others; editing a finding's own text makes it undecided again.
- A finding is open until it is Fixed, Withdrawn or Won't fix. The card closes when none is open.

When you resolve a finding, mark it with `board.py finding fixed|withdrawn|tracked <card> F2 --ref "<link, reason or backlog path>"` (one line, up to 300 characters). The hub writes the line under the finding (`**Fixed:** <commit, PR or card link>`, `**Withdrawn:** <why it was not real>`, `**Tracked:** backlog/x.md`). It never changes the finding's sha, so the user's verdict stays. On the hub's own machine you can write that line into the file yourself; from another machine use the command, so you don't overwrite the file. Only the session that posted the card may (the command sends your session id, or `--as <id>`; anyone else gets 403, and a claim or `status --card` doesn't change that), and the page shows "Fixed per <your name>". Never delete an open finding.

What to do with each verdict is in [clicks.md](clicks.md#a-verdict-on-a-finding).

## Reports

One file in `reports/`: reading material, not a request. Start from [../templates/report.md](../templates/report.md); `**TL;DR:**` is one or two sentences, and the user may read only that.

`## Questions` is optional and uses the decision-card syntax above (several questions, `(choose any)`). Only that section gets buttons. A report with none is marked read with **Done**.
