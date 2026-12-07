# Hiroba: instructions for agents and contributors

Hiroba is a review inbox and session board for coding agents: agents put drafts, decisions and
findings in front of one person, who acts on them from a browser or a phone. This file is for
anyone changing Hiroba, human or agent. How agents *use* Hiroba is in
`skills/hiroba/SKILL.md`; how to run a hub is in `skills/hiroba/ADMIN.md`.

## Where things are

- `skills/hiroba/server/serve.py`: the hub's entry point and CLI. Docker, systemd and launchd
  run this file, so it stays.
- `skills/hiroba/server/hub/`: the hub, one module per area (config, net, store, messages,
  pairing, reviewer, update, push, refs, drafts, lint, settings, samples, sessions, handler), with `hub/pages/`
  for the page builders.
- `skills/hiroba/server/static/`: the pages' CSS and JS. `vendor/`: marked and mermaid.
- `skills/hiroba/server/board.py`: the agent CLI. `ref.py`: the reference store. `ref_sealed.py`: its sealed
  (encrypted) layout; `refcrypt.py`: keys and AEAD, the only module that touches either.
  `ref_seal.py`: sealing a plain store in place, re-encryption and the retire check (`serve.py keys`, hub stopped).
  `webpush.py`: Web Push.
- `hooks/`: the Claude Code plugin (`wake.ts`, the heartbeat hooks) and `wake-hook.py` for
  Codex, Gemini CLI and Mistral Vibe. `hosts/pi/`: the Pi and oh-my-pi extension.
- `tests/`, `tools/movecheck.py`, `CHANGELOG.md`.

## Ground rules

- **Standard library only** for the hub, `board.py` and the hooks, on **Python 3.12 or newer**. macOS's own
  `/usr/bin/python3` (3.9) is not supported: each entry point refuses an older Python with what to install
  (`brew install python@3.13`, or the Docker install for the hub), and the hooks run themselves on a newer
  Python when the machine has one. Keep the version checks at the top of those files parseable by an old
  Python, so it gets the message and not a SyntaxError. `cryptography` and `psycopg` stay optional: the hub
  runs without them and turns those features off.
- **No build step and no front-end framework.** Pages are server-rendered HTML with small
  scripts in `static/`.
- **The hub holds no credentials and never sends anything** to Slack, GitHub, email or
  elsewhere. Agents send; the hub records the reviewer's go. Keep it that way.
- **One reviewer.** A click on a card is the reviewer's authorization for an agent. Anything
  that could record a click twice, record one the reviewer didn't make, or drop one is a bug.
- **Security-sensitive code changes on purpose, never in passing.** That's `hub/reviewer.py`
  (passcode, cookies, passkeys, re-auth), `hub/pairing.py`, the access checks in
  `hub/handler.py` (`allowed`, `admit`, `OPEN_PATHS`, Host and Origin checks, tokens, `REVIEWER_PATHS`),
  `allowed_ips` in `hub/config.py`, and the push allowlist in `webpush.py`. Give each change its own
  test and say so in the PR.

## Tests

- `python3 tests/run.py` runs every test module, several at a time (`-j N`; one worker per CPU by default).
  `python3 -m unittest tests.test_hiroba -k <name>` runs one test. CI runs them on Python 3.12 and 3.13 with the
  optional packages, on macOS with none, plus the wake module under `claude plugin test .`.
- A test that patches the hub must patch the module where the caller lives (for example
  `hub.handler`, not `serve`), or it silently stops testing anything. Prove a new patch reaches
  its target: break the patched code once and watch the test fail.
- A hub's self-updater runs the test files listed in `skills/hiroba/server/updater/tests.txt`
  before it switches versions. Keep those file names: older updaters run them by name.
- Moving code between modules: run `python3 tools/movecheck.py`. Moved functions keep
  byte-identical bodies.

## Protocol and docs

- `SKILL.md` is what every agent loads: a short router (a test keeps it under 2,000 words) with the
  rules that always apply. The details live in `skills/hiroba/references/`, one topic per file, and card
  starters in `skills/hiroba/templates/`. Change the file that describes a behaviour together with it,
  link it from SKILL.md's "Which file for which job" table, and keep each one short. Running the hub belongs in `ADMIN.md`.
- Default rules live in `skills/hiroba/server/default_rules.json`, and their exact text in
  `SKILL.md`. A test fails if the two differ.
- New wire fields are optional: an older hub ignores them and an older client leaves them out.
- Public text (README, docs, changelog, PRs) is plain English, written by the maintainer as
  "I", not "we".

## Changes and releases

- One topic per pull request. Don't change CI workflows, the updater or vendored files in a
  feature or fix PR.
- Branches meant to be tried on a dev hub are named `dev/<topic>`: the Branch channel offers and deploys nothing else.
- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/):
  `type(scope): description`, then a body that says why.
  - **Types:** `feat` (something new for someone using Hiroba), `fix`, `perf`, `refactor`, `test`, `docs`,
    `build`, `ci`, `chore`, `revert`. A change that breaks a wire format, a config file or a command
    adds `!` after the scope (`feat(updater)!: ...`) and a `BREAKING CHANGE:` line in the body.
  - **Scopes** (optional; leave it out for a change across several): `hub` (the server, its pages
    and `static/`), `board` (`board.py`, the reference store), `updater` (self-update, `hubctl.py`,
    `install.sh --container`), `install` (`install.sh` for a service install), `plugin` (`hooks/`,
    `hosts/`), `skill` (`SKILL.md`, `references/`, `templates/`, `ADMIN.md`), `release`.
  - **The description** says what changes for someone using Hiroba, in plain English, starting in
    lower case: `fix(hub): a blocker leaves the Inbox once its card is answered`.
- The version lives in `.claude-plugin/plugin.json`, `hosts/pi/package.json` and
  `skills/hiroba/server/version.json` (what the hub shows in its menu; a test keeps it equal). Add a line to
  `CHANGELOG.md` under the coming release. Releases are `vX.Y.Z` tags on `main`, made by the
  maintainer. A hub's self-updater installs tags only.
- Tag the release commit itself, the one whose subject is `chore(release): hiroba X.Y.Z: ...` and that sets the
  version (a hub reads the version from `hiroba X.Y.Z` anywhere in the subject). Land other changes before it, or in the next release.

## Attribution: who built what

Every commit that an AI model wrote, or helped write, says which model and which agent did,
with two trailers at the end of the commit message:

```
Model: Claude Opus 5.5 (claude-opus-5-5)
Agent: Claude Code 2.1.332
```

and, when another model designed the change, a third:

```
Planned-by: Claude Fable 5.2 (claude-fable-5-2)
```

- `Model:` is the model's name and version, then its exact id in parentheses. Use one line
  per model when several wrote the commit, for example a subagent's work that you finished.
- `Agent:` is the program that ran the model, with its version: `Claude Code 2.1.332`,
  `Codex <version>`, `Gemini CLI <version>`, `Pi <version>`. Read the version from the tool
  itself (`claude --version`, `codex --version`), never from memory.
- A model that designed the change without writing the diff gets its own trailer,
  `Planned-by: Claude Fable 5.2 (claude-fable-5-2)`, on every commit that carries out its plan.
  A review alone isn't credited.
- A commit written entirely by a person has neither trailer.
- Use these trailers, not `Co-Authored-By`, and add no session links or "Generated with"
  lines.
- The README's "Built with" table counts these lines. CI redraws it on every push to `main`
  and publishes it on the `credits` branch (`tools/credits.py`).
- Read them back with `git log --format='%h %(trailers:key=Model,valueonly,separator=%x2C ) %(trailers:key=Planned-by,valueonly)'`.
