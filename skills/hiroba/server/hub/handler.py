"""The request handler: routing, access checks and the API, over the hub modules."""
from __future__ import annotations  # "list | None" hints on Python 3.9, the oldest macOS ships

import base64
import binascii
import difflib
import hashlib
import hmac
import ipaddress
import json
import os
import re
import stat
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from http.server import BaseHTTPRequestHandler

import passkey  # passkey.py next to serve.py: WebAuthn checks for the reviewer sign-in
import webpush  # webpush.py next to serve.py: notifications to the reviewer's devices
import board  # board.py next to serve.py: the session-board core, shared with the CLI
import ids  # ids.py next to serve.py: session ids, shared with the CLI and the heartbeat hook
import sessionlog  # sessionlog.py next to serve.py: per-session details and history
from hub import config, metrics, sessions  # config.TOKEN etc. and sessions.BORN are read through their module, never by name
from hub.config import (ACTIVE, ACTIVE_LOCK, APPROVALS, BOARD_LOCK, DECISIONS, HTML_CSP, LISTENERS, LOCK,
                        ROOT, SIGNAL, _req)
from hub.net import (local_host, own_addresses, own_names)
from hub.store import (SAFE_SEG, TITLE_SEG, title_problem, card_owners, load_owners, finding_writers, history, jsonl_lines, load_state, record, replay_approval, sanitize_seg, answer_take_over, ask_take_over, take_over_request,
                       note_resolution, set_owner, sha, snapshot, status_of, version_text, versions, wait_clicks)
from hub.messages import (MSGLOG, down_message_ok, fold_merged, msg_state, post_message, signal_counts, wait_both, wait_messages)
from hub.pairing import (ClearScope, device_for_token, device_space, is_agent_path, key_scope, listeners_seen, listening, load_devices, pair_approve,
                         session_scope, session_space, is_local_key, local_key,
                         pair_deny, pair_poll, pair_start, revoke_device, single_machine, touch_device)
from hub.reviewer import (PASSCODE_BACK, REVIEWER_COOKIE, REVIEWER_PATHS, REVIEWER_TTL, _check_passcode, _cookie_token, _rev_load,
                          _rev_lock, device_label, is_reviewer_path, passkey_add, passkey_host, passkey_login,
                          passcode_login_allowed, passkey_login_options, passkey_register_options, passkey_remove, passkey_required, reauth, reviewer_drop,
                          set_passcode_login,
                          reviewer_login, reviewer_required, reviewer_session)
from hub.update import (CHANNELS, UPDATE_ACTIONS, allowed_channels, branch_allowed, copy_allowed, test_allowed, update_busy, update_channel,
                        update_request, update_status, update_write_queued)
from hub.push import (push_keys, push_latest, push_remove, push_send, push_subscribe)
from hub import refs
from hub.refs import (REL_RE, is_proposal, ref_index_text, ref_on, ref_parse, ref_propose, spaces_on)
from hub.drafts import (ITEM_ID, RESOLUTION_KINDS, STATUS_ORDER, TLDR, VERDICT_WORDS, check_ref, drafts, find_finding, fmt_choice, mail_parts, mailto, mention_map, parse, parse_choice,
                        parse_decision, parse_report, parse_findings, prod_go, rebuild, resolved_line, set_resolution, unanswered)
from hub import logo
from hub.archive import LinkedFolder, archive_card, open_findings, unarchive_card, unpicked_click
from hub.settings import (logo_colour, card_type, clean_settings, feature, forget_days, lan_open, load_settings, pinfo, platform_table, save_settings,
                          settings_api)
from hub.sessions import (BEAT_STATES, RESERVED_NAMES, SESSIONS, SID_RE, agent_name, board_api, sender_name)
from hub.pages.cards import findings_view
from hub.lint import lint_card
from hub.pages.today import (go_line, summary, today_page, urgency_context, _kind as card_kind)
from hub.pages import search as card_search
from hub.pages.ref import (ref_entry_page, ref_page, ref_rows)
from hub.pages.board import (board_page)
from hub.pages.session import route as session_route
from hub.pages.settings import SET_NAMES, settings_page
from hub.pages.login import (login_page)
from hub.pages.base import (HERE, manifest, STATIC, STATIC_TYPES, ago, autolink, chip, dest_html, esc, esc_code, href, page,
                            row, short_url)


def _has_link(rel: Path) -> bool:
    """Whether the card or any folder above it, under the root, is a symbolic link: a link could point a write at
    a file outside the card's folder."""
    return any((ROOT.joinpath(*rel.parts[:i])).is_symlink() for i in range(1, len(rel.parts) + 1))


# Images a card can show: files in the drafts folder, and uploads (`board.py image`) kept in .review/images under
# their sha, served at /images/<name>. Raster types only: an SVG can carry script.
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
IMAGE_MAX = 5 * 1024 * 1024
IMAGE_JSON_MAX = IMAGE_MAX * 4 // 3 + 4096  # the upload is base64 in JSON
IMAGE_NAME = re.compile(r"[0-9a-f]{32}\.(?:png|jpg|gif|webp)")
SHA_HEX = re.compile(r"[0-9a-f]{64}")  # a card version's sha (store.sha), the name of its file in the history
# Anything under the drafts folder can be agent-written: sandboxed, with no scripts, a file can't act as this
# origin (which carries the reviewer's sign-in cookie), and nosniff keeps a browser from reading it as HTML.
FILE_HEADERS = {"Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'",
                "X-Content-Type-Options": "nosniff"}


# Uploads need opens that don't follow links, relative to a folder: POSIX has them, Windows doesn't.
IMAGES_OK = hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd \
    and os.mkdir in os.supports_dir_fd and os.rename in os.supports_dir_fd


def _images_dir(create: bool = False) -> int:
    """A descriptor for .review/images, opened one folder at a time from the root without following a link, so a
    link planted there or swapped in mid-request (the drafts folder is agent-written) can't send a read or a write
    outside it. OSError when it is missing, or a link."""
    fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in (".review", "images"):
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except OSError:
        os.close(fd)
        raise
    return fd


def read_image(name: str) -> bytes | None:
    """An upload's bytes, or None. Its name is the sha256 of its bytes, so a file that doesn't hash to its name (a
    hard link to the config, a file swapped in) isn't one, whatever it is: nothing but an upload is ever served."""
    if not IMAGES_OK or not IMAGE_NAME.fullmatch(name):
        return None
    try:
        dfd = _images_dir()
    except OSError:
        return None
    try:  # O_NONBLOCK: a named pipe planted under the name would otherwise hang this request until a writer came
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
    except OSError:
        return None
    finally:
        os.close(dfd)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            return None
        try:
            data = f.read(IMAGE_MAX + 1)
        except OSError:
            return None
    stem, ext = name.split(".")
    if hashlib.sha256(data).hexdigest()[:32] != stem or image_ext(data) != "." + ext:
        return None
    return data


def image_ext(data: bytes) -> str:
    """The extension an image's bytes say it is, or "" when they aren't a PNG, JPEG, GIF or WebP."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ""


# Internet-routable ranges Python's is_global calls not global: Teredo and 6to4 tunnels reach the hub from anywhere.
_TUNNELS = (ipaddress.ip_network("2001::/32"), ipaddress.ip_network("2002::/16"))


def public_address(ip: str) -> bool:
    """An address on the internet, not the LAN, a VPN (CGNAT, Tailscale) or this machine. Unparseable: public."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return True
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_global or (a.version == 6 and any(a in n for n in _TUNNELS))


# What the request log never records: a query string, or anything after /api/ref/, /api/refui/ or /ref/ (the words
# searched for and the ids read say what the reference holds). Applied to the whole line, so a malformed request
# that the server quotes back is cleaned too.
# Both end only at whitespace (a quote inside an id or a query must not end the match), and the query pattern is
# anchored after whitespace or a quote with possessive runs, so a long line of slashes costs linear time.
_LOG_REF = re.compile(r"(/api/refui/|/api/ref/|/ref/)\S*")
_LOG_QUERY = re.compile(r"(?<![^\s\"'])([^\s\"'?]*+)\?\S*+")


def log_safe(line: str) -> str:
    return _LOG_QUERY.sub(lambda m: m.group(1) if "/" in m.group(1) else m.group(0), _LOG_REF.sub(r"\1-", line))


class Handler(BaseHTTPRequestHandler):
    server_version = "hiroba"

    def handle(self):
        with ACTIVE_LOCK:
            ACTIVE[0] += 1
        try:
            super().handle()
        finally:
            with ACTIVE_LOCK:
                ACTIVE[0] -= 1

    def client_ip(self) -> str:
        """The client's address: the socket's peer, or what a trusted proxy says the client was."""
        peer = self.client_address[0].removeprefix("::ffff:")
        if peer in config.TRUSTED_PROXIES and getattr(self, "headers", None) is not None:  # no headers yet on a garbled request
            real = str(self.headers.get("X-Real-IP", "")).strip().removeprefix("::ffff:")
            try:
                return str(ipaddress.ip_address(real))
            except ValueError:
                pass
        return peer

    def update_post(self, path: str, body: dict, ip: str) -> None:
        action = path.rsplit("/", 1)[-1]
        # Belt and braces: the reviewer gate matches these exact paths, so refuse anything else, and
        # never act without a signed-in reviewer even if routing changes.
        if path not in REVIEWER_PATHS or action not in UPDATE_ACTIONS:
            return self.send(404, b"not found", "text/plain")
        if reviewer_required() and reviewer_session(self.headers.get("Cookie", ""), ip) is None:
            return self.send(401, b"Sign in first: open /login in this browser.", "text/plain")
        if not update_status():
            return self.send(409, b"Self-update isn't set up on this server.", "text/plain")
        if update_busy(update_status()):
            return self.send(409, b"An update is already running.", "text/plain")
        ust = update_status()
        track = update_channel(ust)
        if action == "branches" and track != "branch":
            return self.send(409, b"This hub follows releases, not branches.", "text/plain")
        if action == "copy" and not copy_allowed(ust, config.DEV):
            return self.send(409, b"This hub follows releases, not branches.", "text/plain")
        if action == "test" and not test_allowed(ust, config.DEV):
            return self.send(409, b"Only a dev hub with a current updater can run the tests on demand.", "text/plain")
        if action == "channel":
            # Only a channel the host said it allows; the host checks again and is the lock (design, section 2).
            want = body.get("channel")
            if not isinstance(want, str) or want not in CHANNELS:
                return self.send(400, b"bad request: channel", "text/plain")
            if want not in allowed_channels(ust):
                return self.send(409, b"This server doesn't allow that channel.", "text/plain")
        # Listing, like checking, only reads the repo: the session is enough. A hub with no passcode (and so no
        # passkey: one needs a passcode first) has no reviewer to confirm, so its updates aren't gated either.
        if action != "check" and action != "branches" and reviewer_required():
            st, why = reauth(body, self.headers.get("Host", ""), ip)
            if st == "wait":
                return self.send(429, f"Too many failed tries. Try again in {why} s.".encode(), "text/plain",
                                 headers={"Retry-After": str(why)})
            if st != "ok":
                return self.send(409 if st == "unset" else 401, str(why).encode(), "text/plain")
        sha_ = str(body.get("sha") or "")
        branch, channel, non_ff = "", "", False
        if action == "apply" and track == "branch":
            branch = body.get("branch")
            if not branch_allowed(branch, ust) or not re.fullmatch(r"[0-9a-f]{40}", sha_):
                return self.send(400, b"bad request: branch", "text/plain")
        elif action == "apply" and not re.fullmatch(r"[0-9a-f]{7,40}", sha_):
            return self.send(400, b"bad request: sha", "text/plain")
        if action == "apply" and body.get("allow_non_ff") is True:
            # The one allowed non-fast-forward: back to a release from code that isn't an ancestor of it.
            lat = ust.get("latest") if isinstance(ust.get("latest"), dict) else {}
            if track != "releases" or lat.get("fast_forward") is not False:
                return self.send(409, b"A non-fast-forward switch is only for coming back to a release.", "text/plain")
            non_ff = True
        if action == "channel":
            channel = want
            if channel == "branch":
                branch = body.get("branch") or ""
                if branch and not branch_allowed(branch, ust):
                    return self.send(400, b"bad request: branch", "text/plain")
        use_updater = action == "apply" and body.get("dev_updater") is True
        if use_updater and not (config.DEV and track == "branch"):
            return self.send(409, b"Only a dev hub can use a branch's updater.", "text/plain")
        sess = reviewer_session(self.headers.get("Cookie", "")) or {}
        label = sess.get("label") or "the reviewer"
        req = update_request(action, sha_, label, branch, channel, non_ff, use_updater)
        # Flip the status to "queued" at once (guarded) so update_busy() is true before the host updater
        # wakes and the page's poller has something to show. Never for "check", which only fetches.
        if action in ("apply", "rollback", "copy", "channel", "test"):
            update_write_queued(label)
        print(f"update requested: {action} {branch} {sha_[:12]} from {ip}", flush=True)
        return self.send_json(202, req)

    def push_post(self, path: str, body: dict) -> None:
        if config.DEV:
            return self.send(403, b"dev hub: notifications are off", "text/plain")
        if not webpush.available():
            return self.send(503, b"notifications need the cryptography package on the server (the container has it)", "text/plain")
        if path == "/api/push/subscribe":
            try:
                rec = push_subscribe(body.get("subscription"), device_label(self.headers.get("User-Agent", "")))
            except webpush.PushError as e:
                return self.send(400, f"Notifications not turned on: {e}.".encode(), "text/plain")
            print(f"push: notifications on for {rec['label']}", flush=True)
            return self.send_json(200, {"id": rec["id"], "label": rec["label"]})
        if path == "/api/push/remove":
            return self.send_json(200 if push_remove(str(body.get("id") or "")) else 404, {})
        out = push_send({"title": "Hiroba", "body": "Notifications work on this device.", "url": "/settings#sec-notify",
                         "tag": "hiroba-test"}, only=str(body.get("id") or ""))
        return self.send_json(200, out)

    def session_cookie(self, tok: str) -> str:
        # Secure when the browser reached us over HTTPS (through the proxy): then it's never sent in clear.
        return (f"{REVIEWER_COOKIE}={tok}; Path=/; Max-Age={REVIEWER_TTL}; HttpOnly; SameSite=Lax"
                + ("; Secure" if self.via_https() else ""))

    def passkey_unusable(self) -> str:
        """Why passkeys can't be used on this request, or ""."""
        if not passkey.available():
            return "Passkeys need the cryptography package on the server (the container has it)."
        if not passkey_host(self.headers.get("Host", "")) or not self.via_https():
            names = ", ".join(f"https://{h}" for h in sorted(config.HOST_NAMES)) or "an https name listed in hostnames"
            return f"Passkeys work only over HTTPS on this inbox's name: open {names}."
        return ""

    def via_https(self) -> bool:
        peer = self.client_address[0].removeprefix("::ffff:")
        return (peer in config.TRUSTED_PROXIES and getattr(self, "headers", None) is not None
                and str(self.headers.get("X-Forwarded-Proto", "")).lower() == "https")

    def tls_or_loopback(self) -> bool:
        """Whether this request's bytes never crossed a network in the clear: HTTPS as a trusted proxy reports it
        (via_https), or a direct connection from this machine's loopback (no proxy, no forwarding header). What a
        sealed space is served over; plain HTTP from the LAN, even from this machine's own LAN address, is not."""
        if self.via_https():
            return True
        try:
            return self.direct_from_here() and ipaddress.ip_address(self.client_ip()).is_loopback
        except ValueError:
            return False

    SEALED_KEY_MSG = b"this key's space is HTTPS only: set url to the https name"

    def sealed_in_clear(self) -> bool:
        """Answer 403 and return True for a request whose key works in a sealed space, or reads one, when it came over
        plain HTTP from another machine: every route, not only the reference, since the key, the session's task line,
        its messages and its cards would cross the LAN in the clear as well. A key of an unsealed space, a request with
        no key, and a hub with no sealed space are let through unchanged."""
        if config.DEV or not config.SPACES_CONF:
            return False
        space = self.key_space()
        if space is None or not config.view_sealed(space) or self.tls_or_loopback():
            return False
        self.send(403, self.SEALED_KEY_MSG, "text/plain")
        return True

    def key_space(self) -> str | None:
        """The space of the key this request sent: a paired machine's, or the base space for the shared token; None
        for no key or one this hub doesn't know."""
        sent = self.bearer()
        if not sent:
            return None
        dev = device_for_token(sent)
        if dev:
            return device_space(dev)
        try:
            shared = bool(config.TOKEN) and hmac.compare_digest(sent, config.TOKEN)
        except TypeError:  # a non-ASCII bearer: no key of this hub
            shared = False
        return config.BASE_SPACE if shared else None

    def https_only_mark(self) -> dict:
        """{"https_only": true} in a reply to a key this hub serves only over HTTPS (its space is sealed or reads a
        sealed one), else {}: the client records it beside that key and never sends the key in the clear again, the
        personal key included (SKILL.md). A hub with nothing sealed, or one in dev mode, answers as before."""
        if config.DEV or not config.SPACES_CONF:
            return {}
        space = self.key_space()
        return {"https_only": True} if space is not None and config.view_sealed(space) else {}

    def bearer(self) -> str:
        auth = self.headers.get("Authorization", "")
        return auth[7:] if auth.startswith("Bearer ") else ""

    def via_proxy(self) -> bool:
        """Whether this request reached us through a trusted reverse proxy, so client_ip() is a
        forwarded address (X-Real-IP) and the socket peer is the proxy, not the client. A forwarded
        address is attacker-controlled, so it must never earn the machine-local shortcut below."""
        peer = self.client_address[0].removeprefix("::ffff:")
        if peer not in config.TRUSTED_PROXIES or getattr(self, "headers", None) is None:
            return False
        real = str(self.headers.get("X-Real-IP", "")).strip().removeprefix("::ffff:")
        try:
            ipaddress.ip_address(real)
            return True
        except ValueError:
            return False

    # Headers a reverse proxy or tunnel adds (nginx, Caddy, cloudflared, tailscale serve...). A request
    # carrying one came from somewhere else, whatever the socket's address says.
    FORWARD_HEADERS = ("X-Forwarded-For", "X-Real-IP", "Forwarded", "X-Forwarded-Host", "X-Forwarded-Proto",
                       "Via", "Cf-Connecting-Ip", "Tailscale-User-Login")

    def direct_from_here(self) -> bool:
        """A connection from one of this machine's own addresses that no proxy or tunnel relayed: not
        through a trusted proxy, no forwarding header, and a Host that is an IP address or localhost.
        A proxy or tunnel on this host (nginx, cloudflared, ssh -R) that isn't in trusted_proxies
        connects from 127.0.0.1 too, and passes on the public name it was reached by."""
        if self.via_proxy() or self.client_ip() not in own_addresses():
            return False
        if any(self.headers.get(h) is not None for h in self.FORWARD_HEADERS):
            return False
        host = str(self.headers.get("Host", "")).strip().lower()
        name = host[1:host.index("]")] if host.startswith("[") and "]" in host else host.rsplit(":", 1)[0]
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            pass
        if name == "localhost" or name.endswith(".localhost"):
            return True
        # This machine's own name ("studio", "studio.local"), from one of its LAN addresses: a browser here
        # reaching the hub by name. Not from loopback, where a proxy on this host would pass on that name.
        try:
            loop = ipaddress.ip_address(self.client_ip()).is_loopback
        except ValueError:
            return False
        return not loop and name in own_names()

    def other_machines_blocked(self) -> bool:
        """Answer 403 and return True when this request isn't from this machine and the "Other machines"
        setting is off. Then nothing admits it: not an allowlisted MAC or IP, a paired key, the shared token, a
        trusted proxy or a signed-in reviewer. Read from settings.json per request, so no restart is needed."""
        if self.direct_from_here() or lan_open():
            return False
        self.send(403, b"forbidden", "text/plain")
        return True

    def allowed(self) -> bool:
        """The network gate, before anyone is identified: this machine always; another one only while "Other
        machines" is on and, when allowed_ips lists addresses, from one of them (a paired machine's key opens the
        agent API from anywhere, as it did in 0.22). Passing it admits nothing by itself: admit() then wants a key
        or a signed-in browser. The "this machine" shortcut is only for a genuine direct connection
        (direct_from_here): a proxied request claiming X-Real-IP: 127.0.0.1 is another machine."""
        if self.direct_from_here():
            return True
        if self.other_machines_blocked():
            return False
        peer = self.client_address[0].removeprefix("::ffff:")
        if peer in config.TRUSTED_PROXIES and not self.via_proxy():
            # A trusted proxy that doesn't say who the client is would make every client look like the proxy: one
            # address for the filter, the pairing check and the wrong-passcode waits.
            self.send(403, b"forbidden: the proxy must send X-Real-IP", "text/plain")
            return False
        if not config.allowed_from(self.client_ip()):
            if not config.DEV and is_agent_path(urllib.parse.urlparse(self.path).path) and (
                    device_for_token(self.bearer()) or self.local_key_ok()):
                return True
            self.send(403, b"forbidden", "text/plain")
            return False
        return True

    # What a signed-out browser must reach to sign in, and nothing more. Pairing (/api/pair/start, /api/pair/poll)
    # is routed before admit(): the asking machine has no key yet, and a signed-in reviewer approves it.
    OPEN_PATHS = {"/login", "/login/", "/api/login", "/api/passkey/login/options", "/api/passkey/login",
                  "/sw.js", "/manifest.webmanifest", "/favicon.ico"}
    # Reads that agents make as well as the pages, so a key or a signed-in browser. The agent API (AGENT_PATHS and
    # the reference) is in this class too; its handlers then hold it to the key where only an agent may act.
    SHARED_GETS = {"/api/settings", "/api/update", "/api/listening", "/api/sha"}
    # Reads for the reviewer alone: a signed-in browser, or a program on the hub's own machine (board.py metrics there).
    # An agent key never opens them: the numbers say how the reviewer works.
    REVIEWER_GETS = {"/api/metrics"}

    def browser_ok(self) -> bool:
        """A browser the reviewer signed in. A hub with no passcode has no one to sign in, so only this machine
        counts as the reviewer there, and another machine's browser is told to set a passcode first."""
        if reviewer_required():
            return reviewer_session(self.headers.get("Cookie", ""), self.client_ip()) is not None
        return self.direct_from_here()

    def admit(self, path: str, get: bool, query: str = "") -> bool:
        """Every request past the network gate is an agent with a key or the reviewer's signed-in browser, except
        OPEN_PATHS and the static files. Answers and returns False otherwise: a page sends a signed-out browser to
        /login, anything else gets 401."""
        if path in self.OPEN_PATHS or (get and path.startswith("/_static/")):
            return True
        if path in self.REVIEWER_GETS:
            if get and config.DEV and self.is_local():  # a dev hub answers no agent or program, as for the agent API
                self.send(403, config.DEV_AGENT_MSG.encode(), "text/plain")
                return False
            if get and (self.browser_ok() or self.is_local()):
                return True
            self.send(403, b"Only the signed-in reviewer, or the hub's own machine, can read this: an agent key does not.",
                      "text/plain")
            return False
        shared = is_agent_path(path) or (get and path in self.SHARED_GETS)
        if shared and config.DEV and self.is_local():
            # A dev hub answers no agent: not even this machine's own, which with no passcode would pass as the
            # reviewer below. Its pages' scripts are a browser, and still read these.
            self.send(403, config.DEV_AGENT_MSG.encode(), "text/plain")
            return False
        if self.browser_ok():
            return True
        if shared and self.has_key():
            return True
        if shared and config.DEV:
            self.send(403, config.DEV_AGENT_MSG.encode(), "text/plain")
            return False
        if get and not path.startswith("/api/"):
            back = path + ("?" + query if query else "")
            self.send(302, b"", "text/plain", {"Location": "/login?next=" + urllib.parse.quote(back, safe="")})
            return False
        self.send(401, b"Sign in first (open /login in this browser), or send an agent key.", "text/plain")
        return False

    def plain_public(self) -> bool:
        """Plain HTTP from a public address: a passcode sent on it would cross the internet in the clear. A private,
        loopback, link-local or shared (CGNAT, Tailscale's 100.64/10) address may still use plain HTTP on its LAN."""
        return not self.via_https() and public_address(self.client_ip())

    def resolve(self, raw: str, missing_ok: bool = False):
        # A non-str path (bad JSON body) or an embedded NUL byte would raise rather than 404, dropping
        # the connection; treat anything malformed as "not found" so the caller answers a clean 4xx.
        # With missing_ok a path to nothing resolves too (same guards, no case check: there is no name on
        # disk to match), for an approval retried after its card was removed.
        try:
            rel = Path(urllib.parse.unquote(raw).lstrip("/"))
            target = (ROOT / rel).resolve()
            if not target.is_relative_to(ROOT) or any(p.startswith(".") for p in rel.parts):
                return None, None
            if not target.exists():
                return (rel, target) if missing_ok and rel.parts else (None, None)
            # On a case-insensitive disk (macOS) "findings/Card.md" opens "findings/card.md", but owners,
            # claims and state are keyed by the exact name: a case variant would miss the owner check in
            # /api/finding and split a card's state. Only the name as it is on disk resolves.
            here = ROOT
            for part in rel.parts:
                if part not in os.listdir(here):
                    return None, None
                here = here / part
        except (TypeError, ValueError, OSError):
            return None, None
        return rel, target

    def card_raw(self, raw: str) -> None:
        """A card's text as it is on disk, for an agent (the page renders it for the reviewer). Only a .md card of a
        space this request reads, never through a link: anything else is answered as a card that isn't there."""
        rel, target = self.resolve(raw)
        scope = self.session_scope()
        if (target is None or not target.is_file() or rel.suffix.lower() != ".md" or _has_link(rel)
                or (scope is not None and refs.card_space(rel.as_posix()) not in scope.spaces)):
            return self.send_json(404, {"error": "unknown", "message": "no such card"})
        data = target.read_bytes()
        self.send_json(200, {"path": rel.as_posix(), "sha": sha(data), "content": data.decode("utf-8", errors="replace")})

    def do_GET(self):
        try:
            self._get()
        except ids.IdError as e:  # e.g. a registry file that is empty or garbled: 503, never a silent reset
            self.id_error(e)

    def _get(self):
        url = urllib.parse.urlparse(self.path)
        # DNS-rebinding: a page on an attacker's domain that re-points at this inbox's address would be
        # same-origin and could read these responses. The POST side checks the Host in same_site(); do
        # the same for GET, so the inbox answers only to an IP, a local name, or a configured hostname.
        if not local_host(self.headers.get("Host", "")):
            return self.send(403, b"forbidden: unexpected host", "text/plain")
        if url.path.startswith("/api/pair/") and config.DEV:
            return self.send(403, b"dev hub: pairing is off", "text/plain")
        if url.path == "/api/local-proof":  # asked before a key is sent, so it can't need one
            return self.local_proof(url.query)
        if url.path == "/api/pair/poll":  # the asking machine has no key yet; see pair_start_req
            if not self.allowed():
                return
            return self.pair_poll_req(url.query)
        if not self.allowed() or not self.admit(url.path, True, url.query) or self.sealed_in_clear():
            return
        _req.required = reviewer_required()
        _sess = reviewer_session(self.headers.get("Cookie", "")) if _req.required else None
        _req.signed_in = not _req.required or _sess is not None
        _req.sess_id = (_sess or {}).get("id", "")  # this browser's own session, left out of Settings' list
        # Re-issue a valid cookie on pages, so ones set before 0.14.5 (SameSite=Strict) turn Lax.
        _req.refresh = _cookie_token(self.headers.get("Cookie", "")) if _req.required and _req.signed_in else ""
        _req.here = self.direct_from_here()  # Settings words the Other machines switch differently for another machine
        _req.pk_host = "" if self.passkey_unusable() else passkey_host(self.headers.get("Host", ""))
        _req.scope = self.session_scope()  # the "no agent is listening" banner counts only the listeners this caller sees
        if url.path in ("/login", "/login/"):
            return self.send(200, login_page(_req.signed_in, _req.required, passkey_host(self.headers.get("Host", "")),
                                             self.via_https(), self.plain_public()))
        if url.path.startswith("/_static/") and logo.lookup(url.path[9:]):  # the logo in a palette colour, made on request
            data, ctype = logo.lookup(url.path[9:])
            ver = urllib.parse.parse_qs(url.query).get("v", [""])[0]
            keep = {"Cache-Control": "private, max-age=31536000, immutable"} if ver == hashlib.sha256(data).hexdigest()[:10] else None
            return self.send(200, data, ctype, keep)
        if url.path.startswith("/_static/") and url.path[9:] in STATIC:
            try:
                name = url.path[9:]
                data = (HERE / STATIC[name]).read_bytes()
                # Kept for good only under the URL that names these exact bytes (the pages' ?v=<hash>); any other
                # request for the file stays no-store, as before.
                ver = urllib.parse.parse_qs(url.query).get("v", [""])[0]
                keep = {"Cache-Control": "private, max-age=31536000, immutable"} if ver == hashlib.sha256(data).hexdigest()[:10] else None
                return self.send(200, data, STATIC_TYPES[Path(name).suffix], keep)
            except OSError:
                return self.send(404, b"static file missing; reinstall", "text/plain")
        if url.path.startswith("/_static/"):  # open to the signed-out: never fall through to the drafts folder
            return self.send(404, b"not found", "text/plain")
        if url.path == "/sw.js":  # at the root, so the worker's scope is the whole inbox
            return self.send(200, (HERE / "static" / "sw.js").read_bytes(), "text/javascript; charset=utf-8")
        if url.path == "/manifest.webmanifest":  # lets a phone add the inbox to its Home Screen (iOS push needs that)
            return self.send(200, json.dumps(manifest()).encode(), "application/manifest+json")
        if url.path == "/api/push/latest":
            # The details a push left out, for the service worker. Only the reviewer's signed-in browser: it is
            # in neither AGENT_PATHS nor SHARED_GETS, so admit() turns an agent key away (401) and allowed()
            # refuses a paired machine's key from an address the allowlist doesn't cover.
            if not self.browser_ok():
                return self.send(401, b"Sign in first.", "text/plain")
            return self.send(200, json.dumps(push_latest(urllib.parse.parse_qs(url.query).get("id", [""])[0],
                                                         keep=lambda rel: not self.card_sealed(rel)), ensure_ascii=False).encode(), "application/json", {"Cache-Control": "no-store"})
        if url.path == "/api/push/key":
            if config.DEV:
                return self.send(403, b"dev hub: notifications are off", "text/plain")
            if not webpush.available():
                return self.send(503, b"notifications need the cryptography package on the server (the container has it)", "text/plain")
            return self.send_json(200, {"key": push_keys()["public"]})
        if url.path == "/favicon.ico":  # browsers that ignore <link rel=icon> still get the mark
            return self.send(200, logo.asset("favicon.svg", logo_colour()), "image/svg+xml")
        if self.page_off_limits(url.path):
            return self.send(403, b"On a hub with spaces the pages are the reviewer's: open them in a browser. "
                                  b"Agents read the board with board.py list.", "text/plain")
        if url.path in ("/today", "/today/"):  # the old Today page: it is the Inbox now
            return self.send(302, b"", "text/plain", {"Location": "/" + ("?" + url.query if url.query else "")})
        if url.path == "/":
            qs = urllib.parse.parse_qs(url.query)
            sp = card_search.params(qs)  # the lane, or a search through every card, whose pending results are cards
            return self.send(200, today_page(qs) if sp["show"] == "needs" or (sp["show"] == "all" and sp["on"]) else self.listing(Path(""), qs))
        if url.path in ("/settings", "/settings/"):
            return self.send(200, settings_page())
        if url.path.startswith("/settings/"):
            slug = url.path[len("/settings/"):].rstrip("/")
            if slug not in SET_NAMES:
                return self.send(404, page("Not found", "<div class='empty'>No such Settings section. <a href='/settings'>Back to Settings</a>.</div>"))
            return self.send(200, settings_page(slug))
        if url.path == "/api/settings":
            # The key source and its state are for the reviewer and for board.py doctor on the hub's own machine. Any
            # other key gets the rest: an agent needs only "locked or not", which a reference call's 503 tells it.
            enc = self.direct_from_here() or (reviewer_required() and
                                              reviewer_session(self.headers.get("Cookie", ""), self.client_ip()) is not None)
            return self.send(200, json.dumps(settings_api(encryption=enc), ensure_ascii=False).encode(), "application/json")
        if url.path == "/api/update":
            return self.send(200, json.dumps(update_status()).encode(), "application/json")
        if url.path in ("/board", "/board/"):
            if not feature("board"):
                return self.send(404, page("Not found", "<div class='empty'>The Sessions board is off. Turn it on in <a href='/settings'>Settings</a>.</div>"))
            return self.send(200, board_page())
        if url.path.startswith("/board/") and len(url.path) > 7:   # one session's page; see hub/pages/session.py
            if not feature("board"):
                return self.send(404, page("Not found", "<div class='empty'>The Sessions board is off. Turn it on in <a href='/settings'>Settings</a>.</div>"))
            code, body, where = session_route(url.path[7:], url.query)
            if code == 302:
                return self.send(302, b"", "text/plain", {"Location": where})
            return self.send(code, body)
        if url.path == "/api/metrics":  # admit() let only the reviewer or this machine in
            try:
                days = float(urllib.parse.parse_qs(url.query).get("days", ["30"])[0])
            except ValueError:
                days = -1
            if not 1 <= days <= 3650:  # also refuses nan and inf
                return self.send(400, b"bad request: days is a number from 1 to 3650", "text/plain")
            return self.send_json(200, metrics.report(days))
        if url.path == "/api/summary":  # the macOS menu bar app: counts only, behind the agent key
            if not self.token_ok():
                return
            return self.send_json(200, summary(self.session_scope()))
        if url.path == "/api/board":
            if not feature("board"):
                return self.send(404, b"board is off", "text/plain")
            return self.send(200, json.dumps(board_api(self.session_scope()), default=str).encode(), "application/json")
        if url.path == "/api/session":
            return self.session_get(url.query)
        if url.path == "/api/inbox":
            return self.inbox(url.query)
        if url.path == "/api/ref" or url.path.startswith("/api/ref/"):
            return self.ref_get(url.path, url.query)
        if url.path in ("/ref", "/ref/") or url.path.startswith("/ref/"):
            if not feature("reference"):
                return self.send(404, page("Not found", "<div class='empty'>The Reference page is off. Turn it on in <a href='/settings'>Settings</a>.</div>"))
            q = urllib.parse.parse_qs(url.query)
            st, down, hidden = self.ref_page_view()
            if st is None and hidden:
                return self.send(403, page("HTTPS only", f"<div class='empty'>{esc(self.sealed_page_msg())}</div>"))
            space = q.get("space", [""])[0]
            if url.path.strip("/") == "ref":
                return self.send(200, ref_page(st, q.get("q", [""])[0][:300], q.get("kind", [""])[0], q.get("retired", [""])[0] == "1",
                                               space, down, hidden))
            return self.send(200, ref_entry_page(st, urllib.parse.unquote(url.path[len("/ref/"):]), space))
        if url.path == "/api/wait":
            q = urllib.parse.parse_qs(url.query)
            try:
                after, timeout = int(q.get("after", ["0"])[0]), min(float(q.get("timeout", ["1500"])[0]), 3000)
                mafter = max(0, int(q.get("mafter", ["0"])[0]))
            except ValueError:
                return self.send(400, b"bad request", "text/plain")
            if "as" in q:
                # One session's wait: clicks on its cards, and, with a key, its messages too. Only a
                # caller with a key may register a session by naming it.
                keyed = self.has_key()
                rec = self.actor(q["as"][0], q.get("sid", [""])[0], q.get("host", [""])[0], mint=keyed, standin=not keyed, touch=keyed)
                if rec is None:
                    return
                msgs = q.get("msgs", ["1"])[0] != "0" and keyed
                d = wait_both(rec, after, mafter, max(0.0, timeout), msgs, wake=q.get("wake", ["0"])[0] == "1")
                return self.send_json(200, {**d, "me": self.me(rec)})
            d = wait_clicks(q.get("who", ["agent"])[0][:64], after, timeout, self.session_scope())
            return self.send(200, json.dumps(d).encode(), "application/json")
        if url.path == "/api/signal":
            return self.signal_req(url.query)
        if url.path == "/api/listening":
            return self.send(200, json.dumps({k: listening(k) for k in listeners_seen(self.session_scope())}).encode(), "application/json")
        if url.path == "/api/card":
            return self.card_raw(urllib.parse.parse_qs(url.query).get("path", [""])[0])
        if url.path == "/api/sha":
            rel, target = self.resolve(urllib.parse.parse_qs(url.query).get("path", [""])[0])
            s = sha(target.read_bytes()) if target is not None and target.is_file() and not self.file_sealed(rel) else ""
            return self.send(200, json.dumps({"sha": s}).encode(), "application/json")
        if url.path.startswith("/images/") and IMAGE_NAME.fullmatch(url.path[len("/images/"):]):
            name = url.path[len("/images/"):]
            if isinstance(self.session_scope(), ClearScope):  # an upload is on record for no space: fail closed (file_sealed)
                return self.send(403, config.sealed_msg("image").encode(), "text/plain")
            data = read_image(name)
            if data is not None:  # named by its sha, so it never changes: the browser may keep it
                return self.send(200, data, IMAGE_TYPES["." + name.split(".")[1]],
                                 headers={**FILE_HEADERS, "Cache-Control": "private, max-age=31536000, immutable"})
        rel, target = self.resolve(url.path)
        key = urllib.parse.unquote(url.path).strip("/")
        if target is None and key in platform_table():
            # a platform set up in Settings whose folder doesn't exist yet: an empty tab, ready for drafts
            self.send(200, self.listing(Path(key), urllib.parse.parse_qs(url.query)))
        elif target is None:
            self.send(404, page("Not found", "<div class='empty'>Not found. It may have been sent and removed.</div>"))
        elif target.is_dir():
            self.send(200, self.listing(rel, urllib.parse.parse_qs(url.query)))
        elif self.file_sealed(rel):  # a sealed space's card, or a file beside one
            what = "card" if target.suffix.lower() == ".md" else "file"
            self.send(403, page("HTTPS only", f"<div class='empty'>{esc(config.sealed_msg(what))}</div>"))
        elif target.suffix.lower() == ".md":
            self.send(200, self.draft(target, rel))
        else:
            ctype = {".html": "text/html; charset=utf-8", ".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml",
                     **IMAGE_TYPES}.get(target.suffix.lower(), "application/octet-stream")
            self.send(200, target.read_bytes(), ctype, headers=FILE_HEADERS)

    def same_site(self) -> bool:
        """Refuse cross-site request forgery. A page on another site, open in the browser of an
        allowed device (the reviewer's phone), could otherwise POST here and pass the address check,
        approving a pairing or a decision. Three checks: a JSON body, which a browser sends to
        another site only after a CORS preflight this server never answers; an Origin, when sent,
        that is this server; and a Host that is an address or a local name, so a DNS-rebinding page
        posing as this server is refused too. board.py, the hook and the pages all send JSON."""
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        host, origin = self.headers.get("Host", ""), self.headers.get("Origin")
        if ctype == "application/json" and local_host(host) and (not origin or urllib.parse.urlparse(origin).netloc.lower() == host.lower()):
            return True
        self.send(403, b"forbidden: cross-site request", "text/plain")
        return False

    def do_POST(self):
        try:
            self._post()
        except ids.IdError as e:
            self.id_error(e)

    def _post(self):
        path = urllib.parse.urlparse(self.path).path
        _req.refresh = ""  # set per GET; a kept-alive thread mustn't carry it into a POST's reply
        _req.scope = None  # likewise: set below for this request (hub/drafts.drafts reads it)
        if not self.same_site():
            return
        if path.startswith("/api/pair/") and config.DEV:
            return self.send(403, b"dev hub: pairing is off", "text/plain")
        if path == "/api/pair/start":  # the asking machine has no key yet; see pair_start_req
            if not self.allowed():
                return
            return self.pair_start_req()
        if not self.allowed() or not self.admit(path, False) or self.sealed_in_clear():
            return
        _req.scope = self.session_scope()
        if path == "/api/image" and self.body_size() > IMAGE_JSON_MAX:
            return self.send(413, b"image too large: at most 5 MB", "text/plain")
        body = self.read_json(limit=IMAGE_JSON_MAX if path == "/api/image" else 2 * 1024 * 1024)
        if not isinstance(body, dict):
            return self.send(400, b"bad request", "text/plain")
        ip = self.client_ip()
        if "passcode" in body and self.plain_public():
            return self.send(403, b"Sign in over HTTPS: this inbox takes no passcode over plain HTTP from the internet.",
                             "text/plain")
        if path == "/api/login":
            st, tok = reviewer_login(str(body.get("passcode") or ""), ip, device_label(self.headers.get("User-Agent", "")))
            if st == "ok":
                return self.send(200, b"signed in", "text/plain", headers={"Set-Cookie": self.session_cookie(tok)})
            if st == "wait":
                return self.send(429, f"Too many wrong passcodes. Try again in {tok} s.".encode(), "text/plain",
                                 headers={"Retry-After": str(tok)})
            if st == "unset":
                return self.send(409, b"No reviewer passcode is set on the server.", "text/plain")
            if st == "disabled":
                return self.send(403, b"Passcode sign-in is off: sign in with a passkey. " + PASSCODE_BACK.encode(), "text/plain")
            return self.send(401, b"Wrong passcode.", "text/plain")
        if path.startswith("/api/passkey/"):
            why = self.passkey_unusable()
            if why:
                return self.send(400, why.encode(), "text/plain")
        if path == "/api/passkey/login/options":
            return self.send_json(200, passkey_login_options(self.headers.get("Host", "")))
        if path == "/api/passkey/login":
            st, extra = passkey_login(self.headers.get("Host", ""), body, ip, device_label(self.headers.get("User-Agent", "")))
            if st == "ok":
                return self.send(200, b"signed in", "text/plain", headers={"Set-Cookie": self.session_cookie(extra)})
            if st == "wait":
                return self.send(429, f"Too many failed sign-ins. Try again in {extra} s.".encode(), "text/plain",
                                 headers={"Retry-After": str(extra)})
            if st == "unset":
                return self.send(409, b"No reviewer passcode is set on the server.", "text/plain")
            return self.send(401, str(extra).encode(), "text/plain")
        # Reviewer actions: an allowed address isn't enough once a passcode is set (agents share it).
        if is_reviewer_path(path) and reviewer_required():
            sess = reviewer_session(self.headers.get("Cookie", ""), ip)
            if sess is None:
                return self.send(401, b"Sign in first: open /login in this browser. Approvals need the reviewer's passcode.", "text/plain")
            if path == "/api/reviewer/logout":
                reviewer_drop(sess["id"])
                return self.send(200, b"signed out", "text/plain",
                                 headers={"Set-Cookie": f"{REVIEWER_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"})
            if path == "/api/reviewer/revoke":
                return self.send_json(200 if reviewer_drop(str(body.get("id") or "")) else 404, {})
            if path == "/api/passkey/register/options":
                # The passcode (or, in passkey-only mode, an existing passkey) again, so a browser session alone
                # (left open, or its cookie copied) can't add a key.
                st, wait = reauth(body, self.headers.get("Host", ""), ip)
                if st == "wait":
                    return self.send(429, f"Too many wrong passcodes. Try again in {wait} s.".encode(), "text/plain",
                                     headers={"Retry-After": str(wait)})
                if st != "ok":
                    return self.send(403 if st == "disabled" else 401, str(wait or "Wrong passcode.").encode(), "text/plain")
                return self.send_json(200, passkey_register_options(self.headers.get("Host", "")))
            if path == "/api/passkey/register":
                try:
                    k = passkey_add(self.headers.get("Host", ""), body, device_label(self.headers.get("User-Agent", "")))
                except passkey.PasskeyError as e:
                    return self.send(400, f"Passkey not added: {e}.".encode(), "text/plain")
                return self.send_json(200, {"id": k["id"], "label": k["label"]})
            if path == "/api/passkey/remove":
                try:
                    return self.send_json(200 if passkey_remove(str(body.get("id") or "")) else 404, {})
                except passkey.PasskeyError as e:
                    return self.send(409, f"Not removed: {e}.".encode(), "text/plain")
            if path == "/api/reviewer/passcode-login":
                # Passkey-only mode on or off. A passkey confirms it, never the passcode, so a typed (or guessed)
                # passcode can't switch itself off. The passcode's hash is kept either way.
                allow = body.get("allow") is True
                st, why = passkey_required(body, self.headers.get("Host", ""), ip)
                if st == "wait":
                    return self.send(429, f"Too many failed tries. Try again in {why} s.".encode(), "text/plain",
                                     headers={"Retry-After": str(why)})
                if st != "ok":
                    return self.send(401, str(why or "Confirm with a passkey.").encode(), "text/plain")
                try:
                    set_passcode_login(allow, (reviewer_session(self.headers.get("Cookie", "")) or {}).get("id", ""))
                except passkey.PasskeyError as e:
                    return self.send(409, f"Not changed: {e}.".encode(), "text/plain")
                return self.send_json(200, {"passcode_login": allow})
        if path in ("/api/update/check", "/api/update/apply", "/api/update/rollback", "/api/update/branches", "/api/update/copy", "/api/update/channel", "/api/update/test"):
            return self.update_post(path, body, ip)
        elif path.startswith("/api/passkey/") and path not in ("/api/passkey/login/options", "/api/passkey/login"):
            return self.send(409, b"Set a reviewer passcode first: passkeys sign in to the same reviewer.", "text/plain")
        # Pairing approvals: the review pages only, never an agent key (allowed() keeps those to AGENT_PATHS).
        if path in ("/api/push/subscribe", "/api/push/remove", "/api/push/test"):
            return self.push_post(path, body)
        if path == "/api/pair/approve":
            try:
                dev = pair_approve(str(body.get("pin") or ""), body.get("space") or None)
            except ValueError as e:
                return self.send(400, f"Not paired: {e}.".encode(), "text/plain")
            return self.send_json(200, {"name": dev["name"], "ip": dev["ip"], **({"space": dev["space"]} if dev.get("space") else {})}) \
                if dev else self.send(404, b"no pending request with that PIN (it may have expired)", "text/plain")
        if path == "/api/pair/deny":
            return self.send_json(200 if pair_deny(str(body.get("id") or "")) else 404, {})
        if path == "/api/pair/revoke":
            return self.send_json(200 if revoke_device(str(body.get("id") or "")) else 404, {})
        if path == "/api/settings":
            # Other machines: from another machine only a signed-in reviewer may change it (a hub with no
            # passcode has none, so only this machine can). From this machine it follows the rest of Settings:
            # the reviewer gate above when a passcode is set, nothing more when none is.
            if "other_machines" in body and body["other_machines"] != lan_open() and not self.direct_from_here() \
                    and (not reviewer_required() or reviewer_session(self.headers.get("Cookie", ""), ip) is None):
                return self.send(403, b"Only this machine, or a signed-in reviewer, can change Other machines.", "text/plain")
            try:
                save_settings(clean_settings(body))
            except ValueError as e:
                return self.send(400, str(e).encode(), "text/plain")
            return self.send(200, b"ok", "text/plain")
        if path == "/api/say":
            # The reviewer's own words to a session: stamped from "user" and verified. The gate above
            # already required the reviewer's cookie when a passcode is set; with none set, any
            # allowed device could post here, so it stays off.
            if not reviewer_required():
                return self.send(409, b"Set a reviewer passcode first: only the signed-in reviewer can message sessions as the user.", "text/plain")
            to, text = str(body.get("to") or "").strip(), body.get("body")
            if not to or agent_name(to) in RESERVED_NAMES or not isinstance(text, str) or not text.strip() or len(text) > 8000:
                return self.send(400, b"bad request: needs to (a session id, name or *) and body (1-8000 chars)", "text/plain")
            got = self.recipient(to)
            if got is None:
                return
            return self.send_json(201, {"id": post_message({"id": "user", "name": "user"}, got[0], text, verified=True,
                                                           urgent=body.get("urgent") is True)})
        if path == "/api/takeover":
            return self.takeover_req(body)
        if path == "/api/draft":
            return self.create_draft(body)
        if path == "/api/image":
            return self.upload_image(body)
        if path == "/api/finding":
            return self.finding_resolution(body)
        if path == "/api/archive":
            return self.archive_req(body)
        if path == "/api/unarchive":
            return self.unarchive_req(body)
        if path in ("/api/ref/search", "/api/ref/get"):  # reads, sent as a body so words and ids stay out of URLs and logs
            return self.ref_read(path, body)
        if path.startswith("/api/ref/"):
            return self.ref_post(path, body)
        if path.startswith("/api/refui/"):
            return self.ref_ui(path, body)
        if path in ("/api/status", "/api/claim", "/api/release", "/api/beat"):
            return self.presence(path, body)
        if path == "/api/message":
            return self.post_msg(body)
        if path == "/api/session":
            return self.session_post(body)
        approves = path == "/api/decision" and body.get("item") is None and body.get("action") in APPROVALS
        note = str(body.get("note", ""))[:2000]
        try:
            rel, target = self.resolve(body["path"], missing_ok=approves)
        except KeyError:
            return self.send(400, b"bad request", "text/plain")
        if target is None or target.is_dir() or target.suffix.lower() != ".md":
            return self.send(404, b"not found", "text/plain")
        # A card of a sealed space over plain HTTP: no click, no edit (the answer and the card's text would cross the
        # LAN, and a click writes to that space's reference store), a retried approval of a removed card included.
        if self.card_sealed(rel):
            return self.send(403, config.sealed_msg("card").encode(), "text/plain")
        # A [go] card is a prod change: the page asks Go, then Confirm prod go, and the server holds
        # it to that, so one stray POST can't authorize it. Checked before anything else, a retry included.
        if approves and rel.name.lower().startswith("[go]") and body.get("confirmed") is not True:
            return self.send(409, b"A [go] card needs Confirm prod go.", "text/plain")
        try:
            data = target.read_bytes()
        except (FileNotFoundError, NotADirectoryError):
            # Gone, most likely because the agent acted on this approval and removed the card before the
            # page saw the answer: a retry of that same approval gets its receipt, anything else a 404.
            # A retry of a prod go needs the confirm step too: the version it names is in the history.
            if approves and body.get("confirmed") is not True and isinstance(body.get("sha"), str) and SHA_HEX.fullmatch(body["sha"]) \
                    and prod_go(rel.as_posix(), version_text(body["sha"])):
                return self.send(409, b"A [go] card needs Confirm prod go.", "text/plain")
            got = replay_approval(rel.as_posix(), body["action"], note, body.get("sha")) if approves else None
            return self.send_json(200, got) if got else self.send(404, b"not found", "text/plain")
        # A decision that publishes to main is a prod go as well (prod_go reads its Publish and go lines): checked
        # on the bytes read, before the item, sha and record steps, so the version recorded is the version checked.
        prod = approves and prod_go(rel.as_posix(), data.decode("utf-8", errors="replace"))
        if prod and body.get("confirmed") is not True:
            return self.send(409, b"A [go] card needs Confirm prod go.", "text/plain")
        if path == "/api/decision" and body.get("item") is not None:
            return self.decision_item(rel, data, body)
        # Refuse to act on a version the reviewer didn't see (e.g. the agent revised it meanwhile).
        if body.get("sha") != sha(data):
            if path == "/api/decision" and body.get("action") in SIGNAL and SHA_HEX.fullmatch(str(body.get("sha") or "")):
                # metrics: a click the card's rewrite overtook. Only a known action and a real sha: both come from the
                # request, so anything else could be text.
                metrics.log("click.stale", path=rel.as_posix(), sha=body["sha"], now_sha=sha(data), action=body["action"],
                            by="reviewer")
            return self.send(409, b"The draft changed since you opened it. Reload first.", "text/plain")
        if path == "/api/decision" and body.get("action") in SIGNAL:
            bad = self.report_click(rel, data, body["action"], note)
            if bad:
                return self.send(400, bad.encode(), "text/plain")
            # "confirmed" in the log means the hub held this version to Confirm prod go and got it, nothing less
            got = record(rel.as_posix(), body["action"], note, data, confirmed=prod and body.get("confirmed") is True)
            if got is None:
                metrics.log("click.refused", path=rel.as_posix(), sha=sha(data), action=body["action"], by="reviewer")
                return self.send(409, b"This card already has an answer for this version: reopen it to change it.", "text/plain")
            if got.get("replay") and got.get("sha") != sha(data):
                # The approval is for an earlier text, to which the agent only added a record: never a receipt that
                # reads as if this text was approved now.
                return self.send(409, b"Already accepted for an earlier text of this card (the agent only added a record "
                                      b"since). Reopen it to approve this one.", "text/plain")
            if approves:  # the receipt: what was recorded, or with "replay" what had been already
                return self.send_json(200, {k: got[k] for k in ("ts", "path", "action", "note", "sha")} | {"replay": bool(got.get("replay"))})
        elif path == "/api/save":
            if isinstance(body.get("content"), str):
                new = body["content"]
            elif isinstance(body.get("draft"), str):
                try:
                    new = rebuild(data.decode("utf-8"), body["draft"], str(body.get("platform", "")))
                except ValueError:
                    return self.send(400, b"draft has no Draft/platform sections", "text/plain")
            else:
                return self.send(400, b"bad request", "text/plain")
            new_b = new.replace("\r\n", "\n").encode()
            with LOCK:  # the same lock /api/finding takes: a save must not overwrite its line, nor the reverse
                if target.read_bytes() != data:  # the card changed between the sha check and now
                    return self.send(409, b"The draft changed since you opened it. Reload first.", "text/plain")
                target.write_bytes(new_b)
            record(rel.as_posix(), "edited", "", new_b)
        else:
            return self.send(400, b"bad request", "text/plain")
        self.send(200, b"ok", "text/plain")

    def report_click(self, rel: Path, data: bytes, action: str, note: str) -> str:
        """Why a card-wide click isn't valid for its folder, or "". A verdict belongs to a finding, so
        it needs an item; a report is "read" only when it asks nothing, and a report with questions is
        answered (chose) only when every question has a valid pick, as is a decision card with options. A findings
        card with findings takes only Not now and Ask card-wide: the rest is per finding."""
        ctype = card_type(rel.parts[0]) if len(rel.parts) > 1 else ""
        if action == "verdict":
            return "bad request: a verdict needs an item"
        if ctype == "findings" and action in ("accepted", "rejected", "chose", "refresh") and parse_findings(data.decode("utf-8", errors="replace")):
            if action in ("accepted", "rejected"):
                return "bad request: a findings card has no whole-card Accept or Reject: send a verdict on each finding (item F1, F2, ...)"
            return f"bad request: a findings card has no whole-card {'choice' if action == 'chose' else 'update request'}: send a verdict or a question on a finding (item F1, F2, ...)"
        if action == "read" and ctype != "reports":
            return "bad request: only a report can be marked read"
        if ctype == "reports" and action in ("read", "chose"):
            qs = parse_report(data.decode("utf-8", errors="replace"))["questions"]
            if action == "read" and qs["groups"]:
                return "bad request: this report has questions: answer them instead"
            if action == "chose" and not qs["groups"]:
                return "bad request: this report has no questions to answer: mark it read"
            if action == "chose":
                left = unanswered(qs, note)
                if left:
                    return "bad request: no valid pick for question " + ", ".join(left)
        if action == "chose" and len(rel.parts) > 1 and rel.parts[0] == "decisions":
            # Every question needs a valid pick, or the agent is woken by an answer it can't act on. Several picks
            # on a pick-one question pass (Recommended can send them). A card with no options takes any note ("go").
            dec = parse_decision(data.decode("utf-8", errors="replace"))
            left = unanswered(dec, note) if dec["options"] else []
            if left:
                return "bad request: no valid pick for question " + ", ".join(left)
        return ""

    def decision_item(self, rel: Path, data: bytes, body: dict) -> None:
        """A click on one finding of a findings/ card: verdict (Fix, Later, Won't fix), asked or reopened.
        It is valid for that finding's sha alone, so editing another finding doesn't make it stale. A second
        verdict for a sha that already has one is refused (409): undo it first, so a double click or a second
        device doesn't wake the agent twice."""
        item, action = body.get("item"), body.get("action")
        note = str(body.get("note", ""))[:2000]
        if (not isinstance(item, str) or not ITEM_ID.match(item) or len(rel.parts) < 2 or card_type(rel.parts[0]) != "findings"
                or action not in ("verdict", "asked", "reopened")):
            return self.send(400, b"bad request", "text/plain")
        fin = find_finding(data.decode("utf-8", errors="replace"), item)
        if fin is None:
            return self.send(400, b"bad request: no such finding", "text/plain")
        if action == "verdict" and note.split("|", 1)[0].strip().lower() not in VERDICT_WORDS:
            return self.send(400, b"bad request: a verdict note starts with fix, later or wontfix", "text/plain")
        if body.get("sha") != fin["sha"]:
            if SHA_HEX.fullmatch(str(body.get("sha") or "")):  # the action is checked above; the sha must be one too
                metrics.log("click.stale", path=rel.as_posix(), item=item, sha=body["sha"], now_sha=fin["sha"], action=action,
                            by="reviewer")
            return self.send(409, b"The finding changed since you opened it. Reload first.", "text/plain")
        if not record(rel.as_posix(), action, note, data, item=item, item_sha=fin["sha"], once=action == "verdict"):
            metrics.log("click.refused", path=rel.as_posix(), item=item, sha=fin["sha"], action=action, by="reviewer")
            return self.send(409, b"already decided: undo first", "text/plain")
        self.send(200, b"ok", "text/plain")

    def finding_resolution(self, body: dict) -> None:
        """An agent's Fixed / Withdrawn / Tracked line under one finding of a findings/ card, written under the
        hub's lock so a remote session doesn't overwrite the file. The agent key opens it, not a reviewer
        cookie: it is the agent's word. `as` (a session id or name) says who wrote it: only the session that
        posted the card may (a claim or a status --card is anyone's to set, so neither counts), and the writer
        is recorded in .review/findings.jsonl for the page's "Fixed per <writer>". The finding's sha doesn't
        change."""
        if not self.token_ok():
            return
        kind, item, ref = body.get("kind"), body.get("item"), check_ref(body.get("ref"))
        if (not isinstance(body.get("path"), str) or kind not in RESOLUTION_KINDS
                or not isinstance(item, str) or not ITEM_ID.match(item)):
            return self.send(400, b"bad request: needs path, item (F1, F2, ...) and kind (fixed, withdrawn or tracked)", "text/plain")
        if not ref:
            return self.send(400, b"bad request: ref is one line of 1 to 300 characters", "text/plain")
        if not isinstance(body.get("as"), str) or not body["as"].strip():
            return self.send(400, b"bad request: needs as (your session id or name)", "text/plain")
        rel, target = self.resolve(body["path"])
        if (target is None or target.is_dir() or target.suffix.lower() != ".md" or len(rel.parts) < 2
                or card_type(rel.parts[0]) != "findings" or _has_link(rel)):
            return self.send(404, b"not found: path must be an existing card in findings/", "text/plain")
        rec = self.actor(body["as"], str(body.get("sid") or ""), mint=False, touch=False)
        if rec is None or self.refuse_gone(rec):
            return
        scope = self.session_scope()
        if scope is not None and refs.card_home(rel.as_posix()) != scope.home:
            # On a hub with spaces only the card's own space marks its findings: anyone else is told what a session
            # of another space holding the card is told, before the card is read (so no item id comes back either).
            return self.send(403, b"forbidden: another session owns this card; only its session marks its findings", "text/plain")
        held = card_owners().get(rel.as_posix())
        if not held or held[1] != "posted":
            return self.send(403, b"forbidden: no session posted this card, so only an edit of the file on the hub's machine marks its findings", "text/plain")
        if not (held[2] in ids.ids_of(ROOT, rec) if held[2] else held[0] in ids.names_of(rec)):
            return self.send(403, f"forbidden: {self.owner_label(held)} posted this card; only its session marks its findings".encode(), "text/plain")
        with LOCK:
            text = target.read_bytes().decode("utf-8", errors="replace")
            new = set_resolution(text, item, kind, ref)
            if new is None:
                return self.send(400, b"bad request: no such finding", "text/plain")
            tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_bytes(new.encode())
            os.replace(tmp, target)
            note_resolution(rel.as_posix(), item, kind, ref, rec["id"], rec.get("name") or rec["id"])
        fin = find_finding(new, item)
        self.send_json(200, {"path": rel.as_posix(), "item": item, "resolution": kind, "sha": fin["sha"],
                             "by": rec.get("name") or rec["id"]})

    def refuse_gone(self, rec: dict) -> bool:
        """Answer 403 and return True when `rec` has ended: acting under a gone session's id would take its cards
        without the reviewer's word (takeover_req)."""
        if ids.is_live(ROOT, rec, forget_days=forget_days()):
            ids.touch(ROOT, rec["id"])
            return False
        self.send(403, b"forbidden: that session has ended; claim the card as your own session", "text/plain")
        return True

    def takeover_req(self, body: dict) -> None:
        """The reviewer hands a card whose session is gone to the session that asked for it, or refuses. Only a
        signed-in browser: a hub with no passcode has nothing to tell the reviewer from an agent on its machine."""
        if not reviewer_required():
            return self.send(409, b"Set a reviewer passcode first: only the signed-in reviewer hands a card over.", "text/plain")
        if self.bearer() or not self.browser_ok():
            return self.send(403, b"forbidden: only the signed-in reviewer hands a card over", "text/plain")
        if not isinstance(body.get("path"), str) or not isinstance(body.get("id"), str) or not isinstance(body.get("allow"), bool):
            return self.send(400, b"bad request: needs path, id and allow (true or false)", "text/plain")
        rel, target = self.resolve(body["path"])
        if target is None or target.is_dir():
            return self.send(404, b"not found", "text/plain")
        if self.card_sealed(rel):
            return self.send(403, config.sealed_msg("card").encode(), "text/plain")
        name = rel.as_posix()
        got = answer_take_over(name, body["id"], body["allow"])
        if got is None:
            return self.send(409, b"No such request is waiting any more. Reload the page.", "text/plain")
        rec, old, missed = got
        texts = [f"{name} is yours: the reviewer handed it over from {old}, which has ended." if body["allow"] else
                 f"The reviewer did not hand you {name}. It stays with {old}."]
        texts += [f"Never read by {old}: " + json.dumps({k: v for k, v in e.items() if k != "owner"}, ensure_ascii=False)
                  for e in missed]  # one each: none is cut off; no session name, which is another session's text
        for text in texts:
            post_message({"id": "hub", "name": "hub"}, rec, text)
        self.send_json(200, {"path": name, "handed_over": body["allow"]})

    def archive_req(self, body: dict) -> None:
        """Take a card out of the queue into .review/archive/. With `as` it is an agent (a key): only the card's
        owner session, and not while a click on it is unread or a finding of it is open. Without `as` it is the
        signed-in reviewer, who may archive any card. Either way the sha must be the file's."""
        agent = body.get("as") is not None
        if agent:
            if not self.token_ok():
                return
            if not isinstance(body["as"], str) or not body["as"].strip():
                return self.send(400, b"bad request: needs as (your session id or name)", "text/plain")
        elif self.bearer() or not self.browser_ok():
            return self.send(403, b"forbidden: an agent archives with as (its session id); else sign in as the reviewer", "text/plain")
        if not isinstance(body.get("path"), str) or not isinstance(body.get("sha"), str):
            return self.send(400, b"bad request: needs path and sha", "text/plain")
        reason = " ".join(str(body.get("reason") or "").split())[:300]
        rel, target = self.resolve(body["path"])
        if (target is None or target.is_dir() or target.suffix.lower() != ".md" or len(rel.parts) < 2
                or _has_link(rel)):
            return self.send(404, b"not found: path must be an existing card", "text/plain")
        name = rel.as_posix()
        if self.card_sealed(rel):
            return self.send(403, config.sealed_msg("card").encode(), "text/plain")
        by = "you"
        if agent:
            rec = self.actor(body["as"], str(body.get("sid") or ""), mint=False, touch=False)
            if rec is None or self.refuse_gone(rec):
                return
            scope = self.session_scope()
            if scope is not None and refs.card_home(name) != scope.home:
                return self.send(403, b"forbidden: another session owns this card; only its session archives it", "text/plain")
            held = card_owners().get(name)
            # Only the session that posted it: a claim or a `status --card` is something any session can set for itself.
            if not held or held[1] != "posted":
                return self.send(403, b"forbidden: no session posted this card; only the reviewer archives it", "text/plain")
            if not (held[2] in ids.ids_of(ROOT, rec) if held[2] else held[0] in ids.names_of(rec)):
                return self.send(403, f"forbidden: {self.owner_label(held)} owns this card; only its session archives it".encode(), "text/plain")
            by = rec.get("name") or rec["id"]
        try:
            snapshot(name, target.read_bytes())  # before LOCK, which snapshot takes itself
        except FileNotFoundError:
            return self.send(404, b"not found", "text/plain")
        with LOCK:
            try:
                data = target.read_bytes()
            except FileNotFoundError:
                return self.send(404, b"not found", "text/plain")
            if body["sha"] != sha(data):
                return self.send(409, b"The card changed since you read it. Read it again first.", "text/plain")
            if agent and unpicked_click(name):
                return self.send(409, b"The card holds a click nobody has picked up yet. Read it first (board.py inbox or wait).", "text/plain")
            if agent and card_type(rel.parts[0]) == "findings":
                left = open_findings(name, data)
                if left:
                    return self.send(409, f"Findings still open: {', '.join(left)}. Close them first.".encode(), "text/plain")
            try:
                to = archive_card(name, data, reason, by)
            except LinkedFolder as e:
                return self.send(409, str(e).encode(), "text/plain")
        self.send_json(200, {"path": name, "archived": to, "by": by})

    def unarchive_req(self, body: dict) -> None:
        """The reviewer's undo: the newest archived version of a card goes back to its place."""
        if self.bearer() or not self.browser_ok():
            return self.send(403, b"forbidden: only the signed-in reviewer brings a card back", "text/plain")
        if not isinstance(body.get("path"), str):
            return self.send(400, b"bad request: needs path", "text/plain")
        rel, target = self.resolve(body["path"], missing_ok=True)
        if target is None or target.suffix.lower() != ".md" or len(rel.parts) < 2 or _has_link(rel):
            return self.send(404, b"not found", "text/plain")
        if self.card_sealed(rel):
            return self.send(403, config.sealed_msg("card").encode(), "text/plain")
        why = unarchive_card(rel.as_posix())
        return self.send(409, why.encode(), "text/plain") if why else self.send_json(200, {"path": rel.as_posix()})

    @staticmethod
    def may_overwrite(rel: str, scope, rec) -> bool:
        """Whether a caller of `scope` (posting as `rec`, or None) may overwrite card `rel` on a hub with spaces: only in
        the card's own space (refs.card_home: its posted space, else card_space, never a claim), and then as the session that posted it, as one holding a live claim on
        it in that space, or when no session of that space is recorded as its poster. Only the caller's own space is
        consulted, so the answer depends on nothing it can't see."""
        if scope.home is None or refs.card_home(rel) != scope.home:
            return False
        o = load_owners().get(rel)
        poster = ids.get(ROOT, o["owner_id"]) if isinstance(o, dict) and isinstance(o.get("owner_id"), str) and o["owner_id"] else None
        if poster is None:
            return True
        mine = ids.ids_of(ROOT, rec) if rec else set()
        if poster["id"] in mine:
            return True
        c = board.read(board.claim_file(ROOT, rel, "" if scope.home == config.BASE_SPACE else scope.home))
        return bool(c) and c.get("owner_id") in mine and c.get("expires", 0) > time.time()

    def owner_label(self, held: tuple) -> str:
        """A card's owner (a card_owners() entry) as this caller may read it, by id: on a hub with spaces, an owner
        session it can't see (or one that never resolved to a session, whose space is unknown) is "another session"."""
        scope = self.session_scope()
        if scope is None:
            return held[2] or held[0]
        rec = ids.get(ROOT, held[2]) if held[2] else None
        return held[2] if rec is not None and scope.sees(rec) else "another session"

    def has_key(self) -> bool:
        """Whether the request may act as an agent: it carries a valid key (the shared TOKEN from the config file, or
        a machine's own key from pairing), or it sends none and is this machine's own agent. Sends nothing, so a
        caller can serve less instead of refusing."""
        if config.DEV:  # no token, paired key or same-machine rule: a dev hub answers no agent
            return False
        sent = self.bearer()
        # "Authorization: Bearer" with nothing after it is no key (board.py and the hooks send that when they have
        # none); any other Authorization header is a key, and must be a right one.
        if sent or str(self.headers.get("Authorization") or "").strip() not in ("", "Bearer"):
            # compare_digest raises TypeError on a non-ASCII str: a garbled bearer must not match, nor drop
            # the connection. A non-ASCII token can't match the hex TOKEN anyway.
            try:
                if config.TOKEN and hmac.compare_digest(sent, config.TOKEN):
                    return True
            except TypeError:
                pass
            dev = device_for_token(sent)
            if dev:
                touch_device(dev, self.client_ip())
                return True
            if self.local_key_ok():  # this machine's own agent: a paired machine's rights here, never the reviewer
                return True
            return False  # a key sent and wrong is refused, even from this machine: never quietly ignored
        return self.keyless_local()

    def local_key_ok(self) -> bool:
        """The request carries the local agent key AND its client is this machine. With no forwarding header: a
        direct connection from loopback (or, on a hub with no token and no paired machine, from one of its own
        addresses). With one: only through a trusted proxy (via_proxy) that says the client is loopback; a proxy on
        this host that isn't trusted, or one that says "one of this machine's addresses" (a Docker bridge gateway is
        one), never counts. A copy of the key used from anywhere else (a drafts folder synced to the cloud, a backup) is
        worth nothing: 401, and never a way past allowed_ips."""
        if not is_local_key(self.bearer()):
            return False
        try:
            ip = ipaddress.ip_address(self.client_ip())
        except ValueError:
            return False
        if any(self.headers.get(h) is not None for h in self.FORWARD_HEADERS):
            return self.via_proxy() and ip.is_loopback
        if ip.is_loopback:
            return True
        return single_machine() and self.client_ip() in own_addresses()

    def local_proof(self, query: str) -> None:
        """GET /api/local-proof?nonce=<16-128 hex>: HMAC-SHA256 of the nonce and this hub's port under the local agent key, so a client can
        tell the hub from a program squatting on its port before it sends the key. Only to a direct, unforwarded
        connection from loopback (where this machine's agents connect); 404 to anyone else, on a dev hub, or with no
        key. It reveals nothing about the key: HMAC is a one-way function of it."""
        nonce = (urllib.parse.parse_qs(query).get("nonce") or [""])[0]
        key = "" if config.DEV else local_key()
        try:
            loop = ipaddress.ip_address(self.client_address[0].removeprefix("::ffff:")).is_loopback
        except ValueError:
            loop = False
        if not key or not loop or any(self.headers.get(h) is not None for h in self.FORWARD_HEADERS):
            return self.send(404, b"not found", "text/plain")
        if not re.fullmatch(r"[0-9a-f]{16,128}", nonce):
            return self.send(400, b"bad request: nonce is 16 to 128 lowercase hex characters", "text/plain")
        # Bound to the port this connection reached (the hub's own listening port): a squatter on another port that
        # relays the question here gets a proof for this port, which never matches the one its client asked.
        try:
            port = self.connection.getsockname()[1]
        except (AttributeError, OSError, IndexError):
            port = config.PORT
        mac = hmac.new(key.encode(), b"hiroba local-agent proof v2\n" + nonce.encode() + b"\n" + str(port).encode(),
                       hashlib.sha256).hexdigest()
        self.send_json(200, {"proof": mac})

    def keyless_local(self) -> bool:
        """This machine's own agent, sending no key, on a hub with no token and no paired machine (single_machine):
        let in by its address alone, as before 0.24.0. Once the hub has a token or a paired machine, its own agents
        send the local agent key instead (the file only the hub's user can read), and a key-less request is refused,
        from here or anywhere. A trusted proxy's address never counts, even one that strips the forwarding headers
        and names the server by IP: the local key works through it."""
        if not single_machine() or not self.is_local():
            return False
        return self.client_address[0].removeprefix("::ffff:") not in config.TRUSTED_PROXIES

    def is_local(self) -> bool:
        """This machine's own agent: a direct connection from here (direct_from_here) that no browser made."""
        if not self.direct_from_here():
            return False
        # A browser on this machine is local too, and any page it visits can fire requests here. Browsers
        # send Origin or Sec-Fetch-Site/-Dest/-User; board.py, curl and the hooks never do. Node's fetch
        # sends Sec-Fetch-Mode alone, so that one doesn't count (the Pi extension runs under Node).
        return not (self.headers.get("Origin") is not None
                    or any(self.headers.get(h) is not None for h in ("Sec-Fetch-Site", "Sec-Fetch-Dest", "Sec-Fetch-User")))

    def caller(self) -> str:
        """Who is asking, for the binding of a session id to a machine: "dev:<id>" for a paired
        machine's key, "local" for this machine, else "shared" (the shared token, or a bare address)."""
        dev = None if config.DEV else device_for_token(self.bearer())
        if dev:
            return "dev:" + dev["id"]
        return "local" if self.is_local() or self.local_key_ok() else "shared"

    def devices(self) -> set:
        return {d["id"] for d in load_devices()}

    def token_ok(self) -> bool:
        # The agent API (drafts, presence, claims, messages) needs a key. Fail closed: without one, 401.
        if self.has_key():
            return True
        if config.DEV:
            self.send(403, config.DEV_AGENT_MSG.encode(), "text/plain")
            return False
        self.send(401, b"unauthorized", "text/plain")
        return False

    def body_size(self) -> int:
        try:
            return int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return 0

    def read_json(self, limit: int = 2 * 1024 * 1024):
        # A negative Content-Length would make read() run until the sender hangs up, unbounded:
        # refuse it, and anything past the limit, without reading the body.
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if n < 0 or n > limit:
            return None
        try:
            return json.loads(self.rfile.read(n))
        except ValueError:
            return None

    def pair_start_req(self) -> None:
        # Open to any device that reaches the port directly (LAN pairing): small body, capped and
        # expiring requests. Through a trusted proxy the source address is whatever the proxy forwarded
        # and a stranger can forge it, so a proxied request must already be allowlisted; that keeps the
        # internet from exhausting the pending-pairing slots. Pairing is a reviewer-present LAN flow.
        # Only from a private address (the LAN, a VPN), or one allowed_ips lists: pairing is a reviewer-present
        # flow, and the internet mustn't fill the pending slots. Through a trusted proxy the address is the one it
        # forwarded. allowed() already ran.
        if not config.ALLOW_FROM and public_address(self.client_ip()):
            return self.send(403, b"Pairing starts only from the hub's network, or an address in allowed_ips. "
                                  b"Use a VPN, or the shared token.", "text/plain")
        body = self.read_json(limit=2048)
        name = agent_name((body or {}).get("name")) if isinstance(body, dict) else ""
        if not name:
            return self.send(400, b"bad request: name must be a machine or session name", "text/plain")
        space = body.get("space") or ""
        if space and (not isinstance(space, str) or not config.SPACE_ID.match(space)):
            return self.send(400, b"bad request: space is a space id (lowercase letters, digits and dashes)", "text/plain")
        if space and not config.SPACES_CONF and space != config.BASE_SPACE:
            return self.send(400, b"this hub has no spaces: pair without --space", "text/plain")
        r = pair_start(name, self.client_ip(), space, clear=not self.tls_or_loopback())
        if isinstance(r, int):  # this address asked a moment ago
            return self.send(429, f"pairing asked from this address a moment ago; try again in {r} s".encode(),
                             "text/plain", headers={"Retry-After": str(r)})
        if r is None:
            return self.send(429, b"too many pairing requests waiting; try again in a few minutes", "text/plain")
        self.send_json(201, r)

    def pair_poll_req(self, query: str) -> None:
        q = urllib.parse.parse_qs(query)
        try:
            timeout = min(max(0.0, float(q.get("timeout", ["0"])[0])), 60)
        except ValueError:
            return self.send(400, b"bad request", "text/plain")
        r = pair_poll(q.get("id", [""])[0][:64], self.client_ip(), timeout, clear=not self.tls_or_loopback())
        if r is None:
            return self.send(404, b"no such pairing request from this address", "text/plain")
        if r == "sealed":  # approved, but its key would come back in the clear: kept for a poll over HTTPS
            return self.send(403, self.SEALED_KEY_MSG, "text/plain")
        self.send_json(200, r)

    # ----- reference store -----

    def ref_ready(self):
        """The reference as this request's key sees it (refs.SpaceView: its space and the spaces that one reads), or None
        after answering 503 (not configured, or the database is down) or 403 (a key whose space the hub no longer
        holds). The space comes from the key alone, never from the request's body or query."""
        space = device_space(None if config.DEV else device_for_token(self.bearer()))
        if space is None and ref_on():
            self.send(403, b"this key's space isn't on this hub: pair the machine again", "text/plain")
            return None
        if config.view_sealed(space) and not self.tls_or_loopback():  # (a keyed request was turned away already)
            self.send(403, self.SEALED_KEY_MSG, "text/plain")
            return None
        st = refs.view(space)
        if st is None:
            self.ref_down(space)
        return st

    def ref_down(self, space=None) -> None:
        """503: the reference is off, its database can't be reached right now, or (a view holding a sealed space) the
        hub waits for its key: then it says so, and never serves the plain part of the view alone."""
        locked = refs.locked_view(space) if space is not None else ""
        msg = "reference store is off: database_url is \"off\" in the server's config" if not ref_on() \
            else locked or "reference store unavailable right now; try again shortly"
        self.send(503, msg.encode(), "text/plain")

    def ref_reviewer(self) -> bool:
        """The reviewer, for the Reference page and its calls on a hub with spaces: they see every space. A signed-in
        browser once a passcode is set; with none, a browser on this machine (an agent there, which sends no browser
        headers, gets the base space, as its key would)."""
        if reviewer_required():
            return reviewer_session(self.headers.get("Cookie", ""), self.client_ip()) is not None
        return self.direct_from_here() and not self.is_local()

    def ref_page_view(self):
        """(view, spaces that didn't open, sealed spaces left out) for the Reference page and /api/refui: every space
        for the reviewer, the base space for anyone else the page lets in. A sealed space is left out (never opened)
        unless the page came over HTTPS or loopback (tls_or_loopback). A hub without spaces: its one store, as before."""
        hidden = [] if self.tls_or_loopback() else [s for s in config.SPACES_CONF.get("spaces", {}) if config.sealed(s)]
        if not spaces_on() or self.ref_reviewer():
            return (*refs.view_all(skip=hidden), hidden)
        if hidden and config.view_sealed(config.BASE_SPACE):
            return None, [], hidden
        return refs.view(config.BASE_SPACE), [], hidden

    def sealed_page_msg(self) -> str:
        """What a browser is told when the Reference page would show only sealed spaces over plain HTTP."""
        names = ", ".join(f"https://{h}" for h in sorted(config.HOST_NAMES)) or "the hub's https name"
        return f"This hub's reference is sealed: it is shown only over HTTPS. Open {names}."

    # ----- sessions by space (G1) -----

    def session_scope(self):
        """What this request may see and act as among the sessions, messages, claims and clicks (pairing.Scope), or
        None for no limit: a hub without spaces, or the reviewer (ref_reviewer). The space comes from the key alone,
        as for the reference (ref_ready): never from `as`, a sid or any other field of the request."""
        if not spaces_on():
            return None
        sessions.stamp_spaces()  # the records from before spaces get their space first (once per process)
        if self.ref_reviewer():
            hidden = self.sealed_hidden()
            return ClearScope(None, [s for s in config.SPACES_CONF["spaces"] if s not in hidden]) if hidden else None
        return key_scope(None if config.DEV else device_for_token(self.bearer()))

    def sealed_hidden(self) -> frozenset:
        """The sealed spaces this request may not see: every one, over plain HTTP from the LAN (not tls_or_loopback);
        none over HTTPS, on loopback, or on a hub with no sealed space. A key of such a space is refused outright
        (sealed_in_clear); this is for the reviewer's browser, whose pages leave those spaces out (ClearScope)."""
        if not config.SPACES_CONF:
            return frozenset()
        sealed = frozenset(s for s in config.SPACES_CONF["spaces"] if config.sealed(s))
        return sealed if sealed and not self.tls_or_loopback() else frozenset()

    def file_sealed(self, rel) -> bool:
        """card_sealed for any file under the drafts folder. A file that isn't a card (an attachment, a screenshot a
        card shows) is on record for no space, and a card can point at it from any folder and in any spelling the
        renderer accepts (encoded, escaped, relative), so no scan could say for sure it isn't a sealed space's: over
        plain HTTP with a sealed space (ClearScope) every such file is refused, fail closed. Over HTTPS or loopback,
        and on a hub with no sealed space, nothing changes."""
        if Path(rel).suffix.lower() != ".md":
            return isinstance(self.session_scope(), ClearScope)
        return self.card_sealed(rel)

    def card_sealed(self, rel) -> bool:
        """Whether card `rel` is of a space this request may not see (sealed_hidden): its page, its clicks and its
        edits are then refused, since the card's text, the reviewer's answer and what the click writes to the space's
        reference store (refs.ref_on_click) would cross the LAN in the clear."""
        scope = self.session_scope()
        return isinstance(scope, ClearScope) and refs.card_space(Path(rel).as_posix()) not in scope.spaces


    def space_gone(self) -> bool:
        """Answer 403 and return True for a key whose space the hub no longer holds: it sees no session, and it
        registers or acts as none (one it made would land in card_space, a space it was never given)."""
        scope = self.session_scope()
        if scope is None or scope.home is not None or isinstance(scope, ClearScope):
            return False
        self.send(403, b"this key's space isn't on this hub: pair the machine again", "text/plain")
        return True

    def page_off_limits(self, path: str) -> bool:
        """A page asked on a hub with spaces by anyone but the reviewer: with no passcode set that is an agent on this
        machine, which would otherwise read every space's sessions on the board, the session pages, the Inbox's rail
        and the owners on the cards. Not the API (it answers by the key's space), the Reference page (the base space
        for them: ref_page_view), Settings (machines, not sessions), images or what signing in needs."""
        if not spaces_on() or path.startswith(("/api/", "/_static/", "/images/")) or path in self.OPEN_PATHS:
            return False
        if path in ("/ref", "/ref/", "/settings", "/settings/") or path.startswith(("/ref/", "/settings/")):
            return False
        return not self.ref_reviewer()

    def ref_call(self, fn, *a, code: int = 200, **kw):
        import ref as refmod
        try:
            out = fn(*a, **kw)
        except refmod.RefError as e:
            return self.send(e.code, str(e).encode(), "text/plain")
        except Exception as e:  # the database went away mid-request
            if getattr(e, "sqlstate", None) in refmod.READ_ONLY_SQLSTATES:  # insufficient_privilege, read_only_sql_transaction
                return self.send(403, refmod.READ_ONLY_MSG.encode(), "text/plain")  # the role is read-only: not an outage
            print(f"reference store error: {e}", flush=True)
            refs.ref_reset_failed()  # reconnect on the next call: the store that failed only
            locked = refs.key_state() and type(e).__name__ in ("Locked", "WrongKey", "KeySourceError")
            return self.send(503, refs.LOCKED_MSG[refs.key_state()].encode() if locked else
                             b"reference store unavailable right now; try again shortly", "text/plain")
        if out is None:
            return self.send(404, b"no such entry", "text/plain")
        self.send_json(code, out)

    def ref_get(self, path: str, query: str) -> None:
        if not self.token_ok():
            return
        st = self.ref_ready()
        if st is None:
            return
        q = urllib.parse.parse_qs(query)
        if path == "/api/ref":
            kind = q.get("kind", [""])[0]
            try:
                limit = min(max(1, int(q.get("limit", ["20"])[0])), 100)
            except ValueError:
                return self.send(400, b"bad request", "text/plain")
            # A search over every kind shows at most 3 decisions (ref.SEARCH_DECISION_CAP); all=1 shows them all.
            return self.ref_call(st.search, q.get("q", [""])[0][:300], kind or None, limit,
                                 include_retired=q.get("retired", [""])[0] == "1",
                                 **({"decision_cap": None} if q.get("all", [""])[0] == "1" else {}))
        if path == "/api/ref/index":
            return self.ref_call(lambda: {**st.index(), "text": ref_index_text(st), **self.https_only_mark()})
        versions = path.endswith("/versions")
        kind, id_ = ref_parse(path[len("/api/ref/"):].removesuffix("/versions"))
        if not kind:
            return self.send(400, b"bad request: expected /api/ref/<kind>/<id>", "text/plain")
        # ?space= picks one space of the caller's view; one outside it answers as an absent entry does.
        pick = {"space": q.get("space", [""])[0]} if st.labelled and q.get("space", [""])[0] else {}
        self.ref_call(st.versions if versions else st.get, kind, id_, **pick)

    def ref_read(self, path: str, body: dict) -> None:
        """POST /api/ref/search and /api/ref/get: the same answers as GET /api/ref?... and GET /api/ref/<kind>/<id>, with
        the words and the id in the body, so no request line (here or at a proxy) carries them. Held to the key like
        the GETs, and read-only hubs answer them: they only read."""
        if not self.token_ok():
            return
        st = self.ref_ready()
        if st is None:
            return
        flag = lambda v: v is True or v == 1 or v == "1"
        if path == "/api/ref/get":
            k, i = body.get("kind"), body.get("id")
            raw = f"{k}/{i}" if isinstance(k, str) and isinstance(i, str) else body.get("ref")
            # What the GET route sees: board.py sends the id percent-encoded in the path, and the hub reads it as sent.
            kind, id_ = ref_parse(urllib.parse.quote(raw, safe="/") if isinstance(raw, str) else raw)
            if not kind:
                return self.send(400, b"bad request: expected kind and id", "text/plain")
            pick = {"space": body["space"]} if st.labelled and isinstance(body.get("space"), str) and body["space"] else {}
            return self.ref_call(st.get, kind, id_, **pick)
        q, kind, limit = body.get("q", ""), body.get("kind") or "", body.get("limit", 20)
        if not isinstance(q, str) or not isinstance(kind, str) or isinstance(limit, bool) or not isinstance(limit, (int, str)):
            return self.send(400, b"bad request", "text/plain")
        try:
            limit = min(max(1, int(limit)), 100)
        except ValueError:
            return self.send(400, b"bad request", "text/plain")
        self.ref_call(st.search, q[:300], kind or None, limit, include_retired=flag(body.get("retired")),
                      **({"decision_cap": None} if flag(body.get("all")) else {}))

    def ref_post(self, path: str, body: dict) -> None:
        """Agent writes. Facts only: a rule or decision needs the user (see ref_propose)."""
        import ref as refmod
        if not self.token_ok():
            return
        if config.read_only():
            return self.send(403, refmod.READ_ONLY_MSG.encode(), "text/plain")
        st = self.ref_ready()
        if st is None:
            return
        rec = self.actor(body.get("as"), body.get("sid"))
        if rec is None:
            return
        who = rec.get("name") or rec["id"]
        ip = self.client_ip()
        src = {"by": who, "via": "agent", "ip": ip}
        if path in ("/api/ref/link", "/api/ref/unlink"):
            (fk, fi), (tk, ti) = ref_parse(body.get("from")), ref_parse(body.get("to"))
            rel = str(body.get("rel") or "")
            if not fk or not tk or not REL_RE.match(rel):
                return self.send(400, b"bad request: from and to are kind/id, rel is lowercase-with-dashes", "text/plain")
            if fk in refmod.USER_KINDS:
                return self.send(403, b"links from a rule or decision are the user's to make", "text/plain")
            if path == "/api/ref/unlink":
                return self.ref_call(lambda: {"removed": st.unlink(f"{fk}/{fi}", rel, f"{tk}/{ti}")})
            return self.ref_call(st.link, f"{fk}/{fi}", rel, f"{tk}/{ti}", src, code=201)
        if path == "/api/ref/propose":
            kind, id_ = ref_parse(body.get("ref"))
            frm = "/".join(ref_parse(body.get("from"))) if body.get("from") else ""
            title, text = str(body.get("title") or "").strip(), body.get("body") or ""
            if kind not in refmod.USER_KINDS or frm == "/":
                return self.send(400, b"bad request: propose a rule/<id> or decision/<id>; from, if set, is kind/id", "text/plain")
            try:
                refmod.check_entry(kind, title, text, {})
            except refmod.RefError as e:
                return self.send(e.code, str(e).encode(), "text/plain")
            if st.labelled and frm:  # it must come from an entry the proposer can read: else the same 404 as nothing
                try:
                    seen = st.get(*frm.split("/", 1))
                except Exception:
                    return self.ref_call(st.get, *frm.split("/", 1))  # answers the failure as every read does
                if seen is None:
                    return self.send(404, b"no such entry", "text/plain")
            return self.send_json(201, {"card": ref_propose(who, ip, kind, id_, title, text, frm, st.home if st.labelled else "")})
        verify = path.endswith("/verify")
        kind, id_ = ref_parse(path[len("/api/ref/"):].removesuffix("/verify"))
        if not kind:
            return self.send(400, b"bad request: expected /api/ref/<kind>/<id>", "text/plain")
        if kind in refmod.USER_KINDS:
            return self.send(403, f"a {kind} comes only from the user: propose it with board.py ref propose".encode(), "text/plain")
        if verify:
            return self.ref_call(st.verify, kind, id_)
        v = body.get("version")
        if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
            return self.send(400, b"bad request: version is a number", "text/plain")
        self.ref_call(st.put, kind, id_, str(body.get("title") or ""), body.get("body") or "",
                      body.get("fields") or {}, src, v, str(body.get("state") or "active"))

    def ref_ui(self, path: str, body: dict) -> None:
        """The Reference page's writes: the user's own, so any kind, rules included."""
        import ref as refmod
        if path == "/api/refui/search":  # the page's search box: a read, so a read-only hub answers it too
            if not feature("reference"):
                return self.send(404, b"the Reference page is off", "text/plain")
            st, _down, hidden = self.ref_page_view()
            if st is None and hidden:
                return self.send(403, self.sealed_page_msg().encode(), "text/plain")
            if st is None:
                self.ref_down()
            q, kind = body.get("q", ""), body.get("kind") or ""
            if st is None or not isinstance(q, str) or not isinstance(kind, str):
                return None if st is None else self.send(400, b"bad request", "text/plain")
            sp = body.get("space") if st.labelled and isinstance(body.get("space"), str) and body["space"] else None
            try:
                hits = st.search(q[:300], kind if kind in refmod.KINDS else None, 60, include_retired=body.get("retired") is True,
                                 decision_cap=None, **({"space": sp} if sp else {}))
            except Exception as e:
                print(f"reference store error: {e}", flush=True)
                refs.ref_reset_failed()  # reconnect on the next call, as ref_call does
                return self.send(503, b"reference store unavailable right now; try again shortly", "text/plain")
            return self.send_json(200, {"html": ref_rows(hits, q)})
        if config.read_only():
            return self.send(403, refmod.READ_ONLY_MSG.encode(), "text/plain")
        sp = config.BASE_SPACE
        if spaces_on():  # the space the page names; the reviewer may write in any, anyone else the page lets in in the base
            sp = body.get("space") if isinstance(body.get("space"), str) and body["space"] else config.BASE_SPACE
            if sp not in config.SPACES_CONF["spaces"] or (sp != config.BASE_SPACE and not self.ref_reviewer()):
                return self.send(404, b"no such entry", "text/plain")
            if config.view_sealed(sp) and not self.tls_or_loopback():  # its view reads a sealed space: HTTPS only
                return self.send(403, self.sealed_page_msg().encode(), "text/plain")
        st = refs.view(sp)
        if st is None:
            return self.ref_down(sp)
        pin = {"space": sp} if st.labelled else {}  # restore and history: the entry of that space, not a lower one
        kind, id_ = ref_parse(body.get("ref"))
        if not kind:
            return self.send(400, b"bad request: ref is kind/id", "text/plain")
        src = {"by": "user", "via": "reference page"}
        if path == "/api/refui/save":
            v = body.get("version")
            if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
                return self.send(400, b"bad request", "text/plain")
            fields = body.get("fields") or {}
            frm = "/".join(ref_parse(body.get("from"))) if body.get("from") else ""

            def save():
                e = st.put(kind, id_, str(body.get("title") or ""), body.get("body") or "", fields, src, v,
                           str(body.get("state") or "active"))
                if frm and frm != "/":
                    st.link(f"{kind}/{id_}", "derived-from", frm, src)
                return e
            return self.ref_call(save)
        if path == "/api/refui/restore":
            cur = st.get(kind, id_, **pin)
            old = next((h for h in st.versions(kind, id_, **pin) if h.get("version") == body.get("version")), None)
            if not cur or not old:
                return self.send(404, b"no such version", "text/plain")
            return self.ref_call(st.put, kind, id_, old["title"], old["body"], old.get("fields") or {},
                                 {**src, "restored": old["version"]}, cur["version"], old.get("state", "active"))
        if path == "/api/refui/verify":
            if kind not in refmod.AGENT_KINDS:  # a rule or a decision is the user's own words: it has no age to restart
                return self.send(400, b"bad request: only a machine, project, term or fact can be verified", "text/plain")
            return self.ref_call(st.verify, kind, id_)  # "still true": the reviewer checked it, so its age restarts
        if path == "/api/refui/unlink":
            (fk, fi), (tk, ti) = ref_parse(body.get("from")), ref_parse(body.get("to"))
            return self.ref_call(lambda: {"removed": st.unlink(f"{fk}/{fi}", str(body.get("rel") or ""), f"{tk}/{ti}")})
        self.send(404, b"not found", "text/plain")

    def send_json(self, code: int, d) -> None:
        self.send(code, json.dumps(d, ensure_ascii=False).encode(), "application/json")

    # ---- sessions: who is asking, and who is meant ----

    def id_error(self, e) -> None:
        self.send_json(e.code, e.body())

    def actor(self, raw, sid=None, host=None, mint: bool = True, standin: bool = False, touch: bool = True):
        """The session record that `as` / `from` names (an id or a name), or None after answering with
        the JSON error. `sid` (the host's session id) wins over a name when it is registered. With
        `standin`, a name no session answers to gets a stand-in record instead of a 404: a caller with
        no key may still read its clicks as before, but never registers anything."""
        sid = sid if isinstance(sid, str) and SID_RE.fullmatch(sid) else None
        if self.space_gone():
            return None
        try:
            rec = ids.actor(ROOT, raw, sid=sid, host=host or None, caller=self.caller(), devices=self.devices(),
                            mint=mint, born=sessions.BORN, forget_days=forget_days(), touch=touch, scope=self.session_scope())
        except ids.IdError as e:
            if standin and e.error == "unknown":
                # On a hub with spaces a stand-in is of its caller's space, which then decides what it waits for.
                return {"id": ids.norm(raw), "name": ids.norm(raw), **({"owner": self.caller()} if spaces_on() else {})}
            self.id_error(e)
            return None
        fold_merged()
        return rec

    def recipient(self, raw):
        """(record, via) for `to`, or None after answering 404, 409 or 410. Never mints or writes."""
        try:
            return ids.recipient(ROOT, raw, forget_days=forget_days(), scope=self.session_scope())
        except ids.IdError as e:
            self.id_error(e)
            return None

    @staticmethod
    def me(rec) -> dict:
        return {"id": rec["id"], "name": rec.get("name", "")}

    def session_get(self, query: str) -> None:
        """Who is this session? By the host's session id (?sid=...) or by id or name (?as=...). Never
        mints and never writes: it only answers, so a client can ask until the heartbeat has registered."""
        if not self.token_ok():
            return
        q = urllib.parse.parse_qs(query)
        rec, err = None, None
        scope = self.session_scope()  # a session outside the caller's view is as unknown as one that never existed
        if q.get("sid"):
            rec = ids._seen(scope, ids.by_sid(ROOT, q["sid"][0]))  # the sid alone: a host is only a label
            if rec is not None and not ids.may_act(rec, self.caller(), self.devices()):
                return self.id_error(ids.IdError(403, "not-yours", f"{ids.label(rec)} belongs to another machine"))
        elif q.get("as"):
            raw = q["as"][0]
            rec = ids._seen(scope, ids.get(ROOT, raw))  # reading who an id is stays open to every keyed caller that sees it
            if rec is None:
                try:
                    rec = self.peek(raw)
                except ids.IdError as e:
                    err = e
        else:
            return self.send(400, b"bad request: ask with ?sid=... or ?as=...", "text/plain")
        if err is not None:
            return self.id_error(err)
        if rec is None:
            return self.send_json(404, {"error": "unknown", "message": "no session is known by that id or name", "candidates": []})
        self.send_json(200, ids.public(ROOT, rec, forget_days=forget_days()))

    def peek(self, raw):
        """actor() for a name, read only: the one live session this caller may act as that is called
        that (now, then in its name history), or None. Raises ids.IdError for a bad or ambiguous name."""
        n = ids.norm(raw)
        if not n or n in ids.RESERVED:
            raise ids.IdError(400, "bad", "'as' must be a session id or name")
        caller, devs, fd, scope = self.caller(), self.devices(), forget_days(), self.session_scope()
        mine = [r for r in ids.load(ROOT)["sessions"].values()
                if not r.get("merged") and ids.is_live(ROOT, r, forget_days=fd) and ids.may_act(r, caller, devs)
                and ids._owns(scope, r)]
        for hits in ([r for r in mine if r.get("kind") != "name" and r.get("name") == n],
                     [r for r in mine if r.get("kind") != "name" and n in ids.names_of(r)],
                     [r for r in mine if r.get("kind") == "name" and r.get("sid") == n]):
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                who = ", ".join(f"{r['id']} ({r.get('name') or 'no name'})" for r in hits)
                raise ids.IdError(409, "ambiguous", f"{len(hits)} live sessions are named {n}: {who}. Use the id.",
                                  [ids.public(ROOT, r, forget_days=fd) for r in hits])
        return None

    def session_post(self, body: dict) -> None:
        """Register a session (sid, kind, host?, name?, alias?), resolve an actor (as, sid?, host?), or
        end a hand-registered one (as, end)."""
        if not self.token_ok():
            return
        fd = forget_days()
        if body.get("as") is not None and body.get("end") is True:
            rec = self.actor(body.get("as"), mint=False)
            if rec is None:
                return
            if rec.get("kind") not in ("cli", "name"):
                return self.send_json(400, {"error": "bad", "candidates": [],
                                            "message": f"{ids.label(rec)} is a {rec.get('kind')} session: it ends with its last heartbeat"})
            try:
                ids.end(ROOT, rec["id"])
            except ids.IdError as e:
                return self.id_error(e)
            return self.send_json(200, ids.public(ROOT, ids.get(ROOT, rec["id"]) or rec, forget_days=fd))
        if body.get("as") is not None:
            rec = self.actor(body.get("as"), str(body.get("sid") or ""), str(body.get("host") or "")[:200] or None)
            if rec is None:
                return
            sessionlog.update_meta(ROOT, rec["id"], sessionlog.clean_fields(body))
            return self.send_json(200, ids.public(ROOT, rec, forget_days=fd))
        if self.space_gone():
            return
        try:
            rec, events = ids.ensure(ROOT, str(body.get("sid") or ""), host=str(body.get("host") or "")[:200],
                                     kind=str(body.get("kind") or "cli"), name=sender_name(body.get("name")),
                                     caller=self.caller(), devices=self.devices(), alias=sender_name(body.get("alias")),
                                     born=sessions.BORN, forget_days=fd, scope=self.session_scope())
        except ids.IdError as e:
            return self.id_error(e)
        sessionlog.update_meta(ROOT, rec["id"], sessionlog.clean_fields(body))
        sessionlog.life(ROOT, rec["id"], True, new="new" in events)   # "reopened" after a leave is a resume
        fold_merged()
        self.send_json(200, {**ids.public(ROOT, rec, forget_days=fd), "created": "new" in events, **self.https_only_mark()})

    def post_msg(self, body: dict) -> None:
        if not self.token_ok():
            return
        to, text, re_ = str(body.get("to") or "").strip(), body.get("body"), body.get("re")
        if not isinstance(text, str) or not text.strip() or len(text) > 8000 \
                or (re_ is not None and (isinstance(re_, bool) or not isinstance(re_, int) or re_ < 1)) \
                or (not to and re_ is None) or (to and to != "*" and not ids.norm(to)):
            return self.send(400, b"bad request: needs from, to (a session id, name or *), body (1-8000 chars)", "text/plain")
        derived = not to
        if not to:  # a reply with no `to` goes to whoever sent the message it answers
            try:
                answered = json.loads(jsonl_lines(MSGLOG)[re_ - 1])  # a message's id is its line number
            except (OSError, IndexError, ValueError):
                answered = None
            if not isinstance(answered, dict):
                return self.send(400, f"bad request: no message #{re_} to answer".encode(), "text/plain")
            seen = self.session_scope()
            to_rec = ids.get(ROOT, answered["to_id"]) if isinstance(answered.get("to_id"), str) and answered["to_id"] not in ("", "*", "user") else None
            if seen is not None and to_rec is not None and not seen.sees(to_rec):  # a message to a session it can't see
                return self.send(400, f"bad request: no message #{re_} to answer".encode(), "text/plain")
            if answered.get("from_id") == "user" or (not answered.get("from_id") and answered.get("from") == "user"):
                return self.send(400, f"bad request: #{re_} came from the reviewer; reply in the inbox".encode(), "text/plain")
            if answered.get("from_id") and answered["from_id"] != "*":
                to = answered["from_id"]
            elif not answered.get("from_id") and isinstance(answered.get("from"), str) and answered["from"] not in ("", "*", "hub"):
                to = answered["from"]  # a line from before ids: its sender's name, resolved like any recipient
            else:
                return self.send(400, f"bad request: no message #{re_} to answer".encode(), "text/plain")
        scope = self.session_scope()
        if derived and scope is not None:
            # A reply to a message whose sender the caller can't see: as if there were no such message, so the
            # number names no session (the 404 of a lookup would echo the sender's id or name).
            try:
                got = ids.recipient(ROOT, to, forget_days=forget_days(), scope=scope)
            except ids.IdError as e:
                if e.code == 404:
                    return self.send(400, f"bad request: no message #{re_} to answer".encode(), "text/plain")
                return self.id_error(e)
        else:
            got = self.recipient(to)  # first, and read only: a refused message registers nobody
            if got is None:
                return
        rec = self.actor(body.get("from"), body.get("sid"), body.get("host"))
        if rec is None:
            return
        target, via = got
        space = session_space(rec) if spaces_on() else ""
        if space and target["id"] not in ("*", "user"):
            down = self.message_down(rec, target, space, text)
            if down:
                return self.send_json(403, {"error": "down", "message": down, "candidates": []})
        mid = post_message({"id": rec["id"], "name": rec.get("name", "")}, target, text, re_,
                           urgent=body.get("urgent") is True, space=space)
        out = {"id": mid, "to": "*"}
        if target["id"] != "*":
            direct = ids.get(ROOT, target["id"])
            out["to"] = {"id": target["id"], "name": target.get("name", ""),
                         "state": ids.state_of(ROOT, direct, forget_days=forget_days()) if direct else "idle",
                         "listening": msg_state(direct)["listening"] if direct else False}
            if via == "was":
                out["note"] = f"was {ids.norm(to)}"
        self.send_json(201, out)

    @staticmethod
    def message_down(rec, target, space: str, text: str) -> str:
        """Why a message from session `rec` (of `space`) may not go to `target`, or "". Up or across to a space that
        reads the sender's goes; down, to one that can't read it, only when down_message_ok says the text may."""
        to_space = session_space(target)
        reads = config.SPACES_CONF["spaces"].get(to_space, {}).get("closure", ())  # (a space the config dropped reads none)
        if space in reads or down_message_ok(text, space, to_space):
            return ""
        return (f"{ids.label(target)} is a {to_space} session, and {to_space} doesn't read {space}: a message from a "
                f"{space} session to it must pass the work-vocabulary check, which this hub doesn't have yet. Nothing "
                "was sent. Ask the reviewer to pass it on.")

    def signal_req(self, query: str) -> None:
        if not self.token_ok():
            return
        q = urllib.parse.parse_qs(query)
        try:
            after = int(q["after"][0]) if "after" in q else None
            mafter = int(q["mafter"][0]) if "mafter" in q else None
        except ValueError:
            return self.send(400, b"bad request", "text/plain")
        try:  # asking writes nothing: a name nobody answers to is not registered
            rec = ids.actor(ROOT, q.get("as", [""])[0], sid=q.get("sid", [""])[0] or None, caller=self.caller(),
                            devices=self.devices(), mint=False, forget_days=forget_days(), scope=self.session_scope())
        except ids.IdError as e:
            if e.error != "unknown":
                return self.id_error(e)
            n = len(jsonl_lines(DECISIONS)) if DECISIONS.exists() else 0
            m = len(jsonl_lines(MSGLOG)) if MSGLOG.exists() else 0
            return self.send_json(200, {"pending": 0, "urgent": 0, "waking": 0, "cursor": {"click": n, "msg": m}, "me": None})
        self.send_json(200, {**signal_counts(rec, after, mafter), "me": self.me(rec)})

    def inbox(self, query: str) -> None:
        if not self.token_ok():
            return
        q = urllib.parse.parse_qs(query)
        try:
            after = max(0, int(q.get("after", ["0"])[0]))
            timeout = min(max(0.0, float(q.get("timeout", ["0"])[0])), 3000)
        except ValueError:
            return self.send(400, b"bad request", "text/plain")
        rec = self.actor(q.get("as", [""])[0], q.get("sid", [""])[0], q.get("host", [""])[0])
        if rec is None:
            return
        self.send_json(200, {**wait_messages(rec, after, timeout), "me": self.me(rec)})

    def presence(self, path: str, body: dict) -> None:
        """Remote agents' side of board.py: status, claims and heartbeats, written to the same
        files the CLI and the heartbeat hook write locally, so both kinds share one board."""
        if not self.token_ok():
            return
        if path == "/api/beat":
            sid, state, name = str(body.get("sid") or ""), body.get("state"), sender_name(body.get("name"))
            if not SID_RE.fullmatch(sid) or state not in BEAT_STATES:
                return self.send(400, b"bad request", "text/plain")
            beat = {k: str(body.get(k) or "")[:200] for k in ("event", "cwd", "branch", "detail", "host")}
            beat.update(sid=sid, name=name, state=state, ts=int(time.time()))
            # Same rule as the local hook: the prompt is kept only when Settings allows it.
            if feature("prompts") and body.get("last_prompt"):
                beat["last_prompt"] = str(body["last_prompt"])[:200]
            # Registered before anything is written: a heartbeat for an id that belongs to another
            # machine is refused, and leaves nothing behind.
            if self.space_gone():
                return
            try:
                rec, events = ids.ensure(ROOT, sid, host=beat["host"], kind="claude", name=name, caller=self.caller(),
                                          devices=self.devices(), born=sessions.BORN, forget_days=forget_days(),
                                          scope=self.session_scope())
            except ids.IdError as e:
                return self.id_error(e)
            SESSIONS.mkdir(parents=True, exist_ok=True)
            board.write(SESSIONS / f"{sid}.json", beat)
            sessionlog.update_meta(ROOT, rec["id"], sessionlog.clean_fields(body))  # optional details, never the prompt
            sessionlog.life(ROOT, rec["id"], state != "ended", new="new" in events)
            metrics.note_state(rec["id"], state, beat["ts"])
            if beat["event"] == "UserPromptSubmit":
                sessionlog.bump(ROOT, rec["id"], "turns")
            fold_merged()
            return self.send_json(200, {"ok": True, "id": rec["id"], "name": rec.get("name", ""), **self.https_only_mark()})
        if path == "/api/status":
            pts = body.get("points") or []
            if not isinstance(pts, list) or not all(isinstance(p, str) for p in pts):
                return self.send(400, b"bad request: points must be a list of strings", "text/plain")
        elif path == "/api/claim":
            try:
                ttl = board.ttl_seconds(body.get("ttl") or "2h")
            except ValueError as e:
                return self.send(400, str(e).encode(), "text/plain")
        card = str(body.get("card") or "").strip()
        if path != "/api/status" and (not card or len(card) > 300 or board.CONTROL.search(card)):
            return self.send(400, b"bad request: card", "text/plain")
        rec = self.actor(body.get("as"), body.get("sid"), body.get("host"))
        if rec is None:
            return
        label = rec.get("name") or rec["id"]
        if path == "/api/status":
            opt = lambda k: str(body[k]) if body.get(k) is not None else None
            d = board.set_status(ROOT, rec["id"], opt("task"), opt("card"), pts[:5], opt("blocker"),
                                 bool(body.get("clear_blocker")), from_cwd=False,
                                 sid=rec["sid"] if rec["kind"] != "name" else None, label=label,
                                 summary=opt("summary"))
            return self.send_json(200, d)
        # Serialized: taking over an expired claim is read-then-write, not atomic on its own.
        # On a hub with spaces a claim is kept in the session's space and holds the card for that space and every space
        # that reads it: a session finds the claims of the spaces it sees, and a claim it can't see is not there at all.
        sp = self.claim_spaces(rec)
        with BOARD_LOCK:
            if path == "/api/claim":
                ok, c = board.claim(ROOT, card, rec["id"], ttl, str(body.get("note") or "")[:300], from_cwd=False,
                                    label=label, aka=tuple(ids.names_of(rec)), **sp)
                reply = {"claimed": ok, "claim": c}
                scope = self.session_scope()
                if ok and (scope is None or refs.card_home(c["card"]) == scope.home):
                    asked = ask_take_over(c["card"], rec)
                    if asked:  # the poster is gone: the card moves only when the reviewer says so, on its page
                        reply["takeover"] = asked[0]
                        reply["owner"] = self.owner_label((asked[1][1], "posted", asked[1][0]))
                return self.send_json(200 if ok else 409, reply)
            res, c = board.release(ROOT, card, rec["id"], from_cwd=False, aka=tuple(ids.names_of(rec)), **sp)
            return self.send_json(409 if res == "held" else 200, {"result": res, "claim": c})

    @staticmethod
    def claim_spaces(rec) -> dict:
        """board.claim's space and reads for a session, {} on a hub without spaces. The base is "" there: its claims
        keep the file names they always had."""
        scope = session_scope(rec)
        if scope is None:
            return {}
        if scope.home is None:  # a session of a space the config dropped: its claims are nobody's to find
            raise ids.IdError(403, "not-yours", "this session's space isn't on this hub")
        as_file = lambda sp: "" if sp == config.BASE_SPACE else sp
        return {"space": as_file(scope.home), "reads": tuple(as_file(x) for x in sorted(scope.spaces) if x != scope.home)}

    def upload_image(self, body: dict) -> None:
        """An agent's image for its cards (board.py image): `data`, the file base64-encoded, and an optional `alt`.
        Kept once under its sha in .review/images, so an agent on another machine can show a screenshot without
        writing into the drafts folder; the reply's `markdown` is the line to put in the card."""
        if not self.token_ok():
            return
        raw = body.get("data")
        try:
            data = base64.b64decode(raw, validate=True) if isinstance(raw, str) else b""
        except (binascii.Error, ValueError):
            data = b""
        if not data:
            return self.send(400, b"bad request: data is the image file, base64-encoded", "text/plain")
        if len(data) > IMAGE_MAX:
            return self.send(413, b"image too large: at most 5 MB", "text/plain")
        ext = image_ext(data)  # by the bytes, never by a name the caller gives
        if not ext:
            return self.send(415, b"not an image: PNG, JPEG, GIF or WebP only (an SVG can carry script)", "text/plain")
        name = hashlib.sha256(data).hexdigest()[:32] + ext
        if not IMAGES_OK:
            return self.send(501, b"image uploads need a hub on macOS or Linux", "text/plain")
        if read_image(name) is not None:  # already here: the same bytes are the same image
            return self.image_reply(name, ext, data, body)
        try:
            dfd = _images_dir(create=True)
        except OSError:
            return self.send(500, b"the images folder (.review/images) is a symbolic link or can't be made: refusing to write through it", "text/plain")
        try:  # every name below is relative to that folder's descriptor, never a path resolved again
            tmp = f".{name}.{os.getpid()}.{threading.get_ident()}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dfd)
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)  # replaces whatever had the name, a planted link too
        finally:
            os.close(dfd)
        self.image_reply(name, ext, data, body)

    def image_reply(self, name: str, ext: str, data: bytes, body: dict) -> None:
        alt = re.sub(r"[\[\]()\\\x00-\x1f]", "", str(body.get("alt") or "")).strip()[:100] or "image"
        self.send_json(201, {"path": f"/images/{name}", "markdown": f"![{alt}](/images/{name})", "bytes": len(data),
                             "type": IMAGE_TYPES[ext]})

    def create_draft(self, body: dict) -> None:
        # Token-gated write path so agents on other machines can post a draft over HTTP.
        if not self.token_ok():
            return
        raw_platform = str(body.get("platform") or "others").strip()
        raw_title = str(body.get("title") or "").strip()
        platform = sanitize_seg(raw_platform)
        title = sanitize_seg(raw_title)
        content = body.get("content")
        # Reject rather than mangle: a leading dot (.review, ..) or any residue that isn't a clean
        # segment is a caller mistake, not something to silently coerce into a junk folder.
        if not isinstance(content, str) or raw_platform.startswith(".") or ".." in platform \
                or not SAFE_SEG.match(platform):
            return self.send(400, b"bad request", "text/plain")
        if raw_title.startswith(".") or ".." in title or not TITLE_SEG.match(title):
            return self.send(400, title_problem(title).encode(), "text/plain")
        if len(title.encode("utf-8")) > 200:  # a file name is at most 255 bytes, and Japanese is 3 bytes a character
            return self.send(400, b"title is too long: at most 200 bytes in UTF-8 (about 66 Japanese characters)", "text/plain")
        # Who the card belongs to: optional, so older clients keep working. Kept in owners.json.
        sid = str(body.get("sid") or "")
        rec = None
        if body.get("as") is not None:
            rec = self.actor(body.get("as"), sid)
            if rec is None:
                return
        owner = (rec.get("name") or rec["id"]) if rec else ""
        rel = Path(platform) / f"{title}.md"
        target = (ROOT / rel).resolve()
        # Same guards as resolve(), minus the exists() check: no traversal, no dotfile, must be .md.
        if not target.is_relative_to(ROOT) or any(p.startswith(".") for p in rel.parts) or target.suffix.lower() != ".md":
            return self.send(400, b"bad request", "text/plain")
        scope = self.session_scope()
        spaced = spaces_on() and scope is not None
        relp, owned = rel.as_posix(), None
        with LOCK:  # an overwrite is a read-modify-write of a card /api/finding may be writing to
            existed = target.exists()
            if existed and not body.get("overwrite"):
                return self.send(409, b"a draft with that title already exists", "text/plain")
            # On a hub with spaces only the card's own space overwrites it (may_overwrite): anyone else gets the answer a
            # title that exists gets, which it already knows, and nothing more. Decided here, under the lock, on the
            # file as it is now: a card another request creates meanwhile is an existing card, not a free path.
            if existed and spaced and not self.may_overwrite(relp, scope, rec):
                return self.send(409, b"a draft with that title already exists", "text/plain")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.replace("\r\n", "\n").encode())
            if spaced:
                # The card is its poster's space's for good (owners.json keeps the space; refs.card_space), recorded
                # under the same lock as the write it describes. A new card records its poster, whatever claims exist
                # (so the reply never depends on one it can't see); an overwrite, which may_overwrite allowed in the
                # card's own space, keeps a poster already recorded.
                o = load_owners().get(relp) if existed else None
                prec = ids.get(ROOT, o["owner_id"]) if isinstance(o, dict) and o.get("owner_id") else None
                if isinstance(o, dict) and o.get("owner_id"):  # also a forgotten one: only the reviewer moves a card
                    owned = (prec.get("name") or prec["id"], prec["id"]) if prec else (str(o.get("owner") or ""), o["owner_id"])
                else:
                    set_owner(relp, owner, sid if SID_RE.fullmatch(sid) and rec else "", rec["id"] if rec else "", scope.home)
                    owned = (owner, rec["id"]) if rec else None
        metrics.note_post(relp, sha(content.replace("\r\n", "\n").encode()), rec["id"] if rec else "")
        # No decisions.jsonl entry: creating a draft is not a reviewer decision. The Today page
        # picks the new pending file up on its next refresh.
        reply = {"path": relp}
        try:
            warnings = lint_card(platform, title, content)  # advice only: the file is already written as sent
        except Exception:  # a lint bug must never turn a saved card into a 500 (a retry would then 409)
            warnings = []
        if warnings:
            reply["warnings"] = warnings
        if spaced:
            if rec and owned:
                reply["owner"], reply["owner_id"] = owned
        elif rec:
            # Don't let a re-post hand another session's card to a new owner (clicks route to the
            # owner): if a different session already holds it by a live claim or an earlier post,
            # keep that owner. A weak "working" link (just a status --card mention) doesn't block a
            # real post. Names aren't authenticated, so this is integrity for distinct names, not
            # proof of identity.
            held = card_owners().get(rel.as_posix())
            mine = ids.ids_of(ROOT, rec)
            if held and (held[2] not in mine if held[2] else held[0] not in ids.names_of(rec)) and held[1] in ("posted", "claimed"):
                reply["owner"], reply["owner_id"] = held[0], held[2]
            else:
                set_owner(rel.as_posix(), owner, sid if SID_RE.fullmatch(sid) else "", rec["id"])
                reply["owner"], reply["owner_id"] = owner, rec["id"]
        self.send(201, json.dumps(reply).encode(), "application/json")

    def draft(self, target: Path, rel: Path) -> bytes:
        items = drafts()
        relp = rel.as_posix()
        data = target.read_bytes()
        text = data.decode("utf-8", errors="replace")
        isgo = prod_go(relp, text)  # what the server holds to Confirm prod go (the POST checks the same)
        info = parse(text)
        platform = rel.parts[0] if len(rel.parts) > 1 else ""
        st = load_state().get(relp, {})
        status = status_of(load_state(), relp, data)
        me = next((d for d in items if d["rel"] == relp), {})
        ctype = card_type(platform) if len(rel.parts) > 1 else ""  # "findings" / "reports", unless a platform of that name is configured
        fs = me.get("findings") if ctype == "findings" else None  # a findings card's status is derived from its findings
        is_rep = ctype == "reports"
        if fs:
            status = me["status"]
        mentions = mention_map(info["draft"], info["platform"]) if platform == "slack" else {}
        # the source, escaped; renderMd() in the page turns it into HTML (shown as text without JS)
        md = lambda s: f"<div class='md'><pre class='md-src'>{esc(autolink(s))}</pre></div>"

        pend = [d["rel"] for d in items if d["status"] == "pending" and d["rel"] != relp]
        order = [d["rel"] for d in items]
        i = order.index(relp) if relp in order else -1
        nxt = pend[0] if pend else ""
        prv = order[i - 1] if i > 0 else ""

        dest = ""
        if info["dest_line"]:
            dest = f"<span class='dest'>→ {dest_html(info['dest_line'])}</span>"
        elif info["dest_url"] or info["dest_label"]:
            label = esc(info["dest_label"] or short_url(info["dest_url"]))
            dest = f"<a href='{esc(info['dest_url'])}' target='_blank'>→ {label}</a>" if info["dest_url"] else f"→ {label}"
        reason = f"<div class='reason'>Rejected: {esc(st['note'])}</div>" if status == "rejected" and st.get("note") else ""
        if status == "read":
            reason = "<div class='upd'>Marked read</div>"
        if status == "updating":
            reason = "<div class='upd'>Update requested, the agent is re-checking the data" + (f": {esc(st['note'])}" if st.get("note") else "") + "</div>"

        copy_btns, body_src = "<button class='sm' onclick='copyText()'>Copy</button>", ""
        if platform == "email" and info["platform"]:
            # an email card: open the mail app, and copy the body without its Subject line (see drafts.mail_parts)
            subject, body = mail_parts(info["platform"])
            link = mailto(info["dest_line"], subject)
            copy_btns = (f"<a class='btn sm' href='{esc(link)}'>Email</a>" if link else "") + \
                "<button class='sm' onclick='copyText()'>Copy body</button>"
            body_src = f"<pre id='plat-body' hidden>{esc(body)}</pre>"

        if info["structured"]:
            if info["mirror"] or not info["platform"]:
                plat_view = ""
            else:
                # rendered as the destination app shows it (static/preview.js); the raw text stays for Copy
                plat_view = (
                    f"<div class='card'><h3>{esc(info['platform_title'])}<span class='sp'></span>"
                    f"{copy_btns}</h3>"
                    f"<div class='slackprev platprev' data-src='{esc(info['platform'])}'></div>"
                    f"<pre id='plat-src' hidden>{esc(info['platform'])}</pre>{body_src}</div>"
                )
            view = f"<div class='card'><h3>Draft</h3>{md(info['draft'])}</div>{plat_view}"
            plat_editor = "" if info["mirror"] else (
                f"<div><div class='card'><h3>{esc(info['platform_title'])} — sent as-is<span class='sp'></span>"
                "<button class='sm' onclick='sync()'>Sync from draft</button></h3>"
                f"<textarea id='ed-plat' rows='16'>{esc(info['platform'])}</textarea></div>"
                "<div class='card'><h3>Preview</h3><div id='ed-prev' class='slackprev'></div></div></div>"
            )
            editor = (
                "<div class='grid2'><div class='card'><h3>Draft (markdown)</h3>"
                f"<textarea id='ed-draft' rows='16'>{esc(info['draft'])}</textarea></div>{plat_editor}</div>"
            )
        elif info["platform_only"]:
            # notes + the text to send, previewed as the app shows it; edited as the raw file
            pre = text[: text.index("## " + info["platform_title"])].strip()
            view = (f"<div class='card'>{md(pre)}</div>" if pre else "") + (
                f"<div class='card'><h3>{esc(info['platform_title'])}<span class='sp'></span>"
                f"{copy_btns}</h3>"
                f"<div class='slackprev platprev' data-src='{esc(info['platform'])}'></div>"
                f"<pre id='plat-src' hidden>{esc(info['platform'])}</pre>{body_src}</div>"
            )
            editor = f"<div class='card'><h3>Raw file</h3><textarea id='ed-raw' rows='24'>{esc(text)}</textarea></div>"
        elif fs:
            view = findings_view(relp, text, fs, load_state(), finding_writers(relp), md)
            editor = f"<div class='card'><h3>Raw file</h3><textarea id='ed-raw' rows='24'>{esc(text)}</textarea></div>"
        elif is_rep:  # TL;DR first, then the report; its questions get the decision buttons below
            rep = parse_report(text)
            view = (f"<div class='card'><h3>TL;DR · about {rep['minutes']} min</h3><p>{esc(rep['tldr'])}</p></div>" if rep["tldr"] else "")
            view += f"<div class='card'>{md(TLDR.sub('', text, 1))}</div>"
            editor = f"<div class='card'><h3>Raw file</h3><textarea id='ed-raw' rows='24'>{esc(text)}</textarea></div>"
        else:
            view = f"<div class='card'>{md(text)}</div>"
            editor = f"<div class='card'><h3>Raw file</h3><textarea id='ed-raw' rows='24'>{esc(text)}</textarea></div>"

        if info["header"] and info["structured"]:
            extra = "\n".join(l for l in info["header"].splitlines() if not l.lower().startswith("destination:")).strip()
            if extra:
                view = f"<div class='card'><h3>Notes</h3>{md(extra)}</div>" + view

        snapshot(relp, data)
        metrics.note_view(relp, sha(data))  # the reviewer opened this version's page (logged once per version)
        hist = history(relp)
        vers = versions(relp)
        cur_sha = sha(data)
        acted = [h for h in hist if h.get("action") in ("accepted", "rejected", "refresh", "chose", "dismissed", "read", "asked") and not h.get("item")]
        last_act = acted[-1] if acted else None
        vnum = {v["sha"]: n for n, v in enumerate(vers, 1)}
        revised_banner = diff_html = hist_html = ""
        base_sha = None
        if last_act and last_act.get("sha") != cur_sha and version_text(last_act.get("sha", "")):
            base_sha = last_act["sha"]
            label = {"accepted": "Accept", "rejected": "Reject", "refresh": "Update request", "chose": "decision", "dismissed": "Not now", "read": "Done", "asked": "question"}[last_act["action"]]
            revised_banner = (f"<div class='upd'>Revised after your {label}"
                              + (f" (\u201c{esc(last_act['note'])}\u201d)" if last_act.get("note") else "")
                              + " · <a href='#changes'>see what changed</a></div>")
        elif len(vers) > 1:
            base_sha = vers[-2]["sha"]
        if base_sha and base_sha != cur_sha:
            d = list(difflib.unified_diff(version_text(base_sha).splitlines(), data.decode("utf-8", "replace").splitlines(), lineterm="", n=1))[2:]
            if d:
                rows = []
                for line in d:
                    cls = "add" if line.startswith("+") else "del" if line.startswith("-") else "hunk" if line.startswith("@@") else "ctx"
                    rows.append(f"<div class='{cls}'>{esc(line) or '&nbsp;'}</div>")
                diff_html = (f"<div class='card' id='changes'><h3>What changed (v{vnum.get(base_sha, '?')} → v{vnum.get(cur_sha, len(vers))})</h3>"
                             f"<div class='diff'>{''.join(rows)}</div></div>")
        if vers or hist:
            ev = [(v["ts"], f"<b>v{n}</b> {'created' if n == 1 else 'revised'}") for n, v in enumerate(vers, 1)]
            ev += [(h["ts"], f"you: <b>{esc(h['item'] + ' · ' if h.get('item') else '')}{esc(h['action'])}</b> on v{vnum.get(h.get('sha'), '?')}" + (f" · {esc(h['note'])}" if h.get("note") else ""))
                   for h in hist if h.get("action") not in ("edited", "archived", "unarchived")]
            ev += [(h["ts"], f"{esc(h.get('by') or 'you')}: <b>{h['action']}</b>" + (f" · {esc(h['note'])}" if h.get("note") else ""))
                   for h in hist if h.get("action") in ("archived", "unarchived")]
            ev += [(h["ts"], f"you edited the text (v{vnum.get(h.get('sha'), '?')})") for h in hist if h.get("action") == "edited"]
            ev.sort(key=lambda e: e[0], reverse=True)
            lines = "".join(f"<div>{esc(ts.replace('T', ' '))} · {txt}</div>" for ts, txt in ev[:30])
            hist_html = f"<div class='card hist'><h3>History · v{vnum.get(cur_sha, len(vers))} of {len(vers)}</h3>{lines}</div>"
        reason = revised_banner + reason
        hist_html = diff_html + hist_html if feature("history") else ""

        crumbs = (f"<div class='crumbs'><a href='/'>Inbox</a> / <a href='{href(platform)}'>{esc(platform)}</a>"
                  "<button class='sm arch' onclick='archiveCard()' title='Move to the archive; you can undo'>Archive</button></div>") if platform else ""
        req = take_over_request(relp)
        if req:
            ask = f"<b>{esc(req['name'])}</b> ({esc(req['id'])}) asks to take over this card: {esc(req['old'])}, which posted it, has ended."
            if reviewer_required():
                ask += (f" <button class='sm ok' onclick=\"takeover(true,'{esc(req['id'])}')\">Hand it over</button>"
                        f" <button class='sm' onclick=\"takeover(false,'{esc(req['id'])}')\">Refuse</button>")
            else:
                ask += " Set a reviewer passcode in Settings to answer."
            crumbs += f"<div class='upd'>{ask}</div>"
        dec = parse_decision(text) if platform == "decisions" else None
        if is_rep and parse_report(text)["questions"]["groups"]:  # only the Questions section gets buttons
            dec = parse_report(text)["questions"]
        decide_card = ""
        rline = resolved_line(text) if platform == "decisions" else None
        resolved = dec is not None and (bool(rline) or status in ("dismissed", "waiting"))
        if status == "waiting":  # set aside by an Ask or a Not now with a reason, until the agent rewrites the card
            said = "Not now" if st.get("action") == "dismissed" else "You asked"
            # Reopen sits in the bar of a decision (set aside, its options can't be picked), else here.
            reason = (f"<div class='upd waiting'>Waiting for the agent. {said}: \u201c{esc(st.get('note', ''))}\u201d"
                      f" ({esc(str(st.get('ts', '')).replace('T', ' ')[:16])}). The card comes back when the agent rewrites it."
                      + ("" if dec is not None and not rline else " <button class='sm' onclick='reopen()'>Reopen</button>")
                      + "</div>" + reason)
        if dec is not None and resolved and not rline:
            parked_note = st.get("note", "")
            parked = "\u23f8 Waiting for the agent" if status == "waiting" else "\u23f8 Set aside (Not now)"
            decision_bar = (
                "<div class='bar' id='vbar'><div class='in'>"
                f"<span class='parked-tag'>{parked}" + (f": {esc(parked_note[:140])}" if parked_note else "") + "</span><span class='sp'></span>"
                "<button onclick='edit(true)'>Edit</button>"
                "<button class='ok' onclick='reopen()'>Reopen</button>"
                + (f"<button onclick=\"go('{href(nxt)}')\">Next \u2192</button>" if nxt else "")
                + "<div id='reasonbox'><textarea id='note' rows='2'></textarea></div></div></div>"
            )
        elif dec is not None and resolved:  # (decisions only: rline is set)
            decision_bar = (
                "<div class='bar' id='vbar'><div class='in'>"
                "<span class='resolved-tag'>\u2713 Resolved \u2014 no action needed</span><span class='sp'></span>"
                "<button onclick='edit(true)'>Edit</button>"
                "<button class='ok' onclick='ack()'>Done</button>"
                + (f"<button onclick=\"go('{href(nxt)}')\">Next \u2192</button>" if nxt else "")
                + "<div id='reasonbox'><textarea id='note' rows='2'></textarea></div></div></div>"
            )
        elif dec is not None:
            st_note = st.get("note", "") if status in ("decided", "dismissed") else ""
            if st_note:
                reason = f"<div class='upd'>{'Decided' if status == 'decided' else 'Set aside'}: {esc(st_note)}</div>" + reason
            rec = dec["recommended"]
            # A decided card is read-only: the options show what was chosen, and Reopen makes it pending again.
            locked = status == "decided" and bool(dec["options"])
            chosen = parse_choice(st_note, dec["multi"], [i for i, _ in dec["options"]]) if locked else []
            def _btn(i, l, title, q, comb):
                return (f"<button class='opt{' rec' if i in rec else ''}{' sel' if i in chosen else ''}' data-l='{i}'{' disabled' if locked else ''} data-q='{esc(q)}' data-combine='{'1' if comb else '0'}' onclick=\"toggleOpt('{i}')\" title='{esc(title)}'>"
                        f"<b>({l})</b>{esc_code(title)}{'<span class=rectag>recommended</span>' if i in rec else ''}</button>")
            if dec["multi"]:
                optbtns = "".join(
                    f"<div class='qgrp' data-q='{esc(g['q'])}'><div class='qt'>{esc(g['q'])}.{' ' + esc_code(g['title']) if g['title'] else ''}{' <span class=qhint>choose any</span>' if g['combinable'] else ''}</div><div class='opts'>"
                    + "".join(_btn(i, l, tt, g['q'], g['combinable']) for i, l, tt in g["ids"]) + "</div></div>"
                    for g in dec["groups"]
                )
            else:
                optbtns = "<div class='opts'>" + "".join(_btn(i, l, tt, (g['q'] or '1'), g['combinable']) for g in dec["groups"] for i, l, tt in g["ids"]) + "</div>"
            if locked:
                decide_card = (f"<div class='card' id='decide'><h3>Your decision</h3>{optbtns}"
                               f"<p class='meta' style='margin:8px 0'>{'Your pick is marked. ' if chosen else ''}Reopen to change it.</p></div>")
                decision_bar = (
                    "<div class='bar' id='vbar'><div class='in'>"
                    f"<span class='resolved-tag'>\u2713 Decided{esc(': ' + fmt_choice(chosen, dec['multi'])) if chosen else ''}</span><span class='sp'></span>"
                    "<button class='ok' onclick='reopen()'>Reopen</button>"
                    + "<button onclick='edit(true)'>Edit</button>"
                    + ("" if is_rep else "<button onclick=\"decide('refresh')\" title='Update'>↻<span class='lbl'> Update</span></button>")
                    + "<button onclick=\"decide('asked')\" title='Ask a question or add an instruction (does not decide)'>Ask</button>"
                    + (f"<button onclick=\"go('{href(nxt)}')\">Next →</button>" if nxt else "")
                    + "<div id='reasonbox'><textarea id='note' rows='2'></textarea></div></div></div>"
                )
            elif dec["options"]:
                main = (f"<button class='ok' id='gorec' data-rec='{esc(fmt_choice(rec, dec['multi']))}' onclick=\"choose({esc(json.dumps(rec))})\" title='Go with the recommendation'>★<span class='lbl'> Recommended</span> {esc(fmt_choice(rec, dec['multi']))}</button>" if rec else "")
                main += "<button class='pri' id='gosel' onclick='choose()'>Pick an option</button>"
                decide_card = f"<div class='card' id='decide'><h3>Your decision</h3>{optbtns}<p class='meta' style='margin:8px 0'>{'Answer each question, then Go.' if dec['multi'] else ('Combine any that apply, then Go.' if dec['groups'][0]['combinable'] else 'Pick one, then Go.')}</p><textarea id='dnote' rows='2' placeholder='Changes or conditions (optional). Sent with your choice, e.g. \"but skip X\" or \"after 18:00\"'></textarea></div>"
                decision_bar = (
                    "<div class='bar' id='vbar'><div class='in'>" + main
                    + "<button onclick=\"decide('dismissed')\">Not now</button><button onclick='edit(true)'>Edit</button>"
                    + ("" if is_rep else "<button onclick=\"decide('refresh')\" title='Update'>↻<span class='lbl'> Update</span></button>")
                    + "<button onclick=\"decide('asked')\" title='Ask a question or add an instruction (does not decide)'>Ask</button><span class='sp'></span>"
                    + (f"<button onclick=\"go('{href(nxt)}')\">Next →</button>" if nxt else "")
                    + "<div id='reasonbox'><textarea id='note' rows='2'></textarea></div></div></div>"
                )
            else:
                decide_card = "<div class='card' id='decide'><h3>Your decision</h3><textarea id='dnote' rows='2' placeholder='Changes or conditions (optional). Sent with your choice, e.g. \"but skip X\" or \"after 18:00\"'></textarea></div>"
                prop = is_proposal(rel.as_posix())
                decision_bar = (
                    "<div class='bar' id='vbar'><div class='in'>"
                    f"<button class='ok' onclick='choose([])'>{'✓ Save' if prop else '✓ Authorize' if isgo else '✓ Go ahead'}</button>"
                    + ("<button onclick=\"decide('rejected')\">Drop</button>" if prop else "<button onclick=\"decide('dismissed')\">Not now</button>")
                    + "<button onclick='edit(true)'>Edit</button>"
                    "<button onclick=\"decide('refresh')\" title='Update'>↻<span class='lbl'> Update</span></button><button onclick=\"decide('asked')\" title='Ask a question or add an instruction (does not decide)'>Ask</button><span class='sp'></span>"
                    + (f"<button onclick=\"go('{href(nxt)}')\">Next →</button>" if nxt else "")
                    + "<div id='reasonbox'><textarea id='note' rows='2'></textarea></div></div></div>"
                )
        body = (
            f"{crumbs}<h1>{esc(target.stem)}</h1>"
            f"<div class='meta'>{chip(platform)}<span class='status {status}'>{status}</span>{dest}<span>edited {ago(target.stat().st_mtime)}</span></div>"
            "<div id='changed' class='banner'>This draft changed since you opened it. <a href='javascript:go()'>Reload</a></div>"
            f"{reason}<div id='view'>{view}{decide_card if dec is not None else ''}{hist_html}</div><div id='edit'>{editor}</div>"
        )
        body += ("<div id='goconfirm' class='goconfirm'>\u26a0 <b>Confirm prod go.</b> This authorizes: <code class='gl'></code>"
            "<button class='ok' onclick='confirmGo()'>Confirm prod go</button><button onclick='cancelGo()'>Cancel</button></div>")
        # A findings card has no whole-card Accept or Reject: each finding has its own buttons. A report with no
        # questions is read (Done); one with questions is answered above.
        card_bar = (
            "<div class='bar' id='vbar'><div class='in'>"
            + ("<button class='ok' onclick='markRead()'>Done</button><button onclick=\"decide('dismissed')\">Not now</button>" if is_rep else "")
            + "<button onclick='edit(true)'>Edit</button><button onclick=\"decide('asked')\" title='Ask a question or add an instruction (does not decide)'>Ask</button>"
            "<span class='sp'></span>"
            + (f"<button onclick=\"go('{href(prv)}')\">← Prev</button>" if prv else "")
            + (f"<button onclick=\"go('{href(nxt)}')\">Next pending →</button>" if nxt else "")
            + "<div id='reasonbox'><textarea id='note' rows='2' placeholder='Your question or note'></textarea></div></div></div>"
        )
        body += decision_bar if dec is not None else card_bar if (fs or is_rep) else (
            "<div class='bar' id='vbar'><div class='in'>"
            "<button class='ok' onclick=\"decide('accepted')\">Accept</button>"
            "<button class='no' onclick=\"decide('rejected')\">Reject</button>"
            "<button onclick='edit(true)'>Edit</button>"
            "<button onclick=\"decide('refresh')\" title='Ask the agent to re-check the data and rewrite this draft'>↻<span class='lbl'> Update</span></button><button onclick=\"decide('asked')\" title='Ask a question or add an instruction (does not decide)'>Ask</button>"
            "<span class='sp'></span>"
            + (f"<button onclick=\"go('{href(prv)}')\">← Prev</button>" if prv else "")
            + (f"<button onclick=\"go('{href(nxt)}')\">Next pending →</button>" if nxt else "")
            + "<div id='reasonbox'><textarea id='note' rows='2' placeholder='Why? (optional) Then press Reject again'></textarea></div>"
            "</div></div>"
        )
        attrs = (
            f"data-path='{esc(relp)}' data-sha='{sha(data)}' data-kind='{esc(platform)}' "
            f"data-ctype='{esc(ctype)}' data-isgo='{'1' if isgo else '0'}' data-goline='{esc(go_line(text, rel.stem))}' "
            f"data-next='{esc(href(nxt) if nxt else '')}' data-prev='{esc(href(prv) if prv else '')}' "
            f"data-mentions='{esc(json.dumps(mentions))}' data-fmt='{esc(platform_table().get(platform, {}).get('format', 'text'))}' "
            f"data-sender='{esc(load_settings()['voice']['sender'] or 'You')}' "
            f"data-rec='{esc(json.dumps(dec['recommended'] if dec else []))}' data-hasopts='{'1' if dec and dec['options'] else '0'}' data-multi='{'1' if dec and dec['multi'] else '0'}' data-qs='{esc(json.dumps([g['q'] for g in dec['groups']] if dec and dec['multi'] else []))}' "
            f"data-optmap='{esc(json.dumps([[i, l, g['q'] or '', 1 if g['combinable'] else 0] for g in dec['groups'] for i, l, _ in g['ids']] if dec and not resolved else []))}' "
            f"data-locked='{'1' if dec and not resolved and status == 'decided' else '0'}' "
            f"data-chosen='{esc(json.dumps(parse_choice(st.get('note', ''), dec['multi'], [i for i, _ in dec['options']]) if dec and not resolved and status == 'decided' else []))}'"
        )
        edit_bar = (
            "<style>body.editing #vbar{display:none}body:not(.editing) .eb{display:none}</style>"
            "<div class='bar eb'><div class='in'><button class='pri' onclick='save()'>Save</button>"
            "<button onclick='edit(false)'>Cancel</button><span class='meta' style='margin:0'>⌘↵ to save. Saving resets it to pending.</span></div></div>"
        )
        return page(target.stem, body + edit_bar, relp, attrs, items)

    def listing(self, rel: Path, qs: dict | None = None) -> bytes:
        """The Inbox's listing views (every status but "Needs you" at /, and every status in a platform's
        folder): rows under the search box, the status row and the chips."""
        sp = card_search.params(qs or {})
        show = sp["show"]
        items = drafts()
        plat = rel.parts[0] if rel.parts else ""
        mine = [d for d in items if not plat or d["platform"] == plat]
        counts = {s: sum(1 for d in mine if d["status"] == s) for s in STATUS_ORDER}
        want = "pending" if show == "needs" else show
        shown = mine if show == "all" else [d for d in mine if d["status"] == want]
        base = href(plat) if plat else "/"
        title = pinfo(plat)[0] if plat else "Inbox"
        rows = "".join(row(d) for d in shown) or "<div class='empty'>Nothing here. All caught up.</div>"
        if sp["on"]:  # a search: the same status row, which keeps the query and filters
            who, blocked = urgency_context() if sp["sort"] == "urgency" else ({}, set())
            found, total, terms = card_search.find(mine, sp, card_kind, who, blocked)
            rows = card_search.results(found, total, terms, sp, base)
        status = card_search.status_row(base, sp, counts, len(mine))
        body = f"<h1>{esc(title)}</h1>{card_search.box(base, sp, status)}<div class='inbox'>{rows}</div>"
        return page(title, body, plat, "", items)

    def send(self, code: int, data: bytes, ctype: str = "text/html; charset=utf-8", headers: dict | None = None):
        headers = dict(headers or {})
        # Clickjacking + injection defence on the inbox's own HTML. Agent-written files under the
        # drafts folder pass their own stricter sandbox CSP, which setdefault leaves in place.
        if ctype.startswith("text/html"):
            if getattr(_req, "refresh", ""):
                headers.setdefault("Set-Cookie", self.session_cookie(_req.refresh))
            headers.setdefault("Content-Security-Policy", HTML_CSP)
            headers.setdefault("X-Frame-Options", "DENY")
        if self.via_https():  # reached over HTTPS through the proxy: the browser keeps to HTTPS for this name
            headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if "Cache-Control" not in headers:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.client_ip()} {log_safe(fmt % args)}\n")
