"""Hiroba: serve a folder of Markdown drafts on the LAN as a review queue.

Layout: <root>/<platform>/<title>.md (e.g. slack/, github/, linear/, decisions/).
Each draft gets Accept / Reject / Edit / Update / Ask; decision cards get option buttons,
one set per question. The home page (the Inbox) lists every pending card with inline actions.
Every action is appended to <root>/.review/decisions.jsonl with the sha256 of the
exact text decided on, so an agent can watch the log, or long-poll /api/wait, and act on it.

Access: this machine always; other machines only when Settings -> Machines -> Other machines is on
(off on a fresh hub), and then only if their MAC (looked up in the ARP table) or IP is listed in the
config, or they pair, or hold the token. Nothing else is allowed by default.
Config: env vars, or ~/.config/hiroba/config.json (see ADMIN.md).
Dotfiles (.review, .obsidian, .DS_Store) are never served.
"""

from __future__ import annotations

import difflib
import hashlib
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys

if sys.version_info < (3, 12):  # before anything that needs a newer Python, so an old one gets this and not a traceback
    sys.exit("The Hiroba hub needs Python 3.12 or newer; this is Python %d.%d. On a Mac: brew install python@3.13 and run install.sh again; or run the hub in Docker: install.sh --container (ADMIN.md)." % sys.version_info[:2])
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import passkey  # noqa: E402  passkey.py next to this file: WebAuthn checks for the reviewer sign-in
import webpush  # webpush.py next to this file: notifications to the reviewer's devices
import board  # board.py next to this file: the session-board core, shared with the CLI
import ids  # ids.py next to this file: session ids, shared with the CLI and the heartbeat hook
from hub import config, metrics, net  # TOKEN, HOST_NAMES, TRUSTED_PROXIES, DATABASE_URL, REF_ASYNC and _own are
# read and assigned as config.X / net.X only: tests and `global` rebind them on the module, one shared binding.
from hub.config import (ACTIVE, ACTIVE_LOCK, AUTO_COLORS, BOARD_LOCK, CLICK, CLICKS,  # noqa: F401
                        COLOR, CONFIG_FILE, DECISIONS, FALLBACK_PLATFORM, FORMATS, HOST, HTML_CSP, LISTENERS, LOCK,
                        PLATFORM_DEFS, PLATFORM_KEY, PORT, REVIEW, ROOT, SIGNAL, STATE, STOPPING, SYSTEM_FOLDERS,
                        WAKE, WATCH_CURSOR, _req, _set, _setting)
from hub.net import local_host, own_addresses  # noqa: F401
from hub.store import (OWNERS, OWNERS_LOCK, SAFE_SEG, TITLE_SEG, VERSIONS, VERSION_LOG, _from_end, _last_version,
                        _load_versions, _rec, _scope, card_owners, click_is_for, clicks_for, history, jsonl_lines,
                        load_owners, load_state, new_clicks, record, sanitize_seg, set_owner, sha, snapshot, stats_of,
                        status_of, version_text, versions, visible, wait_clicks)  # noqa: F401
from hub.messages import (LISTEN_LOCK, MSG, MSGLOG, MSG_LISTENERS, POLLS, POLLS_LOCK, _FOLDED, _end, _higher, _iso_ts,
                        _listen, _save_polls, click_wakes, fold_merged, heal_starts, merge_cursors, messages_for,
                        msg_from, msg_state, msg_to, msg_wakes, note_poll, polls, post_message, recent_messages,
                        signal_counts, wait_both, wait_messages, wake_counts)  # noqa: F401
from hub.pairing import (AGENT_PATHS, DEVICES, PAIR, PAIRS, PAIR_MAX, PAIR_TTL, _dev_stamp, _prune_pairs,
        approved_space, device_for_token, device_space, is_agent_path, listening, load_devices, pair_approve, pair_deny, pair_poll,
        pair_start, pending_pairs, revoke_device, save_devices, single_machine, touch_device,
        ensure_local_key, is_local_key, local_key)  # noqa: F401
# _dev_cache is rebound by `global` in hub.pairing: it lives there and is never imported by name.
from hub.samples import seed_dev_samples
from hub.reviewer import (CHALLENGE_MAX, CHALLENGE_TTL, LOGIN_FREE, LOGIN_MAX_WAIT, PASSCODE_MIN, REVIEWER,
        REVIEWER_COOKIE, REVIEWER_PATHS, REVIEWER_TTL, _challenges, _check_pass, _check_passcode, _cookie_token,
        _hash_pass, _login_fails, _login_key, _login_seen, _new_challenge, _new_session, _rev_load, _rev_lock,
        _rev_save, _take_challenge, _wrong_try, device_label, is_reviewer_path, login_wait, passkey_add,
        passkey_assert, passkey_host, passkey_login, passkey_login_options, passkey_register_options, passkey_remove,
        passcode_login_allowed, passkeys, reauth, reviewer_drop, reviewer_login, reviewer_required, reviewer_session, reviewer_sessions,
        set_passcode, set_passcode_login)  # noqa: F401
from hub.update import (UPDATE_ACTIONS, UPDATE_BUSY_STATES, UPDATE_BUSY_TTL, UPDATE_DIR, update_busy, update_request,
        update_status, update_write_queued)  # noqa: F401
from hub.push import (PUSH, PUSH_EVERY, PUSH_HOSTS, PUSH_SKIP, PUSH_SUBJECT, VAPID, _card_paths, _json_load,
        _json_save_private, _push_lock, card_notice, push_keys, push_remove, push_send, push_subs, push_subscribe,
        push_watch_once, push_watcher)  # noqa: F401
from hub.refs import (RECORD_CARD, REF_PROPOSALS, REL_RE, _load_props, _ref, _ref_lock, _save_props, is_proposal,
        ref_index_text, ref_on, ref_on_click, ref_parse, ref_propose, ref_store)  # noqa: F401
from hub import refs
from hub import sessions  # BORN is rebound by hub.sessions.migrate_ids: read it as sessions.BORN, one shared binding.
from hub.drafts import (COMBINE, FENCE, OPTION, PLATFORM_TITLE, QUESTION, RECO, RESOLVED, SECTION, drafts,  # noqa: F401
        finding_states, fmt_choice, mention_map, parse, parse_choice, parse_decision, parse_findings, parse_report, rebuild,
        resolved_line, unanswered)
from hub.settings import (FEATURES, FORGET_RANGE, SETTINGS, TONES, _apply_platform, _forget_days_of,  # noqa: F401
        auto_color, clean_settings, default_settings, feature, forget_days, lan_default, lan_open, load_settings,  # noqa: F401
        migrate_lan, pinfo, platform_table, save_settings, settings_api, SPACES_OPEN)
from hub.sessions import (BEAT_STATES, CLAIMS, RESERVED_NAMES, SESSIONS, SID_RE, _read_json, _status_file,  # noqa: F401
        _status_owner, _SWEEP_AT, agent_name, board_api, board_data, migrate_ids, purge_sessions, sender_name,
        mark_spaces, stamp_spaces, start_migration, sync_sessions)
from pathlib import Path
from hub.handler import Handler  # the request handler: main() serves it
# Tests reach these page names as serve.X; everything else of the pages is reached as hub.pages.<page>.X.
from hub.pages.today import T_JS  # noqa: F401
from hub.pages.settings import _ver_of  # noqa: F401
from hub.pages.base import JS, _asset_url, dest_html, linkify, short_url  # noqa: F401

# Markdown is rendered in the browser by the bundled vendor/marked.min.js (MIT), so the server
# needs only the standard library.
HERE = Path(__file__).resolve().parent


def cli_set_passcode() -> None:
    import getpass
    if sys.stdin.isatty():
        a, b = getpass.getpass("New reviewer passcode: "), getpass.getpass("Again: ")
    else:  # piped: two lines
        a, b = (sys.stdin.readline().rstrip("\n"), sys.stdin.readline().rstrip("\n"))
    if a != b:
        sys.exit("The two entries differ; nothing changed.")
    if len(a) < PASSCODE_MIN:
        sys.exit(f"Use at least {PASSCODE_MIN} characters (a few words works well); nothing changed.")
    set_passcode(a)
    print(f"Reviewer passcode set in {REVIEWER}. Every browser must sign in again at /login. Passcode sign-in is on.")


def wider_than_host(addr: str, host: str) -> bool:
    """Whether a socket on `addr` listens more widely than the configured host allows. Any address
    is fine when host is 0.0.0.0 or ::; otherwise it must be host itself (a name: one it resolves to)."""
    try:
        if ipaddress.ip_address(host).is_unspecified:
            return False
        allowed = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            allowed = {ipaddress.ip_address(ai[4][0]) for ai in socket.getaddrinfo(host, None)}
        except (OSError, ValueError):
            return True
    try:
        return ipaddress.ip_address(addr) not in allowed
    except ValueError:
        return True


def handed_socket():
    """The listening socket systemd hands over (hiroba.socket), or None. systemd keeps it open
    across restarts of the service, so connections that arrive while one process gives way to the
    next wait in its queue instead of being refused."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        return None
    for k in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        os.environ.pop(k, None)
    return socket.socket(fileno=3)


def main() -> None:
    if config.SPACES_ERROR:  # a policy the hub can't follow as written: stop, never guess (hub/config.py, spaces)
        sys.exit(f"refusing to start: {config.SPACES_ERROR}")
    # First: `serve.py keys seal` and `retire` are refused while these are held, and waited for while one runs, so
    # every check below sees the stores as that command left them.
    refs.hold_running()
    # Encryption configured: the package, keys.json and the key are checked before anything opens (design 7.7). No key
    # yet only keeps the sealed spaces closed; anything else stops the hub. Nothing falls back to a plain store.
    why, note = refs.check_sealed()
    if why:
        sys.exit(f"refusing to start: {why}")
    if note:
        print(f"note: {note}", flush=True)
    same = refs.check_spaces()  # two spaces that are one store, or a store sealed where the config says plain (or the reverse)
    if same:
        sys.exit(f"refusing to start: {same}")
    if config.SPACES_CONF and not reviewer_required():
        print(f"WARNING: {SPACES_OPEN}. Set a reviewer passcode: python3 serve.py set-passcode", flush=True)
    _load_versions()
    start_migration()
    stamp_spaces()  # a hub with spaces: every session from before has its space pinned, once
    mark_spaces()  # and board.py on this machine goes through the API, not the folder
    migrate_lan()  # write down whether other machines are let in, once, before the first request
    seed_dev_samples()  # a dev hub only: its sample cards are back to their shipped text
    try:
        ensure_local_key()  # this machine's agents send it; a dev hub removes one its copy of prod's cards brought
    except OSError as e:
        print(f"warning: no local agent key ({e.strerror or e}): this machine's agents need a paired key or the token",
              flush=True)
    sock = handed_socket()
    if sock and wider_than_host(sock.getsockname()[0], HOST):
        # Never serve on a wider address than configured: a host of 127.0.0.1 behind a socket unit
        # left on 0.0.0.0 would put the inbox on the LAN. Re-running install.sh rewrites the unit.
        sys.exit(f"refusing to start: systemd's socket listens on {sock.getsockname()[0]}, but host is {HOST}. "
                 "Re-run install.sh so hiroba.socket matches.")
    if sock:
        srv = ThreadingHTTPServer(sock.getsockname()[:2], Handler, bind_and_activate=False)
        srv.socket.close()
        srv.socket = sock
        srv.server_name, srv.server_port = socket.getfqdn(), sock.getsockname()[1]
        print(f"Serving {ROOT} on the socket systemd handed over, port {srv.server_port}", flush=True)
    else:
        srv = ThreadingHTTPServer((HOST, PORT), Handler)
        print(f"Serving {ROOT} on http://{HOST}:{PORT}", flush=True)
    if config.LEGACY_ALLOWLIST:
        print("note: allowed_macs in the config is ignored since 0.23.0: MACs aren't checked any more. List the machines' "
              "addresses or ranges in allowed_ips" + ("; until then only this machine gets in." if config.ALLOW_FROM == [None]
                                                    else "."), flush=True)

    def wind_down():
        # Graceful: stop accepting, answer the long-polls now (their clients reconnect to the next
        # process), and give requests in flight a moment to finish.
        STOPPING.set()
        metrics.log("hub.stop")
        for cond in (CLICK, MSG, PAIR, WAKE):
            with cond:
                cond.notify_all()
        srv.shutdown()

    def stop(signum, frame):
        # Only start a thread here: the signal interrupts the main thread wherever it is, and taking a lock that
        # thread already holds (the metrics log's) would never return.
        threading.Thread(target=wind_down, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if webpush.available() and not config.DEV:
        threading.Thread(target=push_watcher, daemon=True).start()
    watch_stop = threading.Event()
    if config.encryption_on():  # the locked hub opens when the key comes, and forgets it when the host does (8.5)
        threading.Thread(target=refs.key_watch, args=(watch_stop,), daemon=True).start()
    elif refs.REF_PENDING.exists():  # clicks queued while a space was locked, and no key_watch now to write them
        threading.Thread(target=refs.pending_watch, args=(watch_stop,), daemon=True).start()
    metrics.log("hub.start")
    threading.Thread(target=metrics.watcher, daemon=True).start()  # card gone, claims run out, no agent listening
    srv.serve_forever()
    end = time.time() + 3
    while ACTIVE[0] and time.time() < end:
        time.sleep(0.05)
    print("Stopped", flush=True)


def cli_local_key_rotate() -> None:
    """serve.py local-key rotate: a new local agent key, written as the user the hub runs as. Run by anyone else (root
    included), the file would belong to them and the hub, or its agents, couldn't read it: refused."""
    rev = config.REVIEW
    if hasattr(os, "geteuid") and rev.exists() and rev.stat().st_uid != os.geteuid():
        sys.exit(f"run this as the user the hub runs as, the owner of {rev}: as anyone else the new key would be "
                 "theirs, and the hub and its agents couldn't read it")
    p = ensure_local_key(rotate=True)
    print(f"a new local agent key is in {p}: this machine's agents read it at their next call" if p else
          "a dev hub has no local agent key: it answers no agent")


USAGE = """usage: serve.py              serve the inbox (settings from the environment and the config file)
       serve.py set-passcode  set the reviewer passcode (reads it from the terminal)
       serve.py keys ...      the keys of the sealed (encrypted) reference spaces: serve.py keys --help
       serve.py local-key rotate   a new local agent key (this machine's agents pick it up; never printed)
       serve.py --help        this text
"""


def cli_keys(argv: list) -> int:
    """serve.py keys: keys.json and its unlock slots (refcrypt.cli). Secrets come from the terminal or stdin only."""
    import refcrypt
    if config.SPACES_ERROR:
        sys.exit(f"keys: {config.SPACES_ERROR}")
    source = refcrypt.source_from_spec(config.ENCRYPTION["key"]) if config.ENCRYPTION.get("key") else None
    return refcrypt.cli(argv, config.KEYS_FILE, config.sealed_spaces(), source, sys.stdin, sys.stdout, sys.stderr,
                        refs.maintenance())

if __name__ == "__main__":
    if sys.argv[1:] in (["--help"], ["-h"]):
        print(USAGE, end="")
    elif sys.argv[1:] == ["set-passcode"]:
        cli_set_passcode()
    elif sys.argv[1:2] == ["keys"]:
        sys.exit(cli_keys(sys.argv[2:]))
    elif sys.argv[1:] == ["local-key", "rotate"]:
        cli_local_key_rotate()
    else:
        main()
