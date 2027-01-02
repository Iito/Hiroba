"""Cards and clicks: where a card's text, owner, versions and decisions are kept, and the click log.
Layer: config -> net -> store -> messages. Reads REF_ASYNC as config.REF_ASYNC.
Names defined further up the stack (board_data, forget_days, ref_on, ref_on_click, _load_props, _save_props)
are imported at the bottom of this file."""
from __future__ import annotations  # "int | None" hints on Python 3.9

import hashlib
import json
import os
import re
import threading
import time
import unicodedata
from datetime import datetime
from pathlib import Path

import ids
import sessionlog
from hub import config
from hub.config import APPROVALS, CLICK, CLICKS, DECISIONS, LISTENERS, LOCK, REVIEW, ROOT, SIGNAL, STATE, STOPPING, WAKE


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sanitize_seg(s: str) -> str:
    # Collapse one path segment to something safe: no separators or colons (the title convention),
    # and no leading/trailing dot so it can't become a dotfile, "." or ".." traversal. NFC, so the
    # same Japanese title typed on a Mac (decomposed) and elsewhere is one file.
    return re.sub(r"[/:\\]", "-", unicodedata.normalize("NFC", s)).strip().strip(".").strip()


# A clean segment after sanitizing: starts alphanumeric, no "..". Anything else is rejected (400)
# rather than mangled into a junk folder like "-..-etc". Platform names stay ASCII.
SAFE_SEG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+#&()-]*$")
# A card title may also start with a kind tag SKILL.md names cards by, and may hold commas and
# apostrophes: every place a title is used escapes it (URL quote, HTML esc, dataset, CSS.escape,
# JSON), and none puts it in a shell or an inline JS string. Letters, digits and marks of any script
# are allowed (a title is often Japanese); control, format (zero-width, bidi), separator and symbol
# characters are not.
TITLE_TAGS = ("go", "done", "decision", "reply", "comment", "approval", "requests")
TITLE_PUNCT = frozenset(" ._+#&(),'-")
# Punctuation Japanese titles are written with: brackets, the middle dot, comma and full stop, the
# wave dash, fullwidth ! ? : and the ideographic space. A fixed list, not "any punctuation": the
# rest of Unicode's punctuation and symbols stays refused.
TITLE_PUNCT_JA = frozenset("「」『』【】（）［］〈〉《》・、。〜～！？：…‥\u3000")
TITLE_OPENERS = frozenset("「『【（［〈《")  # a title may open with one of these: 「お知らせ」の件
TITLE_ALLOWED = ("letters, digits and marks of any script, space and . _ + # & ( ) , ' -, Japanese punctuation "
                 "(「」『』【】（）［］〈〉《》・、。〜～！？：…‥ and the ideographic space); an optional leading "
                 "[go], [done], [decision], [reply], [comment], [approval] or [requests]")
_TAG_RE = re.compile(r"^\[(?:" + "|".join(TITLE_TAGS) + r")\] ?", re.I)


def _title_char_ok(c: str) -> bool:
    return c in TITLE_PUNCT or c in TITLE_PUNCT_JA or unicodedata.category(c)[0] in "LNM"


def _char_name(c: str) -> str:
    if unicodedata.category(c)[0] in "CZ":
        n = unicodedata.name(c, "")
        return "U+%04X" % ord(c) + (" " + n if n else "")
    return repr(c)


class _TitleSeg:
    """TITLE_SEG.match(title): a clean card title (NFC, allowed characters, starts with a letter or digit
    after an optional tag), the same test title_problem() explains."""

    @staticmethod
    def match(title: str):
        rest = _TAG_RE.sub("", title, count=1)
        if not title or unicodedata.normalize("NFC", title) != title or not all(_title_char_ok(c) for c in rest):
            return None
        return title if rest[:1] and (unicodedata.category(rest[0])[0] in "LN" or rest[0] in TITLE_OPENERS) else None


TITLE_SEG = _TitleSeg()


def title_problem(title: str) -> str:
    """Why a card title is refused, naming the characters, or a general reason."""
    rest = _TAG_RE.sub("", title, count=1)
    bad = []
    for c in rest:
        if not _title_char_ok(c) and c not in bad:
            bad.append(c)
    if not title:
        return "title is empty"
    if bad:
        return f"title has characters that are not allowed: {' '.join(_char_name(c) for c in bad)}. Allowed: {TITLE_ALLOWED}"
    if title.startswith(".") or ".." in title:
        return "title must not start with a dot or contain '..'"
    return "title must start with a letter, a digit or an opening Japanese bracket (after an optional tag)"


def visible(p: Path) -> bool:
    return not any(part.startswith(".") for part in p.relative_to(ROOT).parts)


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


# States a click closes a card with. Not "updating" (an Update request) or "waiting" (an Ask, a Not now with a
# reason): those wait for the agent's rewrite, which must bring the card back.
CLOSING = ("accepted", "rejected", "dismissed", "decided", "read")
_SHA_HEX = re.compile(r"[0-9a-f]{64}")


_HOLDS: dict = {}  # (state sha, status, card, its folder's type, file sha) -> holds(): a listing asks for every card each time
_HOLDS_MAX = 512


def holds(s: dict | None, data: bytes, rel: str = "") -> bool:
    """Whether a card's state `s` still counts for its text `data`: the text it was clicked on, or, for a closing
    click, that text plus records only (drafts.record_only). The clicked text is the hub's own snapshot, read and
    decoded as the card is; `rel` (the card) says whether an Accept in its folder sends the text, and without it the
    card is taken to send. Never raises: a snapshot missing or unreadable, or any other error, means not held, so
    the card is pending (fail closed)."""
    if not s:
        return False
    try:
        h, now = str(s.get("sha") or ""), sha(data)
        if h == now:
            return True
        if s.get("status") not in CLOSING or not _SHA_HEX.fullmatch(h):
            return False
        top = rel.split("/", 1)[0] if "/" in rel else ""
        ctype = card_type(top) if top else ""
        key = (h, s.get("status"), rel, ctype, now)
        got = _HOLDS.get(key)
        if got is None:
            sends = not (top == "decisions" or ctype in ("reports", "findings"))
            old = (VERSIONS / f"{h}.md").read_bytes().decode("utf-8", errors="replace")
            got = record_only(old, data.decode("utf-8", errors="replace"), str(s.get("status")), sends)
            while len(_HOLDS) >= _HOLDS_MAX:  # evict the oldest entry; never read back what was just stored
                _HOLDS.pop(next(iter(_HOLDS)), None)
            _HOLDS[key] = got
        return got
    except Exception:  # noqa: BLE001 - one odd card must not take a listing or a click down
        return False


def status_of(state: dict, rel: str, data: bytes) -> str:
    # A decision only counts for the text it was made on; any other edit makes it pending again (holds).
    s = state.get(rel)
    if not holds(s, data, rel):
        return "pending"
    return s["status"]


# ---------- card owners: the session a card belongs to ----------
# Kept beside the cards, never in them: writing the owner into a card would change its sha, and
# a click is only valid for the exact text the reviewer saw.

OWNERS = REVIEW / "owners.json"  # {rel: {"owner": name, "owner_id": hub id or "", "sid": session id or "", "ts": iso}}
OWNERS_LOCK = threading.Lock()


def load_owners() -> dict:
    try:
        d = json.loads(OWNERS.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def set_owner(rel: str, name: str, sid: str = "", owner_id: str = "", space: str = "") -> None:
    """Record `name` (and its hub id) as the session that posted the card, and drop entries whose card is gone. On a
    hub with spaces `space` is the poster's (its key's home): the card's space for good (refs.card_space)."""
    with OWNERS_LOCK:
        REVIEW.mkdir(exist_ok=True)
        d = {k: v for k, v in load_owners().items() if (ROOT / k).is_file()}
        d[rel] = {"owner": name, "owner_id": owner_id, "sid": sid, "ts": datetime.now().isoformat(timespec="seconds"),
                  **({"space": space} if space else {})}
        tmp = OWNERS.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False))
        os.replace(tmp, OWNERS)
    if owner_id:   # history: the card was posted by this session (the survivor, if it was folded)
        rec = ids.get(ROOT, owner_id)
        if rec is not None:
            sessionlog.append(ROOT, rec["id"], "post", card=rel)
            sessionlog.bump(ROOT, rec["id"], "posted")


def _save_owners(d: dict) -> None:
    tmp = OWNERS.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False))
    os.replace(tmp, OWNERS)


def _orphaned(rel: str, o) -> bool:
    """Whether the session that posted the card `rel` has ended or been forgotten. A card never posted, or posted
    before ids, is not: nothing says its session is gone."""
    if not isinstance(o, dict) or not o.get("owner_id") or not (ROOT / rel).is_file():
        return False
    old = ids.get(ROOT, str(o["owner_id"]))
    return old is None or not ids.is_live(ROOT, old, forget_days=forget_days())


def _owner_name(o: dict) -> str:
    old = ids.get(ROOT, str(o["owner_id"]))
    return (old.get("name") or old["id"]) if old else str(o.get("owner") or o["owner_id"])


def ask_take_over(rel: str, rec: dict) -> tuple | None:
    """Session `rec` claimed the card `rel`: when its poster is gone, note that `rec` asks for it. Only the reviewer
    hands it over. ("asked" or "refused", the poster's id and name), or None when there is nothing to ask."""
    with OWNERS_LOCK:
        d = load_owners()
        o = d.get(rel)
        if not _orphaned(rel, o) or str(o["owner_id"]) in ids.ids_of(ROOT, rec):
            return None
        old = (str(o["owner_id"]), _owner_name(o))
        if rec["id"] in (o.get("refused") or []):
            return "refused", old
        o["asked"] = {"id": rec["id"], "ts": datetime.now().isoformat(timespec="seconds")}
        _save_owners(d)
    return "asked", old


def take_over_request(rel: str) -> dict | None:
    """The request waiting on the reviewer for the card `rel`: {"id", "name", "old"}, while its poster is still gone
    and the asking session still there."""
    o = load_owners().get(rel)
    asked = o.get("asked") if isinstance(o, dict) else None
    if not asked or not _orphaned(rel, o):
        return None
    rec = ids.get(ROOT, str(asked.get("id") or ""))
    if rec is None or not ids.is_live(ROOT, rec, forget_days=forget_days()):
        return None
    return {"id": rec["id"], "name": rec.get("name") or rec["id"], "old": _owner_name(o)}


def take_over_requests(scope) -> list:
    """(card, request) for every request waiting on the reviewer, of the cards a page of `scope` shows (None: all)."""
    return [(rel, r) for rel in sorted(load_owners())
            if (scope is None or card_space(rel) in scope.spaces) and (r := take_over_request(rel))]


def answer_take_over(rel: str, who: str, allow: bool) -> tuple | None:
    """The reviewer's answer to `who`'s request for the card `rel`. (its session record, the old owner's id, the
    clicks the old owner never read that the new one may see), or None when no such request is waiting. The entry
    keeps which owners the card passed from and up to which click line, so those clicks no longer count as unread."""
    with OWNERS_LOCK:
        req = take_over_request(rel)
        if req is None or req["id"] != who:
            return None
        rec = ids.get(ROOT, who)
        d = load_owners()
        o = d[rel]
        gave = str(o["owner_id"])  # the caller tells an agent, so the id and never the name
        o.pop("asked", None)
        missed = []
        if not allow:
            o["refused"] = sorted({*(o.get("refused") or []), who})
        else:
            old_id = str(o["owner_id"])
            try:
                lines = jsonl_lines(DECISIONS)
            except OSError:
                lines = []
            scope = session_scope(rec)  # a hub with spaces: only clicks of the spaces the new owner sees
            told, start = len(lines), polls().get(old_id, {}).get("click", 0)
            for at, line in enumerate(lines[start:], start):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if not (isinstance(e, dict) and e.get("path") == rel and e.get("action") in SIGNAL and e.get("owner_id") == old_id):
                    continue
                if scope is None or click_space(e) in scope.spaces:
                    missed.append(e)
                else:
                    told = min(told, at)  # not told to the new owner: from here on the clicks stay unread
            o.update(owner=rec.get("name") or rec["id"], owner_id=rec["id"], sid=rec.get("sid") or "",
                     ts=datetime.now().isoformat(timespec="seconds"),
                     passed={**(o.get("passed") or {}), old_id: told})
            o.pop("refused", None)
        _save_owners(d)
    return rec, gave, missed


# ---------- who wrote a finding's resolution line ----------
# The line itself sits in the card (the agent's word); who wrote it is kept beside the cards, append-only, so the
# page can say "Fixed per <writer>". Not decisions.jsonl: that file is the reviewer's clicks and nothing else.

FINDINGS_LOG = REVIEW / "findings.jsonl"  # {"ts", "path", "item", "kind", "ref", "by_id", "by_name"}


def note_resolution(rel: str, item: str, kind: str, ref: str, by_id: str, by_name: str) -> None:
    """Append who wrote `kind` under finding `item` of card `rel`. The caller holds LOCK (the card write and this
    line are one step)."""
    REVIEW.mkdir(exist_ok=True)
    with FINDINGS_LOG.open("a") as f:
        f.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "path": rel, "item": item, "kind": kind,
                            "ref": ref, "by_id": by_id, "by_name": by_name}, ensure_ascii=False) + "\n")


def finding_writers(rel: str) -> dict:
    """{(item, kind, ref): by_name} for card `rel`: the newest record of each resolution line it was written with.
    A line nobody recorded (written by hand) has no entry."""
    out = {}
    try:
        lines = jsonl_lines(FINDINGS_LOG)
    except OSError:
        return out
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("path") == rel and e.get("by_name"):
            out[(str(e.get("item")), str(e.get("kind")), str(e.get("ref")))] = str(e["by_name"])
    return out


def stats_of(bd: dict) -> list:
    """The status dicts of a board_data() answer."""
    return [s["stat"] for s in bd["sessions"].values() if s.get("stat")]


def card_owners(claims: list | None = None, stats=None, keep=None) -> dict:
    """{rel: (label, how, id)} for every card with a known owner. how is "posted" (the session that
    posted it over /api/draft), else "claimed" (a live claim; the earliest of two), else "working" (the
    newest status whose --card is this card). id is the owner's hub id, "" when the entry never resolved
    to a session. The label is the session's current name when its id is still known. Pass a
    board_data()'s claims and stats_of() to skip reading them again. `keep(rel, id)`, on a hub with
    spaces, says which claiming or working sessions count (a post always does)."""
    if claims is None or stats is None:
        bd = board_data()
        claims, stats = bd["claims"], stats_of(bd)
    ok = keep or (lambda rel, oid: True)
    out = {}
    for s in sorted(stats.values() if isinstance(stats, dict) else stats, key=lambda s: s.get("ts", 0)):
        if s.get("card") and s.get("name") and ok(s["card"], str(s.get("id") or "")):
            out[s["card"]] = (s["name"], "working", str(s.get("id") or ""))
    for c in sorted(claims, key=lambda c: -c.get("since", 0) if isinstance(c.get("since"), (int, float)) else 0):
        if c.get("card") and c.get("owner") and ok(c["card"], str(c.get("owner_id") or "")):
            out[c["card"]] = (c["owner"], "claimed", str(c.get("owner_id") or ""))
    for rel, o in load_owners().items():
        if isinstance(o, dict) and o.get("owner"):
            out[rel] = (str(o["owner"]), "posted", str(o.get("owner_id") or ""))
    for rel, (label, how, oid) in list(out.items()):
        rec = ids.get(ROOT, oid) if oid else None
        if rec is not None:
            out[rel] = (rec.get("name") or rec["id"], how, rec["id"])
    return out


VERSIONS = REVIEW / "versions"
VERSION_LOG = REVIEW / "versions.jsonl"


def jsonl_lines(p: Path) -> list:
    """A JSONL log's complete lines, split on "\\n" only, so line numbers match wc -l and sed in
    watch.sh. Not str.splitlines(): it also splits on U+2028, U+2029, U+0085 and others, which
    json.dumps(ensure_ascii=False) leaves raw inside a note, cutting a record in two (both halves
    invalid JSON, so the click was dropped) and shifting every line number after it. A last line
    without its "\\n" is still being written; wc -l doesn't count it, and neither does this."""
    return p.read_bytes().decode("utf-8", errors="replace").split("\n")[:-1]
_last_version: dict = {}


def _load_versions() -> None:
    try:
        for line in jsonl_lines(VERSION_LOG):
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
        lines = jsonl_lines(VERSION_LOG)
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
        lines = jsonl_lines(DECISIONS)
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


def _status(action: str, note: str) -> str:
    """The state a click leaves its card in. A Not now with a reason is a request ("not like this, do X"): the card
    waits for the agent's answer, as after an Ask, where a plain Not now only sets it aside."""
    if action == "verdict":  # the state is the verdict word itself: the note starts with it
        return note.split("|", 1)[0].strip().lower()
    if action == "dismissed" and note.strip():
        return "waiting"
    return {"refresh": "updating", "chose": "decided"}.get(action, action)


# The states a card-wide Ask may replace with "waiting": none yet (or one for an older text: pending), set aside, or
# already waiting. Any other state for this version (an approval, a Reject, a Done, an Update request) is the
# reviewer's answer and stays: an Ask on a decided card must not undo or hide the decision.
ASK_SETS_ASIDE = ("dismissed", "waiting")


def answers_aside(st: dict) -> bool:
    """Whether a "waiting" state is the reviewer's answer to the card (a Not now with a reason, or a question that
    followed a Not now on the same text), so the move is the agent's; a question on a card nobody answered is not."""
    return st.get("status") == "waiting" and (st.get("action") == "dismissed" or bool(st.get("aside")))


def _replay(held: dict, rel: str, action: str, note: str, digest: str):
    """For a card-wide click on a version the card already holds an approval for (an Accept, or a
    pick or Go): the approval again, as a receipt, when the click repeats it (a retry after a dropped
    response, a double tap, a second device); False when the click says something else, which would
    contradict an approval the agent may already be acting on; None when there is no such approval.
    Reopening the card clears it."""
    if held.get("sha") != digest or held.get("status") not in [_status(a, "") for a in APPROVALS]:
        return None
    if (held["status"], held.get("note", "")) != (_status(action, note), note):
        return False
    return {"ts": held.get("ts", ""), "path": rel, "action": action, "note": note, "sha": digest, "replay": True}


def replay_approval(rel: str, action: str, note: str, digest: str):
    """The receipt of an approval already recorded for this card's version, or None: for a retry that
    arrives after the agent acted on the first one and removed the card."""
    if action not in APPROVALS:
        return None
    with LOCK:
        got = _replay(load_state().get(rel) or {}, rel, action, note, digest)
    return got or None


def record(rel: str, action: str, note: str, data: bytes, item: str = "", item_sha: str = "", once: bool = False,
           confirmed: bool = False):
    """Log a click and update the card's state, and return the entry logged, or None when the click was
    refused. With `item` (a finding id such as "F3") the click is for
    that one finding: its state key is "<rel>#F3", and `item_sha` (the finding's sha) is what it is
    valid for, where a card-wide click is valid for the sha of `data`. With `once`, a verdict for a finding
    that already holds one for the same sha is not recorded (nothing is logged, nobody is woken) and None
    comes back; the check and the write happen under one lock, so two clicks at once record one.
    A card-wide approval is recorded once per version the same way: repeating it logs nothing and
    returns the first one's receipt (with "replay": True), and any other click on that version
    returns None until the card is reopened (_replay). With `confirmed` (the click came through Confirm prod go)
    the entry carries "confirmed": true, so an agent can check that a prod go was confirmed."""
    snapshot(rel, data)
    # On a hub with spaces the click carries its card's space (refs.card_space: its poster's, else card_space), fixed
    # now: who may wait for it (clicks_for) never depends on files that change later. A session that only claims the
    # card or works on it owns the click only when its space sees the card's; else the click goes, unowned, to the
    # waiters that see it.
    space = card_space(rel) if config.SPACES_CONF else ""
    keep = sees_card(space) if space else None
    label, _how, oid = card_owners(keep=keep).get(rel, ("", "", ""))  # read before taking LOCK: it only reads other files
    owner_rec = ids.get(ROOT, oid) if oid else None
    owner_live = owner_rec is not None and ids.is_live(ROOT, owner_rec, forget_days=forget_days())
    with LOCK:
        REVIEW.mkdir(exist_ok=True)
        state = load_state()
        ts = datetime.now().isoformat(timespec="seconds")
        if item:  # "item" sits after "path" so a line reads as card, finding, action
            entry = {"ts": ts, "path": rel, "item": item, "action": action, "note": note, "sha": item_sha or sha(data)}
        else:
            entry = {"ts": ts, "path": rel, "action": action, "note": note, "sha": sha(data)}
            if confirmed:
                entry["confirmed"] = True
        key = f"{rel}#{item}" if item else rel
        held = state.get(key) or {}
        if once and held.get("sha") == entry["sha"] and held.get("status") in ("fix", "later", "wontfix"):
            return None
        if not item and action in CLICKS:
            # A text that only gained record lines is the version that was approved: a second click on it is a replay
            # or refused, as on the same sha, so an Accept is never given twice for one send.
            same = held.get("sha") if held.get("sha") != entry["sha"] and holds(held, data, rel) else entry["sha"]
            prior = _replay(held, rel, action, note, same)
            if prior is not None:
                return prior or None
        if oid and owner_live:  # the session the click is for, by id: a rename doesn't lose it
            entry["owner"], entry["owner_id"] = owner_rec.get("name") or owner_rec["id"], owner_rec["id"]
        elif oid and label:  # its owner is gone: the click goes to every listener instead of to nobody
            entry["owner_was"] = label
        elif label:  # an owner that never resolved to a session (written before ids): by name, as before
            entry["owner"] = label
        if space:
            entry["space"] = space
        if action in CLICKS:
            state[key] = {"status": _status(action, note), "note": note, "sha": entry["sha"], "ts": entry["ts"]}
            if state[key]["status"] == "waiting":
                state[key]["action"] = action
        elif action == "asked" and not item and (not holds(held, data, rel) or held.get("status") in ASK_SETS_ASIDE):
            # A question on the whole card sets it aside until the agent answers: its rewrite (a new sha) makes it
            # pending again (status_of), and so does Reopen. A question on one finding leaves the finding as it is.
            state[key] = {"status": "waiting", "note": note, "sha": entry["sha"], "ts": entry["ts"], "action": action}
            if holds(held, data, rel) and (held.get("status") == "dismissed" or answers_aside(held)):
                state[key]["aside"] = True  # it follows a Not now on this text: still the reviewer's answer
        elif action == "reopened":
            state.pop(key, None)
        tmp = STATE.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False))
        os.replace(tmp, STATE)
        with DECISIONS.open("a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    if action in SIGNAL:
        with CLICK:
            CLICK.notify_all()
        with WAKE:
            WAKE.notify_all()
    if action == "rejected" and rel.startswith("decisions/"):
        with LOCK:
            props = _load_props()
            if props.get(rel, {}).get("status") == "pending":
                props[rel]["status"] = "dropped"
                _save_props(props)
    if ref_on() and ((action in APPROVALS and rel.startswith("decisions/"))
                     or (action == "chose" and "/" in rel and card_type(rel.split("/")[0]) == "reports")):  # a report's answers; reading one decides nothing
        if config.REF_ASYNC:
            threading.Thread(target=ref_on_click, args=(rel, action, note, data), daemon=True).start()
        else:
            ref_on_click(rel, action, note, data)
    if owner_rec is not None:   # history, after the click is safe: card, finding and verb, never the note
        sessionlog.append(ROOT, owner_rec["id"], "click", rel=rel, action=action, **({"item": item} if item else {}))
        if action in ("accepted", "rejected"):
            sessionlog.bump(ROOT, owner_rec["id"], action)
    return entry


def new_clicks(after: int, scope=None) -> tuple:
    """(log line count, click lines past `after`); with a scope (a hub with spaces), only those of the spaces it sees."""
    try:
        lines = jsonl_lines(DECISIONS)
    except OSError:
        return after, []
    out = []
    for line in lines[after:]:
        try:
            e = json.loads(line)
            if e.get("action") in SIGNAL and (scope is None or click_space(e) in scope.spaces):
                out.append(line)
        except ValueError:
            pass
    return len(lines), out


def click_space(e: dict) -> str:
    """The space of a click, on a hub with spaces: the one recorded with it, else (a line from before spaces) its
    card's (refs.card_space: its poster's, else card_space)."""
    sp = e.get("space") if isinstance(e, dict) else None
    if isinstance(sp, str) and sp:
        return sp
    return card_space(str(e.get("path") or "") if isinstance(e, dict) else "")


def sees_card(space: str):
    """card_owners' keep for a card of `space`: a session that claims it or works on it owns its clicks only when its
    own space sees that space; else the click goes, unowned, to the waiters that do."""
    def keep(rel, oid):
        rec = ids.get(ROOT, oid) if oid else None
        scope = session_scope(rec) if rec is not None else None
        return scope is not None and space in scope.spaces
    return keep


def _from_end(after: int) -> int:
    """A cursor below 0 (a first run) or past the end of the log (it was truncated) means "from now"."""
    try:
        n = len(jsonl_lines(DECISIONS))
    except OSError:
        n = 0
    return n if after < 0 or after > n else after


def _rec(who) -> dict:
    """A session record. Given an id, the registry's record for it; given anything else, a stand-in
    for a bare name (the id is the name itself), which matches a line from before ids by name."""
    if isinstance(who, dict):
        return who
    return ids.get(ROOT, str(who)) or {"id": str(who), "name": str(who)}


def _scope(who) -> tuple:
    """(record, ids it answers to, names it answers to, first message line, first click line)."""
    rec = _rec(who)
    mine = ids.ids_of(ROOT, rec)
    sessions = ids.load(ROOT)["sessions"]
    pool = [sessions[i] for i in mine if i in sessions] or [rec]  # a folded-in session may have seen more of the logs
    return (rec, mine, ids.names_of(rec),
            min(r.get("m0", 0) for r in pool), min(r.get("c0", 0) for r in pool))


def click_is_for(e: dict, mine: set, names: set) -> bool:
    """A click is for a session when it names the session as the owner (by id, else by name for a
    line from before ids), or names no owner: those go to every listener, as they always did."""
    if e.get("owner_id"):
        return e["owner_id"] in mine
    return not e.get("owner") or e["owner"] in names


def clicks_for(who, after: int) -> tuple:
    """(log line count, click lines past line `after` that are for the session): clicks on a card it
    owns, and clicks on a card nobody owns. A session never gets a click from before it existed."""
    try:
        lines = jsonl_lines(DECISIONS)
    except OSError:
        return 0, []
    rec, mine, names, _m0, c0 = _scope(who)
    if c0 > len(lines):  # the click log was cleared: this session's start is "from the top" again
        c0 = 0
    seen = session_scope(rec)  # a hub with spaces: only clicks of the spaces this session's own space sees
    out = []
    for line in lines[max(after, c0):]:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("action") in SIGNAL and click_is_for(e, mine, names) and (seen is None or click_space(e) in seen.spaces):
            out.append(line)
    return len(lines), out


def wait_clicks(who: str, after: int, timeout: float, scope=None) -> dict:  # `who` is an anonymous waiter's label, not a session
    """Block until a click lands past line `after`, or timeout. Returns the new line count and clicks. With a scope
    (the waiter's key on a hub with spaces), only clicks of the spaces it sees, and it listens as "<space>:<who>"."""
    after = _from_end(after)
    end = time.time() + timeout
    who = listener_key(who, scope)
    with CLICK:
        metrics.listener_arrives()  # before it counts: ends a stretch with no agent listening
        LISTENERS.setdefault(who, {"active": 0, "ts": 0})["active"] += 1
    try:
        while True:
            LISTENERS[who]["ts"] = time.time()
            n, out = new_clicks(after, scope)
            left = end - time.time()
            if out or left <= 0 or STOPPING.is_set():
                return {"lines": n, "clicks": out}
            with CLICK:
                CLICK.wait(min(left, 20))
    finally:
        with CLICK:
            LISTENERS[who]["active"] -= 1
            LISTENERS[who]["ts"] = time.time()


# Upward names (store is below refs/sessions/settings): bound at the end so the import cycle resolves,
# these are only called at run time, never at import.
from hub.pairing import listener_key, session_scope  # noqa: E402
from hub.refs import _load_props, _save_props, card_space, ref_on, ref_on_click  # noqa: E402
from hub.sessions import board_data  # noqa: E402
from hub.settings import card_type, forget_days  # noqa: E402
from hub.messages import polls  # noqa: E402
from hub.drafts import record_only  # noqa: E402
from hub import metrics  # noqa: E402
