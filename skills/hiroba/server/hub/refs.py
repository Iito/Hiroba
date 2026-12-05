"""The reference store as the hub uses it: opening ref.py's store, proposals as cards, recording accepted cards.
Layer: config -> store -> refs. agent_name and resolved_line come from hub.sessions / hub.drafts (bottom imports).
Not ref.py (the store itself); this is the hub's glue around it."""
from __future__ import annotations  # "dict | None" hints on Python 3.9

import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from hub import config
from hub.config import LOCK, REVIEW, ROOT
from hub.store import sha




# ---------- reference store: facts agents look up before asking ----------
# On by default: the hub keeps a typed, searchable reference (ref.py) in one SQLite file,
# <root>/.review/reference.sqlite3, stdlib only. "database_url" in the config (or HIROBA_DATABASE_URL)
# picks Postgres instead (a postgres:// url, needs psycopg: the container has it), another SQLite file
# ("sqlite:/path"), or "off". Agents write facts; rules and decisions come only from the user: a
# decision when they accept a card, a rule when they accept a proposal card or save one on the
# Reference page. Off, every /api/ref route answers 503 and the rest of the hub runs as before.

_ref = {"store": None, "err": "", "tried": 0.0}
_ref_lock = threading.Lock()
REF_PROPOSALS = REVIEW / "ref_proposals.json"
REL_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")


def ref_on() -> bool:
    return bool(config.DATABASE_URL) and config.DATABASE_URL != "off"


def ref_store():
    """The store, opened on first use and retried every 30 s while it fails, so the hub serves
    everything else even when Postgres is down or still starting."""
    if not ref_on():
        return None
    with _ref_lock:
        if _ref["store"] is None and time.time() - _ref["tried"] > 30:
            _ref["tried"] = time.time()
            try:
                import ref as refmod
                ro = config.read_only()
                st = refmod.open_store(config.DATABASE_URL, ROOT, read_only=ro)
                if not ro:  # a read-only hub never writes, the default rules included
                    _seed_default_rules(st, refmod)
                _ref["store"], _ref["err"] = st, ""
            except Exception as e:  # missing driver, refused connection, bad url: all mean "not now"
                _ref["err"] = f"{type(e).__name__}: {e}"[:300]
                print(f"reference store unavailable: {_ref['err']}", flush=True)
        return _ref["store"]


def _seed_default_rules(st, refmod) -> None:
    """Hiroba's default rules (default_rules.json, the same text as SKILL.md's "Default rules"), added once
    per id. A failure here must not take the whole store down, so it only logs."""
    try:
        rules = json.loads((Path(__file__).resolve().parents[1] / "default_rules.json").read_text(encoding="utf-8"))
        refmod.seed_defaults(st, rules)
    except Exception as e:
        print(f"reference store: couldn't seed the default rules: {e}", flush=True)


def ref_parse(raw: str) -> tuple:
    """"kind/id" -> (kind, normalized id), or ("", "") when it can't be one."""
    import ref as refmod
    kind, _, id_ = str(raw or "").strip().partition("/")
    id_ = agent_name(id_)
    return (kind, id_) if kind in refmod.KINDS and id_ else ("", "")


def _load_props() -> dict:
    try:
        return json.loads(REF_PROPOSALS.read_text())
    except (OSError, ValueError):
        return {}


def _save_props(p: dict) -> None:
    REVIEW.mkdir(exist_ok=True)
    tmp = REF_PROPOSALS.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(p, indent=1, ensure_ascii=False))
    os.replace(tmp, REF_PROPOSALS)


def ref_propose(who: str, ip: str, kind: str, id_: str, title: str, body: str, frm: str = "") -> str:
    """An agent's proposed rule or decision, as a go card. The exact entry is kept server-side with
    the card's sha: accepting that card, unchanged, is what writes it."""
    rel = f"decisions/GO - {kind} {id_}.md"
    what = "a rule every session follows" if kind == "rule" else "a decision"
    src = f" It comes from `{frm}`." if frm else ""
    text = (f"Destination: reference store, {kind}/{id_}\n\n"
            f"**Go = the hub saves `{kind}/{id_}` below as {what}.** Nothing else happens.\n\n"
            f"## Decision\n\n{who} proposes this {kind}.{src} Save keeps it as written, Drop discards the proposal. "
            "If you want other wording, edit it on the Reference page instead: editing this card cancels the proposal.\n\n"
            f"### {title}\n\n{body}\n\n## Context\n\nProposed by {who} from {ip} at {datetime.now().strftime('%Y-%m-%d %H:%M')}.\n")
    data = text.encode()
    target = ROOT / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    with LOCK:
        props = _load_props()
        props[rel] = {"kind": kind, "id": id_, "title": title, "body": body, "from": frm, "as": who,
                      "sha": sha(data), "ts": int(time.time()), "status": "pending"}
        _save_props(props)
    return rel


def is_proposal(rel: str) -> bool:
    """A card the hub wrote for an agent's rule or decision proposal, still waiting."""
    return _load_props().get(rel, {}).get("status") == "pending"


# Cards that only report something ("[done] ...", "FYI - ..."), as opposed to asking for a choice.
RECORD_CARD = re.compile(r"^\s*(?:\[(?:done|fyi)\]|(?:done|fyi)\b)", re.I)


def ref_on_click(rel: str, action: str, note: str, data: bytes) -> None:
    """After the user accepts a card in decisions/ (or answers a report's questions): write the proposal it
    carries, or record the card itself as a decision. Runs off the request thread; a failure is logged, never raised."""
    report = rel.startswith("reports/")
    if report and action != "chose":
        return  # a report is recorded for the answers to its questions only
    if action not in ("accepted", "chose") or not (report or rel.startswith("decisions/")):
        return
    if config.read_only():  # the click itself is still recorded in the hub's files; the reference just isn't
        print(f"reference store: {rel} was {action}; not written to the reference: it is read-only on this hub", flush=True)
        return
    st = ref_store()
    if st is None:
        return
    import ref as refmod
    card_sha = sha(data)
    try:
        with LOCK:
            props = _load_props()
            p = props.get(rel)
        if p:
            if p["sha"] != card_sha:
                p["status"] = "stale: the card changed after it was proposed"
            else:
                st.put(p["kind"], p["id"], p["title"], p["body"], {},
                       source={"by": "user", "via": "card", "card": rel, "sha": card_sha, "proposed_by": p["as"]}, force=True)
                if p.get("from"):
                    try:
                        st.link(f"{p['kind']}/{p['id']}", "derived-from", p["from"], {"by": "user", "card": rel})
                    except refmod.RefError:
                        pass
                p["status"] = "applied"
            with LOCK:
                props = _load_props()
                props[rel] = p
                _save_props(props)
            return
        text = data.decode("utf-8", errors="replace")
        stem = Path(rel).stem
        if not report and (RECORD_CARD.match(stem) or resolved_line(text)):
            return  # a heads-up or a done record: acknowledging it decides nothing
        title = re.sub(r"^(?:\[(?:go|decision)\]\s*|GO\s*-\s*)", "", stem, flags=re.I).strip() or stem
        dest = next((l.split(":", 1)[1].strip() for l in text.splitlines()[:5] if l.lower().startswith("destination:")), "")
        picked = f"Picked: {note}" if action == "chose" else "Accepted" + (f": {note}" if note else "")
        if report:  # the picks, the TL;DR and the questions: not the whole report
            rep = parse_report(text)
            qs = questions_section(text).strip()
            keep = (f"**TL;DR:** {rep['tldr']}\n\n" if rep["tldr"] else "") + (f"## Questions\n\n{qs}" if qs else "")
            text = keep.strip() or text[:2000]
        # The whole card, not the first MAX_BODY chars: fields.sha is the whole card's sha, and a reader (a publish
        # hook, say) re-hashes the text after the first blank line to check the Go was for that card. A card past
        # MAX_CARD_BODY is cut, and says so in fields.truncated.
        body = f"{picked} ({datetime.now().strftime('%Y-%m-%d %H:%M')}).\n\n{text}"
        cut = len(body) > refmod.MAX_CARD_BODY
        body = body[:refmod.MAX_CARD_BODY]
        # agent_name() drops a non-ASCII (e.g. Japanese) title to "", so fall back to the card's sha,
        # and never force-overwrite a different card already parked at this id: append the sha instead.
        cid = agent_name(title) or ("decision-" + card_sha[:8])
        existing = st.get("decision", cid)
        if existing and (existing.get("fields") or {}).get("card") not in (rel, None):
            cid = f"{cid}-{hashlib.sha256((rel + card_sha).encode()).hexdigest()[:8]}"  # rel too: same text, other title
        st.put("decision", cid, title[:refmod.MAX_TITLE], body,
               {"card": rel, "sha": card_sha, "action": action, "picks": note[:500], "destination": dest[:300],
                **({"truncated": True} if cut else {})},
               source={"by": "user", "via": "card", "card": rel, "sha": card_sha}, force=True, max_body=refmod.MAX_CARD_BODY)
    except Exception as e:
        print(f"reference store: couldn't record {rel}: {e}", flush=True)


RULE_IDS_SHOWN = 30


def ref_index_text(limit: int = 15) -> str:
    """The compact index the session-start hook shows: what exists, so agents look before asking."""
    st = ref_store()
    if st is None:
        return ""
    ix = st.index()
    if not ix["counts"]:
        return "The reference store is empty so far."
    counts = ", ".join(f"{n} {k}{'s' if n != 1 else ''}" for k, n in sorted(ix["counts"].items()))
    # Ids only: this text lands in every session's context, and titles are free text any key holder
    # can write. An id is lowercase-with-dashes, too narrow to carry instructions; ref get shows the rest.
    recent = ", ".join(e["ref"] for e in ix["entries"][:limit])
    # The rules come first: they bind every session, and a session that never reads them can't follow them.
    rules = [h["ref"] for h in st.search("", "rule", 100)]
    total = max(len(rules), ix["counts"].get("rule", 0))
    bind = ""
    if rules:
        shown = rules[:RULE_IDS_SHOWN]
        more = f", +{total - len(shown)} more" if total > len(shown) else ""
        bind = f"Rules that bind you: {', '.join(shown)}{more} (read them: board.py ref rules). "
    return f"{bind}Reference store: {counts}. Recently updated: {recent}."


# Upward names (refs is below drafts/sessions): bound at the end so the import cycle resolves, only called at run time.
from hub.drafts import parse_report, questions_section, resolved_line  # noqa: E402
from hub.sessions import agent_name  # noqa: E402
