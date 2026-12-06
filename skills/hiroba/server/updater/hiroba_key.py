#!/usr/bin/env python3
"""hiroba-key: the master key of a container hub's sealed reference, on its Linux host (design 8.3, 8.4).

  hiroba-key unlock [--hub NAME]      ask the passphrase (or the recovery key) without echo, derive the master key in a
                                      one-shot container of the hub's own image (no network, keys.json read-only,
                                      passphrase on stdin, key on stdout), and put it in your kernel keyring
  hiroba-key lock [--hub NAME]        take it out of the keyring: the hub forgets it within a minute, and after a
                                      restart starts locked (refused while a TPM credential serves it: tpm-remove)
  hiroba-key status [--hub NAME]      what the keyring, the socket and a TPM credential hold (never the key)
  hiroba-key tpm-seal [--hub NAME]    a host with a TPM 2.0: seal the key into a systemd credential, so the hub opens
                                      by itself after a reboot; the socket serves it from there
  hiroba-key tpm-remove [--hub NAME]  delete that credential: back to the keyring and `unlock`

NAME is the hub's name from install.sh --container --name (default: "default"). There is no key file anywhere: the hub
reads the key from a unix socket (<config folder>/key/mk.sock, /config/key/mk.sock in the container) whose systemd user
unit runs, for each connection, `keyctl pipe` on the key in your user keyring (or decrypts the TPM credential) and
writes it to the connection; with no key it writes nothing, and the hub stays locked. The keyring is kernel memory: not
on disk, never swapped, gone at reboot. install.sh --container puts this script beside the host updater, writes the
units (--key-units for a hub that exists) and links it as ~/.local/bin/hiroba-key.

The key and the passphrase never go into an argument list, the environment or a log line. Standard library only.
"""
from __future__ import annotations

import argparse
import getpass
import hmac
import importlib.util
import os
import re
import shutil
import socket
import subprocess
import sys

if sys.version_info < (3, 12):
    sys.exit("hiroba-key needs Python 3.12 or newer; this is Python %d.%d." % sys.version_info[:2])
from pathlib import Path

HERE = Path(__file__).resolve().parent
KEY_LEN = 32
RUN = subprocess.run  # tests put a fake here
TIMEOUT = 300  # Argon2id over 256 MiB takes about 1.5 s on a Pi 4; a busy host may take longer


class Fail(Exception):
    pass


def updater():
    """The host updater beside this file: its read_config is the one check of a hub's host config."""
    spec = importlib.util.spec_from_file_location("hiroba_updater_checks", HERE / "updater.py")
    u = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(u)
    return u


def key_desc(name: str) -> str:
    return f"hiroba:mk:{name}"


def unit_base(name: str) -> str:
    """hiroba-key.socket and hiroba-key@.service for the default hub, hiroba-NAME-key.* for another."""
    return "hiroba-key" if name == "default" else f"hiroba-{name}-key"


def sock_path(cfg: dict) -> Path:
    return Path(cfg["config_dir"]) / "key" / "mk.sock"


def cred_path(cfgdir: Path, name: str) -> Path:
    return cfgdir / f"{name}.mk.cred"


def run(argv: list, data: bytes | None = None, timeout: int = 30):
    try:
        return RUN([str(a) for a in argv], input=data, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        raise Fail(f"{argv[0]} isn't installed" + (": sudo apt install keyutils" if argv[0] == "keyctl" else "")) from None
    except subprocess.TimeoutExpired:
        raise Fail(f"{argv[0]} {argv[1] if len(argv) > 1 else ''} took too long") from None


def find_key(name: str) -> str:
    """The id of the hub's key in the user keyring, or ""."""
    r = run(["keyctl", "search", "@u", "user", key_desc(name)])
    out = r.stdout.decode(errors="replace").strip()
    return out if r.returncode == 0 and out.isdigit() else ""


def ask_secret(prompt: str, stdin=None) -> str:
    stdin = stdin or sys.stdin
    if stdin.isatty():
        return getpass.getpass(prompt)
    sys.stderr.write(prompt + "(from stdin)\n")
    return stdin.readline().rstrip("\r\n")


IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")


def image_id(cfg: dict) -> str:
    """The id of the image the hub's container runs right now, else (the container is stopped or gone) of the image
    its tag names here. An id, not the tag: a self-update moves the tag to a newly built image before the container
    runs it, and derive must be the code that reads this keys.json. Never a registry's image."""
    for argv in (["docker", "inspect", "--type", "container", "--format", "{{.Image}}", cfg["container"]],
                 ["docker", "image", "inspect", "--format", "{{.Id}}", cfg["image"]]):
        r = run(argv)
        out = r.stdout.decode(errors="replace").strip()
        if r.returncode == 0 and IMAGE_ID.match(out):
            return out
    raise Fail(f"neither the container {cfg['container']} nor the image {cfg['image']} is on this host: start the hub "
               "first (install.sh --container, or the updater), so the key is worked out by its own image")


def derive(cfg: dict, secret: str) -> bytes:
    """The master key from keys.json and a passphrase or recovery key, worked out in a one-shot container of the hub's
    own image: no network, read-only, no capabilities, as this user, keys.json mounted read-only. The secret goes in on
    stdin and the key comes out on stdout; the host needs no Python crypto."""
    keys = Path(cfg["data"]) / ".review" / "keys.json"
    if not keys.is_file():
        raise Fail(f"{keys} doesn't exist: make it first, in the hub: docker exec -it {cfg['container']} "
                   "python3 /app/serve.py keys init")
    # --log-driver none: the container's stdout is the master key, and Docker's log driver (json-file on the SD card,
    # or journald) would otherwise keep a copy of it. --pull never and an image id: the passphrase only ever goes to
    # the image this host already runs, never to one fetched from a registry because a tag was missing.
    argv = ["docker", "run", "--rm", "-i", "--log-driver", "none", "--pull", "never", "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", f"{os.getuid()}:{os.getgid()}",
            "-v", f"{keys}:/keys.json:ro", "--entrypoint", "python3", image_id(cfg), "/app/refcrypt.py", "derive", "/keys.json"]
    r = run(argv, (secret + "\n").encode(), timeout=TIMEOUT)
    mk = bytes(r.stdout)
    if r.returncode != 0 or len(mk) != KEY_LEN:
        err = r.stderr.decode(errors="replace").strip().splitlines()
        why = err[-1][:200] if err else f"exit {r.returncode}"
        raise Fail(f"no key: {why}")
    return mk


def read_socket(path: Path, timeout: float = 5.0) -> bytes:
    """What the hub would get from its socket right now (bytes, compared and dropped; never printed)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
        buf = b""
        while len(buf) <= 64:
            chunk = s.recv(65 - len(buf))
            if not chunk:
                break
            buf += chunk
        return buf
    finally:
        s.close()


def socket_says(path: Path, want: bytes | None = None) -> str:
    try:
        got = read_socket(path)
    except OSError as e:
        return f"unreachable ({e.strerror or type(e).__name__}): is {path.name}'s unit running? systemctl --user status"
    if not got:
        return "no key (the hub is locked)"
    if len(got) == KEY_LEN:
        if want is None:
            return "a key"
        return "this key" if hmac.compare_digest(got, want) else "ANOTHER key than the one just derived"
    if got.startswith(b"error: "):
        return got.decode("ascii", "replace").strip()[:200]
    return f"{len(got)} bytes, not a key"


def cmd_unlock(cfg: dict, cfgdir: Path, out) -> int:
    name = cfg["name"]
    cred = cred_path(cfgdir, name)
    secret = ask_secret(f"Passphrase of hub {name} (or its recovery key): ")
    if not secret:
        raise Fail("nothing typed; nothing changed")
    out.write("Deriving the master key in a one-shot container (a second or two)...\n")
    out.flush()
    mk = derive(cfg, secret)
    secret = None
    r = run(["keyctl", "padd", "user", key_desc(name), "@u"], mk)
    kid = r.stdout.decode(errors="replace").strip()
    if r.returncode or not kid.isdigit():
        raise Fail("keyctl padd failed: " + r.stderr.decode(errors="replace").strip()[:200])
    # Readable by this user's processes, not only by those that possess the user keyring: the socket's service runs
    # in the user manager, whose session keyring may not link @u, and anything running as this user could ask that
    # socket anyway, so this widens nothing that matters. Its result is checked, but the socket check below is what
    # decides: a key the service can't read shows there as "error: keyctl pipe failed".
    r = run(["keyctl", "setperm", kid, "0x3f030000"])
    if r.returncode:
        out.write("warning: keyctl setperm failed (" + r.stderr.decode(errors="replace").strip()[:200] + "); the socket "
                  "check below says whether the hub can still read the key.\n")
    out.write(f"The key is in your user keyring as {key_desc(name)}.\n")
    if cred.exists():
        out.write(f"Note: {cred} exists, so the socket serves the TPM credential, not the keyring; "
                  "hiroba-key tpm-seal again if the master key changed.\n")
    says = socket_says(sock_path(cfg), mk)
    mk = None
    out.write(f"The hub's socket serves: {says}.\n")
    if says != "this key":
        return 1
    out.write("The hub opens its sealed spaces within a few seconds, without a restart.\n")
    return 0


def cmd_lock(cfg: dict, cfgdir: Path, out) -> int:
    # A TPM credential keeps serving the key whatever the keyring holds: "locked" would be false. Refuse, and change
    # nothing; deleting the credential here would quietly turn a host that opens by itself after a reboot into one
    # that waits for the passphrase, which is tpm-remove's job, asked for by name.
    cred = cred_path(cfgdir, cfg["name"])
    if cred.exists():
        hub = "" if cfg["name"] == "default" else f" --hub {cfg['name']}"
        raise Fail(f"not locked: the TPM credential {cred} keeps serving the key to the hub. Run hiroba-key tpm-remove"
                   f"{hub} first, then hiroba-key lock{hub}")
    kid = find_key(cfg["name"])
    if not kid:
        out.write("No key in the keyring: nothing to lock.\n")
        return 0
    run(["keyctl", "revoke", kid])
    r = run(["keyctl", "unlink", kid, "@u"])
    if r.returncode and find_key(cfg["name"]):
        raise Fail("keyctl unlink failed: " + r.stderr.decode(errors="replace").strip()[:200])
    out.write("Locked: the key is out of the keyring. The running hub forgets it within a minute; after a restart it "
              "starts locked. hiroba-key unlock gives it back.\n")
    return 0


def cmd_status(cfg: dict, cfgdir: Path, out) -> int:
    name, base = cfg["name"], unit_base(cfg["name"])
    out.write(f"hub: {name}\n")
    keys = Path(cfg["data"]) / ".review" / "keys.json"
    out.write(f"keys.json: {keys}" + ("" if keys.is_file() else " (missing: no encryption set up)") + "\n")
    try:
        kid = find_key(name)
        out.write(f"keyring: {key_desc(name)} " + ("is there" if kid else "isn't there (locked)") + "\n")
    except Fail as e:
        out.write(f"keyring: {e}\n")
    cred = cred_path(cfgdir, name)
    out.write(f"TPM credential: {cred}" + (" (the socket serves this)" if cred.exists() else ": none") + "\n")
    r = run(["systemctl", "--user", "is-active", f"{base}.socket"])
    out.write(f"socket unit {base}.socket: {r.stdout.decode(errors='replace').strip() or 'unknown'}\n")
    out.write(f"socket {sock_path(cfg)} serves: {socket_says(sock_path(cfg))}\n")
    swaps = disk_swap()
    if swaps:
        out.write(f"warning: disk swap is on ({', '.join(swaps)}): the hub's memory, the key in it included, can be "
                  "written to that disk\n")
    return 0


def disk_swap(path: str = "/proc/swaps") -> list:
    try:
        lines = Path(path).read_text().splitlines()[1:]
    except OSError:
        return []
    return [ln.split()[0] for ln in lines if ln.split() and not ln.split()[0].startswith("/dev/zram")]


def cmd_tpm_seal(cfg: dict, cfgdir: Path, out) -> int:
    name = cfg["name"]
    if not shutil.which("systemd-creds"):
        raise Fail("systemd-creds isn't installed (systemd 256 or newer has it)")
    r = run(["systemd-creds", "has-tpm2"])
    if r.returncode:
        raise Fail("this host has no usable TPM 2.0 (systemd-creds has-tpm2): use hiroba-key unlock after each reboot")
    secret = ask_secret(f"Passphrase of hub {name} (or its recovery key): ")
    if not secret:
        raise Fail("nothing typed; nothing changed")
    mk = derive(cfg, secret)
    secret = None
    cred = cred_path(cfgdir, name)
    tmp = cred.with_name(cred.name + ".new")
    tmp.unlink(missing_ok=True)
    old = os.umask(0o077)
    try:
        r = run(["systemd-creds", "--user", "encrypt", "--with-key=tpm2", f"--name=hiroba-mk-{name}", "-", tmp], mk)
    finally:
        os.umask(old)
    if r.returncode or not tmp.is_file():
        tmp.unlink(missing_ok=True)
        raise Fail("systemd-creds encrypt failed: " + r.stderr.decode(errors="replace").strip()[:200])
    os.chmod(tmp, 0o600)
    os.replace(tmp, cred)
    says = socket_says(sock_path(cfg), mk)
    mk = None
    out.write(f"Sealed into {cred} (TPM 2.0). The hub's socket serves: {says}.\n")
    return 0 if says == "this key" else 1


def cmd_tpm_remove(cfg: dict, cfgdir: Path, out) -> int:
    cred = cred_path(cfgdir, cfg["name"])
    if not cred.exists():
        out.write("No TPM credential.\n")
        return 0
    cred.unlink()
    out.write(f"Removed {cred}: the socket serves the keyring again (hiroba-key unlock after each reboot).\n")
    return 0


def main(argv: list, out=None) -> int:
    out = out or sys.stdout
    p = argparse.ArgumentParser(prog="hiroba-key", description="The master key of a container hub's sealed reference.")
    p.add_argument("command", choices=("unlock", "lock", "status", "tpm-seal", "tpm-remove"))
    p.add_argument("--hub", default="default")
    a = p.parse_args(argv)
    u = updater()
    try:
        cfg = u.read_config(a.hub, u.HOME)
    except u.ConfigError as e:
        print(f"hiroba-key: {e}", file=sys.stderr)
        return 1
    cfgdir = u.CONFIG_DIR
    try:
        if a.command == "unlock":
            return cmd_unlock(cfg, cfgdir, out)
        if a.command == "lock":
            return cmd_lock(cfg, cfgdir, out)
        if a.command == "status":
            return cmd_status(cfg, cfgdir, out)
        if a.command == "tpm-seal":
            return cmd_tpm_seal(cfg, cfgdir, out)
        return cmd_tpm_remove(cfg, cfgdir, out)
    except Fail as e:
        print(f"hiroba-key: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
