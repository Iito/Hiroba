"""Settings and shared constants of the hub: where the files are, what the config says, the locks.
Imported first by everything else (config -> net -> ...), so it imports none of the hub's own code.
TOKEN, HOST_NAMES, TRUSTED_PROXIES, DATABASE_URL and REF_ASYNC are assigned through this module by
tests, so every reader says config.TOKEN rather than importing the name."""
import ipaddress
import json
import os
import re
import threading
from pathlib import Path

# Headers on the inbox's own HTML pages. frame-ancestors + X-Frame-Options stop clickjacking; the
# rest keeps a page (or a snippet injected into one, e.g. through a diagram) from reaching off-origin.
# script-src keeps 'unsafe-inline': the pages carry inline <script> blocks and ~70 inline event
# handlers (onclick=, onsubmit=, ...), which a nonce does not cover, so a nonce would mean rewriting
# the whole UI to addEventListener. The mermaid bundle loads from 'self' (/_static/), no external origin.
HTML_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
            "object-src 'none'; form-action 'self'")

CONFIG_FILE = Path(os.environ.get("HIROBA_CONFIG", "~/.config/hiroba/config.json")).expanduser()
try:
    _cfg = json.loads(CONFIG_FILE.read_text())
except (OSError, ValueError):
    _cfg = {}


def _setting(name: str, default):
    return os.environ.get("HIROBA_" + name.upper()) or _cfg.get(name, default)


def _flag(value) -> bool:
    """A setting that is on: true, 1, yes or on, as a JSON value or an environment string."""
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _set(value) -> set:
    items = value.split(",") if isinstance(value, str) else (value or [])
    return {i.strip().lower() for i in items if i.strip()}


ROOT = Path(_setting("root", "~/Documents/drafts")).expanduser().resolve()
PORT = int(_setting("port", 8790))


def _networks(value) -> list:
    """allowed_ips as networks. An entry that isn't an address or a CIDR range matches nothing, so a typo narrows
    the filter instead of dropping it (a list of only typos lets this machine alone in)."""
    out = []
    for item in sorted(_set(value)):
        try:
            out.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            out.append(None)
    return out


# Who gets in is a key (agents) or a sign-in (the reviewer's browser), never an address alone (0.23.0). allowed_ips is
# an optional filter in front of both: only these addresses or CIDR ranges (the LAN's, a VPN's) reach the hub at
# all; this machine always does, and a paired machine's key still opens the agent API from anywhere, as in 0.22.
# Empty: no filter. Until 0.22 it also let an address in without a key or a sign-in; now it only narrows.
# allowed_macs is gone (a MAC is spoofable and unreadable behind a proxy): a config that relied on it alone gets the
# narrowest filter, this machine only, until allowed_ips lists the machines' addresses.
ALLOW_FROM = _networks(_setting("allowed_ips", []))
LEGACY_ALLOWLIST = ["allowed_macs"] if _setting("allowed_macs", []) else []
if LEGACY_ALLOWLIST and not ALLOW_FROM:
    ALLOW_FROM = [None]


def allowed_from(ip: str) -> bool:
    """Whether allowed_ips lets this address in (always, when it lists nothing)."""
    if not ALLOW_FROM:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(n is not None and addr.version == n.version and addr in n for n in ALLOW_FROM)

# Bearer token for the write API (POST /api/draft). Unset => the endpoint is disabled (fail closed),
# so a misconfigured server never exposes an open write path. Generate with `openssl rand -hex 32`.
TOKEN = _setting("token", "")
# The address to listen on: every address, so this machine reaches the hub by its LAN address and its
# own name too. Whether other machines get in is the "Other machines" setting (hub/settings.py, lan_open),
# checked on every request, not the listen address. An explicit "host" (or HIROBA_HOST) wins.
HOST_EXPLICIT = str(_setting("host", "") or "").strip()
HOST = HOST_EXPLICIT or "0.0.0.0"

# A dev hub (a branch under test, beside the real one). Read as config.DEV. It is quiet by construction:
# no agent API (no token, paired key or same-machine rule opens it), no pairing, no push, and its pages
# say DEV everywhere. A hub with its copy of someone's cards must never answer for the real one.
DEV = _flag(_setting("dev", False))
DEV_AGENT_MSG = "dev hub: agents talk to prod"
# The reference store is only read: no schema setup, no seeding, every write refused with a 403. For a database
# reached with a SELECT-only role. Implied by dev. A function, not a constant: tests and callers turn DEV on later.
DB_READ_ONLY = _flag(_setting("database_read_only", False))


def read_only() -> bool:
    return DEV or DB_READ_ONLY

BOARD_LOCK = threading.Lock()
# Shutdown: set on SIGTERM so long-polls answer at once and their clients reconnect to the next process.
STOPPING = threading.Event()
ACTIVE = [0]  # requests being handled, so a stop can let them finish
ACTIVE_LOCK = threading.Lock()
# Extra host names this inbox is reached by, beyond IP addresses, localhost and *.local (see local_host).
HOST_NAMES = _set(_setting("hostnames", []))
# Reverse proxies (by exact address) whose X-Real-IP and X-Forwarded-Proto headers are believed, e.g.
# Nginx Proxy Manager's container address. Anyone else sending those headers is ignored, so a device
# can't claim another's address. If the proxy's address changes, its requests fail closed (403).
TRUSTED_PROXIES = _set(_setting("trusted_proxies", []))

REVIEW = ROOT / ".review"
STATE = REVIEW / "state.json"
DECISIONS = REVIEW / "decisions.jsonl"
LOCK = threading.Lock()
CLICKS = ("accepted", "rejected", "refresh", "chose", "dismissed", "verdict", "read")
# Actions an agent is woken for. "asked" carries a question: on the whole card it sets the card aside as "waiting" until
# the agent rewrites it (store.record), unless the card holds an answer for that version; "reopened"
# puts a set-aside or waiting card back to pending. "edited" is left out: it only waits for a decision on the new sha.
# "verdict" is a ruling on one finding of a findings/ card (with an item); "read" marks a report read.
SIGNAL = CLICKS + ("asked", "reopened")
# Clicks that tell the agent to act on the card. One per version: a retry replays it, any other click is refused until
# the card is reopened (store.record).
APPROVALS = ("accepted", "chose")
# Sessions blocked in /api/wait; a click wakes them at once instead of waiting for a poll.
CLICK = threading.Condition()
LISTENERS: dict = {}  # session id (or an anonymous waiter's label) -> {"active": n, "ts": last seen}
# Notified on every click and every message: /api/wait?as= sleeps on it, so one long-poll wakes for either.
WAKE = threading.Condition()
# The shared cursor of a nameless `board.py wait` (watch.sh): a line count of decisions.jsonl. Named waits are in polls.json.
WATCH_CURSOR = _setting("watch_cursor", ".watch_cursor")

# Platforms a draft can go to: folder -> (label, color, preview format, on by default).
# Formats: "slack" (mrkdwn, static/preview.js), "markdown" (GitHub-flavoured), "whatsapp", "email" (Gmail / Outlook / Apple Mail frames), "text".
# The inbox never sends anything itself; the agent sends through whatever the Settings page says.
PLATFORM_DEFS = {
    "slack": ("Slack", "#611f69", "slack", True),
    "github": ("GitHub", "#57606a", "markdown", True),
    "linear": ("Linear", "#5e6ad2", "markdown", True),
    "jira": ("Jira", "#0052cc", "markdown", False),
    "teams": ("Microsoft Teams", "#4b53bc", "markdown", False),
    "whatsapp": ("WhatsApp", "#128c7e", "whatsapp", False),
    "email": ("Email", "#c5221f", "email", False),
    "others": ("Other", "#6e7781", "text", True),
}
FALLBACK_PLATFORM = "others"  # where a draft with no platform lands, so it can't be removed
# Folders that aren't platforms: the inbox's own queues.
SYSTEM_FOLDERS = {"decisions": ("Decisions", "#bf8700"), "backlog": ("Backlog", "#1a7f37"),
                  "findings": ("Findings", "#cf222e"), "reports": ("Reports", "#0969da")}
# System folders added after platforms could already be named the same: a user platform keyed so keeps
# its label and color (and is logged once); a new one is refused.
LATE_FOLDERS = ("findings", "reports")
FORMATS = ("slack", "markdown", "whatsapp", "email", "text")
# A folder nobody configured still gets a stable color of its own, picked from its name.
AUTO_COLORS = ("#0e7490", "#7c3aed", "#b45309", "#be185d", "#15803d", "#1d4ed8", "#a16207", "#9333ea")
PLATFORM_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}){1,2}$")

_req = threading.local()  # per request: whether the reviewer is signed in, for page()

DATABASE_URL = _setting("database_url", "sqlite")
REF_ASYNC = True  # tests switch it off to see the write before the click returns

# ---------- spaces: separate reference stores, and which may read which (opt-in) ----------
# A space is a named reference store with a list of spaces it may read (hub/refs.py's SpaceView is the gate). The
# policy lives here, in the server's config.json, beside database_url: an admin decision, in a file the container
# mounts read-only, so the running hub can't widen it. No "spaces" key: one implicit space, the base, exactly as
# before. A space with "encrypted": true has a sealed store (ref_sealed.py), and needs the "encryption" block, which
# names where the hub gets its master key; a policy the hub can't follow stops it, so a store the admin asked to seal
# is never written in the clear.
BASE_SPACE = "personal"
SPACE_ID = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
PG_SCHEMA = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
SPACE_FIELDS = {"name", "reads", "encrypted", "database_url", "schema"}
# board.py's own keys for a space (its key and the folders it covers) belong in "space_keys", never in the policy.
CLIENT_SPACE_FIELDS = {"token", "paths"}


def _space_loc(sid: str, sp: dict, hub_url: str) -> tuple:
    """Where a space's store lives, to refuse two spaces on one store: ("sqlite", path), ("pg", dsn, schema),
    ("memory", space) or ("off",). A first check on what the config says; hub/refs.py checks again what each store
    turns out to be when it opens (the same file, the same table), since two names can reach one store."""
    url = sp.get("database_url") or hub_url
    own = bool(sp.get("database_url"))
    if not url or url == "off":
        return ("off",)
    if url == "memory:":
        return ("memory", sid)
    if url == "sqlite" or url.startswith("sqlite:"):
        path = url[len("sqlite:"):] if url.startswith("sqlite:") else ""
        path = str(Path(path).expanduser()) if path else str(ROOT / ".review" / "reference.sqlite3")
        return ("sqlite", os.path.realpath(path if own or sid == BASE_SPACE else f"{path}.{sid}"))  # ../ and symlinks resolved
    schema = sp.get("schema") or ("" if own or sid == BASE_SPACE else "hiroba_" + sid.replace("-", "_"))
    return ("pg", url, schema)


def _same_loc(a: tuple, b: tuple) -> bool:
    """Whether two locations are one store as far as the config can tell: Postgres urls compared by host, port and
    database (not by their options), with no schema meaning public."""
    if a[0] != b[0] or a[0] != "pg":
        return a == b and a != ("off",)
    import urllib.parse
    where = lambda u: (lambda x: ((x.hostname or "").lower(), x.port or 5432, x.path.strip("/")))(urllib.parse.urlsplit(u))
    try:
        return where(a[1]) == where(b[1]) and (a[2] or "public") == (b[2] or "public")
    except ValueError:
        return False


# Schemas a space may never use: public is the base space's own, the others are Postgres' (a schema named like the
# connecting role is refused when the store opens: Postgres searches it first by default).
PG_RESERVED = re.compile(r"^(?:public|information_schema|pg_.*)$")


ENCRYPTION_FIELDS = {"key", "hub"}
KEYCHAIN_SPEC = re.compile(r"^keychain:(?:[A-Za-z0-9._][A-Za-z0-9._-]{0,63})?$")  # refcrypt.KEYCHAIN_ACCOUNT, or none
HUB_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,20}$")  # the host updater's name for a hub (updater.valid_hub_name)


def parse_encryption(raw) -> dict:
    """The "encryption" block, checked: {} when there is none, else {"key": the key source, "hub": name}. The key source
    is a unix socket on Linux ("socket:/config/key/mk.sock": the host's socket unit; 32 bytes are the key, none means
    locked) or the macOS Keychain ("keychain:"); refcrypt.source_from_spec reads it. "hub", optional, is the host's
    name for this hub (install.sh --container --name), only for what the locked hub tells you to run."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("\"encryption\" must be an object, e.g. {\"key\": \"socket:/config/key/mk.sock\"}")
    extra = set(raw) - ENCRYPTION_FIELDS
    if extra:
        raise ValueError(f"encryption: unknown setting {', '.join(sorted(extra))} (it takes key and hub)")
    key = raw.get("key")
    if not isinstance(key, str) or not (key.startswith("socket:/") or KEYCHAIN_SPEC.match(key)):
        raise ValueError("encryption.key: \"socket:/absolute/path\", the unix socket that hands the hub its master key, "
                         "or \"keychain:\" for the macOS Keychain")
    hub = raw.get("hub")
    if hub is not None and not (isinstance(hub, str) and HUB_NAME.match(hub)):
        raise ValueError("encryption.hub: the hub's name on its host (lower-case letters, digits and -)")
    return {"key": key, **({"hub": hub} if hub else {})}


def parse_spaces(raw, encryption=None, hub_url: str = "sqlite", card_space=None) -> dict:
    """The "spaces" block of config.json, checked: {} when there is none, else {"spaces": {id: {...}}, "card_space": id}.
    Each space gets "closure": itself, then every space it may read, nearest first (reads order, depth first), and
    "encrypted". Raises ValueError with what to fix: the hub refuses to start rather than guess at a policy."""
    enc = parse_encryption(encryption)
    if raw is None:
        if card_space is not None:
            raise ValueError("\"card_space\" is set but \"spaces\" isn't: card_space names one of the spaces")
        return {}
    if not isinstance(raw, dict) or not raw:
        raise ValueError("\"spaces\" must be an object of spaces, e.g. {\"personal\": {}, \"work\": {\"reads\": [\"personal\"]}}")
    spaces = {}
    for sid, sp in raw.items():
        if not isinstance(sid, str) or not SPACE_ID.match(sid):
            raise ValueError(f"space id {sid!r}: lowercase letters, digits and dashes, starting with a letter, at most 31")
        if sp is None:
            sp = {}
        if not isinstance(sp, dict):
            raise ValueError(f"space {sid}: must be an object")
        if set(sp) & CLIENT_SPACE_FIELDS:
            raise ValueError(f"space {sid}: {' and '.join(sorted(set(sp) & CLIENT_SPACE_FIELDS))} belong to an agent "
                             "machine's \"space_keys\", not to the hub's \"spaces\" policy")
        extra = set(sp) - SPACE_FIELDS
        if extra:
            raise ValueError(f"space {sid}: unknown setting {', '.join(sorted(extra))} "
                             f"(a space takes {', '.join(sorted(SPACE_FIELDS))})")
        if sp.get("encrypted") is not None and not isinstance(sp["encrypted"], bool):  # (1 and 0 are not true and false)
            raise ValueError(f"space {sid}: \"encrypted\" is true or false, not {json.dumps(sp['encrypted'])}")
        if sp.get("encrypted") and not enc:
            raise ValueError(f"space {sid} is \"encrypted\", but the config has no \"encryption\" block naming where the "
                             "hub gets its key, e.g. \"encryption\": {\"key\": \"socket:/run/hiroba/key.sock\"}")
        name = sp.get("name", sid)
        if not isinstance(name, str) or not name.strip() or len(name) > 60:
            raise ValueError(f"space {sid}: name is 1-60 characters")
        reads = sp.get("reads", [])
        if not isinstance(reads, list) or not all(isinstance(r, str) for r in reads):
            raise ValueError(f"space {sid}: reads is a list of space ids")
        for k in ("database_url", "schema"):
            if sp.get(k) is not None and (not isinstance(sp[k], str) or not sp[k].strip()):
                raise ValueError(f"space {sid}: {k} is a string")
        if sp.get("schema") is not None and not PG_SCHEMA.match(sp["schema"]):
            raise ValueError(f"space {sid}: schema is a Postgres name: lowercase letters, digits and _")
        if sp.get("schema") is not None and PG_RESERVED.match(sp["schema"]):
            raise ValueError(f"space {sid}: schema {sp['schema']} is the base space's or Postgres' own; pick another name")
        spaces[sid] = {"id": sid, "name": name.strip(), "reads": list(dict.fromkeys(reads)),
                       "database_url": sp.get("database_url") or "", "schema": sp.get("schema") or "",
                       "encrypted": sp.get("encrypted") is True}
    if BASE_SPACE not in spaces:
        raise ValueError(f"\"spaces\" needs \"{BASE_SPACE}\", the base space: the store this hub has always had")
    base = spaces[BASE_SPACE]
    if base["reads"]:
        raise ValueError(f"space {BASE_SPACE} is the base: it reads no other space")
    if base["database_url"] or base["schema"]:
        raise ValueError(f"space {BASE_SPACE} is the hub's own store: set database_url at the top level, not in the space")
    for sid, sp in spaces.items():
        for r in sp["reads"]:
            if r == sid:
                raise ValueError(f"space {sid} lists itself in reads")
            if r not in spaces:
                raise ValueError(f"space {sid} reads {r}, which isn't in \"spaces\"")
        if sp["schema"] and (sp["database_url"] or hub_url).startswith(("sqlite", "memory:")):
            raise ValueError(f"space {sid}: schema is for a Postgres store")

    def closure(sid: str, path: tuple) -> list:
        out = []
        for r in spaces[sid]["reads"]:
            if r in path:
                raise ValueError("spaces can't read in a circle: " + " -> ".join((*path, r)))
            for x in [r, *closure(r, (*path, r))]:
                if x not in out:
                    out.append(x)
        return out
    for sid, sp in spaces.items():
        sp["closure"] = tuple([sid, *[x for x in closure(sid, (sid,)) if x != sid]])
    seen = []
    for sid, sp in spaces.items():
        loc = _space_loc(sid, sp, hub_url)
        other = next((o for l_, o in seen if _same_loc(l_, loc)), None)
        if other:
            raise ValueError(f"spaces {other} and {sid} would share one store: give {sid} its own database_url or schema")
        seen.append((loc, sid))
    if card_space is None:
        read_by = {r for sp in spaces.values() for r in sp["closure"][1:]}
        tops = [k for k in spaces if k not in read_by]
        if len(tops) > 1:  # siblings (work and a client space, say): which one an unlabelled card belongs to is the admin's call
            raise ValueError(f"no space reads {', '.join(tops)}, so which of them an unlabelled card's decision goes to "
                             "is your call: set \"card_space\" to one of them")
        card_space = most_restricted(spaces)
    elif card_space not in spaces:
        raise ValueError(f"card_space is {card_space!r}, which isn't in \"spaces\"")
    return {"spaces": spaces, "card_space": card_space}


def most_restricted(spaces: dict) -> str:
    """The space fewest others can read: one no space reads, reading the most (config order breaks a tie). An
    unlabelled card is recorded there, so a work card can never land in personal by default."""
    read_by = {r for sp in spaces.values() for r in sp["closure"][1:]}
    tops = [sid for sid in spaces if sid not in read_by] or list(spaces)
    return max(tops, key=lambda sid: (len(spaces[sid]["closure"]), -list(spaces).index(sid)))


def sealed(space) -> bool:
    """Whether `space` is sealed: "encrypted": true in its entry of the hub's "spaces". False on a hub without spaces.
    Read at call time: tests assign SPACES_CONF."""
    sp = SPACES_CONF["spaces"].get(space) if SPACES_CONF and isinstance(space, str) else None
    return bool(sp and sp.get("encrypted"))


def view_sealed(space) -> bool:
    """Whether a caller working in `space` reads a sealed space: its own, or one it reads. Such a caller is served only
    over HTTPS or on this machine's loopback (hub/handler.py's tls_or_loopback)."""
    sp = SPACES_CONF["spaces"].get(space) if SPACES_CONF and isinstance(space, str) else None
    return bool(sp) and any(sealed(s) for s in sp["closure"])


def sealed_msg(what: str) -> str:
    """What the reviewer's browser is told about `what` (a card, a session) of a sealed space over plain HTTP."""
    names = ", ".join(f"https://{h}" for h in sorted(HOST_NAMES)) or "the hub's https name"
    return f"This {what} is in a sealed space: it is shown only over HTTPS. Open {names}."


def sealed_spaces() -> list:
    return [sid for sid, sp in (SPACES_CONF or {}).get("spaces", {}).items() if sp.get("encrypted")]


def encryption_on() -> bool:
    """Whether the hub must check its keys at start (design 7.7): an "encryption" block, or any sealed space."""
    return bool(ENCRYPTION) or bool(sealed_spaces())


KEYS_FILE = REVIEW / "keys.json"
try:
    ENCRYPTION = parse_encryption(_cfg.get("encryption"))
    SPACES_CONF = parse_spaces(_cfg.get("spaces"), _cfg.get("encryption"), DATABASE_URL, _cfg.get("card_space"))
    SPACES_ERROR = ""
except ValueError as e:
    ENCRYPTION, SPACES_CONF, SPACES_ERROR = {}, {}, f"config {CONFIG_FILE}: {e}"
