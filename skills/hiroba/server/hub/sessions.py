"""Sessions: names, the board data (heartbeats, statuses, claims), id sync and migration.
Layer: config -> store -> messages -> settings -> sessions. BORN lives here (migrate_ids rebinds it); read it as sessions.BORN."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import json
import os
import re
import threading
import time
from pathlib import Path

import board
import ids
import sessionlog
from hub import config
from hub import metrics
from hub.config import BOARD_LOCK, LISTENERS, ROOT
from hub.messages import MSG_LISTENERS, POLLS, POLLS_LOCK, _higher, _save_polls, fold_merged, msg_state, polls
from hub.store import OWNERS, OWNERS_LOCK, load_owners

# Agent API inputs. A session name is what board.py and the heartbeat use as --as / name.


def agent_name(raw) -> str:
    """Session or machine name, normalized like a Kubernetes name (DNS-1123 label): lowercase,
    every run of other characters becomes one "-", no "-" at either end, at most 63 chars.
    Session titles carry spaces ("Hiroba" -> "hiroba"); "" means nothing usable was left."""
    return re.sub(r"[^a-z0-9]+", "-", str(raw or "").lower()).strip("-")[:63].rstrip("-")


# The reviewer. Only the signed-in reviewer's compose box sends as "user" (POST /api/say), so a
# message from "user" marked verified is the user's own words; no agent may take the name.
RESERVED_NAMES = {"user", "hub"}


def sender_name(raw) -> str:
    """agent_name for a caller naming itself (`as`, `from`, a heartbeat's `name`): a reserved name
    comes back as "", which every caller already treats as "no usable name"."""
    n = agent_name(raw)
    return "" if n in RESERVED_NAMES else n


SID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")  # ASCII only; always used with fullmatch
BEAT_STATES = ("working", "idle", "waiting", "ended")


SESSIONS = ROOT / ".sessions"
CLAIMS = ROOT / ".claims"


def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


BORN = None  # how a new session counts the logs it starts after: None = their length now; migrate_ids uses (0, 0)
_SWEEP_AT = [0.0]


def _status_file(id_: str) -> Path:
    return SESSIONS / "by-id" / f"{id_}.json"


def purge_sessions() -> int:
    """Drop every session with no sign of life for session_forget_days: its record, names, status, read
    cursors, event log and details. Its id stays in ids-retired.jsonl, so it is never issued again."""
    before = set(ids.load(ROOT)["sessions"])
    n = ids.sweep(ROOT, forget_days=forget_days())
    if not n:
        return 0
    gone = before - set(ids.load(ROOT)["sessions"])
    with POLLS_LOCK:
        d = polls()
        if any(i in d for i in gone):
            _save_polls({k: v for k, v in d.items() if k not in gone})
    for i in gone:
        metrics.note_state(i, "forgotten")  # ends its blocked or waiting stretch in the metrics
        try:
            _status_file(i).unlink()
        except OSError:
            pass
        LISTENERS.pop(i, None)
        MSG_LISTENERS.pop(i, None)
    sessionlog.purge(ROOT, gone)  # the session's history goes with it
    return n


def _status_owner(n: str, ts: float, beat_sid: dict, ended_at: dict, now: float, win: float, fd: int):
    """The session an old name-keyed status belongs to: the one live session called that, else the
    session of the newest heartbeat with that name, else (for a status inside the window) a new named
    session. A name whose heartbeat ended after the status was written is that ended session's: it is
    never turned into a named session of its own."""
    try:
        return ids.actor(ROOT, n, caller="local", mint=False, forget_days=fd, scope=base_scope())
    except ids.IdError as e:
        if e.error == "ambiguous" or e.code == 503:
            raise
    hn = ids.norm(n)
    rec = ids.by_sid(ROOT, beat_sid[hn][1]) if hn in beat_sid else None
    if rec is not None:
        return rec
    if now - ts > win or ended_at.get(hn, 0) >= ts:
        return None
    return ids.actor(ROOT, n, caller="local", mint=True, born=BORN, forget_days=fd, scope=base_scope())


def sync_sessions() -> dict:
    """Bring the files into line with the registry; cheap when there is nothing to do. It gives an id
    to every live heartbeat file that has none (a session that started before ids, or under an old
    local hook), follows a rename the heartbeat shows, moves name-keyed statuses (an old local
    board.py still writes them) to by-id/, and adds owner_id to live claims. It is both the one-time
    migration and the compatibility path. Returns how much it did."""
    out = {"sessions": 0, "statuses": 0, "claims": 0, "unresolved": 0}
    stamp_spaces()
    now, fd = time.time(), forget_days()
    win = fd * 86400
    with BOARD_LOCK:
        beat_sid, ended_at = {}, {}  # heartbeat name -> its newest sid; name -> when its newest heartbeat ended
        for f in SESSIONS.glob("*.json"):
            d = _read_json(f)
            sid, ts = d.get("sid"), d.get("ts")
            if not isinstance(sid, str) or not SID_RE.fullmatch(sid) or isinstance(ts, bool) or not isinstance(ts, (int, float)):
                continue
            hn = ids.norm(d.get("name"))
            if hn and ts >= beat_sid.get(hn, (0, ""))[0]:
                beat_sid[hn] = (ts, sid)
                ended_at[hn] = ts if d.get("state") == "ended" else 0
            # A session that ended over an hour ago is off the board, so it gets no id; one that ended
            # within the hour still shows (greyed) and does.
            if now - ts > win or (d.get("state") == "ended" and now - ts > 3600):
                continue
            host, name = str(d.get("host") or ""), sender_name(d.get("name"))
            rec = ids.by_sid(ROOT, sid, host)
            fields = sessionlog.clean_fields(d)  # a local heartbeat carries the same optional details as /api/beat
            if rec is not None and fields:
                sessionlog.update_meta(ROOT, rec["id"], fields)
            if rec is not None:   # a heartbeat file written locally: the same start/end/resume as /api/beat
                sessionlog.life(ROOT, rec["id"], d.get("state") != "ended")
                metrics.note_state(rec["id"], d.get("state"), ts)  # as of the beat's own time, written by the hook
            if rec is not None and (not name or name == rec.get("name")):
                continue
            try:
                ids.ensure(ROOT, sid, host=host, kind="claude", name=name,
                           caller="shared" if host else "local", born=BORN, forget_days=fd, scope=base_scope())
            except ids.IdError as e:
                if e.code == 503:  # busy or unusable registry: stop, do not half-migrate
                    raise
                continue
            if rec is None:
                new_rec = ids.by_sid(ROOT, sid)
                if new_rec is not None:
                    if fields:
                        sessionlog.update_meta(ROOT, new_rec["id"], fields)
                    sessionlog.life(ROOT, new_rec["id"], d.get("state") != "ended")
                    metrics.note_state(new_rec["id"], d.get("state"), ts)
            out["sessions"] += rec is None
        for f in sorted((SESSIONS / "by-name").glob("*.json")):
            d = _read_json(f)
            n, sid = d.get("name"), d.get("sid")
            if not isinstance(n, str) or not n:
                continue
            ts = d.get("ts") if isinstance(d.get("ts"), (int, float)) else 0
            try:
                rec = ids.by_sid(ROOT, sid) if isinstance(sid, str) and sid else None
                if rec is not None:  # the status says which session it belongs to: the name is an alias of it
                    ids.ensure(ROOT, rec["sid"], host=rec.get("host", ""), kind=rec["kind"], alias=n,
                               caller="local", forget_days=fd, scope=base_scope())
                    rec = ids.get(ROOT, rec["id"])
                else:
                    rec = _status_owner(n, ts, beat_sid, ended_at, now, win, fd)
            except ids.IdError as e:
                if e.code == 503:  # busy or unusable registry: stop, do not half-migrate
                    raise
                rec = None
            if rec is None:
                out["unresolved"] += 1
                continue
            dest = _status_file(rec["id"])
            cur = board.read(dest)
            new = dict(cur if cur.get("ts", 0) > ts else d)
            new["id"], new["name"] = rec["id"], rec.get("name") or rec["id"]
            if rec["kind"] == "name":
                new.pop("sid", None)  # a named session has no host session id
            if new != cur:
                dest.parent.mkdir(parents=True, exist_ok=True)
                board.write(dest, new)
            try:
                f.unlink()
            except OSError:
                pass
            out["statuses"] += 1
        for f in CLAIMS.glob("*.json"):
            c = _read_json(f)
            if c.get("owner_id") or not c.get("owner") or c.get("expires", 0) <= now:
                continue
            try:
                rec = ids.actor(ROOT, str(c["owner"]), caller="local", mint=False, forget_days=fd, scope=base_scope())
            except ids.IdError as e:
                if e.code == 503:  # busy or unusable registry: stop, do not half-migrate
                    raise
                continue
            c["owner_id"] = rec["id"]
            board.write(f, c)
            out["claims"] += 1
        if now - _SWEEP_AT[0] > 60:
            _SWEEP_AT[0] = now
            try:
                purge_sessions()
            except ids.IdError as e:  # a busy lock or a registry it will not touch: try again next minute
                print(f"Session purge skipped: {e.message}", flush=True)
    fold_merged()
    return out


SPACES_MARK = config.REVIEW / "spaces.json"


def mark_spaces() -> None:
    """Tell board.py on this machine whether this hub has spaces, and where it listens (board.hub_with_spaces): with
    spaces it must come through the API, where the hub holds it to its key's space, instead of the folder. Written at
    start, removed on a hub without spaces."""
    try:
        if config.SPACES_CONF:
            config.REVIEW.mkdir(parents=True, exist_ok=True)
            tmp = SPACES_MARK.with_name(f".spaces.{os.getpid()}.tmp")  # 0600, then renamed over: never a file others wrote
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "w") as f:
                if hasattr(os, "fchmod"):
                    os.fchmod(f.fileno(), 0o600)
                f.write(json.dumps({"host": config.HOST, "port": config.PORT}))
            os.replace(tmp, SPACES_MARK)
        else:
            SPACES_MARK.unlink(missing_ok=True)
    except OSError as e:
        print(f"could not mark this folder's hub as one with spaces: {e}", flush=True)


def base_scope():
    """The scope of what this machine writes straight into the folder (a local heartbeat, an old name-keyed status):
    the base space's, on a hub with spaces; None on one without."""
    return space_scope(config.BASE_SPACE)


_STAMPED: dict = {"conf": None}  # the spaces policy stamp_spaces last ran under (per process)


def stamp_spaces() -> None:
    """Once per process on a hub with spaces: pin every session record that has no space yet (registered before
    spaces were on, or by an older hub) to the space its key has now, or card_space for a key that is gone. They
    were readable by every key until now, so their key's present space is no new exposure, and a key that is gone
    can't say more. Pinned, a record keeps its space when its key is later revoked or re-paired (pairing.session_space).
    A busy registry is tried again on the next call."""
    if not config.SPACES_CONF or _STAMPED["conf"] is config.SPACES_CONF:
        return
    try:
        with ids._txn(ROOT) as data:
            for r in data["sessions"].values():
                if not r.get("space"):
                    r["space"] = owner_space(r.get("owner"))
    except ids.IdError as e:
        print(f"Session spaces: not pinned yet ({e.message})", flush=True)
        return
    _STAMPED["conf"] = config.SPACES_CONF


def migrate_ids() -> None:
    """The one-time upgrade to session ids (the first start of a hub that has them), under BORN = (0, 0):
    these sessions predate the stamp, so they keep the mail and clicks addressed to their names."""
    global BORN
    if ids.migrated(ROOT):
        return
    BORN = lambda: (0, 0)
    try:
        done = sync_sessions()
        moved = 0
        with OWNERS_LOCK:  # card owners: the id of whoever posted each card, found by session id, then by name
            owners = load_owners()
            for rel, o in owners.items():
                if not isinstance(o, dict) or o.get("owner_id") or not o.get("owner"):
                    continue
                rec = ids.by_sid(ROOT, o["sid"]) if o.get("sid") else None
                try:
                    rec = rec or ids.actor(ROOT, str(o["owner"]), caller="local", mint=False, forget_days=forget_days())
                except ids.IdError as e:
                    if e.code == 503:  # busy or unusable registry: stop, do not half-migrate
                        raise
                    continue
                o["owner_id"] = rec["id"]
            if owners:
                tmp = OWNERS.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(owners, indent=1, ensure_ascii=False))
                os.replace(tmp, OWNERS)
        lost = done["unresolved"]
        with POLLS_LOCK:  # read cursors: rekeyed from names to ids; a name with no live session is dropped
            old = polls()
            if old:
                backup = POLLS.with_name("polls.pre-ids.json")
                if not backup.exists():  # the first copy is the one worth keeping
                    backup.write_text(POLLS.read_text())
                fresh: dict = {}
                for key, v in old.items():
                    try:
                        rec = ids.actor(ROOT, key, caller="local", mint=False, forget_days=forget_days())
                    except ids.IdError as e:
                        if e.code == 503:  # busy or unusable registry: stop, do not half-migrate
                            raise
                        # A 0.13 listener known only from polls.json (no status, no heartbeat): it still
                        # has mail waiting past its cursors, so it becomes a named session that starts
                        # at those cursors and gets that mail once.
                        cur = lambda k: v[k] if isinstance(v.get(k), int) and not isinstance(v.get(k), bool) and v[k] >= 0 else 0
                        try:
                            rec = ids.actor(ROOT, key, caller="shared", mint=True, born=lambda: (cur("msg"), cur("click")),
                                            forget_days=forget_days())
                        except ids.IdError as e2:
                            if e2.code == 503:
                                raise
                            lost += 1
                            continue
                    fresh[rec["id"]] = _higher(fresh.get(rec["id"], {}), v)
                    moved += 1
                _save_polls(fresh)
        ids.stamp_migrated(ROOT)
    finally:
        BORN = None
    print(f"Session ids: migrated {done['sessions']} sessions, {done['statuses']} statuses, "
          f"{moved} read cursors ({lost} names had no live session)", flush=True)


def start_migration(tries: int = 5, wait: float = 0.5) -> None:
    """migrate_ids() at hub start. A busy registry lock (503) is retried briefly; if it stays busy, or the
    registry file is unusable, the hub logs it and starts anyway (it answers 503 until it is fixed)."""
    for k in range(tries):
        try:
            migrate_ids()
            return
        except ids.IdError as e:
            if e.error != "busy" or k == tries - 1:
                print(f"Session ids: migration skipped ({e.message})", flush=True)
                return
            time.sleep(wait)


def claim_space(c: dict) -> str:
    """The space a claim was made in (board.claim keeps it with the claim); one without is the base's."""
    sp = c.get("space")
    return sp if isinstance(sp, str) and sp else config.BASE_SPACE


def live_claims(rel: str) -> list:
    """The live claims on card `rel`, of every space (on a hub without spaces, its one claim file)."""
    now = time.time()
    out = []
    for sp in ["", *(s for s in (config.SPACES_CONF or {}).get("spaces", {}) if s != config.BASE_SPACE)]:
        c = _read_json(board.claim_file(ROOT, rel, sp))
        if c and c.get("expires", 0) > now:
            out.append(c)
    return out


def board_data(scope=None) -> dict:
    """The sessions on the board, keyed by id: {"sessions": {id: public() + beat + stat}, "claims", "now"}.
    A session is on it with a heartbeat from the last session_forget_days that did not end over an hour
    ago, or a status in the same window whose session did not end over an hour after the status.
    With a scope (a key's, on a hub with spaces) only the sessions and claims of the spaces it sees."""
    sync_sessions()
    now, fd = time.time(), forget_days()
    win = fd * 86400
    sessions = {}
    for rec in list(ids.load(ROOT)["sessions"].values()):
        if rec.get("merged") or (scope is not None and not scope.sees(rec)):
            continue
        b, s = ids.beat_of(ROOT, rec), _read_json(_status_file(rec["id"]))
        if not b.get("ts"):
            b = {}
        # A heartbeat says it ended itself; a session with no heartbeat (cli, named) is ended by its record.
        ended_at = b["ts"] if b.get("state") == "ended" else (rec.get("ended") or 0)
        gone = bool(ended_at) and now - ended_at > 3600
        beat = b if b and now - b["ts"] <= win and not gone else {}
        # A task status lives as long as its session: it goes once the session ended (an hour on)
        # or nothing came from it for the window. Otherwise every session that ever reported a task
        # would stay on the board as a stale card for good.
        if s and (now - max(s.get("ts", 0), b.get("ts", 0)) > win or (gone and ended_at >= s.get("ts", 0))):
            s = {}
        if beat or s:
            sessions[rec["id"]] = {**ids.public(ROOT, rec, now, fd), "beat": beat, "stat": s}
    claims = [c for c in (_read_json(f) for f in CLAIMS.glob("*.json")) if c.get("expires", 0) > now
              and (scope is None or claim_space(c) in scope.spaces)]
    return {"sessions": sessions, "claims": claims, "now": now}


def board_api(scope=None) -> dict:
    """What /api/board answers: `beats` and `stats` still keyed by session name (its id when it has
    none) for older clients, each entry with its `id`, plus `sessions`, a flat list with the ids.
    `scope` as for board_data."""
    d = board_data(scope)
    beats, stats, flat = {}, {}, []
    for id_, s in d["sessions"].items():
        key, b, st = s["name"] or id_, s["beat"], s["stat"]
        if b and b.get("ts", 0) >= beats.get(key, {}).get("ts", 0):
            beats[key] = {**b, "id": id_}
        if st and st.get("ts", 0) >= stats.get(key, {}).get("ts", 0):
            stats[key] = {**st, "id": id_}
        flat.append({"id": id_, "name": s["name"], "names": s["names"], "host": s["host"], "kind": s["kind"],
                     "state": s["state"], "was": s["was"], "aka": s["aka"],
                     "listening": msg_state(ids.get(ROOT, id_))["listening"],
                     "task": st.get("task", ""), "card": st.get("card", ""), "blocker": st.get("blocker", ""),
                     "ts": b.get("ts") or st.get("ts") or 0, "beat_ts": b.get("ts") or 0,
                     **{k: s[k] for k in ("agent", "agent_version", "model", "effort", "mode", "client")}})
    if not feature("prompts"):
        for b in beats.values():
            b.pop("last_prompt", None)
    return {"beats": beats, "stats": stats, "claims": d["claims"], "sessions": flat, "now": d["now"]}


# Upward names (sessions and settings import each other): bound at the end so the import cycle resolves;
# these are only called at run time, never at import.
from hub.pairing import owner_space, space_scope  # noqa: E402
from hub.settings import feature, forget_days  # noqa: E402
