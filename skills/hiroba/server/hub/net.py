"""Who is calling: this machine's own addresses and the MAC behind a LAN address.
HOST_NAMES, PROC_ARP and _own are read and assigned through their modules (config.HOST_NAMES,
net.PROC_ARP, net._own) so tests and own_addresses() share one binding."""
import ipaddress
import re
import socket
import subprocess
import time
from pathlib import Path

from hub import config
from hub.config import _set, _setting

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


_macs: dict = {}


# Optional ARP table dumps (`arp -an` output, refreshed at least every minute) written by a process that
# has Local Network access. Newer macOS hides the ARP table from a launchd-run Python.
ARP_DUMPS = [Path(p).expanduser() for p in _set(_setting("arp_dumps", []))]
PROC_ARP = Path("/proc/net/arp")  # Linux only


def mac_of(ip: str) -> str:
    # arp prints octets without leading zeros (2:0:...); normalise to 02:00:...
    hit = _macs.get(ip)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    # One outgoing UDP packet makes macOS ask for Local Network access (needed to read ARP)
    # and refreshes the neighbour entry; the discard port ignores it.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
            u.sendto(b"", (ip, 9))
    except OSError:
        pass
    out = ""
    for dump in ARP_DUMPS:
        try:
            if time.time() - dump.stat().st_mtime < 60:
                out = next((l for l in dump.read_text().splitlines() if f"({ip}) at " in l), "")
        except OSError:
            continue
        if out:
            break
    mac = ""
    if not out and PROC_ARP.exists():
        # Linux: the kernel's table, no tools needed. Columns: IP, HW type, flags, MAC, mask, device.
        try:
            for line in PROC_ARP.read_text().splitlines()[1:]:
                f = line.split()
                if len(f) >= 4 and f[0] == ip and f[3].replace("0", "").replace(":", ""):  # all zeros: incomplete
                    mac = f[3].lower()
                    break
        except OSError:
            pass
    elif not out:
        try:
            out = subprocess.run(["/usr/sbin/arp", "-n", ip], capture_output=True, text=True).stdout
        except OSError:
            out = ""
    m = re.search(r" at ([0-9a-f:]+) ", out)
    if m:
        mac = ":".join(f"{int(o, 16):02x}" for o in m.group(1).split(":"))
    _macs[ip] = (time.time(), mac)
    return mac
