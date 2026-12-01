# Hiroba: running the hub

Installing, securing and updating the hub, and connecting machines to it. Agents writing drafts and cards, or messaging other sessions, need SKILL.md only; read this when the user asks to install, configure, pair or update.

`board.py doctor` checks a machine's setup end to end and says what to fix.

## Installing the server

```bash
bash ~/.claude/plugins/.../skills/hiroba/server/install.sh --root ~/Documents/drafts --port 8790
```

**Linux (a Raspberry Pi, say):** the same command installs two systemd user units: `hiroba.socket`, which holds the port, and `hiroba.service`, the process behind it. It enables "linger" so both run without a login and start at boot (if that step needs root it prints the `sudo loginctl enable-linger` line to run). The log is `~/.local/share/hiroba/serve.log`.

**Updating with agents connected:** copy the new server files and re-run `install.sh`, or just `systemctl --user restart hiroba` after a config change (the allowlist, say). The socket stays open, so requests arriving during the restart wait a moment instead of failing; long-polls (`board.py wait`, `board.py inbox --wait`) are answered as the old process stops and reconnect to the new one; and `board.py` retries a dropped connection for about 5 s (never resending a message or a draft that may have landed). The first `install.sh` run that adds the socket unit stops the old process once, a second or two, because it holds the port itself. No extra packages: it finds its own addresses with `ip` and reads MACs from `/proc/net/arp`. The macOS gotchas below don't apply.

**macOS:** it copies the server's `*.py` files and its `hub/`, `static/` and `vendor/` folders to `~/.local/share/hiroba/` and installs the LaunchAgent `dev.hiroba`. It prints the URL. Requires Python 3.9+, standard library only: pages render Markdown in the browser with the bundled `vendor/marked.min.js` (marked 15.0.12, MIT) and ```mermaid fences with `vendor/mermaid.min.js` (mermaid 11.10.1, MIT, securityLevel strict, loaded only when a page has a diagram), so nothing loads from the internet.

**On one machine nothing else is needed.** No token, no pairing, no hub URL: sessions get their ids from the files in the drafts folder (the heartbeat hook mints them even with the server stopped), and `board.py send` and `inbox` work from this machine without a key as long as the hub has no token and no machine is paired. A request counts only if it comes straight from one of this machine's own addresses, names the server by an IP address or `localhost`, carries no forwarding header (`X-Forwarded-*`, `X-Real-IP`, `Forwarded`, `Via`, `Cf-Connecting-Ip`) and no browser header (`Origin`, `Sec-Fetch-Site`). The moment a token is set or a machine is paired, the agent API is fail-closed again.

**Access control.** Nothing on the LAN is allowed by default; only this machine is. Until something lets other machines in (an allowlist, a token, a paired machine, a trusted proxy), the server listens on `127.0.0.1` only; then on every address. To pair a first machine, set `"host": "0.0.0.0"` in the config and restart (on Linux, run `install.sh` again so the socket unit follows). Allow devices in `~/.config/hiroba/config.json`, kept out of any repo:

```json
{ "allowed_macs": ["aa:bb:cc:dd:ee:ff"], "allowed_ips": [], "arp_dumps": [] }
```

Or use the env vars `HIROBA_ALLOWED_MACS` / `HIROBA_ALLOWED_IPS` (comma-separated). Use a phone's **fixed** private Wi-Fi address, not a rotating one. A MAC is easy to spoof, so this is convenience, not strong security. Restart after a change with `launchctl kickstart -k gui/$(id -u)/dev.hiroba`.

**Cross-site requests.** Every POST must be JSON, come from this inbox's own pages or a client like `board.py` (a browser `Origin`, when sent, must be this server), and name the server by an IP address, `localhost` or a `*.local` name. That stops a web page on another site, open on an allowed phone, from approving or changing anything. If you open the inbox by another name (say `http://myhub:8790`), list it in the config file: `"hostnames": ["myhub"]`, or its buttons answer 403.

**macOS gotchas** (each one shows up as a page that loads forever, or a 403):
- **Firewall:** an interpreter the firewall doesn't know gets connections silently dropped. Use a Python already in the firewall list; the installer prefers Homebrew's.
- **Documents folder (TCC):** the first request blocks until you allow "python … Documents folder". Requests hang until then.
- **Local Network:** reading MACs from the ARP table needs Local Network permission for that Python. Newer macOS hides the table from a launchd-run Python entirely; then run `arp -an > <file>` every minute from a process that has the permission and list that file in `arp_dumps`. Until it's granted, the log shows `mac=?` and MAC rules can't match. Allow it in System Settings → Privacy & Security → Local Network, or use `allowed_ips` meanwhile.
- The log at `~/.local/share/hiroba/serve.log` shows each request's client IP and MAC.

### Reviewer passcode

Agents run on the same machines as the reviewer's browser, so an allowed address alone can't tell the reviewer's click from an agent's request. Set a passcode on the server and approvals need it:

```bash
python3 serve.py set-passcode                                        # on the server; asks twice, at least 12 characters
docker exec -it hiroba python3 /app/serve.py set-passcode       # when the hub runs in the container
```

- Each browser signs in once at `/login` and gets a long-lived HttpOnly, SameSite=Strict cookie. Clicks, edits, Settings, pairing approvals and Reference page saves then need it; without it they answer 401. Pages stay readable from allowed devices, with a banner linking to `/login`.
- Settings → Reviewer lists the other signed-in browsers, with Sign out for each; this browser has its own row. Setting a new passcode signs every browser out. After three wrong tries, an address waits before the next one, doubling up to 15 minutes (about 100 guesses a day); other devices are never locked out, and Settings shows every wrong try with its address.
- Only a hash is stored, in `<root>/.review/reviewer.json` (mode 600). The agent token and paired keys never count as the reviewer.
- **Agents: never set the passcode, never sign in, and never ask the user for the passcode.** The user types it themselves.
- Without a passcode, everything works as before, and Settings warns that approvals aren't protected.
- **What the passcode can't stop.** It separates the reviewer from agents on other machines and in containers. A process on the hub's own machine that can write the drafts folder can write the files behind it (the message log, the click log, `reviewer.json`) and so forge a `(verified)` message or a click. Run agents you don't trust on another machine, or as another user.

### Behind an HTTPS proxy, and passkeys

The hub can sit behind a reverse proxy such as Nginx Proxy Manager on an HTTPS name (say `https://inbox.example.com`). Two settings in the server's config:

```json
"hostnames": ["inbox.example.com"],
"trusted_proxies": ["172.17.0.2"]
```

- A proxy or tunnel on the hub's own machine (nginx, Caddy, cloudflared, `tailscale serve`, `ssh -R`) must be in `trusted_proxies` too. Its requests come from `127.0.0.1`, and the hub tells them apart from this machine's own only by their forwarding headers and the name they ask for, so leave neither out.
- `trusted_proxies` lists the proxy's exact address. Only from there does the hub believe `X-Real-IP` (the client's address, so the allowlist, pairing and wrong-try waits see the real device) and `X-Forwarded-Proto`. Anyone else sending those headers is ignored. Don't add the proxy to `allowed_ips`: that would let every device the proxy forwards through. If the proxy's address changes, its requests get 403 until the setting is updated.
- Over HTTPS through the proxy, the sign-in cookie is also `Secure`.
- **Passkeys** work only there (browsers refuse them on plain http or a bare IP). In Settings → Passkeys on the HTTPS name, a signed-in browser adds one with the passcode plus Face ID, a fingerprint or the device PIN; `/login` then offers "Sign in with a passkey". Passkeys must verify the user every time. A failed passkey sign-in counts as a wrong try. A new passcode signs browsers out but keeps the passkeys; the passcode stays as the way back in. Needs the `cryptography` package (the container has it). **Passkey-only mode:** once a passkey exists, Settings → Passkeys can switch the hub to "Sign in with passkeys only" (confirmed with a passkey, never the passcode). The passcode's hash stays in `reviewer.json` (`"passcode_login": false`), because a hub with no passcode is open; it just no longer signs in, adds a passkey or confirms an update. The last passkey can't be removed while the mode is on. The way back in, if every passkey is lost: `python3 serve.py set-passcode` on the server (in the container `docker exec -it hiroba python3 /app/serve.py set-passcode`) sets a passcode and turns passcode sign-in on again.

### Notifications

The hub can tell the reviewer's phone or computer that a new card is waiting, with Web Push. In Settings → Notifications, a signed-in browser taps **Turn on here**. From then on, a card that lands in the inbox (any folder but `backlog/`) sends one notification, and several close together go out as one ("3 new cards"). Tapping it opens the card. A findings card says "Findings" ("Findings · 2 high" when some are high severity) and a report says "Report" ("Report · 2 questions"). Verdicts and fixes send nothing.

- Needs a secure origin: the HTTPS name above (or the page opened as `localhost`), plus the `cryptography` package (the container has it). On iPhone and iPad, add the inbox to the Home Screen first (Share → Add to Home Screen) and turn notifications on from there; iOS gives Web Push only to Home Screen apps.
- The message is encrypted for the device that subscribed (RFC 8291), so the push service (Apple, Google, Mozilla, Microsoft) carries only ciphertext. It holds the card's title, never its text.
- The hub only sends to those push services. `"push_hosts": ["push.example.net"]` adds another, and `"push_subject"` sets the contact URL or `mailto:` the hub signs its pushes with (default: this project's page).
- The hub's push key pair lives in `<root>/.review/vapid.json` (mode 600); the subscribed devices in `push.json`. Settings lists each device with a **Test** and a **Remove** button. A device the push service reports as gone is dropped on its own.

### Self-update

When the hub runs in the container, the user can update it from Settings → **Hub version**: **Check for updates** shows the newest release, **Update to …** installs it, **Roll back to …** goes back one version. A release is a `vX.Y.Z` tag on `main`; untagged pushes are never offered. Updating or rolling back asks for the passcode (or a passkey) again; checking doesn't. Needs a reviewer passcode set. An update builds and runs what the clone's remote tagged, after its tests pass: point the clone only at a repo you trust.

The hub itself never touches Docker. It writes `<root>/.review/update/request.json`; `server/updater/updater.py`, started on the host by a systemd user path unit, does the work and writes `status.json` for the page:

1. Fetch `main` and its tags into its own clone. Only the highest `vX.Y.Z` tag that `main` contains is deployed, and only as a fast-forward of what runs (a rewritten `main` needs a hand deploy). A hub running ahead of the newest release is offered nothing until a release passes it. To follow every push to `main` instead, set `HIROBA_TRACK=main` in the drop-in below.
2. Run `tests/test_hiroba.py`, `tests/test_hiroba_ids.py`, `tests/test_reference_store.py` and `tests/test_webpush.py` in a throwaway container (`container/Dockerfile.test`). A failure stops here; the running hub is untouched.
3. Copy the running server folder to `<server>.prev`, copy the new version in (keeping `container/.env`), `docker compose up -d --build`.
4. Wait up to 90 s for `/login` to answer; if it doesn't, put `<server>.prev` back.

One-time setup on the server (as the user that runs the container, with linger on):

```bash
git clone https://github.com/Iito/hiroba.git ~/hiroba-src                   # or your fork; no key needed
git -C ~/hiroba-src rev-parse v0.15.0^{commit} > ~/hiroba-server/.deployed   # the release the running copy is exactly
mkdir -p ~/.config/systemd/user && cp ~/hiroba-server/updater/hiroba-updater.{path,service} ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now hiroba-updater.path
python3 ~/hiroba-server/updater/updater.py --init                               # first status for the page
```

If the clone isn't `~/hiroba-src`, or it is a private fork fetched with a read-only deploy key, add a drop-in (`systemctl --user edit hiroba-updater.service`):

```ini
[Service]
Environment=HIROBA_SRC=%h/my-hiroba
Environment="GIT_SSH_COMMAND=ssh -i %h/.ssh/hiroba_deploy -o IdentitiesOnly=yes -o BatchMode=yes"
```

### Dev channel

A second hub, on the same machine, for trying a branch of the repo on a copy of the real hub's cards. Settings → **Hub version** on the dev hub lists the repo's branches, **Deploy** puts the chosen one on dev after its tests pass, and **Copy prod's cards again** refreshes the copy. Only a click deploys: dev never follows a branch by itself. The real hub is never written to.

What dev is: `"dev": true` in its config. It answers no agent (no token, no paired keys, no same-machine rule: agent calls get 403), pairs nothing, sends no push, and every page carries an orange DEV strip with the branch and commit. It has its own port, container, image, compose project, server folder, drafts folder, config folder, clone, updater units and passcode. Nothing of the real hub's is shared except the build lock.

What the copy takes from the real hub's drafts folder, with `rsync --delete --safe-links`, after the tests pass and before the new hub starts, and again on **Copy prod's cards again**: the cards, `state.json`, `decisions.jsonl`, `findings.jsonl`, owners, settings, versions. What it never takes (and never deletes on the dev side): `reviewer.json` (passcode and sessions), `devices.json`, `push.json` and `vapid.json`, `polls.json`, `update/` (a copied `request.json` would start the dev updater), a local `reference.sqlite3`, `.watch_cursor` and `*.tmp`. The real folder is only the source: no hard links, nothing removed from it, and the updater refuses folders that contain each other.

Sample cards: a dev hub also starts with one `SAMPLE - ...` card of each kind (Slack, GitHub and email drafts, a decision, a three-question decision, a `[go]`, a `[done]`, a findings card, two reports, a backlog item), shipped in `dev_samples/`, so a UI change can be checked on every kind. They are copied over the drafts folder at every start (the deploy and the card copy both restart the hub), reset to pending, and nothing happens on any click; no other file is touched, and a normal hub never gets them.

Read-only reference: give dev a Postgres role that can only `SELECT` and set `"database_url"` to it. A dev hub opens the reference without creating tables or seeding rules, browses and searches it, and answers every save with 403 "The reference is read-only on this hub." The grants are the barrier, not the hub. With the default SQLite store the copy leaves `reference.sqlite3` out, so dev starts with an empty reference.

Setup, next to a working hub (every name below is a placeholder; none is shared with the real hub):

1. A read-only database role, if the real hub uses Postgres: `CREATE ROLE hiroba_ro LOGIN PASSWORD '...' NOSUPERUSER NOCREATEDB NOCREATEROLE CONNECTION LIMIT 5; GRANT CONNECT ON DATABASE hiroba TO hiroba_ro;`, then in that database `GRANT USAGE ON SCHEMA public TO hiroba_ro; REVOKE CREATE ON SCHEMA public FROM hiroba_ro; GRANT SELECT ON ALL TABLES IN SCHEMA public TO hiroba_ro; ALTER DEFAULT PRIVILEGES FOR ROLE hiroba IN SCHEMA public GRANT SELECT ON TABLES TO hiroba_ro;`. Check `pg_hba.conf` lets the role in.
2. Its own clone and server folder: `git clone <repo> ~/hiroba-dev-src`, then copy `skills/hiroba/server` of a release that has the dev channel to `~/hiroba-dev-server` and deploy it by hand once. Its `container/.env` must keep it off the real hub:
   ```
   COMPOSE_PROJECT_NAME=hiroba-dev
   HIROBA_NAME=hiroba-dev
   HIROBA_IMAGE=hiroba-dev:latest
   HIROBA_DEV=1
   HIROBA_DATA=/home/<you>/drafts-dev
   HIROBA_CONFIG_DIR=/home/<you>/.config/hiroba-dev
   HIROBA_UID=...   HIROBA_GID=...
   ```
   Without the project name a dev `up` would replace the real container. The updater doesn't take that on trust: in branch mode, before any `docker` call, it reads this file (the updater's own environment wins, as in compose) and refuses the request, touching nothing, unless `COMPOSE_PROJECT_NAME` is not `container`, `HIROBA_NAME` is not `hiroba`, `HIROBA_IMAGE` is not `hiroba:latest`, `HIROBA_DEV` is `1`, `HIROBA_CONFIG_DIR` is not `~/.config/hiroba` and `HIROBA_DATA` is the updater's `HIROBA_DATA`. It also refuses if its deploy folder is the real hub's (`HIROBA_PROD_DEPLOY`, default `~/hiroba-server`) or the drafts folder overlaps it, and it passes `-p <project>` on every compose call. Prod's calls pass `-p` too (its `COMPOSE_PROJECT_NAME` if set, else `container`).
   Needs Docker Compose v2.3.3 or later (the compose file's top-level `name:`); check `docker compose version`.
3. Its config, `~/.config/hiroba-dev/config.json` (mode 600), with its own port and no `token`: `{"port": 8791, "host": "0.0.0.0", "dev": true, "hostnames": ["dev.inbox.example.com"], "trusted_proxies": [...same as the real hub], "allowed_ips": [...same], "database_url": "postgresql://hiroba_ro:...@127.0.0.1:5432/hiroba"}`. Make the first copy by hand with the rsync line above (the excludes matter), then start it.
4. Its updater, as user units (copy the real ones and rename them `hiroba-dev-updater.{path,service}`; the path unit watches `%h/drafts-dev/.review/update/request.json`). The service copies the updater from the real hub's deploy, so the only code that runs on the host outside a container is released code (the cost: an updater change can't be tried on dev):
   ```ini
   ExecStartPre=/bin/cp %h/hiroba-server/updater/updater.py %h/.cache/hiroba-dev-updater.py
   ExecStart=/usr/bin/python3 %h/.cache/hiroba-dev-updater.py
   Environment=HIROBA_SRC=%h/hiroba-dev-src HIROBA_DEPLOY=%h/hiroba-dev-server HIROBA_DATA=%h/drafts-dev
   Environment=HIROBA_TRACK=branch HIROBA_HEALTH=http://127.0.0.1:8791/login HIROBA_COPY_FROM=%h/drafts
   Environment=HIROBA_MIN_BASE=v0.20.0 HIROBA_UPDATER_STATE=%h/.cache/hiroba-dev-updater HIROBA_TEST_IMAGE=hiroba-dev-test
   ```
   `HIROBA_MIN_BASE` is the first release that has the dev channel (v0.20.0): a branch that doesn't contain it (so has the old fixed container name) is refused. Enable the path unit and run the updater once with `--init`.
5. A name, a proxy host and a certificate for the dev hub, the way the real hub's were made; a firewall rule only for the proxy. Then set its own passcode: `docker exec -it hiroba-dev python3 /app/serve.py set-passcode`. `reviewer.json` is never copied, because dev runs code you haven't released yet.

Passkeys are per hostname (the passkey's relying party is the name in the address bar), so on the dev name you sign in with the dev passcode once and add a dev passkey in Settings → Passkeys; the phone then holds one per name. Cookies are per host as well, so the real hub's sign-in is never sent to dev.

Every image build (the test image, `compose up --build`) takes the build lock (`HIROBA_BUILD_LOCK`, default `~/.cache/hiroba-build.lock`) that the real updater takes too, so the two never build at once on a small machine. The test runs themselves are outside it, and a rollback waits for it at most `HIROBA_ROLLBACK_LOCK_WAIT` seconds (default 120) and then restores without it. The copy's restart is `up -d --no-build`: it never builds, so if the dev image is missing it fails and says so (deploy a branch instead). Branch deploys are limited to one per `HIROBA_APPLY_INTERVAL` seconds (default 60); a request inside that window is refused with the wait. The copy leaves `polls.json` out, so a click copied from the real hub shows on dev as not picked up. The updater lists only `refs/heads/*` of the repo (never pull-request refs), checks every branch name again, and fetches only the chosen branch by an explicit refspec. Branch code runs in a host-networked container as the dev user: it can read the dev folder and the read-only database password. Deploy only branches of a repo you trust.

Removal: `systemctl --user disable --now hiroba-dev-updater.path`; `docker compose -f container/compose.yml down` in `~/hiroba-dev-server`; `docker rmi hiroba-dev:latest hiroba-dev-test`; delete `~/hiroba-dev-server{,.prev}`, `~/hiroba-dev-src`, `~/drafts-dev`, `~/.config/hiroba-dev`, `~/.cache/hiroba-dev-updater`, the two unit files, the proxy host, DNS record and firewall rule; `DROP OWNED BY hiroba_ro; DROP ROLE hiroba_ro;`. The real hub is untouched.

### Reference store setup

On by default: the hub keeps the reference in one SQLite file, `<root>/.review/reference.sqlite3` (mode 600), stdlib only, with nothing to set up. Search ranks words in Python, which is plenty for one person's reference (hundreds or a few thousand entries).

`"database_url"` in the server's `~/.config/hiroba/config.json` (or `HIROBA_DATABASE_URL`) picks something else:

- `"off"`: no reference store; `/api/ref` answers 503 and the Reference page says it's off.
- `"sqlite:/path/to/file.sqlite3"`: SQLite somewhere else.
- `"postgresql://hiroba:<password>@127.0.0.1:5432/hiroba"`: Postgres, with real text search and fuzzy ids (`pg_trgm`), for a hub several machines lean on.

For Postgres:

1. A database and a role that owns it (not a superuser): `CREATE ROLE hiroba LOGIN PASSWORD '...'; CREATE DATABASE hiroba OWNER hiroba;`. The hub creates its tables and the `pg_trgm` extension (trusted, so the owner may) on first use. Keep the config file at mode 600: the url holds the password.
2. The driver: `psycopg` (v3). Where nothing may be installed on the host, run the hub in the container instead of the systemd/launchd service: stop and disable the service, write `printf "HIROBA_UID=%s\nHIROBA_GID=%s\n" $(id -u) $(id -g) > server/container/.env`, then `docker compose -f server/container/compose.yml up -d --build` from the skill folder. It uses host networking, so the allowlist still sees real client addresses and a Postgres on 127.0.0.1 is reachable. A container restart drops connections for 2-3 s (no socket handover); board.py retries for 5 s.

Switching backends starts an empty store; nothing is copied across.

The Reference page (`/ref`) searches, edits, retires, restores old versions, and turns a decision into a rule. What you save there is yours: it's the one place, with accepting a proposal card, where rules come from.

The hub seeds three default rules (`server/default_rules.json`) the first time the store opens: route a question to the session that owns its subject, check a session exists before messaging it, and put findings on a card. Each is added only if its id never existed in the store, so a default you edit becomes yours, and one you retire on the Reference page stays gone across restarts. The same text is in SKILL.md under "Default rules", which agents read; a test keeps the two identical.

### Session pages

Each session has a page at `/board/<id>`, linked from its card on the board and from ids in messages. It shows the summary the agent wrote (or a line built from counters, marked "auto"), what the session is doing now, a details table (agent and version, model, effort, permission mode, machine and OS, directory, times, Hiroba client), a box to message it, and a timeline of its own history, newest first. The page is as open as `/board`: any allowed device can read it, so the table includes the permission mode, which tells that device which sessions run unguarded. Two things are gated: with a reviewer passcode set, message text in the timeline shows only to the signed-in reviewer (others see sender, recipient and time), and the compose box is the reviewer's, as everywhere. Details come from the host's hooks and show "not reported" where a host can't say; a value an agent reports about itself is tagged as such, field by field, and never replaces one a hook reported. A report with no `via` counts as the agent's own, and `via: "hook"` is only the client's label: the hub does not verify it, so anyone holding a key can send it. History starts when a hub is upgraded and is deleted with the session after `session_forget_days`. The hub never sends prompts, transcript text, environment or tokens to the page, and calls no model.

## Connecting agent machines

**Pair each agent machine** (the easy way). On the machine, with this plugin installed:

```bash
python3 <skill dir>/server/board.py pair --url http://<server host>:8790 [--name <machine>]
```

It prints a PIN and waits. The user opens the inbox's **Settings → Machines** on any device that's already allowed and types the PIN. The machine then gets a key of its own, saved with the url in its `~/.config/hiroba/config.json` (mode 600), and its address joins the allowlist. Nothing to copy by hand.

- Typing the PIN, not clicking the request, is the approval: it proves the request is the one on the user's screen. The page never shows the PIN. A pairing request needs no allowlist (a new machine isn't on it yet), so any LAN device can start one; requests are capped at 5, one per machine, and expire after 10 minutes. Don't approve one you didn't start.
- The server keeps only a hash of each key, in `<root>/.review/devices.json`. Settings → Machines lists each machine with its last-seen time and a **Revoke** button, which cuts only that machine.
- A paired key also opens the agent API from a new address (a changed DHCP lease), but never the review pages or approvals.
- **Agents: never run `pair` on your own initiative.** It adds a machine to the user's inbox; run it only when the user asks.

**Or a shared token** (the original way, still supported alongside paired keys): set `token` in the server's `~/.config/hiroba/config.json` (or `HIROBA_TOKEN`), allow each machine by IP or MAC (`allowed_ips` / `allowed_macs`, see "Access control" above), restart the server, and put `{ "url": "http://<server host>:8790", "token": "<the same token>" }` in each agent machine's config. With neither a token nor any paired machine, every agent endpoint answers `401` (fail closed).

With a `url` set (or `HIROBA_URL`), every `board.py` command goes to that server and nothing is written locally, and the heartbeat hook posts each state change to it in the background (it never slows a turn, and never sends prompt text).
