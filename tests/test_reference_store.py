"""The reference store's behaviour, run against every backend.

MemoryStore and SqliteStore always run. PgStore runs when HIROBA_TEST_DATABASE_URL points at a throwaway
database (its tables are dropped before every test) and psycopg is importable; otherwise it's skipped.
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1] / "skills" / "hiroba" / "server"
sys.path.insert(0, str(SERVER))
import ref  # noqa: E402

DEFAULTS = SERVER / "default_rules.json"
PG_URL = os.environ.get("HIROBA_TEST_DATABASE_URL", "")


class DefaultRulesTest(unittest.TestCase):
    def test_skill_md_carries_each_default_rule_verbatim(self):
        # The JSON is the one source; SKILL.md is the copy agents read. A reworded body in one place fails here.
        skill = (SERVER.parent / "SKILL.md").read_text(encoding="utf-8")
        rules = json.loads(DEFAULTS.read_text(encoding="utf-8"))
        self.assertEqual(len(rules), 3)
        for r in rules:
            self.assertEqual(set(r), {"id", "title", "body"})
            ref.check_entry("rule", r["title"], r["body"], {})
            self.assertIn(r["body"], skill, r["id"])
            self.assertIn(f"rule/{r['id']}", skill)
        # The findings rule sends findings to findings/, and keeps decisions/ for a choice made now.
        body = next(r["body"] for r in rules if r["id"] == "findings-go-on-a-card")
        self.assertIn("a card in `findings/`", body)
        self.assertIn("`decisions/` is only for a choice the user must make now", body)
        self.assertNotIn("inbox card (decisions/)", body)


class StoreContract:
    def store(self):
        raise NotImplementedError

    def setUp(self):
        self.st = self.store()

    def test_create_update_and_version_conflicts(self):
        e = self.st.put("fact", "m4-pro-claims", "Claim it first", "Use a TTL.", {"area": "machines"}, {"by": "pi-agent"})
        self.assertEqual((e["version"], e["title"], e["fields"], e["source"]), (1, "Claim it first", {"area": "machines"}, {"by": "pi-agent"}))
        with self.assertRaises(ref.RefError) as cm:
            self.st.put("fact", "m4-pro-claims", "again")
        self.assertEqual(cm.exception.code, 409)
        with self.assertRaises(ref.RefError):
            self.st.put("fact", "m4-pro-claims", "again", version=5)
        with self.assertRaises(ref.RefError):
            self.st.put("fact", "new-one", "t", version=3)  # a version for something that doesn't exist
        e = self.st.put("fact", "m4-pro-claims", "Claim the M4 Pro first", "Use a TTL and a note.", version=1)
        self.assertEqual(e["version"], 2)
        self.assertEqual(self.st.put("fact", "m4-pro-claims", "forced", force=True)["version"], 3)
        self.assertEqual([h["version"] for h in self.st.versions("fact", "m4-pro-claims")], [2, 1])
        self.assertEqual(self.st.versions("fact", "m4-pro-claims")[1]["title"], "Claim it first")
        self.assertIsNone(self.st.get("fact", "nope"))

    def test_bad_entries_and_secrets_are_refused(self):
        for args in (("bogus", "x", "t"), ("fact", "x", ""), ("fact", "x", "t" * 300), ("fact", "x", "t", "b" * 9000)):
            with self.assertRaises(ref.RefError, msg=args) as cm:
                self.st.put(*args)
            self.assertEqual(cm.exception.code, 400)
        for secret in ("-----BEGIN OPENSSH PRIVATE KEY-----", "sk-ant-" + "x" * 30, "xoxb-1234567890-abc",
                       "AKIA" + "A" * 16, "https://me:pw123456@example.com/x", "api_key: 0123456789abcdef"):
            with self.assertRaises(ref.RefError, msg=secret) as cm:
                self.st.put("fact", "x", "t", f"the key is {secret}")
            self.assertEqual(cm.exception.code, 422)
        with self.assertRaises(ref.RefError):
            self.st.put("fact", "x", "t", "", {"note": "token=" + "z" * 20})
        # Talking about secrets is fine; holding one isn't.
        self.st.put("fact", "where-keys-live", "Deploy keys", "The token lives in ~/.config/hiroba/config.json (mode 600).")

    def test_search_ranks_and_hides_retired(self):
        self.st.put("machine", "m4-pro", "M4 Pro (build-mac)", "48 GB, runs phone builds and model races.")
        self.st.put("fact", "m4-pro-claims", "Claim machines/m4-pro before heavy jobs", "TTL and a note; release after.")
        self.st.put("fact", "go-card-titles", "Go card titles start with a letter", "POST /api/draft refuses '[go]'.")
        self.st.put("term", "track-d", "Track D", "ChatApp settings view, on the M4 Pro with Qwen3-Coder.", state="retired")
        refs = [h["ref"] for h in self.st.search("m4 pro")]
        self.assertEqual(set(refs[:2]), {"machine/m4-pro", "fact/m4-pro-claims"})
        self.assertNotIn("term/track-d", refs)
        self.assertIn("term/track-d", [h["ref"] for h in self.st.search("qwen3", include_retired=True)])
        self.assertEqual([h["ref"] for h in self.st.search("card", kind="fact")], ["fact/go-card-titles"])
        self.assertEqual(self.st.search("zebra"), [])
        hit = self.st.search("release")[0]
        self.assertEqual(hit["ref"], "fact/m4-pro-claims")
        self.assertIn("release", hit["snippet"])
        self.assertEqual(len(self.st.search("")), 3)  # no query: everything active, newest first

    def test_links_need_both_ends_and_go_with_them(self):
        self.st.put("project", "webapp", "webapp")
        with self.assertRaises(ref.RefError) as cm:
            self.st.link("project/webapp", "runs-on", "machine/m4-pro")
        self.assertEqual(cm.exception.code, 404)
        self.st.put("machine", "m4-pro", "M4 Pro")
        self.st.link("project/webapp", "runs-on", "machine/m4-pro", {"by": "a"})
        self.st.link("project/webapp", "runs-on", "machine/m4-pro", {"by": "b"})  # same link again: no duplicate
        self.assertEqual([(l["from"], l["rel"], l["to"]) for l in self.st.get("machine", "m4-pro")["links"]],
                         [("project/webapp", "runs-on", "machine/m4-pro")])
        self.assertTrue(self.st.unlink("project/webapp", "runs-on", "machine/m4-pro"))
        self.assertFalse(self.st.unlink("project/webapp", "runs-on", "machine/m4-pro"))

    def test_verify_and_index(self):
        with self.assertRaises(ref.RefError):
            self.st.verify("fact", "nope")
        self.st.put("fact", "a", "A")
        self.st.put("fact", "b", "B")
        self.st.put("rule", "c", "C")
        self.st.put("fact", "d", "D", state="retired")
        self.assertFalse(self.st.verify("fact", "a")["unverified"])
        ix = self.st.index()
        self.assertEqual(ix["counts"], {"fact": 2, "rule": 1})
        self.assertEqual({e["ref"] for e in ix["entries"]}, {"fact/a", "fact/b", "rule/c"})


    def test_default_rules_seed_once_and_never_overwrite(self):
        rules = json.loads(DEFAULTS.read_text(encoding="utf-8"))
        self.assertEqual(ref.seed_defaults(self.st, rules), 3)
        r = self.st.get("rule", "check-recipient-session-exists")
        self.assertEqual((r["source"], r["version"], r["state"]), ({"by": "hiroba", "default": True}, 1, "active"))
        self.assertEqual(ref.seed_defaults(self.st, rules), 0)  # every start runs it: nothing changes the second time
        self.assertEqual(self.st.get("rule", rules[0]["id"])["version"], 1)
        # The user edits one and retires another: neither comes back or changes on the next start.
        mine = self.st.put("rule", rules[0]["id"], "Mine", "My wording.", source={"by": "user", "via": "reference page"}, force=True)
        self.st.put("rule", rules[1]["id"], rules[1]["title"], rules[1]["body"], source={"by": "user"}, state="retired", force=True)
        self.assertEqual(ref.seed_defaults(self.st, rules), 0)
        self.assertEqual((self.st.get("rule", rules[0]["id"])["body"], self.st.get("rule", rules[0]["id"])["version"]), ("My wording.", mine["version"]))
        self.assertEqual(self.st.get("rule", rules[1]["id"])["state"], "retired")

    def test_a_rule_the_user_already_has_is_untouched_by_seeding(self):
        rules = json.loads(DEFAULTS.read_text(encoding="utf-8"))
        self.st.put("rule", "check-recipient-session-exists", "Their title", "Their body.", source={"by": "user", "via": "card"})
        self.assertEqual(ref.seed_defaults(self.st, rules), 2)
        e = self.st.get("rule", "check-recipient-session-exists")
        self.assertEqual((e["title"], e["body"], e["source"]["by"], e["version"]), ("Their title", "Their body.", "user", 1))


class MemoryStoreTest(StoreContract, unittest.TestCase):
    def store(self):
        return ref.MemoryStore()


class SqliteStoreTest(StoreContract, unittest.TestCase):
    def store(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        return ref.open_store("sqlite", self.dir)

    def test_the_default_file_is_private_and_survives_a_restart(self):
        self.st.put("fact", "kept", "Kept", "body", {"a": 1})
        path = Path(self.dir) / ".review" / "reference.sqlite3"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        again = ref.open_store("sqlite", self.dir)
        self.assertEqual((again.get("fact", "kept")["title"], again.get("fact", "kept")["fields"]), ("Kept", {"a": 1}))

    def test_concurrent_writers_get_a_conflict_not_a_lost_update(self):
        self.st.put("fact", "race", "v1")
        results = []

        def write(n):
            try:
                results.append(self.st.put("fact", "race", f"w{n}", version=1)["version"])
            except ref.RefError as e:
                results.append(e.code)

        ts = [threading.Thread(target=write, args=(n,)) for n in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(sorted(results), [2] + [409] * 7)

    def test_off_and_unset_mean_no_store(self):
        self.assertIsNone(ref.open_store("off", self.dir))
        self.assertIsNone(ref.open_store("", self.dir))


@unittest.skipUnless(PG_URL, "set HIROBA_TEST_DATABASE_URL to a throwaway database to run these")
class PgStoreTest(StoreContract, unittest.TestCase):
    def store(self):
        import psycopg
        with psycopg.connect(PG_URL, autocommit=True) as c:
            c.execute("DROP TABLE IF EXISTS ref_links, ref_history, ref_entries, ref_schema CASCADE")
        st = ref.PgStore(PG_URL)
        self.assertTrue(st.trgm, "pg_trgm should be creatable by the database owner")
        return st

    def test_fuzzy_ids(self):
        self.st.put("machine", "m4-pro", "M4 Pro")
        self.assertEqual(self.st.search("m4pro")[0]["ref"], "machine/m4-pro")

    def test_schema_setup_is_repeatable(self):
        self.st.put("fact", "kept", "Kept")
        again = ref.PgStore(PG_URL)  # a restart runs the setup again over existing tables
        self.assertEqual(again.get("fact", "kept")["title"], "Kept")


if __name__ == "__main__":
    unittest.main()
