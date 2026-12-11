"""Where this machine keeps its agent key for a hub: the OS secret store, never config.json.

board.py and the hooks (session-heartbeat.py, wake-hook.py) import this file. hooks/wake.ts, hosts/pi/index.ts and the
menu bar app (apps/menubar) do the same lookup in their own language: change them together.

Lookup, first hit wins:
  1. HIROBA_TOKEN in the environment.
  2. Only when a hub url is configured (HIROBA_URL, or "url" in config.json): the OS secret store, service SERVICE,
     account account(url). macOS: the login Keychain through /usr/bin/security. Linux: the Secret Service (GNOME
     Keyring, KWallet...) through secret-tool, when it is installed and a session bus is up. Windows: none yet.
     Then the key file, <config dir>/agent-keys.json (mode 600), which holds keys only when someone asked for it
     with --key-file (a headless Linux box with no Secret Service).
  3. For the hub on this machine (no url, or a loopback url), before step 2: the local agent
     key the hub keeps in <root>/.review/local-agent/key (a 0700 folder, a 0600 file only the hub's user can read),
     root as board.py finds it (HIROBA_ROOT, "root" in config.json, ~/Documents/drafts).
  4. A "token" in config.json, as before 0.24.0: still read so nothing breaks; `board.py doctor` warns and
     `board.py key migrate` moves it. On the hub's own machine with no url, that "token" is the hub's shared token.

The account is the hub url with its scheme and host in lower case and no trailing slash ("http://jerry.local:8790").
A key per space (0.25.0) will be account(url, space), "<url>#<space>": a url has no "#" of its own here, so the two
never collide and today's keys stay where they are.

HIROBA_KEYSTORE=off leaves the OS store out of this process (tests, CI): keys then come from HIROBA_TOKEN, the key
file or config.json only.

Nothing is cached on disk. A store read happens once per process and account; every read and write goes through one
subprocess and never puts the key on a command line, where `ps` would show it."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SERVICE = "dev.hiroba.agent-key"
LABEL = "Hiroba agent key"
KEY_FILE = "agent-keys.json"
# A read runs inside a hook, which has 5 s in all: a store that doesn't answer in 2 s counts as holding nothing. Writes
# (board.py pair, key migrate) may take longer, a desktop keyring can ask to be unlocked.
READ_TIMEOUT = 2
WRITE_TIMEOUT = 30
SECURITY = "/usr/bin/security"
# What a key and an account may hold to be written: a hub's keys are 64 hex characters; a shared token is whatever the
# admin chose, so allow the usual token alphabet. No quote, backslash, space or control character can reach the
# `security -i` command line this builds.
KEY_RE = re.compile(r"[A-Za-z0-9._~+/=:-]{1,512}")
ACCOUNT_RE = re.compile(r"[^\s\"'\\\x00-\x1f\x7f]{1,600}")


class StoreError(Exception):
    """The secret store couldn't do what was asked: the message says why, never the key."""


def account(url: str, space: str = "") -> str:
    """The store's account for a hub: its url, scheme and host in lower case, no trailing slash; "#<space>" after it
    for a space's key (0.25.0)."""
    u = str(url or "").strip().rstrip("/")
    if "://" in u:
        scheme, rest = u.split("://", 1)
        host, sep, path = rest.partition("/")
        u = scheme.lower() + "://" + host.lower() + sep + path
    return u + ("#" + space if space else "")


def _run(argv: list, data: str | None = None, timeout: float = WRITE_TIMEOUT) -> tuple:
    """(exit code, stdout) of a store command; (None, why) when it can't run. Tests replace this."""
    try:
        r = subprocess.run(argv, input=data, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return None, str(e)
    return r.returncode, r.stdout if r.returncode == 0 else (r.stderr.strip() or r.stdout.strip())


class Keychain:
    """The macOS login Keychain, a generic password per account. Items /usr/bin/security creates trust
    /usr/bin/security, so it reads them back with no prompt; the menu bar app reads through it for that reason."""
    name = "keychain"
    title = "the macOS Keychain"

    def get(self, acct: str) -> str:
        code, out = _run([SECURITY, "find-generic-password", "-s", SERVICE, "-a", acct, "-w"], timeout=READ_TIMEOUT)
        if code == 0:
            return out.strip()
        if code == 44:  # errSecItemNotFound
            return ""
        raise StoreError(f"the Keychain didn't answer ({out or code})")

    def set(self, acct: str, key: str) -> None:
        # `security -i` reads its command from stdin, so the key never shows in the process list. -U updates the item.
        line = f'add-generic-password -U -s "{SERVICE}" -a "{acct}" -l "{LABEL}" -w "{key}"\n'
        code, out = _run([SECURITY, "-i"], line)
        if code != 0:
            raise StoreError(f"the Keychain refused the key ({out or code})")

    def delete(self, acct: str) -> bool:
        code, out = _run([SECURITY, "delete-generic-password", "-s", SERVICE, "-a", acct])
        if code == 0:
            return True
        if code == 44:
            return False
        raise StoreError(f"the Keychain didn't remove the key ({out or code})")


class SecretService:
    """The freedesktop Secret Service (GNOME Keyring, KWallet...) through secret-tool (libsecret-tools)."""
    name = "secret-service"
    title = "the Secret Service (secret-tool)"

    def __init__(self, tool: str):
        self.tool = tool

    def get(self, acct: str) -> str:
        code, out = _run([self.tool, "lookup", "service", SERVICE, "account", acct], timeout=READ_TIMEOUT)
        if code == 0:
            return out.strip()
        if code == 1 and not out:  # nothing stored under these attributes
            return ""
        raise StoreError(f"the Secret Service didn't answer ({out or code})")

    def set(self, acct: str, key: str) -> None:
        # secret-tool reads the secret from stdin when stdin isn't a terminal.
        code, out = _run([self.tool, "store", f"--label={LABEL} ({acct})", "service", SERVICE, "account", acct], key)
        if code != 0:
            raise StoreError(f"the Secret Service refused the key ({out or code})")

    def delete(self, acct: str) -> bool:
        had = bool(self.get(acct))
        code, out = _run([self.tool, "clear", "service", SERVICE, "account", acct])
        if code not in (0, 1):
            raise StoreError(f"the Secret Service didn't remove the key ({out or code})")
        return had


def _session_bus() -> bool:
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return True
    try:
        return Path(f"/run/user/{os.getuid()}/bus").exists()
    except (AttributeError, OSError):
        return False


def backend():
    """The OS secret store this process can use, or None (see missing() for why)."""
    if os.environ.get("HIROBA_KEYSTORE", "").strip().lower() == "off":
        return None
    if sys.platform == "darwin":
        return Keychain() if os.path.exists(SECURITY) else None
    if sys.platform.startswith("linux"):
        tool = shutil.which("secret-tool")
        return SecretService(tool) if tool and _session_bus() else None
    return None


def missing() -> str:
    """Why backend() is None, and what to do about it: one sentence."""
    if os.environ.get("HIROBA_KEYSTORE", "").strip().lower() == "off":
        return "HIROBA_KEYSTORE=off turns the secret store off in this shell"
    if sys.platform.startswith("linux"):
        if not shutil.which("secret-tool"):
            return ("no Secret Service tool: install libsecret-tools (Debian, Ubuntu, Raspberry Pi OS) or libsecret "
                    "(Fedora, Arch) and a keyring such as gnome-keyring")
        return "secret-tool is installed but no session bus is up (DBUS_SESSION_BUS_ADDRESS): log in to a desktop session, or start one with dbus-run-session"
    if sys.platform == "win32":
        return "Windows has no secret store support in Hiroba yet"
    if sys.platform == "darwin":
        return f"{SECURITY} is missing"
    return f"no secret store support on {sys.platform}"


def plaintext_config_ok() -> bool:
    """Whether `board.py pair` may still save the key in config.json, as before 0.24.0: on Windows only, which has no
    store support yet. Everywhere else the key goes to the store or, when asked, the key file."""
    return sys.platform == "win32"


# ---------- the key file: an explicit, separate 0600 file, for a machine with no secret store ----------

def key_file(cfg_path: Path) -> Path:
    return Path(cfg_path).expanduser().parent / KEY_FILE


def _file_read(cfg_path: Path) -> dict:
    try:
        d = json.loads(key_file(cfg_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    keys = d.get("keys") if isinstance(d, dict) else None
    return {k: v for k, v in keys.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(keys, dict) else {}


def _file_write(cfg_path: Path, keys: dict) -> None:
    p = key_file(cfg_path)
    if not keys:
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    try:
        tmp.unlink()  # a file left there could have looser modes, or be a link: O_EXCL makes a new one, 0600 from the start
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as h:
        json.dump({"keys": keys}, h, indent=1)
    os.replace(tmp, p)


# ---------- lookup, save, forget ----------

_cache: dict = {}  # account -> (key, where) from the store: one store read per process


def _check(acct: str, key: str) -> None:
    if not ACCOUNT_RE.fullmatch(acct):
        raise StoreError("the hub url has a space, a quote or a control character in it")
    if not KEY_RE.fullmatch(key):
        raise StoreError("the key has characters a hub key never has")


def stored(url: str, cfg_path: Path) -> tuple:
    """(key, where) for this hub from the secret store or the key file; ("", "") when neither holds one. `where` is
    "keychain", "secret-service" or "key-file". A store that fails to answer counts as holding nothing here;
    status() says why."""
    acct = account(url)
    if acct in _cache:
        return _cache[acct]
    found = ("", "")
    b = backend()
    if b is not None:
        try:
            k = b.get(acct)
        except StoreError:
            k = ""
        if k:
            found = (k, b.name)
    if not found[0]:
        k = _file_read(cfg_path).get(acct, "")
        if k:
            found = (k, "key-file")
    _cache[acct] = found
    return found


# The hosts every client (this file, wake.ts, the Pi extension, the menu bar app) counts as this machine, and sends to
# 127.0.0.1 instead: localhost, *.localhost, 127.x.x.x written as an address, ::1. Not a host name, and not a name that
# only starts like an address ("127.0.0.1.evil.example" is somebody else's).
LOOPBACK_RE = re.compile(r"127\.\d{1,3}\.\d{1,3}\.\d{1,3}")


def loopback_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".").strip("[]")
    return host in ("localhost", "::1") or host.endswith(".localhost") or bool(LOOPBACK_RE.fullmatch(host))


def here(url: str) -> bool:
    """Whether a hub url is this machine: none at all, or a loopback host (loopback_host). No lookup, so every
    client decides the same way."""
    import urllib.parse
    if not url:
        return True
    try:
        return loopback_host(urllib.parse.urlsplit(url).hostname or "")
    except ValueError:
        return False


def pin(url: str) -> str:
    """A loopback url with its host made 127.0.0.1, the address the hub always listens on: "localhost" may resolve to
    ::1 first, where the hub doesn't listen and anyone may. Any other url as it is."""
    import urllib.parse
    if not url or not here(url):
        return url
    u = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((u.scheme, "127.0.0.1" + (f":{u.port}" if u.port else ""), u.path, u.query, u.fragment))


def hub_base(url: str, cfg: dict) -> str:
    """Where this process reaches the hub: the url (pinned), or this machine's hub on its port."""
    if url:
        return pin(url).rstrip("/")
    return f"http://127.0.0.1:{os.environ.get('HIROBA_PORT') or (cfg.get('port') if isinstance(cfg, dict) else None) or 8790}"


PROOF_LABEL = b"hiroba local-agent proof v2\n"


def proof(key: str, nonce: str, port: int) -> str:
    """What the hub answers to GET /api/local-proof?nonce=...: HMAC-SHA256 under the local agent key of the nonce and
    the port the hub was asked at. A proof relayed from the hub on another port (a squatter forwarding the question)
    never matches the port the client asked."""
    import hashlib
    import hmac
    return hmac.new(key.encode(), PROOF_LABEL + nonce.encode() + b"\n" + str(int(port)).encode(), hashlib.sha256).hexdigest()


def _port_of(base: str) -> int:
    import urllib.parse
    u = urllib.parse.urlsplit(base)
    return u.port or (443 if u.scheme == "https" else 80)


def direct_opener():
    """urllib's opener for the hub on this machine: no proxy (it would see the key) and no redirect (a squatter on the
    port could send the request on to the real hub, or the key somewhere else): a 3xx is an HTTPError, never followed."""
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


_proven: dict = {}  # (base, key) -> bool, for this process only


def proven(base: str, key: str, timeout: float = READ_TIMEOUT) -> bool:
    """Whether whatever answers at `base` holds the local agent key, asked before the key is sent: a program squatting
    on the hub's port while the hub is down can't answer. The answer stands until forget_proof(), which board.py and
    the hooks call before each request (and after a connection error), so every keyed request follows a fresh proof."""
    import hmac
    import secrets
    import urllib.request
    if (base, key) not in _proven:
        nonce = secrets.token_hex(16)
        ok = False
        try:
            with direct_opener().open(base + "/api/local-proof?nonce=" + nonce, timeout=timeout) as r:
                got = json.loads(r.read()).get("proof")
            # bytes, so a non-ASCII answer is a plain mismatch rather than compare_digest's TypeError
            want = proof(key, nonce, _port_of(base))  # bound to the port asked: a relayed proof doesn't match
            ok = isinstance(got, str) and hmac.compare_digest(got.encode("utf-8", "replace"), want.encode())
        except Exception:  # noqa: BLE001  anything at all (a list for JSON, a garbled reply, http.client's errors): no
            ok = False
        _proven[(base, key)] = ok
    return _proven[(base, key)]


def root_of(cfg: dict) -> Path:
    """The drafts folder, as board.py and the hooks find it."""
    raw = os.environ.get("HIROBA_ROOT") or (cfg.get("root") if isinstance(cfg, dict) else None) or "~/Documents/drafts"
    return Path(str(raw)).expanduser()


def local_key_file(cfg: dict) -> Path:
    return root_of(cfg) / ".review" / "local-agent" / "key"


_local: dict = {}  # path -> key: read once per process, again after drop_local() (a 401: the hub may have rotated it)


def local_key(cfg: dict) -> str:
    """The hub's local agent key, when this user can read it; "" otherwise."""
    p = local_key_file(cfg)
    if p not in _local:
        try:
            _local[p] = p.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            _local[p] = ""
    return _local[p]


def drop_local() -> None:
    _local.clear()
    _proven.clear()


def lookup(url: str, cfg: dict, cfg_path: Path, base: str | None = None) -> tuple:
    """(key, where): what this process sends the hub at `url`, and where it came from. `where` is "env", "keychain",
    "secret-service", "key-file", "local-key", "config", "unproven" (the listener on this machine didn't prove it
    holds the local key: nothing is sent) or "" (no key).

    For the hub on this machine (no url, or a loopback one) a key goes only to a listener that proved it holds the
    local agent key, since anything may listen on a loopback port: the local key, or HIROBA_TOKEN when it is set.
    HIROBA_TOKEN is still sent when this process can't read a local key (nothing to prove with): the user chose it.
    What pair kept and a "token" in config.json are never sent there; for this machine's hub that "token" is the
    hub's own shared token. For a hub elsewhere: HIROBA_TOKEN, the store, the key file, config.json's token.

    `base` is where the caller will send the request (default hub_base(url, cfg)): the proof is asked of exactly that
    host and port, never of another address the key then goes to."""
    base = (base or hub_base(url, cfg)).rstrip("/")
    env = os.environ.get("HIROBA_TOKEN")
    if here(url):
        k = local_key(cfg)
        if not k:
            return (env, "env") if env else ("", "")
        if not proven(base, k):
            # The hub may have rotated its key since this process read the file: read it again, once.
            _local.pop(local_key_file(cfg), None)
            fresh = local_key(cfg)
            if not fresh or fresh == k or not proven(base, fresh):
                return "", "unproven"
            k = fresh
        return (env, "env") if env else (k, "local-key")
    if env:
        return env, "env"
    k, where = stored(url, cfg_path)
    if k:
        return k, where
    tok = cfg.get("token") if isinstance(cfg, dict) else None
    if isinstance(tok, str) and tok:
        return tok, "config"
    return "", ""


def forget_proof(base: str = "") -> None:
    """Forget a proven listener (all of them with no base) after a connection error: the hub may have stopped and
    something else taken its port, so the next keyed request proves again."""
    for k in [k for k in _proven if not base or k[0] == base]:
        _proven.pop(k, None)


def no_proxy_opener(url: str):
    """urllib's opener for `url`: for a hub on this machine straight there, ignoring HTTP(S)_PROXY and following no
    redirect (direct_opener); the default one, proxies and all, for a hub elsewhere."""
    import urllib.request
    if url.startswith("http://127.0.0.1") or url.startswith("https://127.0.0.1") or here(url):
        return direct_opener()  # no proxy, no redirect
    return urllib.request.build_opener()


def save(url: str, key: str, cfg_path: Path, use_file: bool = False) -> str:
    """Keep `key` for the hub at `url`: in the OS store, or the key file when use_file. Returns where; raises
    StoreError when the store is missing or refuses (never falls back to a plain file on its own)."""
    acct = account(url)
    _check(acct, key)
    if use_file:
        keys = _file_read(cfg_path)
        keys[acct] = key
        _file_write(cfg_path, keys)
        where = "key-file"
    else:
        b = backend()
        if b is None:
            raise StoreError(missing())
        b.set(acct, key)
        if b.get(acct) != key:  # read it back: a locked Keychain can answer 0 and keep nothing
            raise StoreError(f"{b.title} didn't keep the key")
        where = b.name
        keys = _file_read(cfg_path)
        if keys.pop(acct, None) is not None:  # the store has it now: no plain copy left behind
            _file_write(cfg_path, keys)
    _cache[acct] = (key, where)
    return where


def probe(cfg_path: Path, use_file: bool = False) -> None:
    """Make sure a key can be kept, before a pairing asks the hub for one: write, read back and delete a throwaway
    account in the store (or a throwaway file beside the key file). Raises StoreError (or OSError) saying why."""
    import secrets
    if use_file:
        p = key_file(cfg_path).with_name(f".{KEY_FILE}.probe.{os.getpid()}")
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        p.unlink()
        return
    b = backend()
    if b is None:
        raise StoreError(missing())
    acct, key = f"hiroba-probe-{secrets.token_hex(6)}", secrets.token_hex(16)
    try:
        b.set(acct, key)
        if b.get(acct) != key:
            raise StoreError(f"{b.title} didn't keep a test key")
    finally:
        try:
            b.delete(acct)
        except StoreError:
            pass


def forget(url: str, cfg_path: Path) -> list:
    """Remove this hub's key from the store and the key file; the places it was removed from."""
    acct = account(url)
    gone = []
    b = backend()
    if b is not None and b.delete(acct):
        gone.append(b.name)
    keys = _file_read(cfg_path)
    if keys.pop(acct, None) is not None:
        _file_write(cfg_path, keys)
        gone.append("key-file")
    _cache.pop(acct, None)
    return gone


def describe(where: str, cfg_path: Path | None = None) -> str:
    """Where a key lives, in words, for status and doctor lines."""
    return {"env": "HIROBA_TOKEN in the environment",
            "keychain": f"the macOS Keychain (service {SERVICE})",
            "secret-service": f"the Secret Service (service {SERVICE})",
            "key-file": f"the key file {key_file(cfg_path) if cfg_path else KEY_FILE} (plain text, mode 600)",
            "local-key": "the hub's local agent key (<root>/.review/local-agent/key, readable by the hub's user only)",
            "unproven": "nothing: the listener on this machine's hub port didn't prove it holds the local agent key",
            "config": f"{cfg_path or 'config.json'} as plain text"}.get(where, "nowhere")
