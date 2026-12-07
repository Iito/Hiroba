"""Keys and sealing for the sealed reference store: the only module that touches a key or AEAD.

A hub with encryption has one master key (MK, 32 random bytes) that never lives on its disk in the clear. MK wraps, per
sealed space, numbered data keys (DEK_n, AES-256-GCM) and one index key (IK, HMAC-SHA256 for the tags that stand in
for ids). <root>/.review/keys.json (0600) holds only wrapped material: the hub id, each space's wrapped keys, a check
value (a constant sealed under MK, so a wrong key is caught before anything is decrypted) and the unlock slots (ways to
get MK back: a passphrase through Argon2id, or a recovery key shown once). It is useless without MK.

Everything here is symmetric: AES-256-GCM, HMAC-SHA256, Argon2id. pyca/cryptography is imported only when something is
sealed, so a hub that seals nothing runs without it. A key or a passphrase is never put in an exception, a log line or a
repr (Secret hides its bytes), and the CLI reads passphrases from the terminal or stdin, never argv or the environment.

The running hub gets MK from a key source (KeySource): 32 bytes, or "locked". SocketSource reads it from a unix socket
(a systemd socket unit on the host pipes it from the kernel keyring, or decrypts a TPM credential: 32 bytes = the key,
0 bytes = no key yet). KeychainSource reads it from the macOS Keychain. No source ever falls back to a file.

`python3 refcrypt.py derive KEYS_JSON` is the host's `hiroba-key unlock` step, run in a one-shot container of the hub's
own image with no network: a passphrase (or recovery key) on stdin, the master key's 32 bytes on stdout, exit 1 when it
opens no slot. It needs nothing but this file and cryptography.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import threading
import time
import unicodedata
import weakref
from pathlib import Path

FORMAT = 1  # keys.json's format, and the version in every associated data list
KEY_LEN = 32
NONCE_LEN = 12
TAG_LEN = 16
BLOB_V1 = b"\x01"  # a ciphertext: 0x01 | 12 random nonce bytes | AES-256-GCM output with its 16-byte tag
MIN_CRYPTOGRAPHY = (44, 0)  # Argon2id came in 44.0.0
# Argon2id for a passphrase slot: 256 MiB, 3 passes, 4 lanes, about 1.4 s on a Raspberry Pi 4 (measured in the
# hub's image). Stored in the slot, so a slot made with other parameters still opens.
ARGON2_DEFAULT = {"memory_kib": 256 * 1024, "iterations": 3, "lanes": 4}
ARGON2_LIMITS = {"memory_kib": (8 * 1024, 4 * 1024 * 1024), "iterations": (1, 16), "lanes": (1, 16)}
CHECK_TEXT = b"hiroba master key check v1"
RECOVERY_GROUP = 4


class CryptoError(Exception):
    """Something sealed can't be opened, or keys.json can't be used. The message never holds key material."""


class Locked(CryptoError):
    """No key yet: the key source answered with nothing (a hub waiting for its passphrase unlock)."""


class KeyFileError(CryptoError):
    """keys.json is missing, damaged, or doesn't hold what is asked of it."""


class KeySourceError(CryptoError):
    """The key source is broken (not "no key yet"): unreachable, or it sent something that isn't a key."""


class WrongKey(CryptoError):
    """The key source answered with a key that isn't this hub's (keys.json's check value doesn't open with it): most
    often keys.json got a new master key (`serve.py keys rotate --master`) and the host still serves the old one."""


class Secret(bytes):
    """Key bytes that never print: repr, str and format show a placeholder, so a key can't reach a log by accident."""

    def __repr__(self):
        return "<secret>"

    __str__ = __repr__

    def __format__(self, spec):
        return "<secret>"


# ---------- the primitives ----------

def available() -> str:
    """"" when the cryptography package this needs is importable, else what to install."""
    try:
        import cryptography
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
    except ImportError:
        return ("encryption needs the cryptography package (44 or newer), which isn't installed: "
                "pip install 'cryptography>=44,<47', or run the hub's container, which has it")
    try:
        have = tuple(int(x) for x in cryptography.__version__.split(".")[:2])
    except ValueError:
        have = (0, 0)
    if have < MIN_CRYPTOGRAPHY:
        return (f"encryption needs cryptography 44 or newer; this is {cryptography.__version__}: "
                "pip install -U 'cryptography>=44,<47'")
    return ""


def canon(parts) -> bytes:
    """A list of strings and integers as canonical bytes: compact JSON, ASCII only. Associated data and tag inputs."""
    for p in parts:
        if isinstance(p, bool) or not isinstance(p, (str, int)):
            raise TypeError("canon takes strings and integers only")
    return json.dumps(list(parts), separators=(",", ":"), ensure_ascii=True).encode()


def _aesgcm(key: bytes):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if len(key) != KEY_LEN:
        raise CryptoError("a key must be 32 bytes")
    return AESGCM(bytes(key))


def seal(key: bytes, plaintext: bytes, ad: bytes, _nonce: bytes | None = None) -> bytes:
    """AES-256-GCM with a fresh random nonce from the OS. _nonce is for the known-answer tests only."""
    nonce = os.urandom(NONCE_LEN) if _nonce is None else _nonce
    if len(nonce) != NONCE_LEN:
        raise CryptoError("a nonce is 12 bytes")
    return BLOB_V1 + nonce + _aesgcm(key).encrypt(nonce, bytes(plaintext), ad)


def unseal(key: bytes, blob: bytes, ad: bytes) -> bytes:
    """The plaintext of a sealed blob, or CryptoError when it was changed, moved, or sealed under another key."""
    from cryptography.exceptions import InvalidTag
    blob = bytes(blob)
    if len(blob) < 1 + NONCE_LEN + TAG_LEN or blob[:1] != BLOB_V1:
        raise CryptoError("a sealed value is malformed")
    try:
        return _aesgcm(key).decrypt(blob[1:1 + NONCE_LEN], blob[1 + NONCE_LEN:], ad)
    except InvalidTag:
        raise CryptoError("a sealed value failed authentication: changed, moved to another place, or another key") from None


def hmac_hex(key: bytes, parts) -> str:
    return hmac.new(bytes(key), canon(parts), hashlib.sha256).hexdigest()


def wrap_ad(hub: str, space: str, what: str, n: int) -> bytes:
    """Associated data of a wrapped space key (section 7.1): ["hiroba-wrap", 1, hub id, space, "dek" or "ik", n]."""
    return canon(["hiroba-wrap", FORMAT, hub, space, what, n])


def check_ad(hub: str) -> bytes:
    return canon(["hiroba-check", FORMAT, hub])


def slot_ad(hub: str, kind: str, slot_id: str) -> bytes:
    return canon(["hiroba-slot", FORMAT, hub, kind, slot_id])


def row_ad(space: str, table: str, column: str, kind: str, tag: str, version: int, state: str, dek: int,
           extra=()) -> bytes:
    """Associated data of a sealed column (section 7.3): ["hiroba-ref", 1, space, table, column, kind, tag, version,
    state, DEK number], then any clear columns the row also depends on (a link's two ends). A ciphertext moved to another
    row, column, version, space or state, or out of history into the live table, fails to open."""
    return canon(["hiroba-ref", FORMAT, space, table, column, kind, tag, version, state, dek, *extra])


def argon2id(passphrase: bytes, salt: bytes, memory_kib: int, iterations: int, lanes: int,
             secret: bytes | None = None, ad: bytes | None = None) -> Secret:
    from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
    kdf = Argon2id(salt=salt, length=KEY_LEN, iterations=iterations, lanes=lanes, memory_cost=memory_kib, ad=ad, secret=secret)
    return Secret(kdf.derive(passphrase))


def _b64(b: bytes) -> str:
    return base64.b64encode(bytes(b)).decode()


def _unb64(s, what: str) -> bytes:
    if not isinstance(s, str):
        raise KeyFileError(f"keys.json is damaged: {what} isn't text")
    try:
        return base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError):
        raise KeyFileError(f"keys.json is damaged: {what} isn't base64") from None


def _passphrase_bytes(p: str) -> bytes:
    return unicodedata.normalize("NFC", p).encode("utf-8")


def recovery_text(key: bytes) -> str:
    """A recovery key as it is shown once: base32 in dash-separated groups of four, easy to print and retype."""
    s = base64.b32encode(bytes(key)).decode().rstrip("=")
    return "-".join(s[i:i + RECOVERY_GROUP] for i in range(0, len(s), RECOVERY_GROUP))


def recovery_key(text: str) -> Secret | None:
    """The 32 bytes a typed recovery key stands for, or None when it isn't one (case, dashes and spaces don't matter)."""
    s = "".join(ch for ch in str(text).upper() if ch not in "- \t\r\n")
    if len(s) != 52:
        return None
    try:
        b = base64.b32decode(s + "====")
    except (binascii.Error, ValueError):
        return None
    return Secret(b) if len(b) == KEY_LEN else None


# ---------- one space's keys, unwrapped ----------

class SpaceKeys:
    """A sealed space's keys, unwrapped: what a SealedStore seals and opens with. It never hands out a key itself."""

    __slots__ = ("hub", "space", "_ik", "_deks", "current")

    def __init__(self, hub: str, space: str, ik: bytes, deks: dict, current: int):
        self.hub, self.space, self._ik, self._deks, self.current = hub, space, Secret(ik), dict(deks), current

    def __repr__(self):
        return f"<SpaceKeys {self.space} dek {self.current}>"

    @property
    def numbers(self) -> list:
        """The numbers of the data keys held (never the keys)."""
        return sorted(self._deks)

    def tag(self, *parts) -> str:
        """The stand-in for a readable id in the clear columns: HMAC-SHA256 under the space's index key."""
        return hmac_hex(self._ik, ["hiroba-tag", self.space, *parts])

    def meta_check(self) -> str:
        """What ref_meta records, so a store opened with another space's (or another hub's) keys is refused."""
        return hmac_hex(self._ik, ["hiroba-meta", FORMAT, self.hub, self.space])

    def seal(self, plaintext: bytes, table: str, column: str, kind: str, tag: str, version: int, state: str,
             extra=()) -> tuple:
        """(the DEK number it was sealed under: the current one, the blob)."""
        n = self.current
        return n, seal(self._deks[n], plaintext, row_ad(self.space, table, column, kind, tag, version, state, n, extra))

    def unseal(self, blob: bytes, dek: int, table: str, column: str, kind: str, tag: str, version: int, state: str,
               extra=()) -> bytes:
        key = self._deks.get(dek)
        if key is None:
            raise CryptoError(f"a row names data key {dek}, which keys.json doesn't hold for this space")
        return unseal(key, blob, row_ad(self.space, table, column, kind, tag, version, state, dek, extra))


# ---------- keys.json ----------

LOCK_WAIT = 10.0  # seconds a `serve.py keys` command waits for another one to finish before it gives up
_locks: dict = {}  # lock file -> [threading.RLock, depth, fd]: re-entrant in this process, exclusive across processes
_locks_guard = threading.Lock()


@contextlib.contextmanager
def keyfile_lock(path, wait: float | None = None):
    """keys.json's lock: an exclusive flock on keys.json.lock beside it, held from read to save by every command that
    changes keys.json. Re-entrant within a thread (save() takes it again inside a command). KeyFileError when another
    process holds it longer than `wait` seconds."""
    import fcntl
    wait = LOCK_WAIT if wait is None else wait
    lp = Path(path).with_name(Path(path).name + ".lock")
    with _locks_guard:
        slot = _locks.setdefault(str(lp.absolute()), [threading.RLock(), 0, None])
    busy = KeyFileError(f"another `serve.py keys` command is changing {Path(path).name} (it holds {lp.name}): let it "
                        "finish, then run this again; nothing changed")
    deadline = time.monotonic() + wait
    if not slot[0].acquire(timeout=max(wait, 0.001)):
        raise busy
    try:
        if slot[1] == 0:
            lp.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lp, os.O_RDWR | os.O_CREAT, 0o600)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        os.close(fd)
                        raise busy from None
                    time.sleep(0.05)
            slot[2] = fd
        slot[1] += 1
        try:
            yield
        finally:
            slot[1] -= 1
            if slot[1] == 0:
                fd, slot[2] = slot[2], None
                os.close(fd)  # closing the descriptor releases the flock
    finally:
        slot[0].release()


def _fsync_dir(d) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # a file system that can't sync a folder
    finally:
        os.close(fd)


class KeyFile:
    """keys.json: {"format": 1, "hub": id, "check": b64, "spaces": {space: {"dek": {"1": b64, ...}, "current": n,
    "ik": b64}}, "slots": [{"id", "type": "passphrase" | "recovery", ...}]}. Every key in it is wrapped under MK."""

    def __init__(self, path, data: dict):
        self.path, self.data = Path(path), data
        self._read = None  # sha256 of the bytes this was loaded from; None: a new file, which must not exist yet
        self._rewrapped = False  # rewrap() ran: every wrapped key changes its bytes, never its number
        self._retired: set = set()  # (space, number) of data keys retire_dek() took out on purpose: save() lets these go

    @property
    def hub(self) -> str:
        return self.data["hub"]

    @property
    def spaces(self) -> dict:
        return self.data["spaces"]

    @property
    def slots(self) -> list:
        return self.data["slots"]

    # -- reading and writing --

    @classmethod
    def load(cls, path) -> "KeyFile":
        path = Path(path)
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raise KeyFileError(f"{path} is missing: make it with `serve.py keys init`, or restore it from the backup "
                               "kept with the stores") from None
        except OSError as e:
            raise KeyFileError(f"{path} can't be read: {e.strerror}") from None
        try:
            data = json.loads(raw)
        except ValueError:
            raise KeyFileError(f"{path} is damaged: not JSON") from None
        kf = cls(path, data)
        kf._validate()
        kf._read = hashlib.sha256(raw).digest()
        return kf

    def _validate(self) -> None:
        d, p = self.data, self.path
        bad = lambda what: KeyFileError(f"{p} is damaged: {what}")
        if not isinstance(d, dict) or d.get("format") != FORMAT:
            raise bad("not a format 1 key file")
        if not isinstance(d.get("hub"), str) or not d["hub"] or len(d["hub"]) > 64:
            raise bad("no hub id")
        _unb64(d.get("check"), "the check value")
        if not isinstance(d.get("spaces"), dict) or not isinstance(d.get("slots"), list):
            raise bad("spaces or slots missing")
        for sp, v in d["spaces"].items():
            if not isinstance(v, dict) or not isinstance(v.get("dek"), dict) or not v["dek"]:
                raise bad(f"space {sp} has no data keys")
            if not all(isinstance(k, str) and k.isdigit() and int(k) > 0 for k in v["dek"]):
                raise bad(f"space {sp}: data keys are numbered 1, 2, ...")
            if not isinstance(v.get("current"), int) or str(v["current"]) not in v["dek"]:
                raise bad(f"space {sp}: its current data key isn't there")
            for k, w in v["dek"].items():
                _unb64(w, f"space {sp}'s data key {k}")
            _unb64(v.get("ik"), f"space {sp}'s index key")
        for s in d["slots"]:
            if not isinstance(s, dict) or s.get("type") not in ("passphrase", "recovery") or not isinstance(s.get("id"), str):
                raise bad("an unlock slot is malformed")
            _unb64(s.get("wrapped"), f"slot {s.get('id')}")
            if s["type"] == "passphrase":
                _unb64(s.get("salt"), f"slot {s['id']}'s salt")
                for k, (lo, hi) in ARGON2_LIMITS.items():
                    if not isinstance(s.get(k), int) or not lo <= s[k] <= hi:
                        raise bad(f"slot {s['id']}: {k} out of range")

    def save(self) -> None:
        """Atomically, private (0600) from the first byte: a temporary file beside it, a rename, then the folder synced.
        Under keys.json's lock, and only over the very file this was loaded from (a new one only where none exists):
        two `serve.py keys` commands never overwrite each other's change. It also refuses to drop or replace any data
        key or index key keys.json holds: a row sealed under it would be unreadable for good."""
        with keyfile_lock(self.path):
            try:
                raw = self.path.read_bytes()
            except FileNotFoundError:
                raw = None
            if raw is None and self._read is not None:
                raise KeyFileError(f"{self.path} went away while this ran; nothing saved")
            if raw is not None and self._read is None:
                raise KeyFileError(f"{self.path} exists already; nothing saved (rotate keys with `serve.py keys rotate`)")
            if raw is not None and hashlib.sha256(raw).digest() != self._read:
                raise KeyFileError(f"{self.path} changed since this read it (another `serve.py keys` command?): nothing "
                                   "saved; run it again")
            if raw is not None:
                self._refuse_drop(json.loads(raw))
            new = (json.dumps(self.data, indent=1, sort_keys=True) + "\n").encode()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(new)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
            finally:
                if tmp.exists():
                    tmp.unlink()
            _fsync_dir(self.path.parent)  # the rename itself survives a power cut
            self._read, self._rewrapped, self._retired = hashlib.sha256(new).digest(), False, set()

    def _refuse_drop(self, old: dict) -> None:
        """Every data key and index key on disk is still here, wrapped the same (after rewrap(): under the same numbers)."""
        for sp, v in (old.get("spaces") or {}).items():
            mine = self.spaces.get(sp)
            if not isinstance(mine, dict):
                raise KeyFileError(f"refusing to save: it would drop space {sp}'s keys, and its rows with them")
            for n, w in (v.get("dek") or {}).items():
                if n not in mine.get("dek", {}) and (sp, n) in self._retired:
                    continue  # retire_dek(): the caller checked no row names it
                if n not in mine.get("dek", {}) or (not self._rewrapped and mine["dek"][n] != w):
                    raise KeyFileError(f"refusing to save: it would drop or replace space {sp}'s data key {n}, and "
                                       "every row sealed under it")
            if not mine.get("ik") or (not self._rewrapped and mine["ik"] != v.get("ik")):
                raise KeyFileError(f"refusing to save: it would drop or replace space {sp}'s index key")

    @classmethod
    def create(cls, path, mk: bytes, hub: str | None = None) -> "KeyFile":
        hub = hub or secrets.token_hex(16)
        return cls(path, {"format": FORMAT, "hub": hub, "check": _b64(seal(mk, CHECK_TEXT, check_ad(hub))),
                          "spaces": {}, "slots": []})

    # -- the master key --

    def check(self, mk: bytes) -> bool:
        """Whether mk is this file's master key (the check value opens), before anything else is decrypted."""
        if mk is None or len(mk) != KEY_LEN:
            return False
        try:
            return hmac.compare_digest(unseal(mk, _unb64(self.data["check"], "the check value"), check_ad(self.hub)), CHECK_TEXT)
        except CryptoError:
            return False

    def _need(self, mk: bytes) -> None:
        if not self.check(mk):
            raise CryptoError("the master key doesn't match keys.json (its check value doesn't open)")

    # -- spaces --

    def add_space(self, mk: bytes, space: str) -> None:
        self._need(mk)
        if space in self.spaces:
            raise KeyFileError(f"keys.json already holds keys for space {space}")
        self.spaces[space] = {"dek": {"1": _b64(seal(mk, os.urandom(KEY_LEN), wrap_ad(self.hub, space, "dek", 1)))},
                              "current": 1, "ik": _b64(seal(mk, os.urandom(KEY_LEN), wrap_ad(self.hub, space, "ik", 1)))}

    def rotate_dek(self, mk: bytes, space: str) -> int:
        """A new data key for every new write; the old ones stay, so old rows still open. Returns its number."""
        self._need(mk)
        sp = self._space(space)
        n = max(int(k) for k in sp["dek"]) + 1
        sp["dek"][str(n)] = _b64(seal(mk, os.urandom(KEY_LEN), wrap_ad(self.hub, space, "dek", n)))
        sp["current"] = n
        return n

    def retire_dek(self, mk: bytes, space: str, n: int) -> None:
        """Take data key n out of keys.json for good. Only `serve.py keys retire` calls this, after counting that no row
        of the space's store names it; save() refuses to drop any other key. Never the key new writes use."""
        self._need(mk)
        sp = self._space(space)
        if str(n) not in sp["dek"]:
            raise KeyFileError(f"space {space} has no data key {n}")
        if n == sp["current"]:
            raise KeyFileError(f"data key {n} is the one space {space} writes with: rotate first (keys rotate --space "
                               f"{space}), re-encrypt, then retire it")
        del sp["dek"][str(n)]
        self._retired.add((space, str(n)))

    def _space(self, space: str) -> dict:
        sp = self.spaces.get(space)
        if sp is None:
            raise KeyFileError(f"keys.json holds no keys for space {space}: add them with `serve.py keys add-space {space}`")
        return sp

    def space_keys(self, mk: bytes, space: str) -> SpaceKeys:
        self._need(mk)
        sp = self._space(space)
        deks = {int(k): Secret(unseal(mk, _unb64(w, "a data key"), wrap_ad(self.hub, space, "dek", int(k))))
                for k, w in sp["dek"].items()}
        ik = unseal(mk, _unb64(sp["ik"], "an index key"), wrap_ad(self.hub, space, "ik", 1))
        return SpaceKeys(self.hub, space, ik, deks, sp["current"])

    def rewrap(self, old_mk: bytes, new_mk: bytes) -> int:
        """A new master key: every space key re-wrapped under it, a new check value. The slots wrapped the old key, so
        they go (returned: how many); the caller adds new ones before saving."""
        self._need(old_mk)
        for space, sp in self.spaces.items():
            for k, w in list(sp["dek"].items()):
                plain = unseal(old_mk, _unb64(w, "a data key"), wrap_ad(self.hub, space, "dek", int(k)))
                sp["dek"][k] = _b64(seal(new_mk, plain, wrap_ad(self.hub, space, "dek", int(k))))
            plain = unseal(old_mk, _unb64(sp["ik"], "an index key"), wrap_ad(self.hub, space, "ik", 1))
            sp["ik"] = _b64(seal(new_mk, plain, wrap_ad(self.hub, space, "ik", 1)))
        self.data["check"] = _b64(seal(new_mk, CHECK_TEXT, check_ad(self.hub)))
        self._rewrapped = True
        dropped = len(self.slots)
        self.data["slots"] = []
        return dropped

    # -- unlock slots --

    def _slot_id(self, kind: str) -> str:
        used = {s["id"] for s in self.slots}
        n = 1
        while f"{kind}-{n}" in used:
            n += 1
        return f"{kind}-{n}"

    def add_passphrase(self, mk: bytes, passphrase: str, params: dict | None = None) -> str:
        self._need(mk)
        if not isinstance(passphrase, str) or not passphrase:
            raise CryptoError("an empty passphrase")
        p = {**ARGON2_DEFAULT, **(params or {})}
        for k, (lo, hi) in ARGON2_LIMITS.items():
            if not isinstance(p[k], int) or not lo <= p[k] <= hi:
                raise CryptoError(f"{k} out of range")
        sid, salt = self._slot_id("passphrase"), os.urandom(16)
        kek = argon2id(_passphrase_bytes(passphrase), salt, p["memory_kib"], p["iterations"], p["lanes"])
        self.slots.append({"id": sid, "type": "passphrase", "kdf": "argon2id", "salt": _b64(salt), **{k: p[k] for k in ARGON2_DEFAULT},
                           "wrapped": _b64(seal(kek, mk, slot_ad(self.hub, "passphrase", sid))), "created": int(time.time())})
        return sid

    def add_recovery(self, mk: bytes) -> tuple:
        """(slot id, the recovery key's text, to show once and never again)."""
        self._need(mk)
        rk, sid = Secret(os.urandom(KEY_LEN)), self._slot_id("recovery")
        self.slots.append({"id": sid, "type": "recovery", "wrapped": _b64(seal(rk, mk, slot_ad(self.hub, "recovery", sid))),
                           "created": int(time.time())})
        return sid, recovery_text(rk)

    def remove_slot(self, sid: str) -> None:
        keep = [s for s in self.slots if s["id"] != sid]
        if len(keep) == len(self.slots):
            raise KeyFileError(f"no slot {sid}")
        if not keep:
            raise KeyFileError("that is the last unlock slot: add another first, or the master key is lost with it")
        self.data["slots"] = keep

    def unlock_passphrase(self, passphrase: str) -> Secret | None:
        """MK from the first passphrase slot this passphrase opens, or None."""
        for s in self.slots:
            if s["type"] != "passphrase":
                continue
            kek = argon2id(_passphrase_bytes(passphrase), _unb64(s["salt"], "a salt"), s["memory_kib"], s["iterations"], s["lanes"])
            try:
                mk = Secret(unseal(kek, _unb64(s["wrapped"], "a slot"), slot_ad(self.hub, "passphrase", s["id"])))
            except CryptoError:
                continue
            if self.check(mk):
                return mk
        return None

    def unlock_recovery(self, text: str) -> Secret | None:
        rk = recovery_key(text)
        if rk is None:
            return None
        for s in self.slots:
            if s["type"] != "recovery":
                continue
            try:
                mk = Secret(unseal(rk, _unb64(s["wrapped"], "a slot"), slot_ad(self.hub, "recovery", s["id"])))
            except CryptoError:
                continue
            if self.check(mk):
                return mk
        return None


# ---------- key sources: where the running hub gets MK ----------

class KeySource:
    """Gives the master key: fetch() returns 32 bytes, or None for "no key yet" (locked); it raises KeySourceError when
    the source itself is broken. A TPM credential reaches the hub through the same socket as the keyring (the host's
    socket unit decrypts it), so Linux has one source: SocketSource. KeychainSource is the Mac's."""

    # What the admin runs to put the key where this source reads it ("" when nothing can, e.g. in memory).
    unlock_hint = ""

    def fetch(self) -> Secret | None:
        raise NotImplementedError

    def describe(self) -> str:
        return type(self).__name__

    def bind(self, hub: str) -> None:
        """Told keys.json's hub id before the first fetch (the Keychain item's account is the hub id)."""

    def store(self, mk: bytes) -> None:
        """Put the master key where this source reads it. Only the Keychain can, from the hub's side: the host keyring
        is filled on the host (hiroba-key unlock), never by the hub."""
        raise KeySourceError(f"{self.describe()}: the hub can't store the key there")

    can_store = False


class StaticSource(KeySource):
    """A key held in memory (tests, and a CLI that has just unlocked one). None: locked."""

    def __init__(self, key: bytes | None):
        self._key = None if key is None else Secret(key)

    def fetch(self):
        return self._key

    def describe(self) -> str:
        return "in memory"


class SocketSource(KeySource):
    """A unix socket that writes the key and closes: connect, read to EOF. 32 bytes are the key; 0 bytes mean the host
    has no key yet (locked); anything else is an error. On jerry it is a user .socket unit (Accept=yes, mode 0600) whose
    service runs `keyctl pipe` on the key in the kernel keyring, mounted read-only into the container."""

    MAX = 64

    def __init__(self, path: str, timeout: float = 5.0):
        self.path, self.timeout = str(path), timeout

    def describe(self) -> str:
        return f"socket {self.path}"

    def fetch(self):
        # Only a socket this uid owns, reached by its own name: never one a symlink points at, never another user's.
        try:
            st = os.lstat(self.path)
        except OSError as e:
            raise KeySourceError(f"can't reach the key socket {self.path}: {e.strerror or type(e).__name__}") from None
        if not stat.S_ISSOCK(st.st_mode):
            raise KeySourceError(f"the key socket {self.path} isn't a socket" + (" (it is a symlink)" if stat.S_ISLNK(st.st_mode) else ""))
        if st.st_uid != os.getuid():
            raise KeySourceError(f"the key socket {self.path} belongs to another user (uid {st.st_uid}), not this hub's")
        deadline = time.monotonic() + self.timeout  # for the whole exchange, so a slow trickle can't hold the hub

        def left():
            t = deadline - time.monotonic()
            if t <= 0:
                raise socket.timeout("timed out")
            return t
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            try:
                s.settimeout(left())
                s.connect(self.path)
            except OSError as e:
                raise KeySourceError(f"can't reach the key socket {self.path}: {e.strerror or type(e).__name__}") from None
            buf = bytearray()
            try:
                while len(buf) <= self.MAX:
                    s.settimeout(left())
                    chunk = s.recv(self.MAX + 1 - len(buf))
                    if not chunk:
                        break
                    buf += chunk
            except OSError as e:
                buf[:] = b"\0" * len(buf)
                raise KeySourceError(f"the key socket {self.path} failed mid-read: {e.strerror or type(e).__name__}") from None
        finally:
            s.close()
        n = len(buf)
        try:
            if n == 0:
                return None
            if n != KEY_LEN:
                raise KeySourceError(f"the key socket {self.path} sent {n if n <= self.MAX else 'too many'} bytes; "
                                     "a key is 32 (or none while locked)")
            return Secret(bytes(buf))
        finally:
            buf[:] = b"\0" * n


KEYCHAIN_SERVICE = "hiroba-master-key"
KEYCHAIN_ACCOUNT = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]{0,63}$")  # never a leading "-": security would read an option


class KeychainSource(KeySource):
    """The macOS Keychain: a generic password (service hiroba-master-key, account = keys.json's hub id) in the login
    keychain, holding the key as 64 hex digits. Read with `security find-generic-password -w`; written with `security -i`
    and the command on stdin, so the key is never in an argument list. An item that isn't there is an error, not
    "locked": a hub whose key lives in the Keychain doesn't start without it (design 7.7)."""

    SECURITY = "/usr/bin/security"
    NOT_FOUND = 44  # security's exit status for "The specified item could not be found in the keychain."
    can_store = True
    unlock_hint = "serve.py keys store"

    def __init__(self, account: str = "", run=None):
        if account and not KEYCHAIN_ACCOUNT.match(account):
            raise ValueError("encryption.key: keychain:ACCOUNT takes letters, digits, '.', '_' and '-' (not first)")
        self.account, self._fixed = account, bool(account)
        self._run = run or subprocess.run

    def describe(self) -> str:
        return f"Keychain item {KEYCHAIN_SERVICE}" + (f" ({self.account})" if self.account else "")

    def bind(self, hub: str) -> None:
        if not self._fixed and KEYCHAIN_ACCOUNT.match(hub or ""):
            self.account = hub

    def _need_account(self) -> None:
        if not self.account:
            raise KeySourceError("the Keychain source has no account yet: keys.json's hub id names it")

    def fetch(self):
        self._need_account()
        try:
            r = self._run([self.SECURITY, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", self.account, "-w"],
                          capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as e:
            raise KeySourceError(f"can't run {self.SECURITY}: {type(e).__name__}") from None
        if r.returncode == self.NOT_FOUND:
            raise KeySourceError(f"the {self.describe()} isn't in the Keychain: put the master key there with "
                                 "`serve.py keys store` (it asks for the passphrase or the recovery key)")
        if r.returncode:
            raise KeySourceError(f"security find-generic-password failed (exit {r.returncode}): is the login keychain "
                                 "unlocked?")
        out = bytearray(r.stdout.strip())
        try:
            if len(out) != 2 * KEY_LEN:
                raise KeySourceError(f"the {self.describe()} doesn't hold a key (64 hex digits)")
            try:
                return Secret(bytes.fromhex(out.decode("ascii")))
            except ValueError:
                raise KeySourceError(f"the {self.describe()} doesn't hold a key (64 hex digits)") from None
        finally:
            out[:] = b"\0" * len(out)

    def store(self, mk: bytes) -> None:
        self._need_account()
        if mk is None or len(mk) != KEY_LEN:
            raise CryptoError("a master key is 32 bytes")
        # -U updates an item that is there. The whole command goes on stdin: `security -i` reads it like a shell line.
        cmd = (f"add-generic-password -U -s {KEYCHAIN_SERVICE} -a {self.account} -l \"Hiroba master key\" "
               f"-w {bytes(mk).hex()}\n").encode()
        try:
            r = self._run([self.SECURITY, "-i"], input=cmd, capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as e:
            raise KeySourceError(f"can't run {self.SECURITY}: {type(e).__name__}") from None
        finally:
            cmd = None
        if r.returncode:
            raise KeySourceError(f"security add-generic-password failed (exit {r.returncode})")
        try:  # what it stored is what it reads back
            ok = hmac.compare_digest(bytes(self.fetch() or b""), bytes(mk))
        except KeySourceError:
            ok = False
        if not ok:
            raise KeySourceError(f"the {self.describe()} doesn't read back as the key just stored")


def source_from_spec(spec: str) -> KeySource:
    """The key source a config's encryption.key names: "socket:/absolute/path" (Linux: the host's socket unit, fed by
    the kernel keyring or a TPM credential) or "keychain:" (macOS; "keychain:ACCOUNT" names the item's account, else
    keys.json's hub id does)."""
    if isinstance(spec, str) and spec.startswith("socket:") and spec[len("socket:"):].startswith("/"):
        return SocketSource(spec[len("socket:"):])
    if isinstance(spec, str) and spec.startswith("keychain:"):
        return KeychainSource(spec[len("keychain:"):])
    raise ValueError("encryption.key: \"socket:/absolute/path\" (a unix socket that hands the hub its master key) or "
                     "\"keychain:\" (the macOS Keychain)")


# ---------- the vault: the running hub's keys ----------

class Vault:
    """The hub's master key and the space keys it unwraps, from keys.json and a key source. space_keys() is what a
    sealed store asks on every call: it reloads keys.json when the file changes (a rotation by `serve.py keys`) and,
    while locked, asks the source again. lock() forgets every key and tells each sealed store to drop its cache."""

    RECHECK = 1.0  # seconds between stats of keys.json

    def __init__(self, path, source: KeySource):
        self.path, self.source = Path(path), source
        self._mk: Secret | None = None
        self._kf: KeyFile | None = None
        self._stamp = None
        self._seen = 0.0
        self._spaces: dict = {}
        self._lock = threading.RLock()
        self._listeners: list = []
        # What the last answer of the source was, for the locked hub's strip, its 503 text and board.py doctor:
        # "unknown" (not asked yet), "open", "locked" (no key yet), "wrong" (a key that isn't this hub's: keys.json got
        # a new master key the host doesn't serve yet), "error" (the source is broken). locked_at: when it stopped
        # being open (the start, for a hub that never had the key); was_open: whether this process ever had it.
        self.state, self.locked_at, self.was_open, self.last_error = "unknown", time.time(), False, ""

    def _set_state(self, state: str, err: str = "") -> None:
        if state == "open":
            self.was_open = True
        elif self.state == "open":
            self.locked_at = time.time()
        self.state, self.last_error = state, err[:300]

    def on_forget(self, fn) -> None:
        """Call fn() whenever keys are forgotten or replaced (lock, rotation): a store drops its decrypted rows. Held weakly."""
        ref = weakref.WeakMethod(fn) if hasattr(fn, "__self__") else (lambda f=fn: f)
        with self._lock:
            self._listeners.append(ref)

    def _forget(self) -> None:
        self._spaces = {}
        for r in list(self._listeners):
            fn = r()
            if fn is None:
                self._listeners.remove(r)
            else:
                fn()

    def _file_stamp(self):
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def keyfile(self) -> KeyFile:
        with self._lock:
            now = time.monotonic()
            if self._kf is None or now - self._seen >= self.RECHECK:
                self._seen = now
                stamp = self._file_stamp()
                if self._kf is None or stamp != self._stamp:
                    kf = KeyFile.load(self.path)
                    if self._kf is not None:
                        self._forget()  # rotated: new data keys, maybe a new master key
                    self._kf, self._stamp = kf, stamp
            return self._kf

    def unlock(self) -> str:
        """"open" once the source's key passes keys.json's check, "locked" when the source has no key yet. Raises
        CryptoError when keys.json is unusable, the source is broken, or the key isn't this hub's (WrongKey)."""
        with self._lock:
            try:
                state = self._unlock()
            except WrongKey as e:
                self._set_state("wrong", str(e))
                raise
            except CryptoError as e:
                self._set_state("error", str(e))
                raise
            self._set_state(state)
            return state

    def _unlock(self) -> str:
        kf = self.keyfile()
        if self._mk is not None and kf.check(self._mk):
            return "open"
        self.source.bind(kf.hub)
        mk = self.source.fetch()
        if mk is None:
            self._mk = None
            return "locked"
        if not kf.check(mk):
            self._mk = None
            raise WrongKey(f"the key from {self.source.describe()} isn't this hub's master key: keys.json's check "
                           "value doesn't open with it (after `serve.py keys rotate --master`, give the host the new "
                           "key: hiroba-key unlock, or serve.py keys store on a Mac)")
        self._mk = Secret(mk)
        return "open"

    def recheck(self) -> str:
        """While open: ask the source again, and forget the key when it now answers "no key" (`hiroba-key lock` on the
        host). A broken source or another key changes nothing here: the hub keeps what it has. Returns the state."""
        with self._lock:
            if self._mk is None:
                try:
                    return self.unlock()
                except CryptoError:
                    return self.state
            try:
                mk = self.source.fetch()
            except CryptoError:
                return self.state
            if mk is None:
                self.lock()
            return self.state

    def space_keys(self, space: str) -> SpaceKeys:
        with self._lock:
            kf = self.keyfile()
            if self._mk is None or not kf.check(self._mk):
                if self.unlock() == "locked":
                    raise Locked("the reference's sealed spaces are locked: the hub waits for its key")
            sk = self._spaces.get(space)
            if sk is None:
                sk = self._spaces[space] = kf.space_keys(self._mk, space)
            return sk

    def lock(self) -> None:
        """Forget the master key and every space key (E3's locked hub calls this); stores drop what they decrypted."""
        with self._lock:
            self._mk = None
            self._forget()
            self._set_state("locked")

    @property
    def is_open(self) -> bool:
        return self._mk is not None


# ---------- serve.py keys ----------

KEYS_USAGE = """usage: serve.py keys init [--no-passphrase] [--no-recovery] [--kdf-memory MIB]
                                    make keys.json: a master key, keys for every sealed space, a passphrase slot and
                                    a recovery key (shown once)
       serve.py keys status         what keys.json holds and whether the key source has the key (no secrets)
       serve.py keys add-space SPACE      keys for a space marked "encrypted" after init
       serve.py keys add-passphrase [--kdf-memory MIB]
       serve.py keys add-recovery
       serve.py keys remove-slot ID
       serve.py keys rotate --space SPACE  a new data key for new writes; old rows stay readable
       serve.py keys rotate --master       a new master key: re-wraps every space key; new passphrase and recovery key
       serve.py keys rotate --space SPACE --reencrypt
                                    seal again, under the space's current data key, every row still under an older
                                    one (history and links too); safe while the hub runs; run it again to resume
       serve.py keys retire --space SPACE --dek N
                                    drop data key N from keys.json once no row names it (hub stopped); backups
                                    from before can then no longer be opened with this keys.json
       serve.py keys seal --space SPACE [--dry-run | --purge-plain]
                                    move the space's existing plain store to the sealed layout (hub stopped, space
                                    marked "encrypted" first); --dry-run copies and checks only, with the hub running;
                                    --purge-plain deletes the plain copy kept after the move
       serve.py keys store          put the master key where the key source reads it (the macOS Keychain); on Linux
                                    the host keyring gets it from `hiroba-key unlock` on the host
Passphrases are read from the terminal (or one per line on stdin), never from the command line or the environment.
"""


class _Prompt:
    """Reads secrets from the terminal without echo, or one per line from a pipe."""

    def __init__(self, stdin, stderr):
        self.stdin, self.stderr = stdin, stderr

    def ask(self, label: str) -> str:
        import getpass
        if self.stdin.isatty():
            return getpass.getpass(label)
        self.stderr.write(label + "\n")
        line = self.stdin.readline()
        if not line:
            raise SystemExit("keys: no more input")
        return line.rstrip("\r\n")


def _kdf_params(args: list) -> dict:
    if "--kdf-memory" in args:
        i = args.index("--kdf-memory")
        try:
            mib = int(args[i + 1])
        except (IndexError, ValueError):
            raise SystemExit("keys: --kdf-memory takes a number of MiB")
        del args[i:i + 2]
        return {"memory_kib": mib * 1024}
    return {}


def _master_key(kf: KeyFile, source: KeySource | None, prompt: _Prompt, out) -> Secret:
    """MK for a command that changes keys.json: from the key source when it has it, else a passphrase or recovery key."""
    if source is not None:
        try:
            source.bind(kf.hub)
            mk = source.fetch()
        except KeySourceError:
            mk = None
        if mk is not None and kf.check(mk):
            return Secret(mk)
    if not kf.slots:
        raise SystemExit("keys: the key source has no key and keys.json has no unlock slot")
    text = prompt.ask("Passphrase or recovery key: ")
    mk = kf.unlock_recovery(text) if recovery_key(text) is not None else None
    mk = mk or kf.unlock_passphrase(text)
    if mk is None:
        raise SystemExit("keys: that opens no slot of keys.json; nothing changed")
    return mk


def _new_passphrase(prompt: _Prompt) -> str:
    a, b = prompt.ask("New passphrase: "), prompt.ask("Again: ")
    if a != b:
        raise SystemExit("keys: the two entries differ; nothing changed")
    if len(a) < 12:
        raise SystemExit("keys: use at least 12 characters (a few words works well); nothing changed")
    return a


def _show_recovery(out, sid: str, text: str) -> None:
    out.write(f"\nRecovery key ({sid}). It is shown this once: print it or write it down, and keep it away from this "
              f"machine. With it, the master key can be recovered if the passphrase is lost.\n\n    {text}\n\n")


def _serves(kf: KeyFile, source: KeySource | None) -> bool:
    """Whether the key source hands out keys.json's current master key right now (never raises)."""
    if source is None:
        return False
    try:
        source.bind(kf.hub)
        mk = source.fetch()
    except CryptoError:
        return False
    return mk is not None and kf.check(mk)


def _give_source(kf: KeyFile, source: KeySource | None, mk: bytes, out, err) -> None:
    """After init or a new master key: the Keychain gets it at once; a host keyring is told what to run."""
    if source is None:
        return
    if source.can_store:
        source.bind(kf.hub)
        try:
            source.store(mk)
        except CryptoError as e:
            err.write(f"keys: keys.json is saved, but the key didn't reach the source: {e}. Run `serve.py keys store`.\n")
            return
        out.write(f"The master key is in the {source.describe()}.\n")
        return
    out.write(f"The hub reads the key from {source.describe()}: on the host, run `hiroba-key unlock` (with this "
              "passphrase) so it gets the new key. Until then its sealed spaces stay closed.\n")


def cli(argv: list, path, sealed_spaces: list, source: KeySource | None, stdin, stdout, stderr, stores=None) -> int:
    """`serve.py keys ...`. path: keys.json; sealed_spaces: the spaces the config marks encrypted; source: the configured
    key source, or None; stores: what seal, rotate --reencrypt and retire do to a space's store (ref_seal.Ops; this
    module never opens a store itself), or None."""
    args = list(argv)
    if not args or args[0] in ("-h", "--help"):
        stdout.write(KEYS_USAGE)
        return 0 if args else 2
    why = available()
    if why:
        stderr.write(f"keys: {why}\n")
        return 1
    cmd, rest = args[0], args[1:]
    prompt, out, path = _Prompt(stdin, stderr), stdout, Path(path)
    # A command that changes keys.json holds its lock from the read to the save, prompts included: a second one waits
    # (LOCK_WAIT) or gives up, and never works from a copy the first is about to replace.
    try:
        with contextlib.nullcontext() if cmd == "status" else keyfile_lock(path):
            return _cli(cmd, rest, path, sealed_spaces, source, prompt, out, stderr, stores)
    except KeyFileError as e:
        stderr.write(f"keys: {e}\n")
        return 1


def _flags(rest: list, values: tuple, switches: tuple) -> dict:
    """--name VALUE and --switch arguments; SystemExit with the usage on anything else."""
    got, i = {}, 0
    while i < len(rest):
        a = rest[i]
        if a in values and i + 1 < len(rest) and a not in got:
            got[a], i = rest[i + 1], i + 2
        elif a in switches and a not in got:
            got[a], i = True, i + 1
        else:
            raise SystemExit(KEYS_USAGE)
    return got


def _need_stores(stores) -> None:
    if stores is None:
        raise SystemExit("keys: this command needs the hub's config (run it as serve.py keys)")


def _store_cmd(stores, fn, *a) -> int:
    """Run a command of ref_seal.Ops: its refusals are messages, never tracebacks."""
    _need_stores(stores)
    try:
        return fn(*a)
    except Exception as e:
        if type(e).__name__ in ("Refused", "RefError", "LayoutRefused", "SchemaRefused") or \
                type(e).__module__.split(".")[0] in ("psycopg", "sqlite3"):  # the database refused or isn't there
            raise SystemExit(f"keys: {type(e).__name__ if type(e).__name__ != 'Refused' else 'refused'}: {e}") from None
        raise


def _cli(cmd: str, rest: list, path: Path, sealed_spaces: list, source, prompt, out, stderr, stores=None) -> int:
    try:
        if cmd == "init":
            params = _kdf_params(rest)
            flags = set(rest)
            if flags - {"--no-passphrase", "--no-recovery"}:
                raise SystemExit(KEYS_USAGE)
            if {"--no-passphrase", "--no-recovery"} <= flags:
                raise SystemExit("keys: with neither a passphrase nor a recovery key, the master key couldn't be recovered")
            if path.exists():
                raise SystemExit(f"keys: {path} exists already; nothing changed (rotate keys with `serve.py keys rotate`)")
            mk = Secret(os.urandom(KEY_LEN))
            kf = KeyFile.create(path, mk)
            for sp in sealed_spaces:
                kf.add_space(mk, sp)
            if "--no-passphrase" not in flags:
                kf.add_passphrase(mk, _new_passphrase(prompt), params)
            shown = kf.add_recovery(mk) if "--no-recovery" not in flags else None
            kf.save()
            out.write(f"Made {path} (hub {kf.hub}): keys for {', '.join(sealed_spaces) or 'no space yet'}. Back it up with "
                      "the stores: it is useless without the master key, and the stores are unreadable without it.\n")
            if shown:
                _show_recovery(out, *shown)
            _give_source(kf, source, mk, out, stderr)
            return 0
        kf = KeyFile.load(path)
        if cmd == "status":
            out.write(f"keys.json: {path}\nhub: {kf.hub}\n")
            for sp, v in sorted(kf.spaces.items()):
                out.write(f"space {sp}: data keys {', '.join(sorted(v['dek'], key=int))}, writing with {v['current']}\n")
            for sp in sealed_spaces:
                if sp not in kf.spaces:
                    out.write(f"space {sp}: marked encrypted, but keys.json holds no keys for it (serve.py keys add-space {sp})\n")
            for s in kf.slots:
                extra = f", argon2id {s['memory_kib'] // 1024} MiB, {s['iterations']} passes, {s['lanes']} lanes" \
                    if s["type"] == "passphrase" else ""
                out.write(f"slot {s['id']}: {s['type']}{extra}\n")
            if source is None:
                out.write("key source: none configured (encryption.key)\n")
            else:
                try:
                    source.bind(kf.hub)
                    mk = source.fetch()
                    state = "locked: no key yet" if mk is None else ("has the key" if kf.check(mk) else "WRONG KEY: not this hub's")
                except KeySourceError as e:
                    state = f"unreachable: {e}"
                out.write(f"key source: {source.describe()}: {state}\n")
            return 0
        if cmd == "store" and not rest:
            if source is None or not source.can_store:
                raise SystemExit("keys: " + (f"the hub can't store the key in {source.describe()}: on the host, run "
                                             "hiroba-key unlock" if source is not None else
                                             "no key source configured (encryption.key)"))
            mk = _master_key(kf, None, prompt, out)
            source.bind(kf.hub)
            source.store(mk)
            out.write(f"The master key is in the {source.describe()}; the hub reads it there.\n")
            return 0
        if cmd == "add-space" and len(rest) == 1:
            mk = _master_key(kf, source, prompt, out)
            kf.add_space(mk, rest[0])
            kf.save()
            out.write(f"Keys for space {rest[0]} added to {path}.\n")
            return 0
        if cmd == "add-passphrase":
            params = _kdf_params(rest)
            if rest:
                raise SystemExit(KEYS_USAGE)
            mk = _master_key(kf, source, prompt, out)
            sid = kf.add_passphrase(mk, _new_passphrase(prompt), params)
            kf.save()
            out.write(f"Passphrase slot {sid} added. Remove an old one with `serve.py keys remove-slot ID`.\n")
            return 0
        if cmd == "add-recovery" and not rest:
            mk = _master_key(kf, source, prompt, out)
            shown = kf.add_recovery(mk)
            kf.save()
            _show_recovery(out, *shown)
            return 0
        if cmd == "remove-slot" and len(rest) == 1:
            kf.remove_slot(rest[0])
            kf.save()
            out.write(f"Slot {rest[0]} removed.\n")
            return 0
        if cmd == "rotate" and "--reencrypt" in rest:
            f = _flags(rest, ("--space",), ("--reencrypt",))
            if "--space" not in f:
                raise SystemExit(KEYS_USAGE)
            _need_stores(stores)
            mk = _master_key(kf, source, prompt, out)
            sk = kf.space_keys(mk, f["--space"])
            return _store_cmd(stores, lambda: stores.reencrypt(f["--space"], sk, out))
        if cmd == "seal":
            f = _flags(rest, ("--space",), ("--dry-run", "--purge-plain"))
            if "--space" not in f or ("--dry-run" in f and "--purge-plain" in f):
                raise SystemExit(KEYS_USAGE)
            _need_stores(stores)
            mk = _master_key(kf, source, prompt, out)
            sk = kf.space_keys(mk, f["--space"])
            return _store_cmd(stores, lambda: stores.seal(f["--space"], sk, lambda sp: kf.space_keys(mk, sp),
                                                          "--dry-run" in f, "--purge-plain" in f, out))
        if cmd == "retire":
            f = _flags(rest, ("--space", "--dek"), ())
            if set(f) != {"--space", "--dek"} or not f["--dek"].isdigit():
                raise SystemExit(KEYS_USAGE)
            space, n = f["--space"], int(f["--dek"])
            _need_stores(stores)
            mk = _master_key(kf, source, prompt, out)
            sk = kf.space_keys(mk, space)
            if n not in sk.numbers:
                raise SystemExit(f"keys: space {space} has no data key {n}")
            if n == sk.current:
                raise SystemExit(f"keys: data key {n} is the one space {space} writes with: rotate first (keys rotate "
                                 f"--space {space}), re-encrypt (keys rotate --space {space} --reencrypt), then retire it")
            use = _store_cmd(stores, lambda: stores.dek_use(space, sk))
            if use.get(n):
                raise SystemExit(f"keys: {use[n]} row(s) of space {space} are still sealed under data key {n}: run "
                                 f"`serve.py keys rotate --space {space} --reencrypt` first; nothing changed")
            kf.retire_dek(mk, space, n)
            kf.save()
            out.write(f"Data key {n} of space {space} is gone from {path}: no row of the store names it. A backup of the "
                      "store from before the re-encryption can't be opened with this keys.json any more (one with an "
                      "older keys.json backup still can: delete those too if that was the point).\n")
            return 0
        if cmd == "rotate" and len(rest) == 2 and rest[0] == "--space":
            mk = _master_key(kf, source, prompt, out)
            n = kf.rotate_dek(mk, rest[1])
            kf.save()
            out.write(f"Space {rest[1]} writes with data key {n} from now on; rows sealed before stay readable with the "
                      f"older keys. `serve.py keys rotate --space {rest[1]} --reencrypt` seals them again under it.\n")
            return 0
        if cmd == "rotate" and rest == ["--master"]:
            if _serves(kf, source):
                stderr.write(f"keys: note: {source.describe()} serves the current master key. Once this is done the hub "
                             "refuses it, and every sealed space stays closed (503) until it gets the new one"
                             + ("; this command puts it in the Keychain itself.\n" if source.can_store else
                                ": on the host, run `hiroba-key unlock` with the new passphrase right after.\n"))
            old = _master_key(kf, source, prompt, out)
            passphrase = _new_passphrase(prompt)
            new = Secret(os.urandom(KEY_LEN))
            dropped = kf.rewrap(old, new)
            kf.add_passphrase(new, passphrase)
            shown = kf.add_recovery(new)
            kf.save()
            out.write(f"New master key: every space key re-wrapped, {dropped} old slot(s) replaced by a new passphrase "
                      "slot and recovery key. Wherever the old master key is kept for the hub (the host's keyring), "
                      "replace it: the hub refuses the old one.\n")
            _show_recovery(out, *shown)
            _give_source(kf, source, new, out, stderr)
            return 0
        stderr.write(KEYS_USAGE)
        return 2
    except CryptoError as e:
        stderr.write(f"keys: {e}\n")
        return 1
    except SystemExit as e:
        if isinstance(e.code, str):
            stderr.write(e.code if e.code.endswith("\n") else e.code + "\n")
            return 1
        raise


def private(path) -> bool:
    """Whether a file is readable by its owner only (keys.json must be)."""
    try:
        return stat.S_IMODE(os.stat(path).st_mode) & 0o077 == 0
    except OSError:
        return False


# ---------- python3 refcrypt.py derive KEYS_JSON: hiroba-key's one-shot container ----------

def derive(path, stdin, stdout) -> int:
    """One line on stdin (a passphrase or a recovery key), the master key's 32 raw bytes on stdout once it passes
    keys.json's check value. Exit 1, and nothing on stdout, when it opens no slot. Never prints a secret elsewhere."""
    why = available()
    if why:
        sys.stderr.write(f"derive: {why}\n")
        return 1
    try:
        kf = KeyFile.load(path)
    except CryptoError as e:
        sys.stderr.write(f"derive: {e}\n")
        return 1
    line = stdin.readline()
    text = (line.decode("utf-8", "replace") if isinstance(line, bytes) else line).rstrip("\r\n")
    if not text:
        sys.stderr.write("derive: no passphrase on stdin\n")
        return 1
    mk = kf.unlock_recovery(text) if recovery_key(text) is not None else None
    mk = mk or kf.unlock_passphrase(text)
    text = None
    if mk is None or not kf.check(mk):
        sys.stderr.write("derive: that opens no slot of keys.json\n")
        return 1
    stdout.write(bytes(mk))
    stdout.flush()
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["derive"] and len(sys.argv) == 3:
        sys.exit(derive(sys.argv[2], sys.stdin.buffer, sys.stdout.buffer))
    sys.exit("usage: python3 refcrypt.py derive KEYS_JSON  (passphrase on stdin, the master key on stdout)")
