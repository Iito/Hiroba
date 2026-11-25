#!/usr/bin/env python3
"""Seed the reference store from Claude Code's memory files on this machine.

Reads ~/.claude/projects/<folder>/memory/*.md and records each "project" and "reference" memory as a
fact about its project, through the inbox's agent API (same url and key as board.py):

    python3 ref_import.py --dry-run          # what would be sent, nothing written
    python3 ref_import.py                    # send it

What is never sent: "user" memories (about the person, not the work), "feedback" memories (the
user's own corrections: those are rules, and rules only come from the user, so propose them with
`board.py ref propose` instead), and any folder outside the include pattern, which by default keeps
only folders under ~/Projects. Every paired machine can read the store, so personal folders stay out.

Re-running is safe: an unchanged memory is skipped, a changed one updates its fact.
"""
from __future__ import annotations

import argparse
import fnmatch
import re
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import board  # noqa: E402

FRONT = re.compile(r"\A---\n(.*?)\n---\n?(.*)\Z", re.S)


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:63].rstrip("-")


def parse(path: Path) -> dict | None:
    m = FRONT.match(path.read_text(errors="replace"))
    if not m:
        return None
    meta = {}
    for line in m.group(1).splitlines():
        k, sep, v = line.strip().partition(":")
        if sep and v.strip():
            meta.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return {"name": meta.get("name") or path.stem, "description": meta.get("description", ""),
            "type": meta.get("type", ""), "body": m.group(2).strip()}


def fact_id(proj: str, name: str) -> str:
    """Prefixed with the project's last word unless the name already is: pi + pi-printer -> pi-printer."""
    last, n = proj.rsplit("-", 1)[-1], slug(name)
    return n if n == last or n.startswith(last + "-") else slug(f"{last}-{n}")


def project_of(folder: str, home: str) -> str:
    """"-Users-me-Projects-chatapp" -> "chatapp"; "-Users-me-Projects-Mobile-keyboard-app" -> "mobile-keyboard-app"."""
    rest = folder.removeprefix(home.replace("/", "-"))
    rest = re.sub(r"^-?(Projects|Documents)-", "", rest)
    return slug(rest) or "home"


def plan(root: Path, include: list, home: str) -> list:
    out = []
    for mem in sorted(root.glob("*/memory")):
        folder = mem.parent.name
        if not any(fnmatch.fnmatch(folder, pat) for pat in include):
            continue
        proj = project_of(folder, home)
        for f in sorted(mem.glob("*.md")):
            if f.name == "MEMORY.md":
                continue
            m = parse(f)
            if not m or m["type"] not in ("project", "reference"):
                continue
            title = (m["description"] or m["name"])[:200]
            out.append({"project": proj, "folder": folder, "ref": f"fact/{fact_id(proj, m['name'])}",
                        "title": title, "body": m["body"][:8000],
                        "fields": {"memory_type": m["type"], "project": proj, "file": f.name}})
    return out


def main() -> None:
    home = str(Path.home())
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default=str(Path.home() / ".claude" / "projects"))
    ap.add_argument("--include", action="append", help=f"folder glob (default: {home.replace('/', '-')}-Projects-*)")
    ap.add_argument("--as", dest="name", default=f"claude-memory-{socket.gethostname().split('.')[0]}")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    items = plan(Path(a.root), a.include or [home.replace("/", "-") + "-Projects-*"], home)
    projects = sorted({i["project"] for i in items})
    print(f"{len(items)} memories from {len(projects)} projects: {', '.join(projects)}")
    if a.dry_run:
        for i in items:
            print(f"  {i['ref']}  {i['title'][:90]}")
        return
    sent = same = refused = 0
    for p in projects:
        code, _ = board.http("GET", f"/api/ref/project/{p}")
        if code == 404:
            code, d = board.http("POST", f"/api/ref/project/{p}", {"as": a.name, "title": p,
                                 "body": f"Imported from Claude memory on {socket.gethostname().split('.')[0]}."})
            if code != 200:
                board._fail(code, d)
    for i in items:
        code, cur = board.http("GET", "/api/ref/" + i["ref"])
        if code == 200 and (cur["title"], cur["body"], cur["fields"]) == (i["title"], i["body"], i["fields"]):
            same += 1
            continue
        body = {"as": a.name, "title": i["title"], "body": i["body"], "fields": i["fields"],
                "version": cur["version"] if code == 200 else None}
        code, d = board.http("POST", "/api/ref/" + i["ref"], body)
        if code == 422:
            refused += 1
            print(f"  skipped {i['ref']}: {d}")
            continue
        if code != 200:
            board._fail(code, d)
        board.http("POST", "/api/ref/link", {"as": a.name, "from": i["ref"], "rel": "about", "to": f"project/{i['project']}"})
        sent += 1
    print(f"recorded {sent}, unchanged {same}, refused {refused}")


if __name__ == "__main__":
    main()
