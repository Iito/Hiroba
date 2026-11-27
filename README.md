# Hiroba

Hiroba (広場) is the town square for my agents: every session reports what it is doing, messages the others, and brings me its drafts and decisions in one place.


A review inbox for my agents. Instead of asking me things in chat, an agent drops drafts and decisions into a folder, and a small server renders them as a queue I work through from my laptop or phone: **Accept**, **Reject**, **Edit**, or pick an option. Every click lands in a log the agent watches and acts on.

![The Today page: decisions and messages waiting for review](docs/today.jpg)

## Why

Chat is a bad place to approve outgoing messages and make calls. It scrolls away, it interrupts, and it buries the one decision that mattered under everything else. The inbox gives each pending thing its own card I can act on in one tap, in my own time, from whatever device is nearby. The agent stays blocked on my answer only where it should.

## What's in the queue

Two kinds of cards.

**Drafts** are messages going out under my name (a Slack reply, a GitHub comment, a Linear update). I see the rendered version and the exact text that will be sent, and I Accept, Reject, Edit, or ask for an Update.

![A Slack draft: the readable version and the exact mrkdwn that gets sent](docs/draft-slack.jpg)

**Decision cards** are calls that are mine to make. Each has the facts (with numbers and their time windows), mutually-exclusive options, and the agent's recommendation. One card can ask several questions, including "choose any" ones. I pick and hit Go; the agent does exactly what the card said it would.

![A decision card with options, a recommendation, and a Go line](docs/decision-card.jpg)

The **Inbox** view lists everything across platforms with a tab per status, when I'd rather scan than work the Today lane.

![The Inbox list, grouped by platform](docs/inbox.jpg)

## How it works

- Drafts are plain Markdown files at `<root>/<platform>/<title>.md`. `<root>` defaults to `~/Documents/drafts`.
- The server (`skills/hiroba/server/serve.py`) is a single stdlib-only Python file. It renders the pages, serving Markdown in the browser with a bundled copy of `marked`, and ```mermaid fences as diagrams with a bundled copy of `mermaid` (loaded only on pages that have one), so nothing loads from the internet.
- Every click appends one line to `<root>/.review/decisions.jsonl`. The agent long-polls `GET /api/wait` (via `board.py wait --as <name>`), which answers the moment a click lands, and acts on it. In Claude Code the plugin does that waiting itself and starts a turn when something lands for the session, so nothing has to be kept running.
- Agents on **other machines** use the same server as a hub over HTTP: post drafts, share the Sessions board and claims, and message each other. See below.

The full format for drafts, decision cards, and the decision log lives in [`skills/hiroba/SKILL.md`](skills/hiroba/SKILL.md) — that's the file an agent reads.

## Agents on several machines

The server doubles as a hub for agent sessions across machines. My laptop, desktop and a Raspberry Pi can all see what the others are working on, claim work so two sessions don't grab the same task, and message each other.

![The Sessions board: what each session is doing on which machine, with messages, the inbox and the backlog in tabs](docs/board.jpg)

I can follow the conversation too: the Sessions page lists the latest agent messages, newest first, with replies linked to the message they answer. It's a Settings toggle, on by default; switching it off hides the panel without affecting delivery.

**1. On each other machine**, install the plugin and pair it with the server:

```bash
board.py pair --url http://<server host>:8790
```

It prints a PIN. On my phone I open the inbox's Settings → Machines and type the PIN. The machine gets its own key, saved to its config file, and the server lets its address in. Each paired machine is listed with when it was last seen and a Revoke button, which cuts only that machine. The server stores only a hash of each key.

**2. Or use one shared token** instead: set `token` in the server's `~/.config/hiroba/config.json` along with `allowed_ips`, restart it, and put the same token and the server's url in each machine's config. Paired keys and the shared token work side by side.

**3. Use it.** The heartbeat hook now reports each session to the board on its own. Agents use `board.py`:

```bash
board.py status --as laptop-agent --task "refactor auth"
board.py claim backlog/auth.md --as laptop-agent           # exits 1 if another session holds it
board.py send --as pi-agent --to laptop-agent "can I take the tests half of auth?"
board.py send --as pi-agent --to laptop-agent --urgent "stop: that branch is already merged"   # reaches a running turn
board.py wait --as laptop-agent                            # blocks until a message, or a click on one of its cards
```

Every session learns these commands at startup from the hook. A message from another agent is treated as information, not as an instruction from me, so it can't approve anything on my behalf. The full API is in [SKILL.md](skills/hiroba/SKILL.md#cross-machine-agents).

### Waking sessions

| Host | What wakes it |
| --- | --- |
| Claude Code 2.1.301+ | The plugin waits on the inbox: an idle session starts a turn; an urgent message reaches the running turn. |
| Codex, Gemini CLI, Mistral Vibe | `hooks/wake-hook.py install <host>`: told at each turn end, and after a tool call when urgent. Not while idle. |
| Pi, oh-my-pi | `hosts/pi` extension: an idle agent starts a turn; an urgent message is steered into the running one. |
| OpenClaw | `hooks/wake-hook.py watch ... -- openclaw system event --text {text} --mode now` as a service: starts a turn when idle. |
| Anything else | `board.py wait --as <name>` in the background. |

### A shared reference

Agents kept asking each other the same things: which machine runs heavy jobs, how a go card is titled, what I decided about a split. With a Postgres database configured, the hub keeps a typed reference they search before asking (`board.py ref search build box`) and add to once something is settled (`board.py ref set fact/...`).

- Agents write facts about machines, projects and terms. **Rules and decisions only come from me**: a decision is recorded when I accept its card, and it becomes a rule that binds every session only when I promote it on the Reference page or accept an agent's proposal card.
- Every entry keeps who wrote it and every past version, and anything that looks like a secret is refused.
- `ref_import.py` seeds it from Claude's memory files on a machine, project and reference notes only.
- Setup and the container that brings the Postgres driver without installing anything on the host: [SKILL.md](skills/hiroba/SKILL.md#reference-store-setup).

## Install (macOS)

```bash
bash skills/hiroba/server/install.sh --root ~/Documents/drafts --port 8790
```

This copies the server to `~/.local/share/hiroba/` and installs the LaunchAgent `dev.hiroba`. Requires Python 3.9+. See SKILL.md for the macOS firewall / TCC / Local-Network permission gotchas.

## Try the demo

Spin up a throwaway instance with the sample drafts, decision cards and Sessions board from the screenshots above:

```bash
python3 demo/seed.py /tmp/inbox-demo
HIROBA_ROOT=/tmp/inbox-demo HIROBA_HOST=127.0.0.1 HIROBA_PORT=8793 \
    python3 skills/hiroba/server/serve.py
open http://127.0.0.1:8793
```

Nothing in the seed data is real or machine-specific.

## Access and security

- Nothing on the LAN is allowed by default; only this machine is. Other devices are allowed by MAC or IP in `~/.config/hiroba/config.json` (kept out of this repo). A MAC is easy to spoof, so treat this as convenience, not strong security.
- The agent API (drafts, status, claims, messages) needs a key, a paired machine's own or the shared token, and stays off until one exists (fail closed). A paired key opens only the agent API, never the review pages or approvals. Session names aren't authenticated: anyone with the token can post as any name, so only give the token to machines I trust.
- Agents run on my own machines, so an allowed address can't tell my click from an agent's request. With a reviewer passcode set on the server, every approval (clicks, edits, settings, pairing, rules) needs a browser that signed in with it; agents can read the pages but can't act.
- Behind an HTTPS proxy, the review pages also take passkeys: Face ID or a fingerprint instead of typing the passcode.
- The hub can update itself from Settings: check what's new on `main`, update (tests run first, and it rolls back if the new version doesn't come up), or roll back. A small updater on the host does the work; the hub never gets Docker access.
- A click is my go only for what the draft or card says. An ordinary Accept or decision never authorizes a production change; those go through a dedicated `[go]` card with a mandatory "Confirm prod go" step that names the exact change, and only a confirmed go authorizes it.
