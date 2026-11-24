#!/usr/bin/env python3
"""Session board CLI: what each agent session works on, and leases on cards/tasks.

  board.py status --as NAME --task "..." [--card PATH] [--point "..."]... [--blocker "..."] [--clear-blocker]
  board.py claim CARD --as NAME [--ttl 2h] [--note "..."]   # exit 1 if someone else holds it
  board.py release CARD --as NAME
  board.py list

Files live under <root>/.sessions (status) and <root>/.claims (leases); the inbox's /board page
reads them together with the heartbeats hooks/session-heartbeat.sh writes. <root> comes from
HIROBA_ROOT or ~/.config/hiroba/config.json, as serve.py reads it.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

def _root() -> Path:
    try:
        cfg = json.loads(Path(os.environ.get("HIROBA_CONFIG", "~/.config/hiroba/config.json")).expanduser().read_text())
    except (OSError, ValueError):
        cfg = {}
    return Path(os.environ.get("HIROBA_ROOT") or cfg.get("root") or "~/Documents/drafts").expanduser()


ROOT = _root()
SESS = ROOT / ".sessions"
CLAIMS = ROOT / ".claims"


def card_id(card: str) -> str:
    p = Path(card).expanduser()
    try:
        rel = str(p.resolve().relative_to(ROOT.resolve()))
    except ValueError:
        rel = card.strip()
    return rel


def claim_file(rel: str) -> Path:
    return CLAIMS / (hashlib.sha1(rel.encode()).hexdigest()[:16] + ".json")


def ttl_seconds(s: str) -> int:
    m = re.fullmatch(r"(\d+)([mh]?)", s)
    if not m:
        sys.exit(f"bad --ttl {s!r}, use e.g. 30m or 2h")
    return int(m[1]) * (3600 if m[2] in ("h", "") else 60)


def read(p: Path) -> dict:
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def write(p: Path, d: dict) -> None:
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1))
    tmp.replace(p)


def cmd_status(a) -> None:
    (SESS / "by-name").mkdir(parents=True, exist_ok=True)
    f = SESS / "by-name" / (re.sub(r"[^\w.-]", "_", a.name) + ".json")
    d = read(f)
    now = int(time.time())
    if a.task and a.task != d.get("task"):
        d["task"], d["task_since"], d["points"] = a.task, now, []
    if a.card is not None:
        d["card"] = card_id(a.card) if a.card else ""
    pts = d.setdefault("points", [])
    for p in a.point or []:
        pts.append({"ts": now, "text": p[:300]})
    d["points"] = pts[-5:]
    if a.blocker:
        d["blocker"] = a.blocker[:300]
    if a.clear_blocker:
        d.pop("blocker", None)
    d.update(name=a.name, ts=now)
    write(f, d)
    print(f"status saved for {a.name}")


def cmd_claim(a) -> None:
    CLAIMS.mkdir(parents=True, exist_ok=True)
    rel = card_id(a.card)
    f = claim_file(rel)
    now = int(time.time())
    new = {"card": rel, "owner": a.name, "since": now, "expires": now + ttl_seconds(a.ttl), "note": a.note or ""}
    try:
        fd = os.open(f, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w") as h:
            json.dump(new, h, ensure_ascii=False)
        print(f"claimed {rel} until {time.strftime('%H:%M', time.localtime(new['expires']))}")
        return
    except FileExistsError:
        pass
    cur = read(f)
    if cur.get("owner") == a.name or cur.get("expires", 0) < now:
        if cur.get("owner") == a.name:
            new["since"] = cur.get("since", now)
        write(f, new)
        print(f"claimed {rel} until {time.strftime('%H:%M', time.localtime(new['expires']))}")
        return
    print(f"held by {cur.get('owner')} until {time.strftime('%H:%M', time.localtime(cur.get('expires', 0)))}"
          + (f" ({cur['note']})" if cur.get("note") else "") + ". Team up with them instead.")
    sys.exit(1)


def cmd_release(a) -> None:
    rel = card_id(a.card)
    f = claim_file(rel)
    cur = read(f)
    if not cur:
        print("not claimed")
    elif cur.get("owner") != a.name:
        sys.exit(f"held by {cur.get('owner')}, not {a.name}")
    else:
        f.unlink()
        print(f"released {rel}")


def cmd_list(a) -> None:
    now = time.time()
    beats = {}
    for f in SESS.glob("*.json"):
        d = read(f)
        if d.get("name") and d.get("state") != "ended" and now - d.get("ts", 0) < 86400:
            if d["ts"] > beats.get(d["name"], {}).get("ts", 0):
                beats[d["name"]] = d
    stats = {read(f).get("name"): read(f) for f in (SESS / "by-name").glob("*.json")}
    for n in sorted(set(beats) | set(stats)):
        b, s = beats.get(n, {}), stats.get(n, {})
        age = int((now - b["ts"]) / 60) if b else None
        print(f"{n}: {b.get('state', '?')}" + (f" {age}m" if age is not None else "") + f" | {s.get('task', '-')}"
              + (f" | card {s['card']}" if s.get("card") else "") + (f" | BLOCKED: {s['blocker']}" if s.get("blocker") else ""))
    for f in CLAIMS.glob("*.json"):
        c = read(f)
        if c.get("expires", 0) > now:
            print(f"claim: {c['card']} -> {c['owner']} until {time.strftime('%H:%M', time.localtime(c['expires']))}")


def main() -> None:
    ap = argparse.ArgumentParser(prog="board.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status")
    s.add_argument("--as", dest="name", required=True)
    s.add_argument("--task")
    s.add_argument("--card")
    s.add_argument("--point", action="append")
    s.add_argument("--blocker")
    s.add_argument("--clear-blocker", action="store_true")
    c = sub.add_parser("claim")
    c.add_argument("card")
    c.add_argument("--as", dest="name", required=True)
    c.add_argument("--ttl", default="2h")
    c.add_argument("--note")
    r = sub.add_parser("release")
    r.add_argument("card")
    r.add_argument("--as", dest="name", required=True)
    sub.add_parser("list")
    a = ap.parse_args()
    {"status": cmd_status, "claim": cmd_claim, "release": cmd_release, "list": cmd_list}[a.cmd](a)


if __name__ == "__main__":
    main()
