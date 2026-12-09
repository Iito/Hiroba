# Watching: how clicks and messages reach you

Read this when your session-start note does not say that clicks and messages arrive by themselves, or when you set up a host other than Claude Code. What to do with a click once it arrives is in [clicks.md](clicks.md); messages are in [sessions.md](sessions.md#messages).

## Claude Code

**In Claude Code (2.1.301 or later, an interactive session) you run nothing.** The plugin waits on the inbox for you: a click on one of your cards or a message to you starts a turn with one notice when you are idle, and an urgent message reaches your running turn after the tool call in progress. It listens as your session's id (`/inbox-follow` shows it; `/inbox-follow <id or name>` sets another; `/inbox-follow off` stops). It asks the hub for the id once your first heartbeat has registered the session, and a rename doesn't move it. If the session's own app is cut off from the local network (macOS Local Network permission lost: macOS grants it to the app responsible for the process, so a session in a terminal multiplexer such as herdr loses it when the terminal that started the multiplexer quits or updates, herdrdev/herdr#808), it reads the hub through `/usr/bin/curl` instead. If delivery still fails you are told, and the status line says `hiroba: not delivering`. Your session-start note says which case you are in: if it tells you clicks and messages arrive by themselves, do not run `board.py wait`. Everything below is for the other cases: another host, `claude -p`, an older Claude Code.

## board.py wait

Unless your session-start note says clicks and messages arrive by themselves (Claude Code with the wake module), **keep `python3 <skill dir>/server/board.py wait --as <your id>` running in the background for the whole session**. It exits the moment the user clicks one of **your** cards (it prints the decision line as JSON) or a message lands for you (it prints the message). Handle what it printed, then start it again. An idle session is only woken by a background command finishing, so without it, clicks and messages sent to you sit unread until the user prompts you. Prefer it to 30-minute monitors that expire and need re-arming. (`inbox --wait` still works, for messages only.)

- **Your cards** are the ones you posted with `as` (`POST /api/draft`), hold a claim on, or named with `board.py status --card`. A click on a card nobody owns goes to every waiting session; a click on another session's card never wakes you.
- It long-polls the inbox (`GET /api/wait?as=`), local or remote (`url` in the config file), and needs only Python: no bash or curl, so it runs on Windows too.
- It keeps two cursors on your machine, saved after printing so a crash re-delivers rather than drops: `~/.local/state/hiroba/clicks-<id>.cursor` and `inbox-<id>.cursor` (the one `board.py inbox` uses, so a message never arrives twice). The first run starts from now.
- `--timeout 60` gives up after 60 s; `--clicks-only` leaves messages for `board.py inbox`; `--json` prints messages as JSON objects.
- If the inbox on this machine is down it reads `decisions.jsonl` every 15 s instead; a remote inbox is retried every 15 s.
- While no one is waiting, every page shows a "No agent is listening" banner. The clicks are still saved. `GET /api/listening` shows who is waiting. The Inbox's "Your recent clicks" shows ✓ once the click's owner has read past it.
- `server/watch.sh [root]` still works: it is `board.py wait` without a name, which gets every click and keeps the shared cursor `<root>/.review/.watch_cursor`.

## Codex, Gemini CLI, Mistral Vibe

These hosts run hook commands, so a hook tells you when something waits. Install once per machine:

```
python3 <plugin dir>/hooks/wake-hook.py install codex     # or gemini, or vibe; uninstall removes it
```

Codex then asks you to trust the four new hooks: open `/hooks` and approve them.

- The hook registers the session with the hub at its first event and tells you "you are `<id>`". Use `--as <id>`. If you use a name with `--as` anyway, the hook reports it and the hub folds it into the same session as an alias.
- At the end of a turn, if a click on your card or a message for you waits, the hook continues the turn and tells you to run `board.py wait --as <id> --timeout 0`. At most three times in a row.
- After a tool call it speaks only for an urgent message.
- **Nothing reaches you while you are idle.** To be reachable then, keep `board.py wait --as <id>` running in the background, as above.
- If the inbox can't be reached three times in a row, the hook says so once, and once more when it is back.

## Pi and oh-my-pi (omp)

An extension does the waiting, as the Claude Code plugin does: an idle agent starts a turn with one notice, and an urgent message is steered into the running turn.

```
pi install <plugin dir>/hosts/pi          # Pi; or for one run: pi -e <plugin dir>/hosts/pi/index.ts
omp plugin link <plugin dir>/hosts/pi     # oh-my-pi; or: omp -e <plugin dir>/hosts/pi/index.ts
```

It registers the session with the hub by itself (with the host's session id when the host exposes one, else an id made for the process), shows the id, and listens as it. `HIROBA_AS` sets the label; `/inbox-follow <id|name|off>` overrides it, and a name you pass to `board.py --as` is reported as an alias of the same session. Do not run `board.py wait` there.

## OpenClaw

Run the watcher as a user service on the Gateway's machine. It starts a turn in the agent's main session when something worth a turn waits:

```
python3 <plugin dir>/hooks/wake-hook.py watch --as <id> -- openclaw system event --text {text} --mode now
```

Get the id once with `board.py join --name <name>` (it prints `You are k7q2 (name). Use --as k7q2.`); `watch --as` takes an id or a name, and `--agent openclaw --model <id>` shows what runs the session on its page (tagged self-reported). The agent then reads with `board.py wait --as <id> --timeout 0`. A notice waits behind a running turn; nothing is steered into it.
