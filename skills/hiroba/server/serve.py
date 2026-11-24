"""Hiroba: serve a folder of Markdown drafts on the LAN as a review queue.

Layout: <root>/<platform>/<title>.md (e.g. slack/, github/, linear/, decisions/).
Each draft gets Accept / Reject / Edit / Update / Ask; decision cards get option buttons,
one set per question. The home page (Today) lists every pending card with inline actions.
Every action is appended to <root>/.review/decisions.jsonl with the sha256 of the
exact text decided on, so an agent can watch the log, or long-poll /api/wait, and act on it.

Access: this machine always; other LAN devices only if their MAC (looked up in the
ARP table) or IP is listed in the config. Nothing is allowed by default.
Config: env vars, or ~/.config/hiroba/config.json (see SKILL.md).
Dotfiles (.review, .obsidian, .DS_Store) are never served.
"""

from __future__ import annotations  # "list | None" hints on Python 3.9, the oldest macOS ships

import difflib
import hashlib
import html
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Markdown is rendered in the browser by the bundled vendor/marked.min.js (MIT), so the server
# needs only the standard library.
MARKED = Path(__file__).resolve().parent / "vendor" / "marked.min.js"

CONFIG_FILE = Path(os.environ.get("HIROBA_CONFIG", "~/.config/hiroba/config.json")).expanduser()
try:
    _cfg = json.loads(CONFIG_FILE.read_text())
except (OSError, ValueError):
    _cfg = {}


def _setting(name: str, default):
    return os.environ.get("HIROBA_" + name.upper()) or _cfg.get(name, default)


def _set(value) -> set:
    items = value.split(",") if isinstance(value, str) else (value or [])
    return {i.strip().lower() for i in items if i.strip()}


ROOT = Path(_setting("root", "~/Documents/drafts")).expanduser().resolve()
HOST = _setting("host", "0.0.0.0")
PORT = int(_setting("port", 8790))
# Other LAN devices allowed, by MAC (ARP lookup per client IP) or by IP. Empty = this machine only.
ALLOWED_MACS = _set(_setting("allowed_macs", []))
ALLOWED_IPS = _set(_setting("allowed_ips", []))

REVIEW = ROOT / ".review"
STATE = REVIEW / "state.json"
DECISIONS = REVIEW / "decisions.jsonl"
LOCK = threading.Lock()
CLICKS = ("accepted", "rejected", "refresh", "chose", "dismissed")
# Actions an agent is woken for. "asked" carries a question and leaves the status alone; "reopened"
# puts a set-aside card back to pending. "edited" is left out: it only waits for a decision on the new sha.
SIGNAL = CLICKS + ("asked", "reopened")
# Agents blocked in /api/wait; a click wakes them at once instead of on their next poll.
CLICK = threading.Condition()
LISTENERS: dict = {}  # name -> {"active": n, "ts": last seen}

# Folder name -> (label, color) for the menu and chips; unknown folders get a grey chip.
PLATFORMS = {
    "slack": ("Slack", "#611f69"),
    "github": ("GitHub", "#57606a"),
    "linear": ("Linear", "#5e6ad2"),
    "decisions": ("Decisions", "#bf8700"),
}

_own = (0.0, set())


def own_addresses() -> set:
    # Re-read every 30s so a DHCP change on the LAN keeps working.
    global _own
    if time.time() - _own[0] > 30:
        out = subprocess.run(["/sbin/ifconfig"], capture_output=True, text=True).stdout
        addrs = set(re.findall(r"inet6? ([0-9a-f.:]+)", out)) | {"127.0.0.1", "::1"}
        _own = (time.time(), addrs)
    return _own[1]


_macs: dict = {}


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
    out = subprocess.run(["/usr/sbin/arp", "-n", ip], capture_output=True, text=True).stdout
    m = re.search(r" at ([0-9a-f:]+) ", out)
    mac = ":".join(f"{int(o, 16):02x}" for o in m.group(1).split(":")) if m else ""
    _macs[ip] = (time.time(), mac)
    return mac


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def visible(p: Path) -> bool:
    return not any(part.startswith(".") for part in p.relative_to(ROOT).parts)


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def status_of(state: dict, rel: str, data: bytes) -> str:
    # A decision only counts for the text it was made on; any edit makes it pending again.
    s = state.get(rel)
    if not s or s.get("sha") != sha(data):
        return "pending"
    return s["status"]


VERSIONS = REVIEW / "versions"
VERSION_LOG = REVIEW / "versions.jsonl"
_last_version: dict = {}


def _load_versions() -> None:
    try:
        for line in VERSION_LOG.read_text().splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            _last_version[e["path"]] = e["sha"]
    except OSError:
        pass


def snapshot(rel: str, data: bytes) -> None:
    """Keep every distinct version of a draft, so the page can show what changed between them."""
    h = sha(data)
    if _last_version.get(rel) == h:
        return
    with LOCK:
        if _last_version.get(rel) == h:
            return
        VERSIONS.mkdir(parents=True, exist_ok=True)
        snap = VERSIONS / f"{h}.md"
        if not snap.exists():
            snap.write_bytes(data)
        with VERSION_LOG.open("a") as f:
            f.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "path": rel, "sha": h}) + "\n")
        _last_version[rel] = h


def versions(rel: str) -> list:
    try:
        lines = VERSION_LOG.read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("path") == rel and (not out or out[-1]["sha"] != e["sha"]):
            out.append(e)
    return out


def version_text(h: str) -> str:
    try:
        return (VERSIONS / f"{h}.md").read_text()
    except OSError:
        return ""


def history(rel: str) -> list:
    try:
        lines = DECISIONS.read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("path") == rel:
            out.append(e)
    return out


def record(rel: str, action: str, note: str, data: bytes) -> None:
    snapshot(rel, data)
    with LOCK:
        REVIEW.mkdir(exist_ok=True)
        state = load_state()
        entry = {"ts": datetime.now().isoformat(timespec="seconds"), "path": rel, "action": action, "note": note, "sha": sha(data)}
        if action in CLICKS:
            status = {"refresh": "updating", "chose": "decided"}.get(action, action)
            state[rel] = {"status": status, "note": note, "sha": entry["sha"], "ts": entry["ts"]}
        elif action == "reopened":
            state.pop(rel, None)
        STATE.write_text(json.dumps(state, indent=1, ensure_ascii=False))
        with DECISIONS.open("a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    if action in SIGNAL:
        with CLICK:
            CLICK.notify_all()


def new_clicks(after: int) -> tuple:
    """The log's line count, and the signal lines past line `after`."""
    try:
        lines = DECISIONS.read_text().splitlines()
    except OSError:
        return after, []
    out = []
    for line in lines[after:]:
        try:
            if json.loads(line).get("action") in SIGNAL:
                out.append(line)
        except ValueError:
            pass
    return len(lines), out


def wait_clicks(who: str, after: int, timeout: float) -> dict:
    """Block until a click lands past line `after`, or timeout. Returns the new line count and clicks."""
    end = time.time() + timeout
    with CLICK:
        LISTENERS.setdefault(who, {"active": 0, "ts": 0})["active"] += 1
    try:
        while True:
            LISTENERS[who]["ts"] = time.time()
            n, out = new_clicks(after)
            left = end - time.time()
            if out or left <= 0:
                return {"lines": n, "clicks": out}
            with CLICK:
                CLICK.wait(min(left, 20))
    finally:
        with CLICK:
            LISTENERS[who]["active"] -= 1
            LISTENERS[who]["ts"] = time.time()


def listening(who: str | None = None) -> bool:
    # Waiting now, or seen in the last minute (watch.sh re-arms between long-polls).
    if who is None:
        return any(listening(k) for k in list(LISTENERS))
    l = LISTENERS.get(who)
    return bool(l and (l["active"] > 0 or time.time() - l["ts"] < 60))


# ---------- draft parsing ----------

SECTION = re.compile(r"^## (.+)$", re.M)


def parse(text: str) -> dict:
    """Split a draft into header, the markdown draft and the platform-format copy.

    Layout written by Claude: header lines (Destination: ...), "## Draft (markdown)",
    then "## Slack (mrkdwn)" / "## GitHub (GFM)" / ... whose body may be one ``` fence.
    """
    heads = list(SECTION.finditer(text))
    header = text[: heads[0].start()] if heads else text
    sections = []
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        sections.append({"title": m.group(1).strip(), "start": m.start(), "body_start": m.end(), "end": end})
    draft = next((s for s in sections if s["title"].lower().startswith("draft")), None)
    plat = next((s for s in sections if draft and s["start"] > draft["start"]), None)
    urls = re.findall(r"https?://[^\s)>\]]+", header)
    dest_line = next((l for l in header.splitlines() if l.lower().startswith("destination:")), "")
    info = {
        "header": header.strip(),
        "dest_url": urls[0] if urls else "",
        "dest_line": dest_line.split(":", 1)[1].strip() if dest_line else (header.strip().splitlines()[0] if header.strip() and urls and header.strip().splitlines()[0].startswith("http") else ""),
        "dest_label": re.sub(r"https?://\S+", "", dest_line.split(":", 1)[1]).strip(" ,") if dest_line else "",
        "structured": bool(draft and plat),
        "draft": "",
        "platform_title": "",
        "platform": "",
        "fenced": False,
        "mirror": False,
    }
    if draft:
        info["draft"] = text[draft["body_start"] : draft["end"]].strip("\n")
    if plat:
        body = text[plat["body_start"] : plat["end"]].strip("\n")
        fence = re.fullmatch(r"```[a-z]*\n(.*?)\n```", body.strip(), re.S)
        info["platform_title"] = plat["title"]
        info["fenced"] = bool(fence)
        info["platform"] = fence.group(1) if fence else body.strip()
        info["mirror"] = info["platform"].strip().lower().startswith("same text as above")
    return info


def rebuild(text: str, draft: str, platform: str) -> str:
    """Write edited draft/platform bodies back into the file, keeping everything else."""
    heads = list(SECTION.finditer(text))
    info = parse(text)
    if not info["structured"]:
        raise ValueError("not a structured draft")
    out, last = [], 0
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        title = m.group(1).strip()
        out.append(text[last : m.end()])
        if title.lower().startswith("draft"):
            out.append("\n\n" + draft.strip("\n") + "\n\n")
        elif title == info["platform_title"]:
            body = platform.strip("\n")
            if info["mirror"]:
                body = text[m.end() : end].strip("\n")
            elif info["fenced"]:
                body = "```\n" + body + "\n```"
            out.append("\n\n" + body + "\n" + ("\n" if i + 1 < len(heads) else ""))
        else:
            out.append(text[m.end() : end])
        last = end
    return "".join(out)


def mention_map(draft: str, platform: str) -> dict:
    # Pair "@Name" in the markdown draft with "<@U...>" in the Slack copy, in order of appearance.
    names = re.findall(r"(?<![\w<])@([A-Za-z][\w.-]*)", draft)
    ids = re.findall(r"<@(U[A-Z0-9]+)(?:\|[^>]*)?>", platform)
    return {n: i for n, i in zip(names, ids)}


OPTION = re.compile(r"^\s*[-*] \*\*\(([a-z])\)\s*([^*]+?)\.?\*\*", re.M)
RECO = re.compile(r"\*\*Recommendation:\s*([^*]+)\*\*")
QUESTION = re.compile(r"^\s*(?:#{2,4}\s*|\*\*)(\d+)\.\s*([^*\n]+?)\.?(?:\*\*.*)?$")
COMBINE = re.compile(r"\b(choose any|pick any|select any|any that apply|combinable)\b", re.I)


def parse_decision(text: str) -> dict:
    """Options are bullets like `- **(a) Title.** ...`; the recommendation line names letters.

    A card can hold several questions, each opened by `**1. Title.**` or `### 1. Title`, with its
    own options and recommendation. Option ids are then "1a", "2b"... so answers stay per question.
    """
    groups, cur = [], {"q": "", "title": "", "options": [], "recommended": [], "rec_text": ""}
    for line in text.splitlines():
        q = QUESTION.match(line)
        if q and not OPTION.match(line):
            if cur["options"] or cur["q"]:
                groups.append(cur)
            cur = {"q": q.group(1), "title": q.group(2).strip(), "options": [], "recommended": [], "rec_text": ""}
            continue
        o = OPTION.match(line)
        if o:
            cur["options"].append((o.group(1), o.group(2).strip().rstrip(".")))
            continue
        r = RECO.search(line)
        if r and not cur["rec_text"]:
            cur["rec_text"] = r.group(1).strip().rstrip(".")
            # "(b), changed from (a)" recommends b only: read letters before the first clause break
            head = re.split(r",|\b(?:changed|then|from|was|instead|rather|not|so|but|unless|after|before)\b", r.group(1), 1)[0]
            cur["recommended"] = re.findall(r"\(([a-z])\)", head)
    groups.append(cur)
    groups = [g for g in groups if g["options"]]
    multi = len(groups) > 1
    first_opt = OPTION.search(text)
    lead = text[: first_opt.start()] if first_opt else text
    for g in groups:
        letters = {l for l, _ in g["options"]}
        g["recommended"] = [l for l in g["recommended"] if l in letters]
        pre = g["q"] if multi else ""
        g["ids"] = [(pre + l, l, t) for l, t in g["options"]]
        g["rec_ids"] = [pre + l for l in g["recommended"]]
        # Options are mutually exclusive (pick one) unless the question, or for a single-question
        # card the text before its options, says "(choose any)".
        g["combinable"] = bool(COMBINE.search((g["title"] if multi else lead) or ""))
    return {
        "groups": groups,
        "multi": multi,
        "options": [(i, t) for g in groups for i, _, t in g["ids"]],
        "recommended": [i for g in groups for i in g["rec_ids"]],
        "rec_text": " / ".join(g["rec_text"] for g in groups if g["rec_text"]),
    }


def fmt_choice(ids: list, multi: bool) -> str:
    """Single question: "a+c". Several: "1:a 2:b+c"."""
    if not multi:
        return "+".join(sorted(ids))
    per = {}
    for i in ids:
        per.setdefault(re.match(r"\d+", i).group(0), []).append(i.lstrip("0123456789"))
    return " ".join(f"{q}:{'+'.join(sorted(v))}" for q, v in sorted(per.items(), key=lambda kv: int(kv[0])))


def drafts() -> list:
    state = load_state()
    items = []
    for f in ROOT.rglob("*.md"):
        if not visible(f):
            continue
        rel = f.relative_to(ROOT).as_posix()
        data = f.read_bytes()
        snapshot(rel, data)
        info = parse(data.decode("utf-8", errors="replace"))
        items.append(
            {
                "rel": rel,
                "name": f.stem,
                "platform": f.relative_to(ROOT).parts[0] if len(f.relative_to(ROOT).parts) > 1 else "",
                "mtime": f.stat().st_mtime,
                "status": status_of(state, rel, data),
                "revised": bool(state.get(rel)) and state[rel].get("sha") != sha(data),
                "dest": info["dest_line"] or info["dest_label"] or info["dest_url"],
                "preview": re.sub(r"\s+", " ", info["draft"] or info["header"])[:220],
            }
        )
    items.sort(key=lambda d: -d["mtime"])
    return items


# ---------- rendering ----------

CSS = r"""
:root{--bg:#f6f7f9;--card:#fff;--fg:#1f2328;--muted:#656d76;--line:#e1e4e8;--code:#f3f4f6;--link:#0969da;
--ok:#1a7f37;--okbg:#dafbe1;--no:#cf222e;--nobg:#ffebe9;--warn:#9a6700;--warnbg:#fff8c5;--acc:#0969da;--shadow:0 1px 2px rgba(0,0,0,.06),0 1px 8px rgba(0,0,0,.04)}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--card:#161b22;--fg:#e6edf3;--muted:#8d96a0;--line:#30363d;--code:#1f242c;--link:#4493f8;
--ok:#3fb950;--okbg:#12261e;--no:#f85149;--nobg:#2d1214;--warn:#d29922;--warnbg:#2b2111;--acc:#4493f8;--shadow:none}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{background:var(--bg);color:var(--fg);font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,sans-serif;margin:0}
a{color:var(--link);text-decoration:none}a:hover{text-decoration:underline}
code,pre,textarea{font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace}
code{background:var(--code);border-radius:5px;padding:1px 5px}
pre{background:var(--code);border-radius:8px;padding:12px;overflow-x:auto;white-space:pre-wrap;word-break:break-word}pre code{padding:0;background:none}
blockquote{border-left:3px solid var(--line);color:var(--muted);margin:0;padding:0 12px}
table{border-collapse:collapse;display:block;overflow-x:auto}th,td{border:1px solid var(--line);padding:6px 10px}

.side{position:fixed;inset:0 auto 0 0;width:250px;overflow-y:auto;background:var(--card);border-right:1px solid var(--line);padding:18px 12px;font-size:14px}
.brand{display:flex;align-items:center;gap:8px;font-weight:700;font-size:15px;padding:0 8px 14px;color:var(--fg)}
.brand .logo{width:22px;height:22px;border-radius:6px;background:var(--acc);color:#fff;display:grid;place-items:center;font-size:12px}
.side a.it{display:flex;align-items:center;gap:8px;padding:6px 8px;border-radius:7px;color:var(--fg)}
.side a.it:hover{background:var(--code);text-decoration:none}.side a.it.on{background:var(--code);font-weight:600}
.side .lbl{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.side .sub{margin:2px 0 8px 18px;border-left:1px solid var(--line);padding-left:6px}.side .sub a.it{font-size:13px;padding:4px 8px}
.side h6{margin:14px 8px 4px;font-size:11px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
.pill{font-size:11px;font-weight:700;border-radius:999px;padding:0 7px;line-height:18px}
.n{background:var(--warnbg);color:var(--warn)}
.sw{width:9px;height:9px;border-radius:3px;flex:none}
.dot{width:8px;height:8px;border-radius:50%;flex:none}
.dot.pending{background:var(--warn)}.dot.decided{background:var(--ok)}.dot.dismissed{background:var(--muted)}.dot.updating{background:var(--acc)}.dot.accepted{background:var(--ok)}.dot.rejected{background:var(--no)}
.keys{margin:18px 8px 0;color:var(--muted);font-size:12px;line-height:1.9}
kbd{font:11px ui-monospace,Menlo,monospace;border:1px solid var(--line);border-bottom-width:2px;border-radius:4px;padding:0 4px;background:var(--code)}

main{margin-left:250px;padding:24px 28px 120px;max-width:1150px}
.crumbs{color:var(--muted);font-size:13px;margin-bottom:10px;word-break:break-all}
h1{font-size:22px;line-height:1.3;margin:0 0 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow);padding:16px 18px;margin-bottom:14px}
.card h3{margin:0 0 8px;font-size:12px;letter-spacing:.05em;text-transform:uppercase;color:var(--muted);display:flex;align-items:center;gap:8px}
.card h3 .sp{flex:1}
.meta{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:16px;font-size:13px;color:var(--muted)}
.chip{display:inline-flex;align-items:center;gap:6px;border-radius:999px;padding:2px 10px;font-weight:600;font-size:12px;color:#fff}
.status{border-radius:999px;padding:2px 10px;font-weight:700;font-size:12px}
.status.pending{background:var(--warnbg);color:var(--warn)}.status.decided{background:var(--okbg);color:var(--ok)}.status.dismissed{background:var(--code);color:var(--muted)}.status.updating{background:rgba(9,105,218,.12);color:var(--acc)}.status.accepted{background:var(--okbg);color:var(--ok)}.status.rejected{background:var(--nobg);color:var(--no)}
.upd{background:rgba(9,105,218,.12);color:var(--acc);border-radius:8px;padding:8px 12px;margin-bottom:14px;font-size:14px}
.opts{display:flex;flex-wrap:wrap;gap:6px}
.qgrp{margin-bottom:12px}.qgrp .qt{font-weight:600;margin-bottom:6px}
.qhint{font-size:11px;font-weight:600;color:var(--warn);background:var(--warnbg);padding:1px 6px;border-radius:999px;margin-left:8px;vertical-align:middle}
button.opt{font-weight:500;text-align:left;max-width:100%}
button.opt b{font-family:ui-monospace,Menlo,monospace;margin-right:6px}
button.opt.sel{background:var(--okbg);border-color:var(--ok);color:var(--ok)}
button.opt.rec:not(.sel){border-color:var(--ok)}
.parked{color:var(--warn);font-weight:600;font-size:14px}
.rectag{font-size:11px;font-weight:700;color:var(--ok);margin-left:6px}
.dest{word-break:break-word}
#dnote{margin-top:4px}
.reason{background:var(--nobg);color:var(--no);border-radius:8px;padding:8px 12px;margin-bottom:14px;font-size:14px}
.slackprev{white-space:pre-wrap;word-break:break-word;font-size:15px}
.slackprev .m{background:rgba(29,155,209,.12);color:#1d9bd1;border-radius:4px;padding:0 3px;font-weight:600}
.empty{color:var(--muted);text-align:center;padding:48px 0}

.inbox{display:grid;gap:12px}
.row{display:block;color:var(--fg);background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;box-shadow:var(--shadow)}
.row:hover{border-color:var(--acc);text-decoration:none}
.row .top{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:4px}
.row .ttl{font-weight:600;flex:1;min-width:200px}
.row .pv{color:var(--muted);font-size:14px;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.tabs{display:flex;gap:6px;margin:0 0 14px;flex-wrap:wrap}
.tabs a{border:1px solid var(--line);border-radius:999px;padding:3px 12px;font-size:13px;color:var(--fg);background:var(--card)}
.tabs a.on{background:var(--fg);color:var(--bg);border-color:var(--fg);text-decoration:none}

.bar{position:fixed;left:250px;right:0;bottom:0;background:color-mix(in srgb,var(--card) 88%,transparent);backdrop-filter:blur(8px);border-top:1px solid var(--line)}
.bar .in{max-width:1150px;padding:10px 28px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.bar .sp{flex:1}
button{font:inherit;font-weight:600;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--fg);padding:8px 14px;cursor:pointer}
button:hover{border-color:var(--muted)}button.sm{padding:3px 10px;font-size:12px}
button.ok{background:var(--ok);border-color:var(--ok);color:#fff}button.no{background:var(--no);border-color:var(--no);color:#fff}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff}
#reasonbox{display:none;flex-basis:100%}
textarea{width:100%;background:var(--code);color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:10px;resize:vertical}
textarea:focus{outline:2px solid var(--acc);outline-offset:-1px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px}
#edit{display:none}body.editing #edit{display:block}body.editing #view{display:none}
.diff{font:12.5px/1.5 ui-monospace,Menlo,monospace;overflow-x:auto;white-space:pre-wrap;word-break:break-word}.diff .add{background:var(--okbg);color:var(--ok)}.diff .del{background:var(--nobg);color:var(--no);text-decoration:line-through}.diff .hunk,.diff .ctx{color:var(--muted)}
.hist{font-size:13px;color:var(--muted)}.hist div{padding:3px 0;border-bottom:1px dashed var(--line)}
#deaf{margin-left:250px;background:#bc4c00;color:#fff;font-size:13px;padding:7px 28px}
.banner{display:none;background:var(--warnbg);color:var(--warn);border-radius:8px;padding:8px 12px;margin-bottom:14px;font-weight:600}
#toast{position:fixed;top:16px;right:16px;background:var(--fg);color:var(--bg);padding:8px 14px;border-radius:8px;font-weight:600;opacity:0;transition:opacity .2s;z-index:9;pointer-events:none}
#toast.show{opacity:.95}
.card{overflow-x:auto}
.card table{display:block;overflow-x:auto;max-width:100%}
td,th{vertical-align:top}
#decide .opts{flex-direction:column}
#decide button.opt{width:100%;padding:12px 14px}
@media (max-width:900px){
 .bar .in{flex-wrap:nowrap;overflow-x:auto;gap:6px;padding:8px 12px;-webkit-overflow-scrolling:touch}
 .bar .in > button{flex:none;padding:8px 11px;font-size:14px}
 .bar .lbl{display:none}
 .bar .sp{display:none}
 #reasonbox{flex:none;min-width:min(80vw,420px)}
 .bar .in:has(#reasonbox[style*="block"]){flex-wrap:wrap}
 h1{font-size:19px}
 .card{padding:14px}
 td,th{padding:6px 8px;font-size:14px}
 .side{position:sticky;inset:auto;top:0;width:auto;height:auto;display:flex;gap:4px;overflow-x:auto;padding:8px 10px;border-right:0;border-bottom:1px solid var(--line);z-index:5}
 .side .sub,.side h6,.side .keys,.brand .txt{display:none}.brand{padding:0 6px 0 0}.side a.it{flex:none}
 #deaf{margin-left:0;padding:7px 16px}
 main{margin-left:0;padding:16px 16px 140px}.bar{left:0}.bar .in{padding:10px 16px}.grid2{grid-template-columns:1fr}
}
"""

JS = r"""
const B = document.body.dataset;
const $ = id => document.getElementById(id);
function toast(t){const e=$('toast');e.textContent=t;e.classList.add('show');setTimeout(()=>e.classList.remove('show'),1800)}
async function post(url, body){
  const r = await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  if(!r.ok){toast(await r.text());return false} return true;
}
function go(url){location.href = url || location.href}
async function reopen(){if(await post('/api/decision',{path:B.path,action:'reopened',note:'',sha:B.sha})){toast('Reopened');setTimeout(()=>go(),400)}}
let asked = '';
const HINT = {rejected:'Why? (optional) Then press Reject again', refresh:'What should be re-checked? (optional) Then press Update again', dismissed:'Why not now? (optional) Then press Not now again', asked:'Your question or instruction, then press Ask again'};
const picked = new Set(JSON.parse(B.rec||'[]'));
// Same format as fmt_choice() in serve.py: "a+c", or "1:a 2:b+c" on a card with several questions.
function fmtChoice(ids){if(B.multi!=='1')return ids.slice().sort().join('+');const per={};
  ids.forEach(i=>{const q=i.match(/^\d+/)[0];(per[q]=per[q]||[]).push(i.slice(q.length))});
  return Object.keys(per).sort((a,b)=>a-b).map(q=>q+':'+per[q].sort().join('+')).join(' ')}
function missingQ(ids){if(B.multi!=='1')return null;const qs=JSON.parse(B.qs||'[]');return qs.find(q=>!ids.some(i=>i.match(/^\d+/)[0]===q))||null}
function paint(){document.querySelectorAll('button.opt').forEach(b=>b.classList.toggle('sel',picked.has(b.dataset.l)));
  const g=$('gosel'); if(g){const l=[...picked]; g.textContent=l.length?'✓ Go '+fmtChoice(l):'Pick options ↓'; g.disabled=!l.length}}
function padBars(){const bars=[...document.querySelectorAll('.bar')].filter(b=>getComputedStyle(b).display!=='none');
  const h=Math.max(0,...bars.map(b=>b.offsetHeight)); const m=document.querySelector('main'); if(m) m.style.paddingBottom=(h+24)+'px'}
// Picking an option replaces the other picks of its question, unless that question is "(choose any)".
function toggleOpt(l){
  if(picked.has(l)){picked.delete(l);paint();return}
  const btn=[...document.querySelectorAll('button.opt')].find(b=>b.dataset.l===l);
  if(btn&&btn.dataset.combine!=='1'&&btn.dataset.q){document.querySelectorAll('button.opt[data-q="'+btn.dataset.q+'"]').forEach(b=>picked.delete(b.dataset.l))}
  picked.add(l);paint()}
async function choose(letters){
  const l=(letters||[...picked]).slice().sort(); if(!l.length && B.hasopts==='1'){toast('Pick an option first');return}
  const miss=missingQ(l); if(miss){toast('Answer question '+miss+' too');return}
  const extra=[($('dnote')&&$('dnote').value.trim())||'', $('note').value.trim()].filter(Boolean).join(' / ');
  const note=(l.length?fmtChoice(l):'go')+(extra?' | '+extra:'');
  if(await post('/api/decision',{path:B.path,action:'chose',note,sha:B.sha})){toast(l.length?'Decided: '+fmtChoice(l):'Go');setTimeout(()=>go(B.next||'/'),400)}
}
async function decide(action){
  if(action!=='accepted' && asked!==action){
    asked=action; $('reasonbox').style.display='block'; setTimeout(padBars,0); $('note').placeholder=HINT[action]; $('note').focus(); return}
  const q=$('note').value.trim(), dn=($('dnote')&&$('dnote').value.trim())||'';
  // A question doesn't decide anything; it says which picks it's about, if any.
  if(action==='asked'){
    if(!q){toast('Type your question first');return}
    const picks=(B.hasopts==='1'&&picked.size)?'About '+fmtChoice([...picked])+': ':'';
    if(await post('/api/decision',{path:B.path,action:'asked',note:picks+q+(dn?' / '+dn:''),sha:B.sha})){toast('Question sent');setTimeout(()=>go(B.next||'/'),500)}
    return}
  if(await post('/api/decision',{path:B.path,action,note:[q,dn].filter(Boolean).join(' / '),sha:B.sha})){
    toast({accepted:'Accepted',rejected:'Rejected',refresh:'Update requested',dismissed:'Set aside'}[action]); setTimeout(()=>go(B.next||'/'),400)}
}
function edit(on){document.body.classList.toggle('editing',on!==false);setTimeout(padBars,0);if(on!==false){($('ed-draft')||$('ed-raw')).focus();preview()}}
async function save(){
  const body = $('ed-raw') ? {path:B.path,sha:B.sha,content:$('ed-raw').value}
                           : {path:B.path,sha:B.sha,draft:$('ed-draft').value,platform:$('ed-plat')?$('ed-plat').value:''};
  if(await post('/api/save',body)){toast('Saved, now pending');setTimeout(()=>go(),400)}
}
function copyText(){navigator.clipboard.writeText($('plat-src').textContent).then(()=>toast('Copied'))}
// Markdown -> Slack mrkdwn, good enough to start from; review before saving.
function toMrkdwn(md){
  const map = JSON.parse(B.mentions||'{}');
  return md
    .replace(/\*\*(.+?)\*\*/g,'*$1*')
    .replace(/\[([^\]]+)\]\((https?:[^)]+)\)/g,'<$2|$1>')
    .replace(/^(\s*)[-*] /gm,'$1• ')
    .replace(/(^|[^\w<])@([A-Za-z][\w.-]*)/g,(m,p,n)=>map[n]?p+'<@'+map[n]+'>':m);
}
function sync(){
  if(!$('ed-plat')) return;
  $('ed-plat').value = B.kind==='slack' ? toMrkdwn($('ed-draft').value) : $('ed-draft').value;
  preview(); toast('Platform text updated from draft');
}
function esc(s){return s.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
function slackHtml(t){
  const names = Object.fromEntries(Object.entries(JSON.parse(B.mentions||'{}')).map(([n,i])=>[i,n]));
  const blocks = [];
  t = t.replace(/```([\s\S]*?)```/g,(m,c)=>{blocks.push(c);return '\u0000'+(blocks.length-1)+'\u0000'});
  let h = esc(t)
    .replace(/&lt;@(U[A-Z0-9]+)(\|[^&]*)?&gt;/g,(m,i)=>'<span class="m">@'+(names[i]||i)+'</span>')
    .replace(/&lt;!subteam\^[^|&]+\|?([^&]*)&gt;/g,'<span class="m">@$1</span>')
    .replace(/&lt;(https?:[^|&]+)\|([^&]+)&gt;/g,'<a href="$1" target="_blank">$2</a>')
    .replace(/&lt;(https?:[^&]+)&gt;/g,'<a href="$1" target="_blank">$1</a>')
    .replace(/`([^`\n]+)`/g,'<code>$1</code>')
    .replace(/(^|[\s(])\*([^*\n]+)\*/g,'$1<b>$2</b>')
    .replace(/(^|[\s(])_([^_\n]+)_/g,'$1<i>$2</i>')
    .replace(/^&gt; ?(.*)$/gm,'<blockquote>$1</blockquote>');
  return h.replace(/\u0000(\d+)\u0000/g,(m,i)=>'<pre>'+esc(blocks[i])+'</pre>');
}
function preview(){
  const src = $('ed-plat') ? $('ed-plat').value : null;
  if(src!==null && $('ed-prev')) $('ed-prev').innerHTML = B.kind==='slack' ? slackHtml(src) : '<pre>'+esc(src)+'</pre>';
}
// Drafts quote outside text (Slack, GitHub), so raw HTML in them is shown as text, never run,
// and only http(s)/mailto links and http(s) images survive: a script here could press Accept.
const SAFE_URL=/^(https?:|mailto:)/i;
function renderMd(){
  if(!window.marked) return;
  marked.use({renderer:{html(t){return esc(t.text)}}});
  document.querySelectorAll('.md').forEach(e=>{
    const src=e.querySelector('.md-src'); if(!src) return;
    e.innerHTML=marked.parse(src.textContent,{gfm:true,breaks:true});
    e.querySelectorAll('img').forEach(i=>{if(!/^https?:/i.test(i.getAttribute('src')||'')) i.remove()});
    // a GitHub PR or issue link reads as its number; web links open in a new tab
    e.querySelectorAll('a[href]').forEach(a=>{
      const h=a.getAttribute('href');
      if(!SAFE_URL.test(h)){a.removeAttribute('href');return}
      if(/^https?:\/\//i.test(h)){a.target='_blank';a.rel='noopener'}
      const m=h.match(/^https:\/\/github\.com\/[^/]+\/[^/]+\/(?:pull|issues)\/(\d+)/);
      if(m) a.textContent='#'+m[1];
    });
  });
}
document.addEventListener('DOMContentLoaded',()=>{
  renderMd();
  paint(); padBars(); window.addEventListener('resize',padBars);
  if(window.ResizeObserver) document.querySelectorAll('.bar').forEach(b=>new ResizeObserver(padBars).observe(b));
  document.querySelectorAll('.slackprev[data-src]').forEach(e=>e.innerHTML=slackHtml(e.dataset.src));
  ['ed-plat','ed-draft'].forEach(i=>$(i)&&$(i).addEventListener('input',preview));
  if(B.sha) setInterval(async()=>{
    try{const r=await fetch('/api/sha?path='+encodeURIComponent(B.path));const j=await r.json();
      if(j.sha!==B.sha) $('changed').style.display='block'}catch(e){}
  },8000);
});
document.addEventListener('keydown',e=>{
  const typing = /TEXTAREA|INPUT/.test(document.activeElement.tagName);
  if((e.metaKey||e.ctrlKey) && e.key==='Enter' && document.body.classList.contains('editing')){e.preventDefault();save();return}
  if(e.key==='Escape'){edit(false);document.activeElement.blur();return}
  if(e.key==='Enter' && document.activeElement.id==='note' && !e.shiftKey && asked){e.preventDefault();decide(asked);return}
  if(typing||e.metaKey||e.ctrlKey||e.altKey) return;
  if(!B.path && e.key==='j'){const a=document.querySelector('.row');a&&go(a.href)}
  if(!B.path) return;
  if(B.kind==='decisions'){
    const opts=[...document.querySelectorAll('button.opt')];
    if(/^[1-9]$/.test(e.key) && opts[+e.key-1]){toggleOpt(opts[+e.key-1].dataset.l);return}
    if(e.key==='g'){B.hasopts==='1'?choose(JSON.parse(B.rec||'[]').length?JSON.parse(B.rec):null):choose([]);return}
    if(e.key==='Enter' && !typing){choose();return}
    if(e.key==='n'){decide('dismissed');return}
  }
  if(e.key==='a' && B.kind!=='decisions') decide('accepted');
  else if(e.key==='r' && B.kind!=='decisions') decide('rejected');
  else if(e.key==='u') decide('refresh');
  else if(e.key==='e'){e.preventDefault();edit(true)}
  else if(e.key==='j' && B.next) go(B.next);
  else if(e.key==='k' && B.prev) go(B.prev);
  else if(e.key==='c' && $('plat-src')) copyText();
});
"""


def esc(s: str) -> str:
    return html.escape(s, quote=True)


def chip(platform: str) -> str:
    name, color = PLATFORMS.get(platform, (platform.title() or "Other", "#6e7781"))
    return f"<span class='chip' style='background:{color}'>{esc(name)}</span>"


def href(rel: str) -> str:
    return "/" + urllib.parse.quote(rel)


def sidebar(active: str, items: list) -> str:
    cur = active.split("/")[0] if active else ""
    pend = sum(1 for d in items if d["status"] == "pending")
    out = [
        "<aside class='side'><a class='brand' href='/'><span class='logo'>D</span><span class='txt'>Draft review</span></a>",
        f"<a class='it{' on' if active == 'today' else ''}' href='/'><span class='lbl'>Today</span></a>",
        f"<a class='it{' on' if active == '' else ''}' href='/?show=pending'><span class='lbl'>Inbox</span>"
        + (f"<span class='pill n'>{pend}</span>" if pend else "")
        + "</a><h6>Platforms</h6>",
    ]
    for d in sorted(p.name for p in ROOT.iterdir() if p.is_dir() and visible(p)):
        mine = [x for x in items if x["platform"] == d]
        n = sum(1 for x in mine if x["status"] == "pending")
        color = PLATFORMS.get(d, ("", "#6e7781"))[1]
        out.append(
            f"<a class='it{' on' if d == cur and '/' not in active else ''}' href='{href(d)}'><span class='sw' style='background:{color}'></span>"
            f"<span class='lbl'>{esc(PLATFORMS.get(d, (d.title(),))[0])}</span>" + (f"<span class='pill n'>{n}</span>" if n else "") + "</a>"
        )
        if d == cur and mine:
            out.append("<div class='sub'>")
            for x in mine:
                on = " on" if x["rel"] == active else ""
                out.append(f"<a class='it{on}' href='{href(x['rel'])}' title='{esc(x['name'])}'><span class='dot {x['status']}'></span><span class='lbl'>{esc(x['name'])}</span></a>")
            out.append("</div>")
    if active == "today":  # the Today page lists its own keys
        out.append("</aside>")
        return "".join(out)
    out.append(
        "<div class='keys'><kbd>a</kbd> accept <kbd>r</kbd> reject <kbd>e</kbd> edit<br><kbd>u</kbd> ask for an update<br>decisions: <kbd>1</kbd>-<kbd>9</kbd> pick <kbd>g</kbd> recommended <kbd>n</kbd> not now<br>"
        "<kbd>j</kbd>/<kbd>k</kbd> next/prev <kbd>c</kbd> copy<br><kbd>⌘</kbd><kbd>↵</kbd> save <kbd>esc</kbd> close</div></aside>"
    )
    return "".join(out)


def page(title: str, body: str, active: str = "", attrs: str = "", items: list | None = None) -> bytes:
    items = drafts() if items is None else items
    return (
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{esc(title)}</title><style>{CSS}</style></head>"
        f"<body {attrs}>{deaf()}{sidebar(active, items)}<main>{body}</main><div id='toast'></div>"
        f"<script src='/_static/marked.min.js'></script><script>{JS}</script></body></html>"
    ).encode()


def deaf() -> str:
    if listening():
        return ""
    return "<div id='deaf'>No agent is listening right now. Your clicks are saved and get picked up when one is back.</div>"


def ago(ts: float) -> str:
    s = int(time.time() - ts)
    return f"{s // 60}m ago" if s < 3600 else f"{s // 3600}h ago" if s < 86400 else datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


URL = re.compile(r"https?://[^\s)>\]|]+")


def short_url(u: str) -> str:
    """github.com/.../pull/N -> '#N', linear issue -> 'ENG-123', slack -> 'Slack thread'."""
    m = re.match(r"https://github\.com/[^/]+/([^/]+)/(?:pull|issues)/(\d+)", u)
    if m:
        return f"#{m.group(2)}"
    m = re.match(r"https://linear\.app/[^/]+/issue/([A-Z]+-\d+)", u)
    if m:
        return m.group(1)
    if "slack.com/archives/" in u:
        return "Slack thread"
    return re.sub(r"^https?://(www\.)?", "", u)[:48]


def dest_html(line: str, links: bool = True) -> str:
    out, last = [], 0
    for m in URL.finditer(line):
        out.append(esc(line[last:m.start()]))
        u = m.group(0).rstrip(".,")
        out.append(f"<a href='{esc(u)}' target='_blank' onclick='event.stopPropagation()'>{esc(short_url(u))}</a>" if links else esc(short_url(u)))
        last = m.start() + len(u)
    out.append(esc(line[last:]))
    return "".join(out)


def autolink(text: str) -> str:
    # Bare URLs -> <url> so markdown links them; leave [x](url), <url> and code alone.
    return re.sub(
        r"(?<![(<`\]])(?<!\]\()(https?://[^\s)>\]`]+)",
        lambda m: f"[{short_url(m.group(1).rstrip('.,'))}]({m.group(1).rstrip('.,')})" + m.group(1)[len(m.group(1).rstrip('.,')):],
        text,
    )


def row(d: dict) -> str:
    return (
        f"<a class='row' href='{href(d['rel'])}'><div class='top'>{chip(d['platform'])}<span class='ttl'>{esc(d['name'])}</span>"
        f"<span class='status {d['status']}'>{d['status']}</span><span class='meta' style='margin:0'>{ago(d['mtime'])}</span></div>"
        + (f"<div class='meta' style='margin:0 0 4px'>→ {dest_html(d['dest'], links=False)}</div>" if d["dest"] else "")
        + f"<div class='pv'>{esc(d['preview'])}</div></a>"
    )


# ---------- today page (home) ----------

T_CSS = r"""
.tw{margin-left:250px;padding:20px 24px 80px;display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:24px;max-width:1400px}
@media (max-width:1100px){.tw{grid-template-columns:minmax(0,1fr)}}
@media (max-width:900px){.tw{margin-left:0;padding:12px}.kpi{padding:4px 10px}.top h1{font-size:19px}.acts input{flex-basis:100%}}
.top{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:14px;grid-column:1/-1}
.top h1{margin:0 12px 0 0;font-size:22px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:6px 14px;font-size:13px;color:var(--muted)}
.kpi b{font-size:18px;color:var(--fg);margin-right:4px}.kpi.hot{border-color:var(--warn)}.kpi.hot b{color:var(--warn)}
.lane h2{font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);margin:18px 0 8px}
.c{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin-bottom:12px;box-shadow:var(--shadow);border-left:5px solid var(--line);outline:none;transition:opacity .3s}
.c:focus{box-shadow:0 0 0 2px var(--acc)}.c.decision{border-left-color:var(--warn)}.c.draft{border-left-color:var(--acc)}
.c.done{opacity:.45}
.c .hd{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}
.c .kind{font-size:11px;font-weight:700;letter-spacing:.05em;border-radius:5px;padding:1px 7px;color:#fff;background:var(--muted)}
.c.decision .kind{background:var(--warn)}.c.draft .kind{background:var(--acc)}
.c .t{font-weight:650;font-size:15px;flex:1;min-width:200px}.c .t a{color:var(--fg)}
.c .age{font-size:12px;color:var(--muted)}
.c .dest{font-size:12px;color:var(--muted);margin-top:2px;word-break:break-all}
.c .q{margin-top:10px}.c .q .qt{font-size:13px;font-weight:600;margin-bottom:6px}
.c .opts{display:flex;flex-direction:column;gap:6px}
.c .opt{display:flex;gap:10px;align-items:flex-start;text-align:left;background:var(--bg);border:1px solid var(--line);border-radius:9px;padding:8px 10px;cursor:pointer;color:var(--fg);font:inherit;font-size:14px}
.c .opt:hover{border-color:var(--acc)}.c .opt .k{font:600 12px ui-monospace,Menlo,monospace;color:var(--muted);min-width:18px}
.c .opt.recd{border-color:var(--ok)}.c .opt.recd .k{color:var(--ok)}.c .opt.sel{background:var(--okbg);border-color:var(--ok)}
.bubble{background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin-top:10px;font-size:14px;white-space:pre-wrap;word-break:break-word;max-height:260px;overflow:auto}
.acts{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px;align-items:center}
.acts input{flex:1;min-width:160px;background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:7px 10px;font:inherit;font-size:13px}
.b{border:1px solid var(--line);background:var(--card);color:var(--fg);border-radius:8px;padding:7px 12px;font:inherit;font-size:13px;font-weight:600;cursor:pointer}
.b:hover{border-color:var(--acc)}.b.pri{background:var(--ok);border-color:var(--ok);color:#fff}.b.dng{color:var(--no)}.b:disabled{opacity:.4;cursor:default}
.empty2{background:var(--card);border:1px dashed var(--line);border-radius:12px;padding:20px;text-align:center;color:var(--muted)}
.box{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:6px 14px;box-shadow:var(--shadow)}
.feed{font-size:12px}.feed div{display:flex;gap:6px;padding:5px 0;border-bottom:1px solid var(--line)}.feed div:last-child{border:0}
.feed .ok{color:var(--ok)}.feed .q{color:var(--warn)}.feed .w{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#toast2{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:var(--fg);color:var(--bg);padding:8px 16px;border-radius:999px;font-size:13px;opacity:0;transition:opacity .2s;pointer-events:none}
#toast2.show{opacity:1}
.hint{font-size:12px;color:var(--muted);margin-top:16px}
"""

T_JS = r"""
const $$=s=>[...document.querySelectorAll(s)];
function toast(t){const e=document.getElementById('toast2');e.textContent=t;e.classList.add('show');setTimeout(()=>e.classList.remove('show'),2000)}
let busy=false;
async function post(card,action,note){
  busy=true;
  const r=await fetch('/api/decision',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({path:card.dataset.path,sha:card.dataset.sha,action,note})});
  busy=false;
  if(!r.ok){toast(r.status===409?'This card changed. Reloading':'Error: '+await r.text());if(r.status===409)setTimeout(()=>location.reload(),900)}
  return r.ok}
async function send(card,action,note){
  if(!await post(card,action,note))return;
  card.classList.add('done');card.querySelectorAll('button,input').forEach(x=>x.disabled=true);
  toast({chose:'Decided '+note,accepted:'Accepted',rejected:'Rejected',refresh:'Asked for an update',dismissed:'Set aside'}[action]||'Done');
  setTimeout(()=>{card.remove();next()},700)
}
// Same format as fmt_choice() in serve.py; "MISSING:n" while question n has no pick.
function fmt(card){const multi=card.dataset.multi==='1';const per={};
  card.querySelectorAll('.opt.sel').forEach(b=>{(per[b.dataset.q]=per[b.dataset.q]||[]).push(b.dataset.l)});
  const qs=Object.keys(per).sort((a,b)=>a-b);
  if(!qs.length)return '';
  if(!multi)return per[qs[0]].sort().join('+');
  const need=JSON.parse(card.dataset.qs);const miss=need.find(q=>!per[q]);if(miss)return 'MISSING:'+miss;
  return qs.map(q=>q+':'+per[q].sort().join('+')).join(' ')}
function paint(card){const v=fmt(card);const b=card.querySelector('.sendsel');if(!b)return;
  b.disabled=!v||v.startsWith('MISSING');b.textContent=!v?'Pick an option':v.startsWith('MISSING')?'Answer question '+v.slice(8):'Send '+v}
function note(card){const i=card.querySelector('input.nt');return i?i.value.trim():''}
function withNote(card,v){const n=note(card);return v+(n?' | '+n:'')}
document.addEventListener('click',e=>{
  const o=e.target.closest('.opt');const card=e.target.closest('.c');if(!card)return;
  if(o){const q=o.dataset.q,comb=o.dataset.combine==='1';
    if(!o.classList.contains('sel')&&!comb&&q){card.querySelectorAll('.opt[data-q="'+q+'"]').forEach(b=>b.classList.remove('sel'))}
    o.classList.toggle('sel');paint(card);return}
  const a=e.target.closest('[data-act]');if(!a)return;const act=a.dataset.act;
  if(act==='sendsel'){const v=fmt(card);if(!v||v.startsWith('MISSING'))return;send(card,'chose',withNote(card,v));return}
  if(act==='rec'){send(card,'chose',withNote(card,card.dataset.rec));return}
  if(act==='go'){send(card,'chose',withNote(card,'go'));return}
  if(act==='asked'){const i=card.querySelector('input.nt');const q=i?i.value.trim():'';if(!q){if(i){i.placeholder='Type your question, then Ask again';i.focus()}return}ask(card,q);return}
  send(card,act,note(card))
});
async function ask(card,q){
  const sel=fmt(card);const pre=(sel&&!sel.startsWith('MISSING'))?'About '+sel+': ':'';
  if(!await post(card,'asked',pre+q))return;
  const i=card.querySelector('input.nt');if(i){i.value='';i.placeholder='Question sent ✓'}
  toast('Question sent, card stays open')}
function cards(){return $$('.c:not(.done)')}
function next(){const c=cards();const i=c.indexOf(document.activeElement);(c[i+1]||c[0])?.focus()}
document.addEventListener('keydown',e=>{
  if(e.target.matches('input,textarea'))return;
  const c=cards();const card=document.activeElement.closest?.('.c');
  if(e.key==='j'||e.key==='k'){const i=c.indexOf(card);const n=e.key==='j'?c[i+1]||c[0]:c[i-1]||c[c.length-1];n?.focus();e.preventDefault();return}
  if(!card)return;
  if(/^[1-9]$/.test(e.key)){const b=card.querySelectorAll('.opt')[+e.key-1];b?.click();return}
  const map={g:'[data-act=rec],[data-act=go]',a:'[data-act=accepted]',s:'[data-act=sendsel]',x:'[data-act=dismissed]',u:'[data-act=refresh]'};
  if(map[e.key]){card.querySelector(map[e.key])?.click();return}
  if(e.key==='r'){const i=card.querySelector('input.nt');if(i&&!i.value){i.placeholder='Why reject? Then press r again';i.focus();return}card.querySelector('[data-act=rejected]')?.click();return}
  if(e.key==='n'){card.querySelector('input.nt')?.focus();e.preventDefault();return}
  if(e.key==='o'){const l=card.querySelector('.t a');if(l)location.href=l.href}
});
// Background refresh. It must never move the reader: skip while they scroll or touch, swap only
// what changed, and pin the first visible card to the same screen position afterwards.
let lastTouch=0;['scroll','touchstart','touchmove','wheel'].forEach(t=>addEventListener(t,()=>{lastTouch=Date.now()},{passive:true}));
setInterval(()=>{const f=document.activeElement;if(busy||document.hidden||Date.now()-lastTouch<4000||$$('.opt.sel').length||(f&&f.matches('input')&&f.value))return;
  fetch(location.href).then(r=>r.text()).then(h=>{if(Date.now()-lastTouch<4000)return;
  const d=new DOMParser().parseFromString(h,'text/html');
  const keep=f&&f.closest?.('.c')?.dataset.path;
  const vis=[...document.querySelectorAll('.c[data-path]')].find(c=>c.getBoundingClientRect().bottom>0);
  const anchor=vis&&{path:vis.dataset.path,top:vis.getBoundingClientRect().top}, y=scrollY;
  let changed=false;
  ['#lane','#rail'].forEach(s=>{const n=d.querySelector(s),o=document.querySelector(s);if(n&&o&&n.innerHTML!==o.innerHTML){o.replaceWith(n);changed=true}});
  if(!changed)return;
  if(keep){document.querySelector(`.c[data-path="${CSS.escape(keep)}"]`)?.focus({preventScroll:true})}
  const a=anchor&&document.querySelector(`.c[data-path="${CSS.escape(anchor.path)}"]`);
  if(a)scrollBy(0,a.getBoundingClientRect().top-anchor.top);else scrollTo(0,y)})},15000);
window.addEventListener('load',()=>{if(location.hash!=='#nofocus')cards()[0]?.focus({preventScroll:true})});
"""


def _kind(d: dict) -> str:
    return "decision" if d["platform"] == "decisions" else "draft"


def _card(d: dict) -> str:
    raw = (ROOT / d["rel"]).read_bytes()
    text = raw.decode("utf-8", errors="replace")
    k = _kind(d)
    label = "DECISION" if k == "decision" else PLATFORMS.get(d["platform"], (d["platform"].title() or "Draft",))[0].upper()
    attrs = f"data-path='{esc(d['rel'])}' data-sha='{sha(raw)}'"
    head = (
        f"<div class='hd'><span class='kind'>{esc(label)}</span><span class='t'><a href='{href(d['rel'])}'>{esc(d['name'])}</a></span>"
        f"<span class='age'>{'revised · ' if d.get('revised') else ''}{ago(d['mtime'])}</span></div>"
    )
    if d.get("dest"):
        head += f"<div class='dest'>→ {dest_html(d['dest'], links=False)}</div>"
    body = ""
    nt = "<input class='nt' placeholder='Note, or a question then Ask (n)'>"
    if k == "decision":
        dec = parse_decision(text)
        qs = []
        for g in dec["groups"]:
            qs.append(g["q"] or "1")
            opts = "".join(
                f"<button class='opt{' recd' if i in g['rec_ids'] else ''}' data-q='{esc(g['q'] or '1')}' data-combine='{'1' if g['combinable'] else '0'}' data-l='{esc(l)}'>"
                f"<span class='k'>{esc(l)}{' ★' if i in g['rec_ids'] else ''}</span><span>{esc(t)}</span></button>"
                for i, l, t in g["ids"]
            )
            hint = "<span class='qhint'>choose any that apply</span>" if g["combinable"] else ""
            qt = f"<div class='qt'>{esc(g['q'] + '. ' if g['q'] else '')}{esc(g['title'])}{hint}</div>" if (g["title"] or hint) else ""
            body += f"<div class='q'>{qt}<div class='opts'>{opts}</div></div>"
        rec = fmt_choice(dec["recommended"], dec["multi"]) if dec["recommended"] else ""
        attrs += f" data-multi='{'1' if dec['multi'] else '0'}' data-qs='{esc(json.dumps(qs))}' data-rec='{esc(rec)}'"
        if dec["options"]:
            acts = (
                (f"<button class='b pri' data-act='rec'>★ Recommended ({esc(rec)})</button>" if rec else "")
                + "<button class='b sendsel' data-act='sendsel' disabled>Pick an option</button>"
            )
        else:
            acts = "<button class='b pri' data-act='go'>Go ahead</button>"
        acts += "<button class='b' data-act='dismissed'>Not now</button><button class='b' data-act='asked'>Ask</button>"
    else:
        info = parse(text)
        msg = info["platform"] if info["platform"] and not info["mirror"] else info["draft"] or text
        body = f"<div class='bubble'>{esc(msg)}</div>"
        acts = "<button class='b pri' data-act='accepted'>Accept</button><button class='b dng' data-act='rejected'>Reject</button><button class='b' data-act='refresh'>Ask update</button><button class='b' data-act='asked'>Ask</button>"
    return f"<article class='c {k}' tabindex='0' {attrs}>{head}{body}<div class='acts'>{nt}{acts}</div></article>"


def _feed() -> str:
    """The last clicks; ✓ once watch.sh has handed them to the agent (its cursor is past them)."""
    try:
        lines = DECISIONS.read_text().splitlines()
    except OSError:
        return ""
    try:
        cursor = int((REVIEW / ".watch_cursor").read_text().strip() or 0)
    except (OSError, ValueError):
        cursor = 0
    out = []
    for n in range(len(lines), max(0, len(lines) - 12), -1):
        try:
            e = json.loads(lines[n - 1])
        except ValueError:
            continue
        ok = n <= cursor
        what = e["action"] + (f" {e['note'].split(' | ')[0]}" if e["action"] == "chose" and e.get("note") else "")
        out.append(
            f"<div title='{esc(e.get('note', ''))}'><span class='{'ok' if ok else 'q'}'>{'✓' if ok else '…'}</span>"
            f"<span>{esc(e['ts'][11:16])}</span><b>{esc(what)}</b><span class='w'>{esc(Path(e['path']).stem)}</span></div>"
        )
    return "".join(out)


def today_page() -> bytes:
    items = drafts()
    pend = sorted((d for d in items if d["status"] == "pending"), key=lambda d: (_kind(d) != "decision", -d["mtime"]))
    lane = ""
    for k, label in (("decision", "Decisions"), ("draft", "Messages to send")):
        mine = [d for d in pend if _kind(d) == k]
        if mine:
            lane += f"<h2>{label} ({len(mine)})</h2>" + "".join(_card(d) for d in mine)
    if not pend:
        lane += "<div class='empty2'>Nothing needs you. Cards show up here when an agent writes them.</div>"
    lane += "<div class='hint'><kbd>j</kbd>/<kbd>k</kbd> move · <kbd>1</kbd>-<kbd>9</kbd> pick · <kbd>s</kbd> send picks · <kbd>g</kbd> recommended · <kbd>a</kbd> accept · <kbd>r</kbd> reject · <kbd>u</kbd> update · <kbd>x</kbd> not now · <kbd>n</kbd> note · <kbd>o</kbd> open</div>"
    body = (
        f"<div class='tw'><div class='top'><h1>Today</h1><span class='kpi{' hot' if pend else ''}'><b>{len(pend)}</b>need you</span></div>"
        f"<div id='lane' class='lane'>{lane}</div>"
        f"<div id='rail' class='lane'><h2>Your recent clicks</h2><div class='box feed'>{_feed()}</div>"
        "<div class='hint'>✓ picked up by the agent · … not yet</div></div></div>"
    )
    return (
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Today ({len(pend)})</title><style>{CSS}{T_CSS}</style></head>"
        f"<body>{deaf()}{sidebar('today', items)}{body}<div id='toast2'></div><script>{T_JS}</script></body></html>"
    ).encode()


class Handler(BaseHTTPRequestHandler):
    server_version = "hiroba"

    def allowed(self) -> bool:
        ip = self.client_address[0].removeprefix("::ffff:")
        if ip in own_addresses():
            return True
        mac = mac_of(ip)
        self.mac = mac
        if mac in ALLOWED_MACS or ip in ALLOWED_IPS:
            return True
        self.send(403, b"forbidden", "text/plain")
        return False

    def resolve(self, raw: str):
        rel = Path(urllib.parse.unquote(raw).lstrip("/"))
        target = (ROOT / rel).resolve()
        if not target.is_relative_to(ROOT) or any(p.startswith(".") for p in rel.parts) or not target.exists():
            return None, None
        return rel, target

    def do_GET(self):
        if not self.allowed():
            return
        url = urllib.parse.urlparse(self.path)
        if url.path in ("/today", "/today/") or (url.path == "/" and not url.query):
            return self.send(200, today_page())
        if url.path == "/api/wait":
            q = urllib.parse.parse_qs(url.query)
            try:
                after, timeout = int(q.get("after", ["0"])[0]), min(float(q.get("timeout", ["1500"])[0]), 3000)
            except ValueError:
                return self.send(400, b"bad request", "text/plain")
            d = wait_clicks(q.get("who", ["agent"])[0][:64], after, timeout)
            return self.send(200, json.dumps(d).encode(), "application/json")
        if url.path == "/api/listening":
            return self.send(200, json.dumps({k: listening(k) for k in list(LISTENERS)}).encode(), "application/json")
        if url.path == "/api/sha":
            rel, target = self.resolve(urllib.parse.parse_qs(url.query).get("path", [""])[0])
            s = sha(target.read_bytes()) if target is not None and target.is_file() else ""
            return self.send(200, json.dumps({"sha": s}).encode(), "application/json")
        if url.path == "/_static/marked.min.js":
            try:
                return self.send(200, MARKED.read_bytes(), "text/javascript; charset=utf-8")
            except OSError:
                return self.send(404, b"marked.min.js missing; reinstall", "text/plain")
        rel, target = self.resolve(url.path)
        if target is None:
            self.send(404, page("Not found", "<div class='empty'>Not found. It may have been sent and removed.</div>"))
        elif target.is_dir():
            self.send(200, self.listing(rel, urllib.parse.parse_qs(url.query).get("show", ["pending"])[0]))
        elif target.suffix.lower() == ".md":
            self.send(200, self.draft(target, rel))
        else:
            self.send(200, target.read_bytes(), "application/octet-stream")

    def do_POST(self):
        if not self.allowed():
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            rel, target = self.resolve(body["path"])
        except (ValueError, KeyError):
            return self.send(400, b"bad request", "text/plain")
        if target is None or target.is_dir() or target.suffix.lower() != ".md":
            return self.send(404, b"not found", "text/plain")
        data = target.read_bytes()
        # Refuse to act on a version the reviewer didn't see (e.g. Claude revised it meanwhile).
        if body.get("sha") != sha(data):
            return self.send(409, b"The draft changed since you opened it. Reload first.", "text/plain")
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/decision" and body.get("action") in SIGNAL:
            record(rel.as_posix(), body["action"], str(body.get("note", ""))[:2000], data)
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
            target.write_bytes(new_b)
            record(rel.as_posix(), "edited", "", new_b)
        else:
            return self.send(400, b"bad request", "text/plain")
        self.send(200, b"ok", "text/plain")

    def draft(self, target: Path, rel: Path) -> bytes:
        items = drafts()
        relp = rel.as_posix()
        data = target.read_bytes()
        text = data.decode("utf-8", errors="replace")
        info = parse(text)
        platform = rel.parts[0] if len(rel.parts) > 1 else ""
        st = load_state().get(relp, {})
        status = status_of(load_state(), relp, data)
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
        if status == "updating":
            reason = "<div class='upd'>Update requested, the agent is re-checking the data" + (f": {esc(st['note'])}" if st.get("note") else "") + "</div>"

        if info["structured"]:
            if info["mirror"] or not info["platform"]:
                plat_view = ""
            elif platform == "slack":
                plat_view = (
                    f"<div class='card'><h3>{esc(info['platform_title'])}<span class='sp'></span>"
                    "<button class='sm' onclick='copyText()'>Copy</button></h3>"
                    f"<div class='slackprev' data-src='{esc(info['platform'])}'></div>"
                    f"<pre id='plat-src' hidden>{esc(info['platform'])}</pre></div>"
                )
            else:
                plat_view = (
                    f"<div class='card'><h3>{esc(info['platform_title'])}<span class='sp'></span>"
                    "<button class='sm' onclick='copyText()'>Copy</button></h3>"
                    f"<pre id='plat-src'>{esc(info['platform'])}</pre></div>"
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
        else:
            view = f"<div class='card'>{md(text)}</div>"
            editor = f"<div class='card'><h3>Raw file</h3><textarea id='ed-raw' rows='24'>{esc(text)}</textarea></div>"

        if info["header"] and info["structured"]:
            extra = "\n".join(l for l in info["header"].splitlines() if not l.lower().startswith("destination:")).strip()
            if extra:
                view = f"<div class='card'><h3>Notes</h3>{md(extra)}</div>" + view

        snapshot(relp, data)
        hist = history(relp)
        vers = versions(relp)
        cur_sha = sha(data)
        acted = [h for h in hist if h.get("action") in CLICKS]
        last_act = acted[-1] if acted else None
        vnum = {v["sha"]: n for n, v in enumerate(vers, 1)}
        diff_html = hist_html = ""
        # Diff against the version the reviewer last acted on, else against the previous version.
        base_sha = None
        if last_act and last_act.get("sha") != cur_sha and version_text(last_act.get("sha", "")):
            base_sha = last_act["sha"]
            label = {"accepted": "Accept", "rejected": "Reject", "refresh": "Update request", "chose": "decision", "dismissed": "Not now"}[last_act["action"]]
            reason = (f"<div class='upd'>Revised after your {label}"
                      + (f" (\u201c{esc(last_act['note'])}\u201d)" if last_act.get("note") else "")
                      + " · <a href='#changes'>see what changed</a></div>") + reason
        elif len(vers) > 1:
            base_sha = vers[-2]["sha"]
        if base_sha and base_sha != cur_sha:
            d = list(difflib.unified_diff(version_text(base_sha).splitlines(), text.splitlines(), lineterm="", n=1))[2:]
            if d:
                rows = []
                for line in d:
                    cls = "add" if line.startswith("+") else "del" if line.startswith("-") else "hunk" if line.startswith("@@") else "ctx"
                    rows.append(f"<div class='{cls}'>{esc(line) or '&nbsp;'}</div>")
                diff_html = (f"<div class='card' id='changes'><h3>What changed (v{vnum.get(base_sha, '?')} → v{vnum.get(cur_sha, len(vers))})</h3>"
                             f"<div class='diff'>{''.join(rows)}</div></div>")
        if vers or hist:
            ev = [(v["ts"], f"<b>v{n}</b> {'created' if n == 1 else 'revised'}") for n, v in enumerate(vers, 1)]
            ev += [(h["ts"], f"you: <b>{esc(h['action'])}</b> on v{vnum.get(h.get('sha'), '?')}" + (f" · {esc(h['note'])}" if h.get("note") else ""))
                   for h in hist if h.get("action") != "edited"]
            ev += [(h["ts"], f"you edited the text (v{vnum.get(h.get('sha'), '?')})") for h in hist if h.get("action") == "edited"]
            ev.sort(key=lambda e: e[0], reverse=True)
            lines = "".join(f"<div>{esc(ts.replace('T', ' '))} · {txt}</div>" for ts, txt in ev[:30])
            hist_html = f"<div class='card hist'><h3>History · v{vnum.get(cur_sha, len(vers))} of {len(vers)}</h3>{lines}</div>"
        hist_html = diff_html + hist_html

        crumbs = f"<div class='crumbs'><a href='/?show=pending'>Inbox</a> / <a href='{href(platform)}'>{esc(platform)}</a></div>" if platform else ""
        dec = parse_decision(text) if platform == "decisions" else None
        decide_card = ""
        if dec is not None and status == "dismissed":
            parked = st.get("note", "")
            decision_bar = (
                "<div class='bar' id='vbar'><div class='in'>"
                "<span class='parked'>⏸ Set aside (Not now)" + (f": {esc(parked[:140])}" if parked else "") + "</span><span class='sp'></span>"
                "<button onclick='edit(true)'>Edit</button><button class='ok' onclick='reopen()'>Reopen</button>"
                + (f"<button onclick=\"go('{href(nxt)}')\">Next →</button>" if nxt else "")
                + "<div id='reasonbox'><textarea id='note' rows='2'></textarea></div></div></div>"
            )
        elif dec is not None:
            st_note = st.get("note", "") if status in ("decided", "dismissed") else ""
            if st_note:
                reason = f"<div class='upd'>{'Decided' if status == 'decided' else 'Set aside'}: {esc(st_note)}</div>" + reason
            rec = dec["recommended"]

            def btn(i, l, title, q, comb):
                return (f"<button class='opt{' rec' if i in rec else ''}' data-l='{i}' data-q='{esc(q)}' data-combine='{'1' if comb else '0'}' onclick=\"toggleOpt('{i}')\" title='{esc(title)}'>"
                        f"<b>({l})</b>{esc(title[:60])}{'<span class=rectag>recommended</span>' if i in rec else ''}</button>")

            if dec["multi"]:
                optbtns = "".join(
                    f"<div class='qgrp'><div class='qt'>{esc(g['q'])}. {esc(g['title'])}{' <span class=qhint>choose any</span>' if g['combinable'] else ''}</div><div class='opts'>"
                    + "".join(btn(i, l, t, g["q"], g["combinable"]) for i, l, t in g["ids"]) + "</div></div>"
                    for g in dec["groups"]
                )
            else:
                optbtns = "<div class='opts'>" + "".join(btn(i, l, t, "1", g["combinable"]) for g in dec["groups"] for i, l, t in g["ids"]) + "</div>"
            if dec["options"]:
                hint = "Answer each question, then Go." if dec["multi"] else "Combine any that apply, then Go." if dec["groups"][0]["combinable"] else "Pick one, then Go."
                main = (f"<button class='ok' onclick=\"choose({esc(json.dumps(rec))})\">✓<span class='lbl'> Recommended</span> {esc(fmt_choice(rec, dec['multi']))}</button>" if rec else "")
                main += "<button class='pri' id='gosel' onclick='choose()'>Pick an option</button>"
                decide_card = f"<div class='card' id='decide'><h3>Your decision</h3>{optbtns}<p class='meta' style='margin:8px 0'>{hint}</p><textarea id='dnote' rows='2' placeholder='Changes or conditions (optional). Sent with your choice, e.g. \"but skip X\" or \"after 18:00\"'></textarea></div>"
                decision_bar = (
                    "<div class='bar' id='vbar'><div class='in'>" + main
                    + "<button onclick=\"decide('dismissed')\">Not now</button><button onclick='edit(true)'>Edit</button>"
                    "<button onclick=\"decide('refresh')\" title='Update'>↻<span class='lbl'> Update</span></button>"
                    "<button onclick=\"decide('asked')\" title='Ask a question or add an instruction (does not decide)'>Ask</button><span class='sp'></span>"
                    + (f"<button onclick=\"go('{href(nxt)}')\">Next →</button>" if nxt else "")
                    + "<div id='reasonbox'><textarea id='note' rows='2'></textarea></div></div></div>"
                )
            else:
                decide_card = "<div class='card' id='decide'><h3>Your decision</h3><textarea id='dnote' rows='2' placeholder='Changes or conditions (optional). Sent with your choice, e.g. \"but skip X\" or \"after 18:00\"'></textarea></div>"
                decision_bar = (
                    "<div class='bar' id='vbar'><div class='in'>"
                    "<button class='ok' onclick='choose([])'>✓ Go ahead</button>"
                    "<button onclick=\"decide('dismissed')\">Not now</button><button onclick='edit(true)'>Edit</button>"
                    "<button onclick=\"decide('refresh')\" title='Update'>↻<span class='lbl'> Update</span></button>"
                    "<button onclick=\"decide('asked')\" title='Ask a question or add an instruction (does not decide)'>Ask</button><span class='sp'></span>"
                    + (f"<button onclick=\"go('{href(nxt)}')\">Next →</button>" if nxt else "")
                    + "<div id='reasonbox'><textarea id='note' rows='2'></textarea></div></div></div>"
                )
        body = (
            f"{crumbs}<h1>{esc(target.stem)}</h1>"
            f"<div class='meta'>{chip(platform)}<span class='status {status}'>{status}</span>{dest}<span>edited {ago(target.stat().st_mtime)}</span></div>"
            "<div id='changed' class='banner'>This draft changed since you opened it. <a href='javascript:go()'>Reload</a></div>"
            f"{reason}<div id='view'>{view}{decide_card if dec is not None else ''}{hist_html}</div><div id='edit'>{editor}</div>"
        )
        body += decision_bar if dec is not None else (
            "<div class='bar' id='vbar'><div class='in'>"
            "<button class='ok' onclick=\"decide('accepted')\">Accept</button>"
            "<button class='no' onclick=\"decide('rejected')\">Reject</button>"
            "<button onclick='edit(true)'>Edit</button>"
            "<button onclick=\"decide('refresh')\" title='Ask the agent to re-check the data and rewrite this draft'>↻<span class='lbl'> Update</span></button>"
            "<button onclick=\"decide('asked')\" title='Ask a question or add an instruction (does not decide)'>Ask</button>"
            "<span class='sp'></span>"
            + (f"<button onclick=\"go('{href(prv)}')\">← Prev</button>" if prv else "")
            + (f"<button onclick=\"go('{href(nxt)}')\">Next pending →</button>" if nxt else "")
            + "<div id='reasonbox'><textarea id='note' rows='2' placeholder='Why? (optional) Then press Reject again'></textarea></div>"
            "</div></div>"
        )
        attrs = (
            f"data-path='{esc(relp)}' data-sha='{sha(data)}' data-kind='{esc(platform)}' "
            f"data-next='{esc(href(nxt) if nxt else '')}' data-prev='{esc(href(prv) if prv else '')}' "
            f"data-mentions='{esc(json.dumps(mentions))}' "
            f"data-rec='{esc(json.dumps(dec['recommended'] if dec else []))}' data-hasopts='{'1' if dec and dec['options'] else '0'}' "
            f"data-multi='{'1' if dec and dec['multi'] else '0'}' data-qs='{esc(json.dumps([g['q'] for g in dec['groups']] if dec and dec['multi'] else []))}'"
        )
        edit_bar = (
            "<style>body.editing #vbar{display:none}body:not(.editing) .eb{display:none}</style>"
            "<div class='bar eb'><div class='in'><button class='pri' onclick='save()'>Save</button>"
            "<button onclick='edit(false)'>Cancel</button><span class='meta' style='margin:0'>⌘↵ to save. Saving resets it to pending.</span></div></div>"
        )
        return page(target.stem, body + edit_bar, relp, attrs, items)

    def listing(self, rel: Path, show: str) -> bytes:
        items = drafts()
        plat = rel.parts[0] if rel.parts else ""
        mine = [d for d in items if not plat or d["platform"] == plat]
        order = ("pending", "updating", "decided", "accepted", "dismissed", "rejected")
        counts = {s: sum(1 for d in mine if d["status"] == s) for s in order}
        shown = mine if show == "all" else [d for d in mine if d["status"] == show]
        base = href(plat) if plat else "/"
        tabs = "".join(
            f"<a class='{'on' if show == s else ''}' href='{base}?show={s}'>{s.title()} {counts.get(s, len(mine))}</a>"
            for s in [x for x in order if x == "pending" or counts[x] or show == x] + ["all"]
        )
        title = PLATFORMS.get(plat, (plat.title(),))[0] if plat else "Inbox"
        rows = "".join(row(d) for d in shown) or "<div class='empty'>Nothing here. All caught up.</div>"
        body = f"<h1>{esc(title)}</h1><div class='tabs'>{tabs}</div><div class='inbox'>{rows}</div>"
        return page(title, body, plat, "", items)

    def send(self, code: int, data: bytes, ctype: str = "text/html; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.client_address[0]} mac={getattr(self, 'mac', '-') or '?'} {fmt % args}\n")


if __name__ == "__main__":
    _load_versions()
    print(f"Serving {ROOT} on http://{HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
