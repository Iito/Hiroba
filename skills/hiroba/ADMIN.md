# Hiroba: running the hub

Installing, securing and updating the hub, and connecting machines to it. Agents writing drafts and cards, or messaging other sessions, need SKILL.md and the files it points to only; read this when the user asks to install, configure, pair or update.

`board.py doctor` checks a machine's setup end to end and says what to fix.

## Installing the server

```bash
bash ~/.claude/plugins/.../skills/hiroba/server/install.sh --root ~/Documents/drafts --port 8790
```

**Linux (a Raspberry Pi, say):** the same command installs two systemd user units: `hiroba.socket`, which holds the port, and `hiroba.service`, the process behind it. It enables "linger" so both run without a login and start at boot (if that step needs root it prints the `sudo loginctl enable-linger` line to run). The log is `~/.local/share/hiroba/serve.log`.

**Updating with agents connected:** copy the new server files and re-run `install.sh`, or just `systemctl --user restart hiroba` after a config change (`allowed_ips`, say). The socket stays open, so requests arriving during the restart wait a moment instead of failing; long-polls (`board.py wait`, `board.py inbox --wait`) are answered as the old process stops and reconnect to the new one; and `board.py` retries a dropped connection for about 5 s (never resending a message or a draft that may have landed). The first `install.sh` run that adds the socket unit stops the old process once, a second or two, because it holds the port itself. No extra packages: it finds its own addresses with `ip` and reads MACs from `/proc/net/arp`. The macOS gotchas below don't apply.

**macOS:** it copies the server's `*.py` files and its `hub/`, `static/` and `vendor/` folders to `~/.local/share/hiroba/` and installs the LaunchAgent `dev.hiroba`. It prints the URL. Requires Python 3.12 or newer (on a Mac, `brew install python@3.13`: macOS's own `/usr/bin/python3` is 3.9), standard library only: pages render Markdown in the browser with the bundled `vendor/marked.min.js` (marked 15.0.12, MIT) and ```mermaid fences with `vendor/mermaid.min.js` (mermaid 11.10.1, MIT, securityLevel strict, loaded only when a page has a diagram), so nothing loads from the internet.

**On one machine nothing else is needed.** The hub's own machine always reaches it, whatever the "Other machines" setting says (below). No token, no pairing, no hub URL: sessions get their ids from the files in the drafts folder (the heartbeat hook mints them even with the server stopped), and this machine's agents get in with a key the hub makes for them.

- **The local agent key** (0.24.0). At start the hub makes a random key if there is none, in `<root>/.review/local-agent/key`: the folder mode 700, the file mode 600, so only the user the hub runs as can read it. It is never in `config.json`, never logged and never served (no path into `.review` is). `board.py`, the hooks, the wake modules and the menu bar app send it by themselves when the hub is on this machine (no `url`, or a loopback one), reading it from the `root` in the same `config.json` (or `HIROBA_ROOT`). It counts as a paired machine's key, and never as the reviewer (with a passcode set it opens no page and no approval), **only when the request comes from this machine**: straight from loopback with no forwarding header (or, on a hub with no token and no paired machine, from one of its own addresses), or through a trusted proxy that says the client is loopback. A request from loopback that carries a forwarding header (`X-Forwarded-*`, `X-Real-IP`, `Forwarded`, `Via`...) from a proxy not in `trusted_proxies` is refused, and so is one a trusted proxy says came from another of this machine's addresses (a Docker bridge gateway is one). From anywhere else it gets 401, and it never gets anyone past `allowed_ips`. So a drafts folder synced to iCloud or another cloud, or a backup of it, doesn't expose the hub: the copy of the key in it is useless on another machine. A proxy on this host that isn't in `trusted_proxies` connects from loopback, so whoever reaches the hub through it with a copy of the key gets in: list such a proxy in `trusted_proxies`. `serve.py local-key rotate`, run as the user the hub runs as (it refuses anyone else, root included, whose new file the hub couldn't read), writes a new one; the hub reads it at once, and the agents at their next call (`board.py` reads it again after a 401).
- **No key for a squatter.** A client sends the local key only to 127.0.0.1 (a `url` of `localhost`, `*.localhost`, `127.x.x.x` or `::1` is rewritten to it: `localhost` may resolve to `::1`, where the hub doesn't listen and any local user may), and only after the listener proved it holds the key: `GET /api/local-proof?nonce=<random>` answers HMAC-SHA256 of the nonce and the port the hub was asked at under the key, to a direct, unforwarded connection from loopback only, so a program on another port can't pass the hub's answer off as its own. No client follows a redirect, on the proof or on a keyed request to this machine's hub. A program squatting on the hub's port while the hub is down can't answer, and gets nothing usable. Every keyed request follows a fresh proof (the hub can stop, and something else take its port, between two requests with no error to see); a "no" is remembered for a minute. When the proof fails, no key goes at all: not the local key, not what `pair` kept, not a `token` in `config.json` (on the hub's machine that is the hub's own shared token). `HIROBA_TOKEN`, which you set yourself, goes only after the same proof, and unproven only when this user can't read a local key to prove with. **Update the hub before the plugin**: until the hub has made its local key, or for agents running as a user who can't read it, this machine's agents get 401 (a `token` in `config.json` is no longer sent here); set `HIROBA_TOKEN` to the shared token for them, or run them as the hub's user. `board.py doctor` says when this is the case. Requests to the hub on this machine never go through `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`: board.py and the hooks bypass them, the Claude Code wake module sends every keyed request to this machine's hub, and the proof, by `curl --noproxy` with no `-L` (the engine's fetch in Claude Code 2.1.332 can't be told not to follow a redirect), the Pi extension talks to 127.0.0.1 over a plain socket (Bun's fetch follows a proxy even there), and the menu bar app uses a session with no proxy. Lookup order on every client: for the hub on this machine, after a proof, `HIROBA_TOKEN` or the local key, and nothing else; for a hub elsewhere, `HIROBA_TOKEN`, the OS secret store, a `token` left in `config.json`.
- **A hub in a container** (`install.sh --container`, `network_mode: host`) keeps it in its data folder, which the host mounts (the config folder is mounted read-only), owned by the hub's user (`HIROBA_UID`). The host's agents find it when their `config.json` has the host path of that folder as `root`, which local mode needs anyway.
- **A dev hub** answers no agent: it makes no local key, and removes one its copy of prod's cards brought along.
- **With no token and no paired machine**, an address alone still lets this machine's agents in, as before 0.24.0: a request counts only if it comes straight from one of this machine's own addresses (never from one in `trusted_proxies`), names the server by an IP address, `localhost`, or this machine's own host name (`studio`, `studio.local`, `DESKTOP-4F2K9QZ`; by name only from one of its LAN addresses, never loopback, where a proxy on this host would pass a name on), carries no forwarding header (`X-Forwarded-*`, `X-Real-IP`, `Forwarded`, `Via`, `Cf-Connecting-Ip`) and no browser header (`Origin`, `Sec-Fetch-Site`). **The moment a token is set or a machine is paired, no address is trusted**: a key-less request is refused from anywhere, this machine included, and its agents send the local key. A key that is sent and wrong is refused (401), never ignored.
- **The risk:** any process running as the hub's user can read the local key and act as any agent session (post, message, claim), as it could already by writing the drafts folder. Other users of the machine can't read it. Run agents you don't trust as another user, or on another machine.

**Access control.** The hub listens on every address (`0.0.0.0`) so its own machine reaches it by its LAN address too; who gets in is decided per request. *Security-sensitive.* Since 0.23.0 **every request is an agent with a key or the reviewer's signed-in browser**: an address alone lets no one in, so the hub can face a network you don't control.

- **This machine always reaches the hub:** by `localhost`, `127.0.0.1`, `::1`, any of its own addresses, and its own host name. No setting turns that off. With no passcode set, this machine's browser is the reviewer and needs no sign-in (the one-machine setup); once a passcode is set, it signs in like any other.
- **Other machines need Settings, Machines, Other machines.** Off (a fresh hub), every request from another machine gets 403, pages and API alike, whatever key or sign-in it carries. Pairing (`/api/pair/*`) and `/login` are shut too. The switch takes effect on the next request, with no restart. It is saved as `other_machines` in `<root>/.review/settings.json`.
- **Then a key or a sign-in.** With it on, another machine still gets nothing by its address: its **pages** need a browser signed in with the reviewer's passcode or a passkey (signed out, a page sends it to `/login` and back afterwards; an API answers 401); the **agent API** needs a key, a paired machine's or the shared token; the reads agents share with the pages (`GET /api/settings`, `/api/update`, `/api/board`, `/api/listening`, `/api/sha`, `/api/wait`, the reference) take either. A key never opens a page or an approval. Open to anyone who reaches the port: `/login` and its sign-in calls, the static files, the icons, the web app manifest and the service worker, and starting a pairing (below).
- **No passcode set: only this machine gets the pages.** Another machine's browser is told to set one (`serve.py set-passcode`); agents with a key are unaffected. Set a passcode before turning Other machines on.
- **`allowed_ips`, an optional filter in front of all of it.** Addresses or CIDR ranges in `~/.config/hiroba/config.json` (or `HIROBA_ALLOWED_IPS`, comma-separated); only those reach the hub at all, even with a sign-in or the shared token, and this machine always does. A paired machine's key still opens the agent API from any address (a changed DHCP lease), as before. Empty: no filter. Useful in front of a public server: `"allowed_ips": ["100.64.0.0/10"]` lets only your Tailscale network in. An entry that isn't an address or a range matches nothing (a list of only typos lets this machine alone in). **Until 0.22 an address on it also got in without a key or a sign-in; since 0.23.0 it only narrows.**
- **`allowed_macs` is ignored** (a MAC is spoofable, and unreadable behind a proxy or from a container). A hub that listed only MACs lets this machine alone in until `allowed_ips` lists the machines' addresses; the log says so at start, and so do Settings → Machines and `board.py doctor`. The `arp_dumps` setting is gone with it.
- **A hub that already let other machines in starts with it on**, so an update cuts nobody off: `allowed_ips` or `allowed_macs`, a `token`, `trusted_proxies`, a paired machine in `.review/devices.json`, or an explicit `"host"` other than loopback (`0.0.0.0`, `::`, a LAN address). The first start writes the choice into `settings.json`; later config changes don't flip it. A fresh hub starts off: turn it on in Settings.
- **In a container** the switch starts on (fresh or not): the Docker gateway is not this machine, so with it off even the host's own browser would be refused. With host networking (the shipped compose file) the host's requests arrive from its own addresses and need no switch.
- **Who can flip it:** this machine, or a signed-in reviewer. With a passcode set, even this machine must be signed in, like the rest of Settings. A signed-in reviewer on another machine may turn it off, which cuts that browser off; only this machine can turn it back on.
- **Exposure:** Settings → Machines and `board.py doctor` say in one line who can reach the hub and how they get in, say "Reachable from any address that reaches the port · sign-in: passcode and passkeys · agent keys: 2 paired machines · HTTPS through the proxy".
- **To pair a first machine:** turn Other machines on in Settings (on the hub's own machine), then run `board.py pair` on the other one. A `"host"` in the config (or `HIROBA_HOST`) still wins: `"host": "127.0.0.1"` keeps the hub off the network entirely. On Linux the systemd socket unit follows the same default (`ListenStream=0.0.0.0:<port>`); run `install.sh` again after changing `host`.
- A dev hub (`"dev": true`) follows the same rules, except that it answers no agent at all.

**Cross-site requests.** Every POST must be JSON, come from this inbox's own pages or a client like `board.py` (a browser `Origin`, when sent, must be this server), and name the server by an IP address, `localhost`, a `*.local` name or this machine's own host name. That stops a web page on another site, open on an allowed phone, from approving or changing anything. If you open the inbox by another name (say `http://myhub:8790`), list it in the config file: `"hostnames": ["myhub"]`, or its buttons answer 403.

**macOS gotchas** (each one shows up as a page that loads forever, or a 403):
- **Firewall:** an interpreter the firewall doesn't know gets connections silently dropped. Use a Python already in the firewall list; the installer prefers Homebrew's.
- **Documents folder (TCC):** the first request blocks until you allow "python … Documents folder". Requests hang until then.
- The log at `~/.local/share/hiroba/serve.log` shows each request's client IP. It never records a query string, nor anything after `/api/ref/`, `/api/refui/` or `/ref/`: those show as `/api/ref/-`, `/api/refui/-` and `/ref/-`, so the words searched for and the entries read stay out of it. Lookups (`board.py ref search` and `ref get`, the Reference page's search) go by POST, so their words and ids are in no URL. Writes (`ref set`, `ref verify`), entry pages (`/ref/<kind>/<id>`) and `/versions` still carry ids in URLs: the hub's log hides them, but a reverse proxy's log or a browser's history still sees them.

### Reviewer passcode

Agents run on the same machines as the reviewer's browser, so an address can't tell the reviewer's click from an agent's request. Set a passcode on the server; every page and every approval then needs a browser signed in with it, and other machines' browsers get nothing without one:

```bash
python3 serve.py set-passcode                                        # on the server; asks twice, at least 12 characters
docker exec -it hiroba python3 /app/serve.py set-passcode       # when the hub runs in the container
```

- Each browser signs in once at `/login` and gets a long-lived HttpOnly, SameSite=Lax cookie. Every page, click, edit, Settings change, pairing approval and Reference page save needs it; signed out, a page sends the browser to `/login` and back, and an API answers 401.
- **No passcode over plain HTTP from the internet:** from a public address the sign-in page shows no passcode box over plain HTTP (it links to the HTTPS name), and a passcode sent anyway (sign-in, or the one an update asks again) is refused before it is checked; sign in through the HTTPS proxy. A LAN, VPN (Tailscale's `100.64.0.0/10`) or loopback address may still use plain HTTP.
- Settings → Reviewer lists the other signed-in browsers, with Sign out for each; this browser has its own row. Setting a new passcode signs every browser out. After three wrong tries, an address waits before the next one, doubling up to 15 minutes (about 100 guesses a day); other devices are never locked out, and Settings shows every wrong try with its address.
- Only a hash is stored, in `<root>/.review/reviewer.json` (mode 600). The agent token and paired keys never count as the reviewer.
- **Agents: never set the passcode, never sign in, and never ask the user for the passcode.** The user types it themselves.
- Without a passcode, only the hub's own machine gets the pages and the approvals; Settings says to set one.
- **What the passcode can't stop.** It separates the reviewer from agents on other machines and in containers, and from this machine's agents, whose local key never counts as the reviewer. A process on the hub's own machine that can write the drafts folder can write the files behind it (the message log, the click log, `reviewer.json`) and so forge a `(verified)` message or a click. Run agents you don't trust on another machine, or as another user.

### Behind an HTTPS proxy, and passkeys

The hub can sit behind a reverse proxy such as Nginx Proxy Manager on an HTTPS name (say `https://inbox.example.com`). Two settings in the server's config:

```json
"hostnames": ["inbox.example.com"],
"trusted_proxies": ["172.17.0.2"]
```

- A proxy or tunnel on the hub's own machine (nginx, Caddy, cloudflared, `tailscale serve`, `ssh -R`) must be in `trusted_proxies` too. Its requests come from `127.0.0.1`, and the hub tells them apart from this machine's own only by their forwarding headers and the name they ask for, so leave neither out.
- `trusted_proxies` lists the proxy's exact address. Only from there does the hub believe `X-Real-IP` (the client's address, so `allowed_ips`, pairing and wrong-try waits see the real device) and `X-Forwarded-Proto`. Anyone else sending those headers is ignored. The proxy must send `X-Real-IP`: a request from it without one gets 403, or every client would look like the proxy. If you use `allowed_ips`, list the clients' addresses, not the proxy's. If the proxy's address changes, its requests are treated as another machine's.
- Over HTTPS through the proxy, the sign-in cookie is also `Secure`, and every answer carries `Strict-Transport-Security: max-age=31536000`, so the browser keeps to HTTPS for that name (no `includeSubDomains`).
- **Passkeys** work only there (browsers refuse them on plain http or a bare IP). In Settings → Passkeys on the HTTPS name, a signed-in browser adds one with the passcode plus Face ID, a fingerprint or the device PIN; `/login` then offers "Sign in with a passkey". Passkeys must verify the user every time. A failed passkey sign-in counts as a wrong try. A new passcode signs browsers out but keeps the passkeys; the passcode stays as the way back in. Needs the `cryptography` package (the container has it). **Passkey-only mode:** once a passkey exists, Settings → Passkeys can switch the hub to "Sign in with passkeys only" (confirmed with a passkey, never the passcode). The passcode's hash stays in `reviewer.json` (`"passcode_login": false`), because a hub with no passcode is open; it just no longer signs in, adds a passkey or confirms an update. The last passkey can't be removed while the mode is on. The way back in, if every passkey is lost: `python3 serve.py set-passcode` on the server (in the container `docker exec -it hiroba python3 /app/serve.py set-passcode`) sets a passcode and turns passcode sign-in on again.

### Notifications

The hub can tell the reviewer's phone or computer that a new card is waiting, with Web Push. In Settings → Notifications, a signed-in browser taps **Turn on here**. From then on, a card that lands in the inbox (any folder but `backlog/`) sends one notification, and several close together go out as one. The push carries no card text, only "Hiroba" and "1 new card" or "3 new cards", because Web Push encryption (RFC 8291) uses P-256, which a quantum computer could break on a recording made today. Once the notification arrives, the browser asks the hub for the titles over its own HTTPS connection and the sign-in it already has, and swaps in the real wording: the card's title for one (a findings card says "Findings · 2 high", a report "Report · 2 questions"), a count and the first names for several. Tapping it opens the card. If that request fails (signed out, offline), the generic notification stays. The switch **Show card titles in notifications** in the same section turns the lookup off: the browser then never asks and the hub gives no titles. It is on by default. The lookup is open only to the signed-in browser once a reviewer passcode is set; on a hub with no passcode, any process on the hub's own machine counts as the reviewer, as for every other reviewer page. Each push carries a random batch id, and a push that arrives late keeps the generic text rather than showing a newer batch's titles. Verdicts and fixes send nothing.

- Needs a secure origin: the HTTPS name above (or the page opened as `localhost`), plus the `cryptography` package (the container has it). On iPhone and iPad, add the inbox to the Home Screen first (Share → Add to Home Screen) and turn notifications on from there; iOS gives Web Push only to Home Screen apps.
- The message is encrypted for the device that subscribed (RFC 8291), so the push service (Apple, Google, Mozilla, Microsoft) carries only ciphertext, and that ciphertext holds no card text at all, not even a title. The titles come from `GET /api/push/latest`, which only the reviewer's signed-in browser can read (an agent key or a paired machine's key is refused).
- The hub only sends to those push services. `"push_hosts": ["push.example.net"]` adds another, and `"push_subject"` sets the contact URL or `mailto:` the hub signs its pushes with (default: this project's page).
- The hub's push key pair lives in `<root>/.review/vapid.json` (mode 600); the subscribed devices in `push.json`. Settings lists each device with a **Test** and a **Remove** button. A device the push service reports as gone is dropped on its own.

### Self-update and channels

A hub that runs in the container updates itself from Settings → **Hub version**, on a **channel** you choose. **Check for updates** shows what is newer, **Update to …** (or **Deploy**) installs it, **Roll back to …** goes back one version. Updating, rolling back and changing channel ask for the passcode (or a passkey) again when one is set; with no passcode and no passkey there is no one to ask, and they go through. Checking never asks. An update builds and runs what the clone's remote holds, after its tests pass (a dev hub skips them, see below): point the clone only at a repo you trust.

| Channel | What the hub runs | Moves when |
|---|---|---|
| **Releases** (default) | the newest `vX.Y.Z` tag that `main` contains, only as a fast-forward of what runs | you click **Update to …** |
| **Main** | the tip of `main` | you click it; nothing follows `main` by itself |
| **Branch** | a branch named `dev/…` (`dev/0.22`, `dev/inbox-merge`), picked on the page. Everything else is never offered or deployed: `main`, release branches, `credits`, feature branches without the prefix, pull-request refs | you click **Deploy** |

Every hub, real or dev, may choose Releases, Main or a `dev/…` branch, and every new hub starts on Releases: trying code that hasn't been released is your call. A channel change deploys nothing: it runs a check, and the page then offers the next step. To restrict a hub, list the channels it may use in the host config (`allow_channels`, or `install.sh --container --name N --allow-channels releases,main`); Releases is always allowed, so a hub can always come back, and the page lists only the allowed ones. Coming back to Releases from a commit that isn't an ancestor of the newest tag offers **Switch to vX.Y.Z**, one allowed non-fast-forward with a note that newer code may have changed data.

On Main or a branch a real (non-dev) hub runs code that hasn't been released, on your real cards, with your agents connected. So: the page asks for the passcode and says so, every page carries a strip ("MAIN · abc1234", "BRANCH name · abc1234"), the tests still run first, `.prev` and rollback still work, and when it first leaves Releases the updater copies `.review` to `<data>.before-main` (or `-branch`) beside the drafts folder (mode 700, no `update/`, links not followed); a dev hub skips that snapshot and the warning, because it only holds a copy. Coming back to a release from a commit that isn't its ancestor offers **Switch to vX.Y.Z**. A tree whose `container/compose.yml` isn't byte-identical to a released one (the newest release on `main`, or the newest the tree itself contains) is refused off Releases, because a compose file can mount any host folder; set `allow_compose_changes` in the host config to deploy one anyway. `min_base` (a tag the tree must contain) applies on Main and Branch. Deploys on Branch are limited to one per `HIROBA_APPLY_INTERVAL` seconds (default 60).

**The branch prefix.** On the Branch channel only branches whose name starts with `dev/` are listed, picked or deployed, so a branch has to be named `dev/<topic>` to be tried on a hub. The host updater enforces it: an `apply` for any other name is refused before a fetch or a docker call, and `status.json` carries `branch_prefix` so the page can say which branches are offered. The hub repeats the check (and falls back to `dev/` if the status names no valid prefix), so it holds even with an older host updater. To use another prefix, give `install.sh --container --branch-prefix next/` when creating a hub, or set `branch_prefix` in its host config (a non-empty name ending in `/`, matching `[A-Za-z0-9][A-Za-z0-9._-]{0,30}/`; an empty prefix is refused). A hand-made install without `--hub` reads `HIROBA_BRANCH_PREFIX` and can set it to `*` to mean any branch (a blank value keeps `dev/`); a hub's host config never can.

The hub itself never touches Docker. It writes `<root>/.review/update/request.json` (`id`, `action`, `sha`, `branch`, `channel`, `allow_non_ff`, `ts`, `by`); `server/updater/updater.py`, started on the host by a systemd user path unit, does the work and writes `status.json` for the page. For a release it:

1. Fetches `main` and its tags into its own clone. A hub running ahead of the newest release is offered nothing until a release passes it.
2. Runs the test files named in `updater/tests.txt` in a throwaway container (`container/Dockerfile.test`). A failure stops here; the running hub is untouched. A dev hub skips this step unless its host config sets `run_tests`.
3. Copies the running server folder to `<server>.prev`, copies the new version in (keeping `container/.env`), `docker compose up -d --build`.
4. Waits up to 90 s for `/login` to answer; if it doesn't, puts `<server>.prev` back.

#### The installer

One installer for everything. `install.sh` with no `--container` installs the non-container service as before; with `--container` it sets up a container hub and its updater:

```bash
install.sh --container [--name N] [--port P] [--dev] [--copy-from ROOT] [--src-url URL]
           [--allow-channels releases,main,branch] [--channel releases|main|branch] [--branch-prefix dev/]
install.sh --container [--name N] --remove [--yes] [--purge-data] | --adopt | --unadopt
install.sh --container [--name N] --allow-channels LIST      # a hub that exists: rewrites only that key
install.sh --updater-rollback
```

Every form takes `--dry-run`, which prints exactly what would be written and run and changes nothing. A new hub, dev or not, gets all three channels allowed and starts on Releases (`--channel` starts it elsewhere); `--dev` changes nothing about channels. The default hub is the one without `--name` and keeps today's names; a named hub derives everything from its name (the name is `[a-z0-9][a-z0-9-]{0,20}`; `default`, `test`, `updater` and anything ending `-test` are refused):

| | default | `--name dev` |
|---|---|---|
| project / container / image | `container` / `hiroba` / `hiroba:latest` | `hiroba-dev` / `hiroba-dev` / `hiroba-dev:latest` |
| server, clone, data | `~/hiroba-server`, `~/hiroba-src`, `~/drafts` | `~/hiroba-dev-server`, `~/hiroba-dev-src`, `~/drafts-dev` |
| hub config | `~/.config/hiroba` | `~/.config/hiroba-dev` |
| units | `hiroba-updater.{path,service}` | `hiroba-dev-updater.{path,service}` |
| test image | `hiroba-test` | `hiroba-dev-test` |

A named hub needs its own `--port`. Creating a hub writes the folders and the clone, deploys the newest release once, writes `container/.env`, the host config and the units, starts the container through the updater and runs `--init`. `--remove` deletes only what that hub's host config lists, keeps the drafts folder unless `--purge-data`, and refuses the default hub without `--yes`. The host updater itself is put in `~/.local/share/hiroba-updater/updater.py` and is never replaced by an older tree.

**The host config**, `~/.config/hiroba-updater/<name>.json` (folder 700, file 600, written only by `install.sh --container`, never mounted into a container): `name`, `dev`, `port`, `src`, `deploy`, `data`, `config_dir`, `project`, `container`, `image`, `test_image`, `allow_channels`, `min_base`, `copy_from`, `supplies_updater`, `git_ssh_command`, `state`, `allow_compose_changes`, `run_tests`, and optionally `branch_prefix`. `run_tests` (default: on for a real hub, off for a dev hub) decides whether a deploy runs the tests first. Paths are absolute, plain characters, and resolve inside your home folder; an unknown key or a bad value stops the updater before it runs anything. The updater passes project, container, image, dev flag, data and config folder to compose as environment from this file (compose lets the environment win over `container/.env`), so `.env` is a generated convenience for `docker compose` by hand, and the updater refuses to run if it disagrees. The state folder (`~/.local/state/hiroba-updater/<name>/`: `lock`, `channel.json`, `branch.json`, `last-apply`) is host-only too: the channel lives there.

The units are a generated pair per hub and carry no settings: `PathExists=<data>/.review/update/request.json` and `ExecStart=/usr/bin/python3 %h/.local/share/hiroba-updater/updater.py --hub <name>`. Only `install.sh` writes them; don't edit them or add drop-ins.

#### What the host believes

The hub's container can write its data folder, and on Main or Branch it runs unreleased code, so nothing in `request.json` is trusted beyond four things: an action from a fixed list; a channel name, if it is in that hub's `allow_channels`; a branch name that passes `valid_branch`, starts with the branch prefix (with a name after it), is in a fresh `ls-remote --heads` and isn't hidden; a sha equal to the tip the updater fetched itself. Paths, port, project and image names, the clone's remote, `min_base`, `copy_from`, `dev`, `allow_channels`, `branch_prefix`, `allow_compose_changes` and `run_tests` are host-only. So `allow_channels` is the real lock: a hub bug can at worst deploy a branch of the repo you already trust, after tests on a real hub, and only if you allowed that channel. To change it: `install.sh --container --name N --allow-channels releases,main`.

Before any docker call, for every hub, the updater checks that its project, container, image, test image, port, config folder, data folder, deploy folder, clone and state folder differ from those of every other registered hub (and that no folder contains another's, nor the updater's own folders), that a named hub uses none of the default names, and that `copy_from` (honoured only on a dev hub) overlaps nothing but another hub's data folder. One unreadable config file in `~/.config/hiroba-updater/` stops them all.

**Which updater code runs.** The host runs one copy of `updater.py` for every hub. It is replaced only by `install.sh`, run by you, or by the updater itself after it deploys a verified release tag (`vX.Y.Z`, merged in `origin/main`, higher than the installed version) to a hub that is on Releases, has `supplies_updater: true` and came up healthy. That file is taken with `git show <tag>:…` from the hub's clone, kept as `updater.py.prev`, and `install.sh --updater-rollback` puts the previous one back and stops that release being promoted again. A hub on Main or Branch never supplies host code, and the copy that was just deployed is never run on the host: the refresh after a switch runs the host copy. Dev hubs get `supplies_updater: false` (their clone may point at a fork); the cost is that an updater change can't be tried on a dev hub.

#### A second hub for trying a branch (dev)

A second hub on the same machine, for trying a branch of the repo on a copy of the real hub's cards: `install.sh --container --name dev --port 8791 --dev --copy-from ~/drafts`. Its Settings → **Hub version** lists the repo's branches, **Deploy** puts the chosen one on dev, and **Copy prod's cards again** refreshes the copy (offered on any channel of a dev hub that has a copy source). Only a click deploys. The real hub is never written to. A dev hub deploys without running the tests: it is there to try code that may not pass yet, and holds only a copy of the cards. The health check and the automatic rollback still apply, and `"run_tests": true` in its host config brings the tests back. It does hold a copy of your real cards, though: for a branch that changes who gets in, wait for CI to pass before deploying it. Dev is separate from channel: any hub can be on any allowed channel, and a new dev hub starts on Releases like any other.

What dev is: `"dev": true` in its hub config. It answers no agent (no token, no paired keys, no same-machine rule: agent calls get 403), pairs nothing, sends no push, and every page carries an orange DEV strip with the branch and commit. It has its own port, container, image, compose project, server folder, drafts folder, config folder, clone, units and passcode. Nothing of the real hub's is shared except the build lock.

What the copy takes from the real hub's drafts folder, with `rsync --delete --safe-links`, before the new hub starts, and again on **Copy prod's cards again**: the cards, `state.json`, `decisions.jsonl`, `findings.jsonl`, owners, settings, versions. What it never takes (and never deletes on the dev side): `reviewer.json` (passcode and sessions), `devices.json`, `push.json` and `vapid.json`, `polls.json`, `update/` (a copied `request.json` would start the dev updater), a local `reference.sqlite3`, `.watch_cursor` and `*.tmp`. The real folder is only the source: no hard links, nothing removed from it, and the updater refuses folders that contain each other.

Sample cards: a dev hub also starts with one `SAMPLE - ...` card of each kind (Slack, GitHub and email drafts, a decision, a three-question decision, a `[go]`, a `[done]`, a findings card, two reports, a backlog item), shipped in `dev_samples/`, so a UI change can be checked on every kind. They are copied over the drafts folder at every start, reset to pending, and nothing happens on any click; no other file is touched, and a normal hub never gets them.

Read-only reference: give dev a Postgres role that can only `SELECT` and set `"database_url"` to it in `~/.config/hiroba-dev/config.json`. A dev hub opens the reference without creating tables or seeding rules, browses and searches it, and answers every save with 403 "The reference is read-only on this hub." The grants are the barrier, not the hub. With the default SQLite store the copy leaves `reference.sqlite3` out, so dev starts with an empty reference.

What the installer doesn't do for dev:

1. A read-only database role, if the real hub uses Postgres: `CREATE ROLE hiroba_ro LOGIN PASSWORD '...' NOSUPERUSER NOCREATEDB NOCREATEROLE CONNECTION LIMIT 5; GRANT CONNECT ON DATABASE hiroba TO hiroba_ro;`, then in that database `GRANT USAGE ON SCHEMA public TO hiroba_ro; REVOKE CREATE ON SCHEMA public FROM hiroba_ro; GRANT SELECT ON ALL TABLES IN SCHEMA public TO hiroba_ro; ALTER DEFAULT PRIVILEGES FOR ROLE hiroba IN SCHEMA public GRANT SELECT ON TABLES TO hiroba_ro;`. Check `pg_hba.conf` lets the role in.
2. Its hub config, `~/.config/hiroba-dev/config.json` (mode 600; the installer writes `port` and `dev`): add `"hostnames": ["dev.inbox.example.com"]`, `"trusted_proxies": [...same as the real hub]`, `"allowed_ips": [...same]`, `"database_url": "postgresql://hiroba_ro:...@127.0.0.1:5432/hiroba"`, and no `token`.
3. A name, a proxy host and a certificate for the dev hub, the way the real hub's were made; a firewall rule only for the proxy. Then set its own passcode: `docker exec -it hiroba-dev python3 /app/serve.py set-passcode`. `reviewer.json` is never copied, because dev runs code you haven't released yet.

Passkeys are per hostname (the passkey's relying party is the name in the address bar), so on the dev name you sign in with the dev passcode once and add a dev passkey in Settings → Passkeys; the phone then holds one per name. Cookies are per host as well, so the real hub's sign-in is never sent to dev.

Every image build (the test image, `compose up --build`) takes the build lock (`HIROBA_BUILD_LOCK`, default `~/.cache/hiroba-build.lock`) that every updater on the machine shares, so two never build at once on a small machine. The test runs themselves are outside it, and a rollback waits for it at most `HIROBA_ROLLBACK_LOCK_WAIT` seconds (default 120) and then restores without it. The copy's restart is `up -d --no-build`: it never builds, so if the dev image is missing it fails and says so (deploy a branch instead). The updater lists only `refs/heads/*` of the repo that start with the branch prefix (never pull-request refs), checks every branch name again, and fetches only the chosen branch by an explicit refspec. Branch code runs in a host-networked container as the hub's user: on a dev hub it can read the dev folder and the read-only database password; on a real hub, everything that hub can. Deploy only branches of a repo you trust.

A private fork fetched with a read-only deploy key: put `git_ssh_command` in the hub's host config (the installer writes it from a unit's `GIT_SSH_COMMAND` when it adopts one).

#### An existing hand-made install

The unit files from before still work: `updater.py` without `--hub` reads the environment (`HIROBA_SRC`, `HIROBA_DEPLOY`, `HIROBA_DATA`, `HIROBA_TRACK`, `HIROBA_MIN_BASE`, `HIROBA_COPY_FROM`, `HIROBA_HEALTH`, `HIROBA_UPDATER_STATE`, `HIROBA_TEST_IMAGE`, `GIT_SSH_COMMAND`) exactly as it did, and has no channels. Its unit copies the deployed `updater.py` before each run, so on `HIROBA_TRACK=main` the copy of the updater that runs is the deployed one; adopting closes that.

`install.sh --container [--name N] --adopt` turns one such hub into a registered one without touching Docker. Run it with `--dry-run` first. It takes the updater's lock (and refuses while an update runs), reads the unit's environment and drop-ins and `container/.env`, refuses if they disagree about the drafts folder or name something unsafe, writes the host config with the values it found (the current channel from `HIROBA_TRACK`, which stays as it was; `allow_channels` is all three; a dev hub gets `supplies_updater: false`; the existing state folder is kept), copies the old units and drop-ins to `~/.config/hiroba-updater/backup-<date>-<name>/`, installs the host updater, rewrites the two units under the same names, removes the drop-ins, reloads systemd and restarts the path unit. `--unadopt` restores the backed-up files byte for byte and removes the host config. Afterwards `python3 ~/.local/share/hiroba-updater/updater.py --hub N --init` refreshes the page's status.

The non-container service install has no channels: this hub runs as a service, so update it with `git pull` and `install.sh`.

### Reference store setup

On by default: the hub keeps the reference in one SQLite file, `<root>/.review/reference.sqlite3` (mode 600), stdlib only, with nothing to set up. Search ranks words in Python, the same way on every backend, which is plenty for one person's reference (hundreds or a few thousand entries).

`"database_url"` in the server's `~/.config/hiroba/config.json` (or `HIROBA_DATABASE_URL`) picks something else:

- `"off"`: no reference store; `/api/ref` answers 503 and the Reference page says it's off.
- `"sqlite:/path/to/file.sqlite3"`: SQLite somewhere else.
- `"postgresql://hiroba:<password>@127.0.0.1:5432/hiroba"`: Postgres, for a hub several machines lean on. A search there ranks like SQLite's: since 0.24.0 the hub no longer uses Postgres' text search or `pg_trgm` for it.

For Postgres:

1. A database and a role that owns it (not a superuser): `CREATE ROLE hiroba LOGIN PASSWORD '...'; CREATE DATABASE hiroba OWNER hiroba;`. The hub creates its tables and the `pg_trgm` extension (trusted, so the owner may) on first use. Keep the config file at mode 600: the url holds the password.
2. The driver: `psycopg` (v3). Where nothing may be installed on the host, run the hub in the container instead of the systemd/launchd service: stop and disable the service, write `printf "HIROBA_UID=%s\nHIROBA_GID=%s\n" $(id -u) $(id -g) > server/container/.env`, then `docker compose -f server/container/compose.yml up -d --build` from the skill folder. It uses host networking, so the allowlist still sees real client addresses and a Postgres on 127.0.0.1 is reachable. A container restart drops connections for 2-3 s (no socket handover); board.py retries for 5 s.

Switching backends starts an empty store; nothing is copied across.

The Reference page (`/ref`) searches, edits, retires, restores old versions, and turns a decision into a rule. What you save there is yours: it's the one place, with accepting a proposal card, where rules come from.

The hub seeds three default rules (`server/default_rules.json`) the first time the store opens: route a question to the session that owns its subject, check a session exists before messaging it, and put findings on a card. Each is added only if its id never existed in the store, so a default you edit becomes yours, and one you retire on the Reference page stays gone across restarts. The same text is in SKILL.md under "Default rules", which agents read; a test keeps the two identical.

### Spaces

A space is a reference store of its own, with a list of the spaces it may read. Without `"spaces"` in the server's config the hub has one store, as it always had, and nothing below applies. To keep work knowledge apart from personal knowledge:

```json
"spaces": {
  "personal": {},
  "work": {"name": "Work", "reads": ["personal"]}
}
```

- `personal` is the base: the store the hub already has, unchanged. It reads no other space.
- A space id is lowercase letters, digits and dashes (at most 31). `reads` lists the spaces it may read; the hub follows them through (a space reading `work` reads `personal` too), and refuses a circle.
- Each other space gets its own store: with SQLite the file `<root>/.review/reference.sqlite3.<space>` next to the base one, with Postgres the schema `hiroba_<space>` in the same database (the role needs CREATE on the database). `database_url` and `schema` in a space put it elsewhere; two spaces never share a store.
- `"encrypted": true` on a space, or an `"encryption"` block, stops the hub at start: this version can't encrypt the store yet, and it won't keep in the clear what you asked to seal.
- The hub checks the whole block when it starts and refuses to start on anything it can't follow, saying what to fix. The config folder is mounted read-only in the container, so the running hub can't widen its own policy.

**Keys carry a space.** `board.py pair --space work` asks for a work key; Settings → Machines shows the space each request asks for and each paired machine's space, and the PIN form has a list to approve it as asked or pick another. One machine may hold a key per space: re-pairing replaces only the key of the same name, address and space. The shared token, and this machine without a key, are `personal`. A key whose space you later remove from the config opens nothing in the reference.

### Session pages

Each session has a page at `/board/<id>`, linked from its card on the board and from ids in messages. It shows the summary the agent wrote (or a line built from counters, marked "auto"), what the session is doing now, a details table (agent and version, model, effort, permission mode, machine and OS, directory, times, Hiroba client), a box to message it, and a timeline of its own history, newest first. The page is as open as `/board`: any allowed device can read it, so the table includes the permission mode, which tells that device which sessions run unguarded. Two things are gated: with a reviewer passcode set, message text in the timeline shows only to the signed-in reviewer (others see sender, recipient and time), and the compose box is the reviewer's, as everywhere. Details come from the host's hooks and show "not reported" where a host can't say; a value an agent reports about itself is tagged as such, field by field, and never replaces one a hook reported. A report with no `via` counts as the agent's own, and `via: "hook"` is only the client's label: the hub does not verify it, so anyone holding a key can send it. History starts when a hub is upgraded and is deleted with the session after `session_forget_days`. The hub never sends prompts, transcript text, environment or tokens to the page, and calls no model.

### Wait-time metrics

The hub logs how long things wait, so the numbers have a history before teams exist. One append-only file, `<root>/.review/metrics.jsonl`, one JSON line per event: `{"ts", "ev", ...}` with ids, card paths, shas, action and state names, session ids, line numbers and times. Never a note, a message's text, a card's text, a token, a prompt or a passcode: the writer keeps only a fixed list of field names, and a value that comes from a request (a click's action and sha, a claim's key) is written only when it is a known action, a real sha or a card path. Writing never fails or slows a request: nothing is fsynced, and an error drops the line and prints one warning per process to the hub's log. Past 20 MB the file moves to `metrics.jsonl.1` and starts again, so it takes at most about 40 MB; the move happens under the session registry's file lock, which the hub and every local `board.py` share. The lock is tried once and never waited for: when it is busy the line goes to the full file and a later write rotates. Settings → Features → **Wait-time metrics** (on by default) turns the logging off; what is already logged can still be read.

What is logged, and where the hub sees it:

- `click.pickup`, `msg.pickup`: a session's poll cursor passed a click or a message for it (`/api/wait`, `/api/inbox`). The cursor a session sends is the last line it handled, so this is when it had handled the item and polled again. Each item once per session; a broadcast once per session that reads it. A session's first cursor after its first poll, or after `polls.json` was reset, logs nothing: when it read those lines is unknown.
- `card.post` (posted over `POST /api/draft`, exact), `card.seen` (a version the hub found in the folder before anything else logged it, within 20 s; after a restart such a version can be logged as seen again, and the reader keeps the earliest), `card.view` (the reviewer opened the card's page, once per version; the Inbox list is not a view), `card.gone` (the folder scan found the file gone, with its last sha and the last action on that path, which can belong to an earlier card of the same name; an upper bound, up to 20 s late). The scan skips dot folders and keeps a card it can't read this time.
- `click.stale`, `click.refused`: a click the hub refused because the card changed since the page loaded, or already had an answer.
- `session.state` (a heartbeat's working, idle, waiting or ended changed, at the heartbeat's own time; a local heartbeat file is read every 20 s, a remote one as it arrives; `forgotten` when the hub drops the session) and `session.blocker` (set or cleared, never its text).
- `claim.taken`, `claim.refused`, `claim.released`, `claim.expired` (at the claim's own expiry; a claim file that ran out before the hub started is not logged by the scan). A claim on a card names the card, and its release or expiry still does once the card file is gone (the claim file keeps `is_card`); any other claim key is free text, so only a hash of it (`key`) is written, salted with a random secret made once in `.review/metrics.salt` (mode 600): one key keeps one hash on a hub, and a short key can't be found by hashing guesses. Claims and blockers are logged by `board.py`'s core, so a local `board.py` writes them too.
- `listen.none`, `listen.back`: a stretch with no agent waiting for clicks, the Inbox's "No agent is listening" banner. `hub.start`, `hub.stop`.

`board.py metrics [--days 30] [--json]`, or `GET /api/metrics?days=N` (N from 1 to 3650), reports count, median and p90 of:

- card posted to first view and to first click (also per action);
- click to the first agent pickup, counting only clicks that were picked up, plus how many clicks since logging began were not (`not_picked_up`). That count includes clicks only a nameless watcher (`board.py wait` without `--as`, watch.sh) saw, which have no session cursor, and Reopen clicks; message to its addressee's pickup, and a broadcast to each reader;
- Accept or a pick to the card gone; Ask or Not now with a reason to the card's next version;
- rounds: the versions posted between one final click on a card (Accept, a pick, Reject, a plain Not now, Mark read) and the next, and the share of rounds with a Reject or an update request;
- clicks the hub refused, and views of a version rewritten before any click on it;
- the time each session spent blocked and waiting on you. A stretch ends when the blocker is cleared or the state changes, when the session ends or is forgotten, or `session_forget_days` after the session's last logged state change (only changes are logged, so this counts from that change, not from its last heartbeat). A blocker ends with its session; if the session resumes with the same blocker unchanged, nothing new is logged and that time is not counted. Sessions with nothing in the window are left out;
- time with no agent listening.

Only the signed-in reviewer or a program on the hub's own machine (a direct connection, no proxy or forwarding header) may read it; an agent key is refused, and a dev hub answers no program, only its signed-in reviewer. "Posted" is the first time the hub knew a version: older versions come from `versions.jsonl`, which records a version when a page first showed it, so card to click works for the past, and everything else starts with the upgrade (`metrics_from`, the log's first line). A dev hub's copy of prod's cards brings `metrics.jsonl` along: the copy's exclude list lives in the updater, which a feature change doesn't touch.

## Connecting agent machines

**Pair each agent machine** (the easy way). On the machine, with this plugin installed (and Settings → Machines → **Other machines** turned on, on the hub, or the hub answers 403):

```bash
python3 <skill dir>/server/board.py pair --url http://<server host>:8790 [--name <machine>] [--space <space>]
```

It prints a PIN and waits. The user opens the inbox's **Settings → Machines** in a signed-in browser and types the PIN. The machine then gets a key of its own: the url goes in its `~/.config/hiroba/config.json` (mode 600), the key in the OS secret store, never in that file. Nothing to copy by hand.

- Typing the PIN, not clicking the request, is the approval: it proves the request is the one on the user's screen. The page never shows the PIN. A pairing request needs no key (a new machine has none yet), so it is the one call a stranger can make: it starts only from a private address (the LAN, a VPN) or one `allowed_ips` lists, never from the internet; requests are capped at 5, one per address, an address may ask once every 30 s, and each expires after 10 minutes. Don't approve one you didn't start.
- The server keeps only a hash of each key, in `<root>/.review/devices.json`. Settings → Machines lists each machine with its last-seen time and a **Revoke** button, which cuts only that machine.
- A paired key opens the agent API from any address (a changed DHCP lease), even outside `allowed_ips`, but never the review pages or approvals.
- **Agents: never run `pair` on your own initiative.** It adds a machine to the user's inbox; run it only when the user asks.

**Where the key lives** (since 0.24.0). One key per hub, under the service `dev.hiroba.agent-key` with the hub url as the account (`http://jerry.local:8790`: scheme and host in lower case, no trailing slash). A key per space will later be the account `<url>#<space>`.

| Machine | Where `pair` keeps the key |
|---|---|
| macOS | the login Keychain, a generic password written and read through `/usr/bin/security`, so neither `board.py` nor the hooks nor the menu bar app ever show a Keychain prompt. The key goes to `security` on its stdin, never on a command line. |
| Linux with a desktop session | the Secret Service (GNOME Keyring, KWallet) through `secret-tool`: install `libsecret-tools` (Debian, Ubuntu, Raspberry Pi OS) or `libsecret` (Fedora, Arch). It needs a session bus (`DBUS_SESSION_BUS_ADDRESS`) and an unlocked keyring. |
| Linux with no Secret Service (a headless box) | nowhere, by default: `pair` refuses before it asks the hub, and says what to install. `pair --key-file` keeps the key in `agent-keys.json` next to `config.json` (plain text, mode 600, never in `config.json` itself); `board.py doctor` warns about it. |
| Windows | `config.json` as before (mode 600): Hiroba has no Windows store support yet. |

- Every reader looks in the same order. For a hub elsewhere: `HIROBA_TOKEN`, the store and the key file, a `token` left in `config.json`. For the hub on this machine (no `url`, or a loopback one): only after it proved it holds the local agent key, `HIROBA_TOKEN` or that local key; never the store or `config.json`'s token. That's `board.py`, the heartbeat and wake hooks, the Claude Code wake module, the Pi extension and the menu bar app. The store is read once per hook run that reports to the hub (about 15 ms on a Mac), at most once a minute in the long-lived ones, and nothing is cached on disk.
- **A machine paired before 0.24.0** keeps working with its key in `config.json`; `board.py doctor` warns. `board.py key migrate` moves it into the store (or `--key-file`) and takes it out of the file, keeping every other field. `board.py key status` says where the key lives, never what it is; `board.py key forget` removes it from this machine (revoke the machine in Settings → Machines too).
- `HIROBA_KEYSTORE=off` leaves the OS store out of a process (CI, tests): `pair` then needs `--key-file`.
- In the hub's own `config.json`, `token` is the hub's shared token: `key migrate`, `key forget` and `pair` leave it alone. A config counts as the hub's when it has no `url`, has a setting only the hub reads (`trusted_proxies`, `hostnames`, `allowed_ips`, `host`, `database_url`, `dev`...), has a `root` holding a hub's `.review` folder, or has a `url` that names this machine (loopback, its host name, or a name or address that resolves to one of its addresses).
- `pair` checks the store before it asks the hub: it writes, reads back and deletes a throwaway key, so a locked or broken keyring is found before a key is handed out. Reads give up after 2 seconds (a hook has 5 in all) and then count as no key; writes may take longer.

**Or a shared token** (the original way, still supported alongside paired keys): set `token` in the server's `~/.config/hiroba/config.json` (or `HIROBA_TOKEN`), turn on Other machines (see "Access control" above), restart the server, and put `{ "url": "http://<server host>:8790", "token": "<the same token>" }` in each agent machine's config, then run `board.py key migrate` there to move the token into the secret store. With neither a token nor any paired machine, every agent endpoint answers `401` (fail closed).

With a `url` set (or `HIROBA_URL`), every `board.py` command goes to that server and nothing is written locally, and the heartbeat hook posts each state change to it in the background (it never slows a turn, and never sends prompt text).
