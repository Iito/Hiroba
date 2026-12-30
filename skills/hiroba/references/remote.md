# Other machines, keys and posting a card

Read this to post a card, to work from a machine other than the hub's, or when a call is refused for its key.

One inbox server is the hub for agent sessions on every machine: they share the Sessions board and claims, message each other, and post drafts, all over HTTP. Agents on the server's own machine use the same commands.

## Setup

A machine joins with `board.py pair`, which the user starts (see `ADMIN.md`, "Connecting agent machines"). **Agents: never run `pair` on your own initiative.** It adds a machine to the user's inbox; run it only when the user asks. The hub refuses every other machine (403, even with a key) until the user turns on Settings → Machines → Other machines; that is the user's switch, never yours. With a `url` in `~/.config/hiroba/config.json` (or `HIROBA_URL`), every `board.py` command goes to that hub.

The machine's key lives in the OS secret store (the macOS Keychain, the Secret Service on Linux), not in the config file. `board.py` and the hooks add it to every call: never read, print or copy it yourself. `board.py key status` says where it lives without showing it; `board.py doctor` checks it works. `HIROBA_TOKEN` in the environment still comes first. On the hub's own machine `board.py` and the hooks send the hub's local agent key by themselves: never read or copy it. Where `board.py` finds a key, in order, is in [api.md](api.md).

**Spaces.** A hub may keep separate reference stores (spaces, such as `personal` and `work`), and each key works in one space. A machine with a key for another space lists it, and the folders each space covers, under `space_keys` in its config (the hub's own `spaces` is its policy, not this). `board.py pair --space <space>` writes it there, in the config file (mode 600) rather than the secret store; this machine's own key, `personal`'s, stays in the secret store:

```json
"space_keys": {"work": {"token": "<work key>", "paths": ["~/work", "~/Projects/acme-*"]}, "personal": {"paths": ["~/Projects"]}},
"default_space": "work"
```

`board.py` and the hooks use the key of the space whose path holds the real working folder (the deepest one), else of `default_space`, else this machine's own key (the one above). Only `personal` may use that key: any other space needs its own key, or nothing is sent. `HIROBA_TOKEN`, when set, overrides all of this with its one key. `HIROBA_SPACE` may narrow that choice (a personal folder to work), never widen it: in a work folder, `HIROBA_SPACE=personal` is refused. The session-start note says which space you are in, or that the session has no key and why; never work around that with another key. The hook exports `HIROBA_SPACE` for your own `board.py` commands, bound to your session, so you can run them from another folder; a process you start doesn't inherit it. On the hub's own machine a space's key goes to the hub only once it proved it holds the local agent key, as the local key does; otherwise nothing is sent, and the session-start note says so.

A key of any space but `personal` goes only over HTTPS or to this machine's loopback. With a plain `http://` url to another machine, `board.py` and the hooks send nothing and say so (the session-start note too), and a hub with a sealed space answers such a key over plain HTTP with 403 `this key's space is HTTPS only: set url to the https name` (once `personal` itself is sealed, every key, the shared token included). It never goes through an `http_proxy` in the clear either: if the note says so, ask the user to add the hub's address to `NO_PROXY`. Ask the user to set `url` to the hub's https name; never switch keys, never unset the proxy yourself, and never send it with curl. The personal key goes the same way once config.json has `"https_only": true`: the user may set it, and `board.py` and the hooks record it themselves when the hub says it serves that key only over HTTPS (in a reply, or in that 403). Never remove it.

Once paired, the session board, claims and messages ([sessions.md](sessions.md)) work over HTTP with the same commands. The heartbeat hook then reports to the inbox too, and the board shows the machine's name next to a remote session.

## Posting a card

On another machine, first run `board.py doctor`: it checks the config, that the hub answers, and that the key works, and says what to fix. If it says the machine has no key, the machine isn't paired; tell the user, and don't run `pair` yourself. `board.py key status` says where the key lives without showing it.

An agent on another machine (or this one) drops a card into the review queue with `board.py post`, which adds the machine's key itself:

```
python3 <skill dir>/server/board.py post <file|-> --platform <folder> --title "<title>" [--as <your id>] [--overwrite]
```

It prints `posted <path>, owner <name> (<id>)` and any `warning:` lines, and exits 1 with the hub's message on a refusal (a bad title, `a draft with that title already exists` without `--overwrite`, a refused key). Inside Claude Code it finds your id from the session without `--as`. Never read the key yourself; for a client that can't run Python, the call it makes is:

```
POST /api/draft
{ "platform": "github", "title": "Fix OOM in acme-api", "content": "<full draft body>", "as": "<your id>", "overwrite": false }
```

- `content` is the whole file, byte for byte, same format as a draft you'd write by hand (destination line, `## Draft`, platform section). It's saved to `<root>/<platform>/<title>.md`.
- `platform` defaults to `others`. In both `platform` and `title`, `/` and `:` become `-`; a leading dot, `..`, or other junk is rejected (400), never coerced into a stray folder.
- `as` is your id or name (the one you use with `board.py --as`); the answer carries `owner_id`. The inbox records you as the card's owner in `<root>/.review/owners.json`, never in the file, so the text and its sha stay exactly what you sent. The Inbox and the Sessions board show the owner, and each click on the card carries `"owner"`. Optional `sid` is your Claude Code session id. A rewrite with `overwrite` and no `as` keeps the owner. A card you write to disk yourself has no posted owner: claim it (`board.py claim`) or report it (`board.py status --card`) to own it, which gets you its clicks. Marking its findings with `board.py finding` still needs a posted card.
- The `201` reply carries `"warnings": [...]` (at most 10 plain sentences) only when the card reads differently from what you likely meant, for example an option the hub reads no button from, or a `## ` heading inside a draft. The card is saved exactly as sent; fix it and post again with `overwrite`.
- Creating a draft writes **no** `decisions.jsonl` line, it's not a reviewer decision. The new pending file just appears on the Inbox page at its next refresh.

How a call is authorized, and every other call, is in [api.md](api.md).
