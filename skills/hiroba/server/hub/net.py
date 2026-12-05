"""Who is calling: this machine's own addresses and names.
HOST_NAMES and _own are read and assigned through their modules (config.HOST_NAMES, net._own) so tests and
own_addresses() share one binding."""
import ipaddress
import re
import socket
import subprocess
import time
from pathlib import Path

from hub import config

def own_names() -> set:
    """This machine's own host name as a browser on it reaches the hub, on macOS ("Studio.local"), Linux
    ("jerry", or a full name like "jerry.lan") and Windows ("DESKTOP-4F2K9QZ"): the name, its first label,
    and that label + ".local" (Bonjour, Avahi). Read each call: a rename applies at once."""
    try:
        full = socket.gethostname().strip().lower().rstrip(".")
    except OSError:
        return set()
    short = full.split(".")[0]
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,62})", short) or short == "localhost":
        return set()
    names = {short, short + ".local"}
    if re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,62})(\.[a-z0-9]([a-z0-9-]{0,62}))*", full) and len(full) <= 253:
        names.add(full)
    return names


def local_host(host: str) -> bool:
    """Whether a Host header names this inbox the way a LAN device does: an IP address, localhost,
    a *.local name, or one listed in `hostnames`. A DNS-rebinding page uses its own domain instead."""
    host = host.strip().lower()
    name = host[1:host.index("]")] if host.startswith("[") and "]" in host else host.rsplit(":", 1)[0]
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return bool(name) and (name == "localhost" or name.endswith((".local", ".localhost")) or name in config.HOST_NAMES
                               or name in own_names())


_own = (0.0, set())


def own_addresses() -> set:
    # Re-read every 30s so a DHCP change on the LAN keeps working.
    global _own
    if time.time() - _own[0] > 30:
        # ifconfig on macOS; Linux often lacks net-tools, so fall back to iproute2's `ip -o addr`.
        # Both print "inet <addr>" (Linux adds "/prefix", which the pattern stops before). This runs
        # on every request, so a missing tool must never raise.
        out = ""
        for cmd in (["/sbin/ifconfig"], ["ip", "-o", "addr"]):
            try:
                out = subprocess.run(cmd, capture_output=True, text=True).stdout
            except OSError:
                continue
            if out:
                break
        addrs = set(re.findall(r"inet6? ([0-9a-f.:]+)", out)) | {"127.0.0.1", "::1"}
        if not out:  # a slim container has neither tool: the kernel's routing table lists local addresses
            try:
                addrs |= set(re.findall(r"\|-- ([0-9.]+)\n\s+/32 host LOCAL", Path("/proc/net/fib_trie").read_text()))
            except OSError:
                pass
        _own = (time.time(), addrs)
    return _own[1]
