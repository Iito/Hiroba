"""Archiving a card: it leaves the queue for .review/archive/, its text and click history kept, and can be put back.
The log lines go to decisions.jsonl with actions that are not in SIGNAL, so no waiting agent is woken by them."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from hub.config import DECISIONS, LOCK, REVIEW, ROOT, SIGNAL
from hub.drafts import finding_states
from hub.messages import polls
from hub.store import OWNERS, OWNERS_LOCK, jsonl_lines, load_owners, load_state, sha, snapshot

ARCHIVE = REVIEW / "archive"
ARCHIVED, UNARCHIVED = "archived", "unarchived"


class LinkedFolder(Exception):
    """A folder on the way into the archive is a symbolic link: a move through it could leave the drafts folder."""


def archive_dir(parts, make: bool) -> Path:
    """.review/archive/<parts...>, refusing a symbolic link at every level (made one level at a time when `make`)."""
    here = ROOT
    for part in (*ARCHIVE.relative_to(ROOT).parts, *parts):
        here = here / part
        if here.is_symlink():
            raise LinkedFolder(f"{here.relative_to(ROOT).as_posix()} is a symbolic link: nothing moved")
        if make:
            here.mkdir(exist_ok=True)
    return here


def unpicked_click(rel: str) -> bool:
    """Whether the newest click on card `rel` has not been read by the session it is for (by any session, when it
    names none). "Read" is the poll cursor having passed its line."""
    try:
        lines = jsonl_lines(DECISIONS)
    except OSError:
        return False
    for n in range(len(lines), 0, -1):
        try:
            e = json.loads(lines[n - 1])
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get("path") != rel or e.get("action") not in SIGNAL:
            continue
        owned = load_owners().get(rel) or {}
        if n <= (owned.get("passed") or {}).get(e.get("owner_id"), 0):
            return False  # its session ended and the card was claimed since: the claim's reply listed it
        seen = polls()
        readers = [seen.get(e["owner_id"], {})] if e.get("owner_id") else list(seen.values())
        return all(r.get("click", 0) < n for r in readers)
    return False


def open_findings(rel: str, data: bytes) -> list:
    """The ids of the findings of a findings/ card that are not closed."""
    return [f["id"] for f in finding_states(rel, data.decode("utf-8", errors="replace"), load_state()) if not f["closed"]]


def _log(entry: dict) -> None:
    with DECISIONS.open("a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def archive_card(rel: str, data: bytes, reason: str, by: str) -> str:
    """Move card `rel` to the archive and return its name there, relative to the archive. The caller holds LOCK and
    has checked that `data` is what the file holds."""
    snapshot_target = archive_dir(Path(rel).parent.parts, make=True) / Path(rel).name
    now = datetime.now()
    dest, n = snapshot_target, 0
    while dest.exists() or dest.is_symlink():  # an earlier card of this name is kept
        n += 1
        dest = snapshot_target.with_name(f"{snapshot_target.stem} {now:%Y-%m-%d %H%M%S}{f' {n}' if n > 1 else ''}.md")
    owner = load_owners().get(rel)  # kept in the log line: set_owner drops the entry of a card that is gone
    os.replace(ROOT / rel, dest)
    name = dest.relative_to(ARCHIVE).as_posix()
    _log({"ts": now.isoformat(timespec="seconds"), "path": rel, "action": ARCHIVED, "note": reason, "sha": sha(data),
          "by": by, "to": name, **({"owned": owner} if owner else {})})
    return name


def last_archived(rel: str) -> dict | None:
    """The log line of card `rel`'s newest archive, or None."""
    try:
        lines = jsonl_lines(DECISIONS)
    except OSError:
        return None
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("path") == rel and e.get("action") == ARCHIVED:
            return e
    return None


def unarchive_card(rel: str) -> str:
    """Put the newest archived version of card `rel` back. "" when done, else why not."""
    with LOCK:
        e = last_archived(rel)
        to = Path(str(e.get("to") or "")) if e else Path()
        if not to.name or to.is_absolute() or ".." in to.parts:
            return "nothing archived under that path"
        try:
            src = archive_dir(to.parent.parts, make=False) / to.name
        except LinkedFolder as why:
            return str(why)
        if src.is_symlink() or not src.is_file():
            return "nothing archived under that path"
        target = ROOT / rel
        if target.exists():
            return "a card of that name exists again"
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, target)
        if isinstance(e.get("owned"), dict):
            with OWNERS_LOCK:
                d = load_owners()
                d[rel] = e["owned"]
                tmp = OWNERS.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False))
                os.replace(tmp, OWNERS)
        _log({"ts": datetime.now().isoformat(timespec="seconds"), "path": rel, "action": UNARCHIVED, "note": "",
              "sha": sha(target.read_bytes()), "by": "you"})
    return ""
