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
# The hub's own agents (board.py and the hooks on this machine, straight to it over loopback) need no key, even on a hub
# with a token or paired machines (0.24.0). True: they need one whenever the hub has one to give, as before 0.24.0.
LOCAL_AGENTS_NEED_KEY = _flag(_setting("local_agents_need_key", False))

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
# Formats: "slack" (mrkdwn, static/preview.js), "markdown" (GitHub-flavoured), "whatsapp", "text".
# The inbox never sends anything itself; the agent sends through whatever the Settings page says.
PLATFORM_DEFS = {
    "slack": ("Slack", "#611f69", "slack", True),
    "github": ("GitHub", "#57606a", "markdown", True),
    "linear": ("Linear", "#5e6ad2", "markdown", True),
    "jira": ("Jira", "#0052cc", "markdown", False),
    "teams": ("Microsoft Teams", "#4b53bc", "markdown", False),
    "whatsapp": ("WhatsApp", "#128c7e", "whatsapp", False),
    "email": ("Email", "#c5221f", "text", False),
    "others": ("Other", "#6e7781", "text", True),
}
FALLBACK_PLATFORM = "others"  # where a draft with no platform lands, so it can't be removed
# Folders that aren't platforms: the inbox's own queues.
SYSTEM_FOLDERS = {"decisions": ("Decisions", "#bf8700"), "backlog": ("Backlog", "#1a7f37"),
                  "findings": ("Findings", "#cf222e"), "reports": ("Reports", "#0969da")}
# System folders added after platforms could already be named the same: a user platform keyed so keeps
# its label and color (and is logged once); a new one is refused.
LATE_FOLDERS = ("findings", "reports")
FORMATS = ("slack", "markdown", "whatsapp", "text")
# A folder nobody configured still gets a stable color of its own, picked from its name.
AUTO_COLORS = ("#0e7490", "#7c3aed", "#b45309", "#be185d", "#15803d", "#1d4ed8", "#a16207", "#9333ea")
PLATFORM_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}){1,2}$")

_req = threading.local()  # per request: whether the reviewer is signed in, for page()

DATABASE_URL = _setting("database_url", "sqlite")
REF_ASYNC = True  # tests switch it off to see the write before the click returns
