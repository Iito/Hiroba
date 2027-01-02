import importlib, json, os, re, shutil, sys, tempfile, threading, time, unittest, unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "skills" / "hiroba" / "server"


class IdsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / ".review").mkdir()
        (self.tmp / ".sessions").mkdir()
        sys.path.insert(0, str(SERVER))
        self.addCleanup(sys.path.remove, str(SERVER))
        import ids
        self.ids = importlib.reload(ids)

    def beat(self, sid, state="idle", ts=None, **kw):
        (self.tmp / ".sessions" / f"{sid}.json").write_text(
            json.dumps({"sid": sid, "state": state, "ts": int(ts or time.time()), **kw}))

    def live(self, sid, name, **kw):
        self.beat(sid)
        return self.ids.ensure(self.tmp, sid, name=name, **kw)[0]

    def stub(self, chars):
        it = iter(chars)
        return lambda _seq: next(it)

    # ---- task 1 ----
    def test_an_id_is_four_safe_characters_with_a_letter_first_and_a_digit(self):
        ids = self.ids
        for _ in range(300):
            i = ids.new_id(set(), set())
            self.assertRegex(i, r"^[a-hjkmnp-z][a-hjkmnp-z2-9]{3}$")
            self.assertTrue(any(c.isdigit() for c in i))
            self.assertFalse(set(i) & set("il o01".replace(" ", "")))
        self.assertTrue(ids.is_id("k7q2"))
        for bad in ("main", "1234", "user", "K7Q2", "k7"):
            self.assertFalse(ids.is_id(bad), bad)

    def test_an_id_is_never_issued_twice_and_never_equals_a_known_name(self):
        ids = self.ids
        seq = list("k7q2p4m8")
        self.assertEqual(ids.new_id({"k7q2"}, set(), pick=self.stub(seq)), "p4m8")
        self.assertEqual(ids.new_id(set(), {"k7q2"}, pick=self.stub(seq)), "p4m8")

    def test_ids_grow_a_character_when_the_short_ones_run_out(self):
        import itertools
        cyc = itertools.cycle("a222")
        got = self.ids.new_id({"a222"}, set(), pick=lambda _s: next(cyc))
        self.assertEqual(len(got), 5)

    def test_norm_matches_the_hubs_agent_name(self):
        env = {"HIROBA_ROOT": str(self.tmp), "HIROBA_CONFIG": str(self.tmp / "none.json")}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            for m in [m for m in sys.modules if m == "serve" or m == "hub" or m.startswith("hub.")]:
                del sys.modules[m]
            import serve
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        for x in ("Hiroba Dev", "  --A__b--  ", "日本語", "x" * 80, None, ""):
            self.assertEqual(self.ids.norm(x), serve.agent_name(x))

    def test_a_missing_registry_is_empty_but_a_blank_or_garbled_one_fails_closed(self):
        p = self.tmp / ".review" / "ids.json"
        self.assertEqual(self.ids.load(self.tmp), {"v": 1, "sessions": {}})
        rec, _ = self.ids.ensure(self.tmp, "s1")
        good = p.read_text()
        for text in ("", "{", "[]", "   "):
            p.write_text(text)
            with self.assertRaises(self.ids.IdError) as cm:
                self.ids.load(self.tmp)
            self.assertEqual(cm.exception.code, 503, text)
            with self.assertRaises(self.ids.IdError):
                self.ids.ensure(self.tmp, "s2")
            with self.assertRaises(self.ids.IdError):
                self.ids.actor(self.tmp, "newname")
            self.assertEqual(p.read_text(), text)  # never overwritten
        p.write_text(good)
        self.assertEqual(self.ids.load(self.tmp)["sessions"][rec["id"]]["sid"], "s1")

    def test_the_registry_is_written_atomically_without_leftovers(self):
        self.ids.ensure(self.tmp, "s1")
        self.assertEqual(sorted(x.name for x in (self.tmp / ".review").iterdir()), ["ids.json"])

    def test_a_newer_registry_is_read_but_never_written(self):
        (self.tmp / ".review" / "ids.json").write_text(json.dumps({"v": 2, "sessions": {}}))
        self.assertEqual(self.ids.load(self.tmp)["v"], 2)
        with self.assertRaises(self.ids.IdError) as cm:
            self.ids.ensure(self.tmp, "s1")
        self.assertEqual(cm.exception.code, 503)

    # ---- task 2 ----
    def test_the_first_sight_of_a_session_mints_an_id_and_the_second_returns_it(self):
        ids = self.ids
        self.beat("s1")
        rec, ev = ids.ensure(self.tmp, "s1", name="Hiroba Dev")
        self.assertEqual(ev, ["new"])
        self.assertEqual(rec["name"], "hiroba-dev")
        self.assertTrue(ids.is_id(rec["id"]))
        rec2, ev2 = ids.ensure(self.tmp, "s1", name="Hiroba Dev")
        self.assertEqual((rec2["id"], ev2), (rec["id"], []))
        self.assertEqual(len(json.loads((self.tmp / ".review" / "ids.json").read_text())["sessions"]), 1)

    def test_a_new_session_starts_past_the_logs_that_exist(self):
        (self.tmp / ".messages").mkdir()
        (self.tmp / ".messages" / "log.jsonl").write_text("{}\n{}\n{}\n")
        (self.tmp / ".review" / "decisions.jsonl").write_text("{}\n{}\n")
        rec, _ = self.ids.ensure(self.tmp, "s1")
        self.assertEqual((rec["m0"], rec["c0"]), (3, 2))
        rec, _ = self.ids.ensure(self.tmp, "s2", born=lambda: (0, 0))
        self.assertEqual((rec["m0"], rec["c0"]), (0, 0))

    def test_a_rename_keeps_the_id_and_remembers_the_old_name(self):
        ids = self.ids
        now = int(time.time())
        a, _ = ids.ensure(self.tmp, "s1", name="alpha", now=now)
        b, ev = ids.ensure(self.tmp, "s1", name="beta", now=now + 10)
        self.assertEqual((b["id"], ev, b["name"]), (a["id"], ["renamed"], "beta"))
        self.assertEqual(ids.names_of(b), {"alpha", "beta"})
        self.assertEqual(ids.was(b, now + 10), "alpha")
        self.assertEqual(ids.was(b, now + 10 + 2 * 86400), "")
        # Naming a session that had no name is not a rename: no event, and no old name to show.
        ids.ensure(self.tmp, "s2", name="")
        rec, ev = ids.ensure(self.tmp, "s2", name="gamma")
        self.assertEqual(ev, [])
        self.assertEqual(ids.was(rec), "")

    def test_resume_reopens_the_same_id(self):
        ids = self.ids
        self.beat("s1", "ended")
        rec, _ = ids.ensure(self.tmp, "s1")
        self.assertFalse(ids.is_live(self.tmp, rec))
        self.assertEqual(ids.state_of(self.tmp, rec), "ended")
        self.beat("s1", "idle")
        again, _ = ids.ensure(self.tmp, "s1")
        self.assertTrue(ids.is_live(self.tmp, again))
        self.assertEqual(again["id"], rec["id"])

    def test_a_session_is_live_by_heartbeat_or_by_being_seen(self):
        ids = self.ids
        now = int(time.time())
        self.beat("s1", ts=now - 4 * 86400)
        rec, _ = ids.ensure(self.tmp, "s1", now=now - 4 * 86400)
        self.assertFalse(ids.is_live(self.tmp, rec, now))
        cli, _ = ids.ensure(self.tmp, "c1", kind="cli", now=now)
        self.assertTrue(ids.is_live(self.tmp, cli, now))
        self.assertFalse(ids.is_live(self.tmp, cli, now + 4 * 86400))
        cx, _ = ids.ensure(self.tmp, "x1", kind="codex", now=now)
        self.assertTrue(ids.is_live(self.tmp, cx, now))

    def test_a_host_session_id_is_one_session_whatever_host_label_it_comes_with(self):
        ids = self.ids
        a, _ = ids.ensure(self.tmp, "s1", host="laptop")
        b, ev = ids.ensure(self.tmp, "s1", host="laptop-2")  # the machine was renamed mid-session
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(b["host"], "laptop-2")
        self.assertEqual(len(ids.load(self.tmp)["sessions"]), 1)
        self.assertEqual(ids.by_sid(self.tmp, "s1")["id"], a["id"])
        self.assertEqual(ids.by_sid(self.tmp, "s1", "anything")["id"], a["id"])

    def test_a_host_label_is_stripped_of_control_characters_and_capped(self):
        rec, _ = self.ids.ensure(self.tmp, "s1", host="lap\x1b[31mtop\n" + "x" * 100)
        self.assertEqual(len(rec["host"]), 40)
        self.assertTrue(rec["host"].isprintable())

    def test_reserved_and_unusable_names_become_no_name(self):
        ids = self.ids
        rec, _ = ids.ensure(self.tmp, "s1", name="user")
        self.assertEqual(rec["name"], "")
        self.assertEqual(ids.label(rec), rec["id"])
        rec, _ = ids.ensure(self.tmp, "s1", name="alpha")
        self.assertEqual(ids.label(rec), rec["id"])  # the id, never the name

    def test_two_threads_minting_at_once_get_two_ids_and_both_are_saved(self):
        ids = self.ids
        errs = []

        def run(i):
            try:
                ids.ensure(self.tmp, f"s{i}")
            except Exception as e:  # pragma: no cover
                errs.append(e)
        ts = [threading.Thread(target=run, args=(i,)) for i in range(20)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errs, [])
        sessions = json.loads((self.tmp / ".review" / "ids.json").read_text())["sessions"]
        self.assertEqual(len(sessions), 20)
        self.assertEqual(len(set(sessions)), 20)

    def test_a_stale_lock_file_is_broken(self):
        lock = self.tmp / ".review" / "ids.lock"
        lock.write_text("")
        old = time.time() - 60
        os.utime(lock, (old, old))
        t0 = time.monotonic()
        self.ids.ensure(self.tmp, "s1")
        self.assertLess(time.monotonic() - t0, 1)
        self.assertFalse(lock.exists())

    # ---- task 3 ----
    def test_an_id_registered_with_a_machines_key_answers_only_to_that_machine(self):
        ids = self.ids
        dv = {"aa", "bb"}
        rec, _ = ids.ensure(self.tmp, "s1", host="laptop", caller="dev:aa", devices=dv)
        self.assertTrue(ids.may_act(rec, "dev:aa", dv))
        self.assertFalse(ids.may_act(rec, "dev:bb", dv))
        self.assertFalse(ids.may_act(rec, "shared", dv))
        self.assertTrue(ids.may_act(rec, "local", dv))
        with self.assertRaises(ids.IdError) as cm:
            ids.ensure(self.tmp, "s1", caller="dev:bb", devices=dv)
        self.assertEqual((cm.exception.code, cm.exception.error), (403, "not-yours"))
        # Sending a different host label does not help the other machine take the sid, by ensure or by actor,
        # and the record keeps its host and stays the only one.
        with self.assertRaises(ids.IdError) as cm:
            ids.ensure(self.tmp, "s1", host="pi", caller="dev:bb", devices=dv)
        self.assertEqual((cm.exception.code, cm.exception.error), (403, "not-yours"))
        with self.assertRaises(ids.IdError) as cm:
            ids.actor(self.tmp, "whatever", sid="s1", host="pi", caller="dev:bb", devices=dv)
        self.assertEqual(cm.exception.code, 403)
        self.assertEqual(ids.get(self.tmp, rec["id"])["host"], "laptop")
        self.assertEqual(len(ids.load(self.tmp)["sessions"]), 1)

    def test_a_shared_token_id_moves_to_the_first_machine_key_that_beats_for_it(self):
        ids = self.ids
        ids.ensure(self.tmp, "s1", caller="shared")
        rec, ev = ids.ensure(self.tmp, "s1", caller="dev:aa")
        self.assertEqual(ev, ["rebound"])
        self.assertEqual(rec["owner"], "dev:aa")

    def test_a_revoked_machines_ids_can_be_picked_up_again(self):
        ids = self.ids
        rec, _ = ids.ensure(self.tmp, "s1", caller="dev:aa", devices={"aa"})
        self.assertTrue(ids.may_act(rec, "dev:bb", {"bb"}))
        rec, ev = ids.ensure(self.tmp, "s1", caller="dev:bb", devices={"bb"})
        self.assertEqual((ev, rec["owner"]), (["rebound"], "dev:bb"))

    def test_local_ids_are_for_local_callers_only(self):
        ids = self.ids
        rec, _ = ids.ensure(self.tmp, "s1", caller="local")
        self.assertEqual(rec["owner"], "local")
        self.assertTrue(ids.may_act(rec, "local"))
        self.assertFalse(ids.may_act(rec, "shared"))
        self.assertFalse(ids.may_act(rec, "dev:aa"))

    # ---- task 4 ----
    def test_an_actor_is_found_by_id_then_by_host_session_id_then_by_name(self):
        ids = self.ids
        a = self.live("s1", "alpha")
        self.assertEqual(ids.actor(self.tmp, a["id"])["id"], a["id"])
        self.assertEqual(ids.actor(self.tmp, "whatever", sid="s1")["id"], a["id"])
        self.assertEqual(ids.actor(self.tmp, "Alpha")["id"], a["id"])
        self.assertEqual(ids.aka(ids.get(self.tmp, a["id"])), ["whatever"])

    def test_a_name_nobody_answers_to_becomes_a_named_session(self):
        ids = self.ids
        r = ids.actor(self.tmp, "scratch")
        self.assertEqual(r["kind"], "name")
        self.assertTrue(ids.is_live(self.tmp, r))
        self.assertEqual(ids.actor(self.tmp, "scratch")["id"], r["id"])
        with self.assertRaises(ids.IdError) as cm:
            ids.actor(self.tmp, "nobody", mint=False)
        self.assertEqual((cm.exception.code, cm.exception.error), (404, "unknown"))

    def test_two_live_sessions_with_one_name_make_the_name_ambiguous_for_an_actor(self):
        ids = self.ids
        self.live("s1", "atlas")
        b = self.live("s2", "atlas")
        with self.assertRaises(ids.IdError) as cm:
            ids.actor(self.tmp, "atlas")
        self.assertEqual((cm.exception.code, len(cm.exception.candidates)), (409, 2))
        self.assertEqual(ids.actor(self.tmp, "atlas", sid="s2")["id"], b["id"])

    def test_a_name_picks_the_callers_own_session_when_another_machine_has_the_same_name(self):
        ids = self.ids
        dv = {"aa", "bb"}
        self.live("s1", "atlas", host="laptop", caller="dev:aa", devices=dv)
        b = self.live("s2", "atlas", host="pi", caller="dev:bb", devices=dv)
        self.assertEqual(ids.actor(self.tmp, "atlas", caller="dev:bb", devices=dv)["id"], b["id"])

    def test_acting_as_another_machines_id_is_refused(self):
        ids = self.ids
        dv = {"aa", "bb"}
        a = self.live("s1", "atlas", host="laptop", caller="dev:aa", devices=dv)
        with self.assertRaises(ids.IdError) as cm:
            ids.actor(self.tmp, a["id"], caller="dev:bb", devices=dv)
        self.assertEqual((cm.exception.code, cm.exception.error), (403, "not-yours"))

    def test_a_named_session_is_folded_into_the_host_session_that_proves_the_name(self):
        ids = self.ids
        n = ids.actor(self.tmp, "coordinator")
        h = self.live("s1", "hiroba")
        self.assertEqual(ids.actor(self.tmp, "coordinator", sid="s1")["id"], h["id"])
        self.assertEqual(ids.get(self.tmp, n["id"])["id"], h["id"])
        self.assertEqual(ids.ids_of(self.tmp, h), {h["id"], n["id"]})
        self.assertEqual(ids.actor(self.tmp, "coordinator")["id"], h["id"])

    def test_reserved_and_empty_actor_names_are_refused(self):
        ids = self.ids
        for raw in ("user", "hub", "", "日本語"):
            with self.assertRaises(ids.IdError) as cm:
                ids.actor(self.tmp, raw)
            self.assertEqual((cm.exception.code, cm.exception.error), (400, "bad"), raw)

    # ---- task 5 ----
    def test_a_recipient_is_an_id_or_the_one_live_session_with_that_name(self):
        ids = self.ids
        a = self.live("s1", "alpha")
        self.assertEqual(ids.recipient(self.tmp, a["id"])[0]["id"], a["id"])
        self.assertEqual(ids.recipient(self.tmp, "ALPHA")[1], "name")
        self.assertEqual(ids.recipient(self.tmp, "*")[0]["id"], "*")
        self.assertEqual(ids.recipient(self.tmp, "user")[0]["id"], "user")

    def test_a_message_to_an_ended_session_bounces_and_says_when(self):
        ids = self.ids
        a = self.live("s1", "alpha")
        self.beat("s1", "ended")
        with self.assertRaises(ids.IdError) as cm:
            ids.recipient(self.tmp, a["id"])
        e = cm.exception
        self.assertEqual((e.code, e.error), (410, "ended"))
        self.assertIn(ids.label(a), e.message)
        self.assertIn("nothing was sent", e.message)
        with self.assertRaises(ids.IdError) as cm:
            ids.recipient(self.tmp, "alpha")
        self.assertEqual(cm.exception.code, 404)

    def test_an_ambiguous_recipient_lists_the_candidate_ids(self):
        ids = self.ids
        a, b = self.live("s1", "atlas"), self.live("s2", "atlas")
        with self.assertRaises(ids.IdError) as cm:
            ids.recipient(self.tmp, "atlas")
        e = cm.exception
        self.assertEqual(e.code, 409)
        self.assertEqual({c["id"] for c in e.candidates}, {a["id"], b["id"]})
        self.assertIn(a["id"], e.message)
        self.assertIn(b["id"], e.message)
        self.assertIn("Send to the id", e.message)

    def test_an_unknown_recipient_suggests_close_matches(self):
        ids = self.ids
        a = self.live("s1", "atlas")
        self.live("s2", "hiroba-dev")
        with self.assertRaises(ids.IdError) as cm:
            ids.recipient(self.tmp, "atla")
        e = cm.exception
        self.assertEqual(e.code, 404)
        self.assertEqual([c["name"] for c in e.candidates], ["atlas"])
        self.assertIn("Close: atlas", e.message)
        with self.assertRaises(ids.IdError) as cm:
            ids.recipient(self.tmp, "zzzz")
        self.assertEqual((cm.exception.code, cm.exception.candidates), (404, []))
        # Past names are searched too: renamed away from "atlas", the session is still a close match for "atla".
        ids.ensure(self.tmp, "s1", name="beta")
        with self.assertRaises(ids.IdError) as cm:
            ids.recipient(self.tmp, "atla")
        self.assertEqual([c["id"] for c in cm.exception.candidates], [a["id"]])

    def test_a_recipient_is_never_minted(self):
        ids = self.ids
        with self.assertRaises(ids.IdError):
            ids.recipient(self.tmp, "nobody")
        self.assertEqual(ids.load(self.tmp)["sessions"], {})
        self.assertFalse((self.tmp / ".review" / "ids.json").exists())

    def test_a_scope_hides_the_sessions_outside_it_and_keeps_a_caller_to_its_own(self):
        # The hub's pairing.Scope on a hub with spaces: here a stand-in where a session's space is its owner.
        ids = self.ids

        class Scope:
            def __init__(s, home, spaces):
                s.home, s.spaces = home, spaces

            def sees(s, rec):  # (a record pinned to a space, as the hub pins them, else its owner)
                return (rec.get("space") or rec.get("owner")) in s.spaces

            def owns(s, rec):
                return (rec.get("space") or rec.get("owner")) == s.home
        work = self.live("w1", "acme", caller="dev:w")
        base = self.live("b1", "basic", caller="local")
        mine = Scope("local", {"local"})  # local sees and owns its own; dev:w's sessions are not there
        for raw in (work["id"], "acme"):
            with self.assertRaises(ids.IdError) as cm:
                ids.recipient(self.tmp, raw, scope=mine)
            self.assertEqual(cm.exception.code, 404)
            self.assertNotIn("acme" if raw != "acme" else work["id"], json.dumps(cm.exception.body()))
        with self.assertRaises(ids.IdError) as cm:
            ids.recipient(self.tmp, "acm", scope=mine)  # no close match from outside the view
        self.assertEqual(cm.exception.candidates, [])
        self.assertNotEqual(ids.actor(self.tmp, "acme", caller="local", scope=mine)["id"], work["id"])  # a new named one
        self.assertNotEqual(ids.actor(self.tmp, "x", sid="w1", caller="local", scope=mine)["id"], work["id"])
        with self.assertRaises(ids.IdError) as cm:  # its sid: taken, by whom it doesn't say
            ids.ensure(self.tmp, "w1", caller="local", scope=mine)
        self.assertEqual((cm.exception.code, cm.exception.message), (403, "that session id belongs to another machine"))
        # Seen but of another space: found, never acted as (local may act as anyone, so only the scope stops it).
        reads = Scope("dev:w", {"dev:w", "local"})
        self.assertEqual(ids.recipient(self.tmp, "basic", scope=reads)[0]["id"], base["id"])
        for call in (lambda: ids.actor(self.tmp, base["id"], caller="local", scope=Scope("x", {"x", "local"})),
                     lambda: ids.ensure(self.tmp, "b1", caller="local", scope=Scope("x", {"x", "local"}))):
            with self.assertRaises(ids.IdError) as cm:
                call()
            self.assertEqual(cm.exception.message, f"{base['id']} belongs to another space")
        # A record minted for a caller keeps its space; purged, its retired row does too.
        minted = ids.actor(self.tmp, "fresh", caller="dev:w", scope=reads)
        self.assertEqual(ids.get(self.tmp, minted["id"])["space"], "dev:w")
        ids.sweep(self.tmp, now=time.time() + 400 * 86400)
        rows = {r["id"]: r for r in ids._retired_rows(self.tmp)}
        self.assertEqual(rows[minted["id"]].get("space"), "dev:w")
        self.assertNotIn("space", rows[base["id"]])  # minted with no scope: none
        with self.assertRaises(ids.IdError) as cm:
            ids.actor(self.tmp, minted["id"], caller="local", mint=False, scope=mine)
        self.assertEqual(cm.exception.code, 404)
        with self.assertRaises(ids.IdError) as cm:
            ids.actor(self.tmp, minted["id"], caller="dev:w", mint=False, scope=reads)
        self.assertEqual(cm.exception.code, 410)
        # Without a scope, everything as before.
        with self.assertRaises(ids.IdError) as cm:
            ids.recipient(self.tmp, work["id"])
        self.assertEqual(cm.exception.code, 404)  # (purged by the sweep above: no session, with or without a scope)

    def test_leave_ends_a_hand_registered_session(self):
        ids = self.ids
        rec, _ = ids.ensure(self.tmp, "cli-1", kind="cli")
        ids.end(self.tmp, rec["id"])
        self.assertFalse(ids.is_live(self.tmp, ids.get(self.tmp, rec["id"])))
        with self.assertRaises(ids.IdError) as cm:
            ids.recipient(self.tmp, rec["id"])
        self.assertEqual(cm.exception.code, 410)

    def test_a_purged_session_drops_its_names_and_id_and_the_id_is_never_reissued(self):
        ids = self.ids
        now = int(time.time())
        rec, _ = ids.ensure(self.tmp, "c1", kind="cli", name="alpha", now=now - 4 * 86400)
        self.assertEqual(ids.sweep(self.tmp, now), 1)
        self.assertEqual(ids.load(self.tmp)["sessions"], {})
        self.assertIsNone(ids.get(self.tmp, rec["id"]))
        for who in (rec["id"], "alpha"):
            with self.assertRaises(ids.IdError) as cm:
                ids.recipient(self.tmp, who)
            self.assertEqual(cm.exception.code, 404)
        rows = [json.loads(l) for l in (self.tmp / ".review" / "ids-retired.jsonl").read_text().split("\n") if l]
        self.assertEqual(rows, [{"id": rec["id"]}])  # ids only, no names
        orig = ids.new_id
        chars = iter(list(rec["id"]) + list("p4m8"))
        ids.new_id = lambda taken, names: orig(taken, names, pick=lambda _s: next(chars))
        try:
            new, _ = ids.ensure(self.tmp, "c2", kind="cli")
        finally:
            ids.new_id = orig
        self.assertEqual(new["id"], "p4m8")

    def test_the_forget_window_is_a_parameter_clamped_to_one_to_365_days(self):
        ids = self.ids
        self.assertEqual(ids.window(None), 3 * 86400)
        self.assertEqual(ids.window(0), 86400)
        self.assertEqual(ids.window(9999), 365 * 86400)
        self.assertEqual(ids.window("x"), 3 * 86400)
        now = int(time.time())
        rec, _ = ids.ensure(self.tmp, "c1", kind="cli", now=now - 5 * 86400)
        self.assertFalse(ids.is_live(self.tmp, rec, now))
        self.assertTrue(ids.is_live(self.tmp, rec, now, forget_days=7))
        self.assertEqual(ids.sweep(self.tmp, now, forget_days=7), 0)
        self.assertEqual(ids.sweep(self.tmp, now, forget_days=4), 1)
        # With no window passed, the hub's setting on disk decides; a bad one falls back to the default.
        self.assertEqual(ids.window(None, self.tmp), 3 * 86400)
        (self.tmp / ".review" / "settings.json").write_text(json.dumps({"session_forget_days": 30}))
        self.assertEqual(ids.window(None, self.tmp), 30 * 86400)
        self.assertEqual(ids.window(7, self.tmp), 7 * 86400)
        self.beat("s1", ts=now - 10 * 86400)
        rec, _ = ids.ensure(self.tmp, "s1", now=now - 10 * 86400)
        self.assertTrue(ids.is_live(self.tmp, rec, now))   # local callers pass no forget_days
        (self.tmp / ".review" / "settings.json").write_text(json.dumps({"session_forget_days": "x"}))
        self.assertEqual(ids.window(None, self.tmp), 3 * 86400)

    def test_an_old_name_still_resolves_days_later_while_the_session_is_active(self):
        ids = self.ids
        now = int(time.time())
        t0 = now - 20 * 86400
        self.beat("s1", ts=now)
        a, _ = ids.ensure(self.tmp, "s1", name="alpha", now=t0)
        ids.ensure(self.tmp, "s1", name="beta", now=t0 + 10)
        ids.ensure(self.tmp, "s1", name="gamma", now=t0 + 20, forget_days=30)
        rec, via = ids.recipient(self.tmp, "alpha", now, forget_days=30)
        self.assertEqual((rec["id"], via), (a["id"], "was"))
        self.assertEqual(ids.actor(self.tmp, "beta", now=now, forget_days=30)["id"], a["id"])
        self.assertEqual(ids.was(ids.get(self.tmp, a["id"]), now), "")  # display only; resolution stays

    def test_the_current_name_of_one_session_beats_a_past_name_of_another(self):
        ids = self.ids
        old = self.live("s1", "alpha")
        ids.ensure(self.tmp, "s1", name="beta")
        self.assertEqual(ids.actor(self.tmp, "alpha")["id"], old["id"])  # until then the old name still finds it
        new = self.live("s2", "alpha")
        self.assertEqual(ids.recipient(self.tmp, "alpha")[0]["id"], new["id"])
        self.assertEqual(ids.actor(self.tmp, "alpha")["id"], new["id"])
        self.assertEqual(ids.recipient(self.tmp, old["id"])[0]["id"], old["id"])

    def test_two_sessions_with_the_same_past_name_are_ambiguous(self):
        ids = self.ids
        a, b = self.live("s1", "alpha"), self.live("s2", "alpha")
        ids.ensure(self.tmp, "s1", name="beta")
        ids.ensure(self.tmp, "s2", name="gamma")
        for call in (lambda: ids.recipient(self.tmp, "alpha"), lambda: ids.actor(self.tmp, "alpha")):
            with self.assertRaises(ids.IdError) as cm:
                call()
            e = cm.exception
            self.assertEqual(e.code, 409)
            self.assertEqual({c["id"] for c in e.candidates}, {a["id"], b["id"]})
            self.assertTrue(all("alpha" in c["names"] for c in e.candidates))
            self.assertIn("beta", e.message)

    def test_name_history_is_kept_in_full(self):
        ids = self.ids
        rec = None
        for n in range(12):
            rec, _ = ids.ensure(self.tmp, "s1", name=f"name-{n}", now=1000 + n)
        self.assertEqual(len(ids.names_of(rec)), 12)

    # ---- review findings ----

    def test_a_polling_tab_stays_live_though_its_heartbeat_is_old(self):
        ids = self.ids
        now = int(time.time())
        self.beat("s1", ts=now - 5 * 86400)
        rec, _ = ids.ensure(self.tmp, "s1", name="idle", now=now - 5 * 86400)
        self.assertFalse(ids.is_live(self.tmp, rec, now))
        ids.touch(self.tmp, rec["id"], now - 60)   # a wait poll stamps `seen`
        rec = ids.get(self.tmp, rec["id"])
        self.assertTrue(ids.is_live(self.tmp, rec, now))
        self.assertEqual(ids.recipient(self.tmp, rec["id"], now)[0]["id"], rec["id"])
        self.beat("s1", state="ended", ts=now - 60)
        self.assertFalse(ids.is_live(self.tmp, rec, now))

    def test_a_session_that_went_quiet_is_not_reported_as_ended_at_its_last_poll(self):
        ids = self.ids
        now = int(time.time())
        self.beat("s1", ts=now - 6 * 86400)
        rec, _ = ids.ensure(self.tmp, "s1", name="quiet", now=now - 6 * 86400)
        with self.assertRaises(ids.IdError) as cm:
            ids.recipient(self.tmp, rec["id"], now)
        self.assertEqual(cm.exception.code, 410)
        self.assertNotIn("ended at", cm.exception.message)
        self.assertIn("quiet", cm.exception.message)
        ids.end(self.tmp, rec["id"], now - 3600)
        with self.assertRaises(ids.IdError) as cm:
            ids.recipient(self.tmp, rec["id"], now)
        self.assertIn("ended at", cm.exception.message)

    def test_a_purged_or_id_shaped_token_never_comes_back_as_a_name(self):
        ids = self.ids
        now = int(time.time())
        rec, _ = ids.ensure(self.tmp, "s1", name="gone", now=now - 9 * 86400)
        ids.sweep(self.tmp, now)
        self.assertIsNone(ids.get(self.tmp, rec["id"]))
        with self.assertRaises(ids.IdError) as cm:
            ids.actor(self.tmp, rec["id"], now=now)
        self.assertEqual(cm.exception.code, 410)
        for mint in (True, False):
            with self.assertRaises(ids.IdError) as cm:
                ids.actor(self.tmp, "k7q2", mint=mint)    # id-shaped, never issued
            self.assertEqual(cm.exception.code, 404, mint)
        self.assertEqual(ids.actor(self.tmp, "beta2")["kind"], "name")   # a name, not an id
        self.assertEqual(ids.actor(self.tmp, "coordinator")["name"], "coordinator")
        self.assertFalse(ids.is_id("k7q2\n"))
        self.assertEqual(len(ids.load(self.tmp)["sessions"]), 2)

    def test_concurrent_first_use_of_a_name_mints_one_session(self):
        ids = self.ids
        got, errs = [], []
        gate = threading.Barrier(8)

        def go():
            gate.wait()
            try:
                got.append(ids.actor(self.tmp, "coordinator")["id"])
            except Exception as e:  # pragma: no cover
                errs.append(e)
        ts = [threading.Thread(target=go) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errs, [])
        self.assertEqual(len(set(got)), 1)
        self.assertEqual(len([r for r in ids.load(self.tmp)["sessions"].values() if r["kind"] == "name"]), 1)

    def test_the_named_check_is_repeated_inside_the_transaction(self):
        ids = self.ids
        real, calls, other = ids._named, [], []

        def racy(root, data, *a, **kw):
            if not calls:  # the unlocked look finds nothing; then another process mints the name
                calls.append(1)
                out = real(root, data, *a, **kw)
                with ids._txn(root) as d:
                    other.append(ids._mint(root, d, None, int(time.time()), sid="coordinator", host="", kind="name",
                                           name="coordinator", owner="local")["id"])
                return out
            return real(root, data, *a, **kw)
        with unittest.mock.patch.object(ids, "_named", racy):
            got = ids.actor(self.tmp, "coordinator")
        self.assertEqual(got["id"], other[0])
        self.assertEqual(len(ids.load(self.tmp)["sessions"]), 1)

    def test_reading_never_writes_an_alias_or_folds_a_named_session(self):
        ids = self.ids
        host = self.live("s1", "alpha")
        named = ids.actor(self.tmp, "coordinator")
        before = (self.tmp / ".review" / "ids.json").read_text()
        got = ids.actor(self.tmp, "coordinator", sid="s1", mint=False, touch=False)
        self.assertEqual(got["id"], host["id"])  # the sid wins, but nothing is recorded
        self.assertEqual((self.tmp / ".review" / "ids.json").read_text(), before)
        self.assertNotIn("coordinator", ids.names_of(ids.get(self.tmp, host["id"])))
        self.assertFalse(ids.get(self.tmp, named["id"]).get("merged"))
        ids.actor(self.tmp, "coordinator", sid="s1")   # a keyed, writing call may
        self.assertIn("coordinator", ids.names_of(ids.get(self.tmp, host["id"])))
        self.assertEqual(ids.load(self.tmp)["sessions"][named["id"]]["merged"], host["id"])

    def test_ending_a_folded_id_logs_no_end_for_its_survivor(self):
        import sessionlog
        ids = self.ids
        host = self.live("s1", "alpha")
        named = ids.actor(self.tmp, "coordinator")
        ids.actor(self.tmp, "coordinator", sid="s1")
        reg = json.loads((self.tmp / ".review" / "ids.json").read_text())
        self.assertEqual(reg["sessions"][named["id"]]["merged"], host["id"])
        reg["sessions"][named["id"]].pop("ended", None)   # folded, and not itself marked ended
        (self.tmp / ".review" / "ids.json").write_text(json.dumps(reg))
        ids.end(self.tmp, named["id"], now=100)
        self.assertEqual([e for e in sessionlog.tail(self.tmp, {host["id"], named["id"]}) if e["t"] == "end"], [])
        self.assertFalse((self.tmp / ".sessions" / "log" / f"{named['id']}.jsonl").exists())
        ids.end(self.tmp, host["id"], now=200)   # the survivor's own end is still written, once
        ids.end(self.tmp, host["id"], now=300)
        self.assertEqual([e["ts"] for e in sessionlog.tail(self.tmp, {host["id"]}) if e["t"] == "end"], [200])

    def test_a_folded_record_is_not_purged_while_its_survivor_is_live(self):
        ids = self.ids
        now = int(time.time())
        host = self.live("s1", "alpha")
        named = ids.actor(self.tmp, "coordinator")
        ids.actor(self.tmp, "coordinator", sid="s1")
        self.assertEqual(ids.get(self.tmp, named["id"])["id"], host["id"])
        self.beat("s1", ts=now + 3 * 86400 + 80000)    # the host session is still beating
        ids.sweep(self.tmp, now + 4 * 86400)
        self.assertIn(named["id"], ids.load(self.tmp)["sessions"])
        self.assertEqual(ids.get(self.tmp, named["id"])["id"], host["id"])
        ids.sweep(self.tmp, now + 9 * 86400)    # the survivor goes quiet: both go
        self.assertNotIn(named["id"], ids.load(self.tmp)["sessions"])
        self.assertNotIn(host["id"], ids.load(self.tmp)["sessions"])

    def test_a_non_string_owner_matches_nobody(self):
        ids = self.ids
        for owner in (None, 5, ["local"], {"a": 1}):
            self.assertFalse(ids.may_act({"owner": owner}, "local"), owner)
            self.assertFalse(ids.may_act({"owner": owner}, "shared"), owner)

    def test_sids_are_ascii_only_and_must_match_whole(self):
        ids = self.ids
        for bad in ("abc\n", "caf\u00e9", "\u0663\u0662", "a b", ""):
            with self.assertRaises(ids.IdError) as cm:
                ids.ensure(self.tmp, bad)
            self.assertEqual(cm.exception.code, 400, repr(bad))

    def test_the_lock_file_is_private_and_a_stale_lock_taken_by_a_third_process_is_left_alone(self):
        ids = self.ids
        lock = self.tmp / ".review" / "ids.lock"
        seen = []
        real = ids.os.open

        def spy(path, flags, mode=0o777, **kw):
            seen.append(mode)
            return real(path, flags, mode, **kw)
        with unittest.mock.patch.object(ids.os, "open", spy):
            ids.ensure(self.tmp, "s1")
        self.assertIn(0o600, seen)
        lock.write_text("")
        old = time.time() - 60
        os.utime(lock, (old, old))
        real_stat = ids.os.stat
        n = []

        def swap(path, *a, **kw):
            out = real_stat(path, *a, **kw)
            if str(path) == str(lock) and not n:
                n.append(1)                 # between the two looks, a third process takes the lock
                lock.unlink()
                lock.write_text("")
            return out
        with unittest.mock.patch.object(ids.os, "stat", swap):
            self.assertFalse(ids._break_stale(lock))
        self.assertTrue(lock.exists())

    def test_public_carries_the_reported_details_and_defaults_the_agent_to_the_host_kind(self):
        import sessionlog
        ids = self.ids
        rec = self.live("s1", "alpha", kind="codex")
        pub = ids.public(self.tmp, rec)
        self.assertEqual((pub["agent"], pub["model"], pub["effort"], pub["mode"], pub["agent_version"], pub["client"]),
                         ("codex", "", "", "", "", ""))
        sessionlog.update_meta(self.tmp, rec["id"], {"agent": "omp", "model": "m", "os": "Darwin", "via": "hook"})
        pub = ids.public(self.tmp, rec)
        self.assertEqual((pub["agent"], pub["model"]), ("omp", "m"))
        self.assertNotIn("os", pub)
        self.assertNotIn("via", pub)
        named = ids.actor(self.tmp, "solo", caller="local")
        self.assertEqual(ids.public(self.tmp, named)["agent"], "")   # a named session has no host kind
        (self.tmp / ".sessions" / "meta" / f"{rec['id']}.json").write_text('{"model": ["x"], "agent": 5}')
        pub = ids.public(self.tmp, rec)
        self.assertEqual((pub["agent"], pub["model"]), ("codex", ""))   # a hand-edited file cannot break the record

class SessionLogTest(unittest.TestCase):
    """sessionlog.py: the per-session event log and meta file the session pages read."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        sys.path.insert(0, str(SERVER))
        self.addCleanup(sys.path.remove, str(SERVER))
        import sessionlog
        self.sl = importlib.reload(sessionlog)

    def lines(self, i="k7q2"):
        return (self.tmp / ".sessions" / "log" / f"{i}.jsonl").read_text().splitlines()

    def test_an_event_is_one_json_line_and_the_tail_reads_it_back_oldest_first(self):
        sl = self.sl
        self.assertTrue(sl.append(self.tmp, "k7q2", "task", now=100, text="fix the build"))
        self.assertTrue(sl.append(self.tmp, "k7q2", "claim", now=101, card="a/b.md"))
        self.assertEqual(self.lines()[0], '{"t":"task","ts":100,"text":"fix the build"}')
        self.assertEqual([e["t"] for e in sl.tail(self.tmp, "k7q2")], ["task", "claim"])
        self.assertEqual([e["t"] for e in sl.tail(self.tmp, "k7q2", limit=1)], ["claim"])
        self.assertEqual(sl.tail(self.tmp, "p4m8"), [])   # no log, no events, no error

    def test_the_tail_is_by_time_across_folded_ids_and_within_one_log_with_no_repeats(self):
        sl = self.sl
        for ts, t in ((10, "start"), (30, "task"), (50, "point")):
            sl.append(self.tmp, "k7q2", t, now=ts)
        for ts, t in ((20, "start"), (40, "claim"), (60, "end")):
            sl.append(self.tmp, "p4m8", t, now=ts)
        sl.append(self.tmp, "k7q2", "blocker", now=5)   # written late, stamped early
        got = sl.tail(self.tmp, ["p4m8", "k7q2"])
        self.assertEqual([e["ts"] for e in got], [5, 10, 20, 30, 40, 50, 60])
        self.assertEqual(len({json.dumps(e, sort_keys=True) for e in got}), len(got))
        self.assertEqual([e["ts"] for e in sl.tail(self.tmp, "k7q2")], [5, 10, 30, 50])   # one id too
        self.assertEqual([e["ts"] for e in sl.tail(self.tmp, ["k7q2", "p4m8"], limit=2)], [50, 60])

    def test_a_summary_replaces_the_last_logs_one_event_and_is_capped(self):
        sl = self.sl
        self.assertTrue(sl.set_summary(self.tmp, "k7q2", "first\x00 one", now=10))
        self.assertFalse(sl.set_summary(self.tmp, "k7q2", "first  one", now=11))   # unchanged: no event, no new time
        self.assertTrue(sl.set_summary(self.tmp, "k7q2", "é" + "x" * 900, now=20))
        self.assertFalse(sl.set_summary(self.tmp, "k7q2", "   ", now=21))
        self.assertFalse(sl.set_summary(self.tmp, "../x", "t"))
        m = sl.get_meta(self.tmp, "k7q2")
        self.assertEqual((len(m["summary"]), m["summary_ts"]), (sl.SUMMARY_MAX, 20))
        self.assertTrue(m["summary"].startswith("éx"))
        self.assertEqual([e["t"] for e in sl.tail(self.tmp, "k7q2")], ["summary", "summary"])

    def test_a_bad_id_or_type_writes_nothing_and_cannot_leave_the_folder(self):
        sl = self.sl
        for bad in ("../x", "a/b", "", "K7Q2", "abc", "k7q2k7q2", None, 5):
            self.assertFalse(sl.append(self.tmp, bad, "task"), bad)
        self.assertFalse(sl.append(self.tmp, "k7q2", "Bad Type"))
        self.assertFalse(sl.append(self.tmp, "k7q2", "x" * 17))
        self.assertFalse((self.tmp / ".sessions").exists())

    def test_a_line_is_capped_and_a_caller_cannot_overwrite_the_type_or_time(self):
        sl = self.sl
        sl.append(self.tmp, "k7q2", "task", now=5, ts=999, t="end", text="x" * 5000, other="y" * 5000,
                  nested={"a": 1}, ok=3)
        raw = (self.tmp / ".sessions" / "log" / "k7q2.jsonl").read_bytes()
        self.assertLessEqual(len(raw), sl.MAX_LINE)
        ev = json.loads(raw)
        self.assertEqual((ev["t"], ev["ts"], ev["ok"]), ("task", 5, 3))
        self.assertNotIn("nested", ev)
        self.assertLessEqual(len(ev["text"]), sl.FIELD_MAX)

    def test_the_tail_skips_a_cut_first_line_and_a_garbled_one(self):
        sl = self.sl
        for n in range(300):
            sl.append(self.tmp, "k7q2", "point", now=n, text="p%03d" % n + "." * 60)
        p = self.tmp / ".sessions" / "log" / "k7q2.jsonl"
        with open(p, "ab") as f:
            f.write(b"not json\n[1]\n")
        got = sl.tail(self.tmp, "k7q2", max_bytes=4096)
        self.assertTrue(0 < len(got) < 300)
        self.assertEqual(got[-1]["text"][:4], "p299")
        self.assertTrue(all(e["text"].startswith("p") for e in got))   # nothing half-read came through

    def test_the_log_is_trimmed_to_its_newest_half_with_a_trimmed_line_first(self):
        sl = self.sl
        for n in range(sl.MAX_EVENTS + 1):
            sl.append(self.tmp, "k7q2", "point", now=n)
        rows = [json.loads(r) for r in self.lines()]
        self.assertEqual(rows[0]["t"], "trimmed")
        self.assertLessEqual(len(rows), sl.MAX_EVENTS // 2 + 2)
        self.assertEqual(rows[-1]["ts"], sl.MAX_EVENTS)
        self.assertEqual(rows[0]["dropped"] + len(rows) - 1, sl.MAX_EVENTS + 1)
        sl.trim(self.tmp, "k7q2")                       # within the caps: nothing happens
        self.assertEqual(len(self.lines()), len(rows))

    def test_the_log_is_trimmed_by_size_and_dropped_counts_add_up_across_trims(self):
        sl = self.sl
        total = 0
        for n in range(1200):
            total += sl.append(self.tmp, "k7q2", "point", now=n, text="z" * 190)
        p = self.tmp / ".sessions" / "log" / "k7q2.jsonl"
        self.assertLessEqual(p.stat().st_size, sl.MAX_BYTES)
        rows = [json.loads(r) for r in self.lines()]
        self.assertEqual(rows[0]["t"], "trimmed")
        self.assertEqual(sum(1 for r in rows if r["t"] != "trimmed") + rows[0]["dropped"], total)
        self.assertEqual(sum(1 for r in rows if r["t"] == "trimmed"), 1)   # an old marker is folded in

    def test_an_event_field_loses_its_unprintable_characters(self):
        sl = self.sl
        sl.append(self.tmp, "k7q2", "task", now=1, text="a\x00b\u202ec\x1b[31md\ne\u3042")
        self.assertEqual(sl.tail(self.tmp, "k7q2")[0]["text"], "abc[31mde\u3042")

    def test_an_append_that_meets_a_trim_in_another_thread_is_not_lost(self):
        sl = self.sl
        p = sl.log_path(self.tmp, "k7q2")
        p.parent.mkdir(parents=True)
        p.write_bytes(b"".join(b'{"t":"point","ts":%d}\n' % n for n in range(sl.MAX_EVENTS + 500)))
        real, started = sl._rows, []

        def rows_then_an_append(path):
            got = real(path)
            if not started:   # the moment a trim has read the log and not yet replaced it
                t = threading.Thread(target=sl.append, args=(self.tmp, "k7q2", "task"), kwargs={"now": 99999, "text": "late"})
                started.append(t)
                t.start()
                t.join(0.5)   # with the lock the append waits here; without it, it is done by now
            return got

        with unittest.mock.patch.object(sl, "_rows", rows_then_an_append):
            self.assertGreater(sl.trim(self.tmp, "k7q2"), 0)
        started[0].join(5)
        self.assertIn("late", [e.get("text") for e in sl.tail(self.tmp, "k7q2")])

    def test_a_normal_append_reads_nothing_before_the_log_needs_a_trim(self):
        sl = self.sl
        reads = []
        real = sl._rows
        sl._COUNTS.clear()
        with unittest.mock.patch.object(sl, "_rows", lambda path: reads.append(path) or real(path)):
            for n in range(3 * sl.MAX_EVENTS):
                sl.append(self.tmp, "k7q2", "point", now=n)
        self.assertLessEqual(len(reads), 6)   # one count when the log passes _COUNT_AT, one read per trim
        rows = [json.loads(r) for r in self.lines()]
        self.assertLessEqual(len(rows), sl.MAX_EVENTS)
        self.assertEqual(rows[-1]["ts"], 3 * sl.MAX_EVENTS - 1)
        self.assertEqual(rows[0]["t"], "trimmed")

    def test_clean_keeps_a_short_safe_label_and_nothing_else(self):
        c = self.sl.clean
        self.assertEqual(c("claude-fable-5-2", 80), "claude-fable-5-2")
        self.assertEqual(c("  Darwin   arm64\n", 32), "Darwin arm64")
        self.assertEqual(c("<img src=x onerror=1>&\"'`${HOME}", 80), "img srcx onerror1HOME")
        self.assertEqual(c("a\x00b\u202ec\u3042", 80), "abc")
        self.assertEqual(c("x" * 100, 16), "x" * 16)
        self.assertEqual(c("ab  ", 2), "ab")
        for bad in (None, True, ["a"], {"a": 1}, b"x"):
            self.assertEqual(c(bad, 10), "")
        self.assertEqual(c(2, 10), "2")

    def test_clean_fields_reads_only_the_named_details_and_drops_empty_ones(self):
        got = self.sl.clean_fields({"agent": "omp", "model": "m" * 200, "effort": "", "mode": None,
                                    "via": "root", "last_prompt": "secret", "env": {"A": "b"}, "os": "Darwin arm64"})
        self.assertEqual(got, {"agent": "omp", "model": "m" * 80, "os": "Darwin arm64"})
        self.assertEqual(self.sl.clean_fields({"via": "hook"}), {"via": "hook"})
        self.assertEqual(self.sl.clean_fields("nope"), {})

    def test_meta_merges_details_never_clears_and_writes_only_on_change(self):
        sl = self.sl
        sl.update_meta(self.tmp, "k7q2", {"model": "claude-a", "effort": "high"}, now=1)
        m = sl.meta_path(self.tmp, "k7q2")
        stamp = m.stat().st_mtime_ns
        sl.update_meta(self.tmp, "k7q2", {"model": "claude-a"}, now=2)
        self.assertEqual(m.stat().st_mtime_ns, stamp)
        sl.update_meta(self.tmp, "k7q2", {"model": "", "mode": "never"}, now=3)
        self.assertEqual(sl.get_meta(self.tmp, "k7q2"), {"model": "claude-a", "effort": "high", "mode": "never", "via_model": "self", "via_effort": "self", "via_mode": "self"})
        self.assertEqual(sl.get_meta(self.tmp, "p4m8"), {})
        self.assertEqual(sl.update_meta(self.tmp, "../x", {"model": "a"}), {})

    def test_a_model_change_is_an_event_but_the_first_report_is_not(self):
        sl = self.sl
        sl.update_meta(self.tmp, "k7q2", {"model": "claude-a"}, now=10)
        self.assertEqual(sl.tail(self.tmp, "k7q2"), [])
        sl.update_meta(self.tmp, "k7q2", {"model": "claude-b"}, now=20)
        self.assertEqual(sl.tail(self.tmp, "k7q2"), [{"t": "model", "ts": 20, "from": "claude-a", "to": "claude-b"}])
        sl.update_meta(self.tmp, "k7q2", {"model": "claude-b"}, now=30)
        self.assertEqual(len(sl.tail(self.tmp, "k7q2")), 1)

    def test_a_self_report_fills_blanks_but_never_replaces_what_a_hook_reported(self):
        sl = self.sl
        sl.update_meta(self.tmp, "k7q2", {"model": "claude-a", "via": "hook"})
        # A report with no via, or one the hub doesn't know, counts as self too.
        for body in ({"model": "guess"}, {"model": "guess", "via": "root"}, {"model": "guess", "via": ""}):
            sl.update_meta(self.tmp, "k7q2", body)
            self.assertEqual(sl.get_meta(self.tmp, "k7q2")["model"], "claude-a", body)
        sl.update_meta(self.tmp, "k7q2", {"mode": "plan"})  # a blank filled with no via is tagged self
        self.assertEqual(sl.field_via(sl.get_meta(self.tmp, "k7q2"), "mode"), "self")
        sl.update_meta(self.tmp, "k7q2", {"model": "guess", "effort": "low", "via": "self"})
        self.assertEqual(sl.get_meta(self.tmp, "k7q2"), {"model": "claude-a", "effort": "low", "mode": "plan",
                                                         "via_model": "hook", "via_effort": "self", "via_mode": "self"})
        sl.update_meta(self.tmp, "k7q2", {"model": "claude-b", "via": "hook"})
        self.assertEqual(sl.get_meta(self.tmp, "k7q2")["model"], "claude-b")
        self.assertEqual(sl.tail(self.tmp, "k7q2")[-1]["to"], "claude-b")

    def test_provenance_is_kept_per_field_and_the_old_single_via_is_still_read(self):
        sl = self.sl
        sl.update_meta(self.tmp, "k7q2", {"model": "claude-a", "via": "hook"})
        sl.update_meta(self.tmp, "k7q2", {"effort": "low", "via": "self"})   # a self-filled field after a hook report
        m = sl.get_meta(self.tmp, "k7q2")
        self.assertEqual([sl.field_via(m, k) for k in ("model", "effort", "mode")], ["hook", "self", ""])
        old = {"model": "m", "effort": "e", "via": "self"}                   # written before per-field provenance
        self.assertEqual([sl.field_via(old, k) for k in ("model", "effort", "mode")], ["self", "self", ""])
        sl.meta_path(self.tmp, "p4m8").parent.mkdir(parents=True, exist_ok=True)
        sl.meta_path(self.tmp, "p4m8").write_text(json.dumps({"model": "from-hook", "via": "hook"}))
        sl.update_meta(self.tmp, "p4m8", {"model": "guess", "effort": "x", "via": "self"})
        m = sl.get_meta(self.tmp, "p4m8")
        self.assertEqual((m["model"], m["effort"], sl.field_via(m, "effort")), ("from-hook", "x", "self"))

    def test_counters_accumulate_beside_the_details(self):
        sl = self.sl
        sl.update_meta(self.tmp, "k7q2", {"model": "claude-a"})
        sl.bump(self.tmp, "k7q2", "posted")
        sl.bump(self.tmp, "k7q2", "posted", 2)
        sl.bump(self.tmp, "k7q2", "bogus")
        sl.update_meta(self.tmp, "k7q2", {"effort": "high"})
        self.assertEqual(sl.get_meta(self.tmp, "k7q2")["counts"], {"posted": 3})
        self.assertEqual(sl.get_meta(self.tmp, "k7q2")["model"], "claude-a")

    def test_purge_removes_both_files_and_only_for_the_ids_given(self):
        sl = self.sl
        for i in ("k7q2", "p4m8"):
            sl.append(self.tmp, i, "task")
            sl.update_meta(self.tmp, i, {"model": "m"})
        self.assertEqual(sl.purge(self.tmp, {"k7q2"}), 2)
        self.assertEqual((sl.tail(self.tmp, "k7q2"), sl.get_meta(self.tmp, "k7q2")), ([], {}))
        self.assertEqual(len(sl.tail(self.tmp, "p4m8")), 1)
        self.assertEqual(sl.purge(self.tmp, ["k7q2", "../x"]), 0)

    def test_the_session_files_stay_out_of_the_heartbeat_glob(self):
        sl = self.sl
        sl.append(self.tmp, "k7q2", "task")
        sl.update_meta(self.tmp, "k7q2", {"model": "m"})
        self.assertEqual(list((self.tmp / ".sessions").glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
