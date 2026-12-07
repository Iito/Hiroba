"""The reference store's behaviour, run against every backend.

MemoryStore and SqliteStore always run. PgStore runs when HIROBA_TEST_DATABASE_URL points at a throwaway
database (its tables are dropped before every test) and psycopg is importable; otherwise it's skipped.
"""
import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SERVER = Path(__file__).resolve().parents[1] / "skills" / "hiroba" / "server"
os.environ["HIROBA_KEYSTORE"] = "off"  # never this machine's secret store: board.py's key lookup leaves it out
sys.path.insert(0, str(SERVER))
import ref  # noqa: E402
import time  # noqa: E402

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


LONG_PROSE = " ".join(f"filler{i % 40}" for i in range(1500))
# One synthetic reference: every store must rank it the same way, to the entry (RankingContract.test_parity...).
# Each row: kind, id, title, body, fields, state. Row i is stamped updated_at = T0 + i minutes, so later rows are newer.
RANKING_FIXTURE = [
    ("machine", "build-box", "Build box (M4 Pro)", "48 GB. Runs phone builds and model races. Claim it first.", {"host": "build-box.local"}, "active"),
    ("machine", "jerry", "jerry, the Raspberry Pi", "Hosts the hub on port 8790. SSH as pi.", {"host": "192.168.1.33"}, "active"),
    ("machine", "old-laptop", "Old laptop", "Retired from builds.", {}, "retired"),
    ("rule", "commit-dates-outside-business-hours", "Commit dates fall outside business hours",
     "Weekdays 10:00-19:00 are business hours. Set the author and committer dates outside them.", {}, "active"),
    ("rule", "public-text-says-i", "Public text says I", "READMEs, PRs and issues say I, not we.", {}, "active"),
    ("rule", "claim-build-box", "Claim the build box before heavy jobs", "board.py claim build-box with a TTL; release it after.", {}, "active"),
    ("rule", "no-push-to-main", "Never push to main without a go", "Every push to main needs the user's go card.", {}, "active"),
    ("fact", "release-flow", "Release flow: tags on main",
     "Push the branch, open a PR into main, merge, then tag main. Releases are pushed by the maintainer; main stays green.", {}, "active"),
    ("fact", "go-card-titles", "Go card titles start with a letter", "POST /api/draft refuses '[go]'.", {"area": "inbox"}, "active"),
    ("fact", "hub-port", "The hub listens on 8790", "jerry serves the hub; board.py talks to it over HTTP.", {}, "active"),
    ("fact", "build-box-ssh", "Build box SSH", "ssh build-box.local", {}, "active"),
    ("fact", "build-box-history", "Build box history", "build box " * 40 + LONG_PROSE, {}, "active"),
    ("fact", "testflight-builds", "Builds released to TestFlight", "The phone app is released every Friday.", {}, "active"),
    ("fact", "sqlite-default", "SQLite is the default store", "One file in .review, nothing to install.", {}, "active"),
    ("fact", "postgres-store", "Postgres for a shared hub", "Set database_url; psycopg is needed.", {}, "active"),
    ("fact", "old-release-steps", "Old release steps", "Tag by hand, push main.", {}, "retired"),
    ("term", "track-d", "Track D", "ChatApp settings view, on the build box with Qwen3.", {}, "active"),
    ("term", "go-line", "Go line", "The line of a go card that its Go acts on.", {}, "active"),
    ("project", "web-app", "web-app", "Deploys from main; a push needs CI.", {"repo": "example/web-app", "branch": "main"}, "active"),
    ("project", "phone-app", "phone-app", "Release builds run on the build box.", {}, "active"),
    ("decision", "web-app-pushes-to-main-tonight", "web-app pushes to main tonight",
     "Accepted.\n\nDestination: web-app (main)\n\nPublish: push abc123 to main\n\nThe card's prose: release flow, commit hours, jerry.",
     {"picks": "", "destination": "web-app (main)"}, "active"),
    ("decision", "phone-app-1-2-release", "phone-app 1.2 release",
     'Chose a.\n\nGo line: "Push the 1.2 tag to main"\n\nProse: the build box, commit hours.', {"picks": "a", "destination": "phone-app (main)"}, "active"),
    ("decision", "merge-pr-12", "Merge PR 12 into main", "Accepted.\n\nPublish: merge PR #12 into main\n\nProse: jerry, push.", {}, "active"),
    ("decision", "dev-hub-on-jerry", "Run the dev hub on jerry", 'Accepted.\n\nGo line: "Deploy the dev hub to jerry"\n\nProse: commit hours.', {}, "active"),
    ("decision", "rename-the-settings-page", "Rename the settings page", "Prose only: commit hours, push to main, the build box.", {}, "active"),
    ("decision", "push-the-docs", "Push the docs", "Publish: push def456 to docs\nPublish: open PR docs into main", {}, "active"),
    ("decision", "late-go-line", "A long card", "x " * 1000 + "\nGo line: unicorn", {}, "active"),
    ("decision", "retired-push", "Push main, retired", "Publish: push 1 to main", {}, "retired"),
    # A "kind/" query: the fact says "spindll" and "project" more often, but project/spindll is the one named.
    ("project", "spindll", "spindll", "Imported from memory.", {}, "active"),
    ("fact", "spindll-server", "Spindll server", "spindll spindll spindll, a project project project.", {"memory_type": "project"}, "active"),
    ("fact", "commit-rules", "Commit message rules", "Conventional Commits.", {}, "active"),
    ("fact", "release-steps-ja", "リリース手順", "まずタグを打つ。", {}, "active"),
    # Postgres stores 1e20 as 100000000000000000000: a number in fields is not searchable, so no store finds "1e".
    ("fact", "archive-disk", "Archive disk", "The big one.", {"bytes": 1e20, "unit": "bytes"}, "active"),
]
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class RankingContract:
    """Search ranking (ref._rank). Every store ranks in Python from the same rows, so each list is asserted exactly
    and must come out the same on Memory, SQLite and Postgres."""

    def load_ranking_fixture(self):
        for i, (kind, id_, title, body, fields, state) in enumerate(RANKING_FIXTURE):
            self.st.put(kind, id_, title, body, fields, {"by": "test"}, state=state, max_body=ref.MAX_CARD_BODY)
            self.stamp(kind, id_, T0 + timedelta(minutes=i))

    def refs(self, q, **kw):
        return [h["ref"] for h in self.st.search(q, **kw)]

    def test_parity_one_fixture_ranks_the_same_on_every_store(self):
        self.load_ranking_fixture()
        expect = {
            # The cap: three decisions, then the rest. A rule and a fact with the words in their text come first.
            ("push main", ()): ["rule/no-push-to-main", "fact/release-flow", "decision/web-app-pushes-to-main-tonight",
                                "project/web-app", "decision/push-the-docs", "decision/phone-app-1-2-release"],
            ("push main", (("kind", "decision"),)): ["decision/web-app-pushes-to-main-tonight", "decision/push-the-docs",
                                                     "decision/phone-app-1-2-release", "decision/merge-pr-12"],
            ("push main", (("decision_cap", None),)): ["rule/no-push-to-main", "fact/release-flow",
                                                       "decision/web-app-pushes-to-main-tonight", "project/web-app",
                                                       "decision/push-the-docs", "decision/phone-app-1-2-release",
                                                       "decision/merge-pr-12"],
            # Decisions whose prose says "commit hours" don't match: only their id, title, picks and go lines count.
            ("commit hours", ()): ["rule/commit-dates-outside-business-hours", "fact/commit-rules"],
            ("jerry", ()): ["machine/jerry", "decision/dev-hub-on-jerry", "fact/hub-port"],
            # The long history repeats "build box" forty times, and still comes after the two-line SSH fact.
            ("build box", ()): ["rule/claim-build-box", "machine/build-box", "fact/build-box-ssh", "fact/build-box-history",
                                "project/phone-app", "term/track-d", "fact/testflight-builds"],
            ("buildbox", ()): ["machine/build-box", "rule/claim-build-box", "fact/build-box-ssh", "fact/build-box-history"],
            # "release" and "released" find each other's forms ("releases", "pushed").
            ("release", ()): ["fact/testflight-builds", "fact/release-flow", "fact/release-steps-ja",
                              "decision/phone-app-1-2-release", "rule/claim-build-box", "project/phone-app"],
            ("released", ()): ["fact/testflight-builds", "fact/release-flow", "fact/release-steps-ja",
                               "decision/phone-app-1-2-release", "rule/claim-build-box", "project/phone-app"],
            ("go card", ()): ["fact/go-card-titles", "rule/no-push-to-main", "term/go-line", "decision/late-go-line",
                              "decision/dev-hub-on-jerry", "decision/phone-app-1-2-release"],
            ("m4 pro", ()): ["machine/build-box", "fact/spindll-server"],  # "pro" starts "project"
            # A word naming a kind counts for entries of that kind, which must still match another word; "kind/id"
            # names the entry. A kind name alone matches only entries whose text says it.
            ("project/spindll", ()): ["project/spindll", "fact/spindll-server"],
            ("machine/jerry", ()): ["machine/jerry", "decision/dev-hub-on-jerry", "fact/hub-port"],
            ("machine jerry", ()): ["machine/jerry", "decision/dev-hub-on-jerry", "fact/hub-port"],
            ("rules commit", ()): ["rule/commit-dates-outside-business-hours", "fact/commit-rules"],
            ("rules", ()): ["fact/commit-rules"],
            ("machine", ()): [],
            ("the machine for the hub", ()): ["machine/jerry", "fact/hub-port", "fact/postgres-store",
                                              "decision/dev-hub-on-jerry"],  # stop words drop out
            ("手順", ()): ["fact/release-steps-ja"],  # a CJK word matches inside a token
            ("uildbox", ()): [],  # a squashed query matches an id from the start of one of its parts only
            ("1e", ()): [],
            ("unicorn", ()): [],  # a go line past a decision's first 2,000 characters isn't read, on any store
            ("hub", ()): ["fact/hub-port", "fact/postgres-store", "decision/dev-hub-on-jerry", "machine/jerry"],
            ("", (("kind", "rule"),)): ["rule/no-push-to-main", "rule/claim-build-box", "rule/public-text-says-i",
                                        "rule/commit-dates-outside-business-hours"],  # no query: newest first
            ("main", (("include_retired", True), ("limit", 6))): ["rule/no-push-to-main", "fact/release-flow",
                                                                  "decision/web-app-pushes-to-main-tonight",
                                                                  "decision/retired-push", "decision/merge-pr-12",
                                                                  "project/web-app"],
        }
        self.assertEqual({k: self.refs(k[0], **dict(k[1])) for k in expect}, expect)
        self.assertEqual(self.refs("jerry jerry"), self.refs("jerry"))  # a repeated word counts once

    def put_at(self, minute, kind, id_, title, body="", fields=None):
        self.st.put(kind, id_, title, body, fields or {}, max_body=ref.MAX_CARD_BODY)
        self.stamp(kind, id_, T0 + timedelta(minutes=minute))

    def test_an_entry_with_every_word_outranks_one_with_only_some(self):
        self.put_at(1, "fact", "both", "Notes", "We deploy on a friday.")
        self.put_at(2, "fact", "one", "Deploy deploy", "deploy deploy deploy")  # scores more, newer, but lacks "friday"
        self.assertEqual(self.refs("deploy friday"), ["fact/both", "fact/one"])

    def test_a_rule_outranks_an_equal_fact_and_a_fact_an_equal_decision(self):
        for minute, kind in enumerate(("rule", "fact", "decision")):  # the decision newest: it would win a tie
            self.put_at(minute, kind, "deploy-freeze", "Deploy freeze")
        self.assertEqual(self.refs("deploy freeze"), ["rule/deploy-freeze", "fact/deploy-freeze", "decision/deploy-freeze"])

    def test_a_long_body_does_not_beat_a_short_exact_one(self):
        self.put_at(1, "fact", "build-box-ssh", "Build box SSH", "ssh build-box.local")
        self.put_at(2, "fact", "build-box-history", "Build box history", "build box " * 40 + LONG_PROSE)
        self.assertEqual(self.refs("build box"), ["fact/build-box-ssh", "fact/build-box-history"])

    def test_a_decision_matches_on_its_go_lines_and_picks_not_its_prose(self):
        body = 'Accepted.\n\nGo line: "Ship the zebra"\nPublish: push v1 to narwhal\n\nThe card\'s prose: unicorn.'
        self.put_at(1, "decision", "ship-it", "Ship it", body + "\n" + "x " * 1000 + "\nGo line: okapi",
                    {"picks": "2:quagga", "destination": "example/repo (main)"})
        self.put_at(2, "fact", "unicorn", "A fact", "Its body counts: unicorn.")
        for q in ("zebra", "narwhal", "repo", "ship", "quagga"):  # quagga: only in its picks
            self.assertEqual(self.refs(q), ["decision/ship-it"], q)
        self.assertEqual(self.refs("unicorn"), ["fact/unicorn"])
        self.assertEqual(self.refs("okapi"), [])  # a go line past the first 2,000 characters isn't read

    def test_a_search_over_every_kind_shows_three_decisions_unless_asked_for_more(self):
        for n in range(5):
            self.put_at(n, "decision", f"ship-zebra-{n}", f"Ship zebra {n}")
        self.put_at(9, "fact", "notes", "Notes", "A zebra, once.")  # ranks below every decision
        three = ["decision/ship-zebra-4", "decision/ship-zebra-3", "decision/ship-zebra-2", "fact/notes"]
        self.assertEqual(self.refs("zebra"), three)
        self.assertEqual(self.refs("zebra", limit=4), three)  # the cap comes before the limit
        # The last decision shown says how many the cap left out; nothing else carries the field.
        self.assertEqual([h.get("more_decisions") for h in self.st.search("zebra")], [None, None, 2, None])
        self.assertEqual([h.get("more_decisions") for h in self.st.search("zebra", limit=2)], [None, None])
        self.assertEqual(len(self.refs("zebra", kind="decision")), 5)
        self.assertEqual(len(self.refs("zebra", decision_cap=None)), 6)
        self.assertNotIn("more_decisions", json.dumps(self.st.search("zebra", decision_cap=None)))
        self.assertEqual(len(self.refs("")), 6)  # no query, no cap: a listing of everything

    def test_a_sql_store_reads_only_the_top_of_a_decision(self):
        if isinstance(self.st, ref.MemoryStore):
            self.skipTest("nothing to fetch")
        self.put_at(1, "decision", "long", "Long card", "x " * 3000)
        self.put_at(2, "fact", "long", "Long fact", "y " * 3000)
        seen = {}
        real = ref._rank
        with mock.patch.object(ref, "_rank", lambda rows, *a: seen.update({r["kind"]: len(r["body"]) for r in rows}) or real(rows, *a)):
            self.st.search("long")
        self.assertEqual(seen, {"decision": ref.SEARCH_DECISION_CHARS, "fact": 6000})

    def test_a_word_as_written_beats_the_same_word_found_only_by_its_stem(self):
        self.put_at(1, "fact", "branching-model", "Branching model", "next takes features.")
        self.put_at(2, "fact", "branch-cleanup", "Branch cleanup", "Delete a branch, never the branch the branch PR uses.")
        self.assertEqual(self.refs("branching"), ["fact/branching-model", "fact/branch-cleanup"])
        self.put_at(3, "fact", "one-machine", "One machine", "")
        self.assertEqual(self.refs("machines", kind="fact"), ["fact/one-machine"])  # by the stem: not a kind match here

    def test_every_word_in_the_title_counts_for_more_than_the_same_words_in_the_body(self):
        self.put_at(1, "machine", "storm", "Windows PC with a GPU", "x " * 30)
        self.put_at(2, "machine", "notes", "Windows notes", "pc gpu pc gpu pc gpu")  # as many hits, and shorter
        self.assertEqual(self.refs("windows pc gpu"), ["machine/storm", "machine/notes"])

    def test_a_repeated_word_counts_once(self):
        self.put_at(1, "fact", "zebra", "Zebra")  # first for "zebra", by its exact id
        self.put_at(2, "fact", "zebra-notes", "Zebra notes", "zebra zebra zebra")  # would win if each copy scored
        self.assertEqual(self.refs("zebra"), ["fact/zebra", "fact/zebra-notes"])
        self.assertEqual(self.refs("zebra zebra Zebra"), ["fact/zebra", "fact/zebra-notes"])

    def test_equal_scores_go_newest_first_then_by_ref(self):
        self.put_at(1, "fact", "b-tie", "Tie", "same words")
        self.put_at(1, "fact", "a-tie", "Tie", "same words")
        self.put_at(2, "fact", "c-tie", "Tie", "same words")
        for _ in range(3):
            self.assertEqual(self.refs("tie"), ["fact/c-tie", "fact/a-tie", "fact/b-tie"])


class StemTest(unittest.TestCase):
    def test_endings_come_off_only_when_enough_is_left(self):
        for word, stem in (("released", "releas"), ("releases", "releas"), ("release", "releas"), ("releasing", "releas"),
                           ("pushes", "push"), ("hours", "hour"), ("rules", "rule"),
                           ("string", "string"), ("uses", "uses"), ("use", "use")):
            self.assertEqual(ref._stem(word), stem, word)


class StoreContract(RankingContract):
    def store(self):
        raise NotImplementedError

    def setUp(self):
        self.st = self.store()

    def test_a_search_ranks_the_rows_it_reads_and_the_index_can_carry_stamps(self):
        # hub/refs.py's SpaceView ranks the rows of several stores in one _rank call: rows() must be what search ranks.
        self.st.put("fact", "a", "Build box", "heavy jobs")
        self.st.put("fact", "b", "Old build", "retired", state="retired")
        self.st.put("decision", "d", "Go", "Go line: build " + "x" * 3000)
        for q, retired in (("build", False), ("build", True), ("", False)):
            self.assertEqual(self.st.search(q, None, 20, retired), ref._rank(self.st.rows(None, retired), q, None, 20, retired), (q, retired))
        plain, stamped = self.st.index(), self.st.index(stamps=True)
        self.assertEqual([set(e) for e in plain["entries"]], [{"ref", "title"}] * 2)
        self.assertEqual([e["ref"] for e in stamped["entries"]], [e["ref"] for e in plain["entries"]])
        self.assertTrue(all(e["updated_at"] for e in stamped["entries"]))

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

    def test_the_secret_scan_takes_no_time_on_a_long_unbroken_run(self):
        # A card's base64 image is one run of 50,000+ characters with no space. The URL-with-a-password pattern read
        # to the run's end from every position: 14 s for 70,000 characters, minutes on a Pi, on a Go's background
        # thread. Bounded, it is linear.
        for body in ("x" * 200_000, "http://" + "x" * 200_000, "http://u:" + "x" * 200_000, "QUJD" * 50_000):
            t = time.monotonic()
            self.assertIsNone(ref.secret_in("t", body, {}))
            self.assertLess(time.monotonic() - t, 1.0, body[:12])
        for leak in ("postgres://user:hunter2@db:5432/x", "x=HTTPS://A:B@C", "git+ssh://a:b@h/x"):
            self.assertEqual(ref.secret_in("t", leak, {}), "a URL with a password", leak)
        for fine in ("https://example.com/a:b@c", "mailto:a@b.com", "http://host:8790/path"):
            self.assertIsNone(ref.secret_in("t", fine, {}), fine)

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


    def _aged(self, days):
        real = ref._now
        return mock.patch.object(ref, "_now", lambda: real() + timedelta(days=days, minutes=5))

    def test_each_kind_goes_unverified_on_its_own_clock(self):
        for kind in ("machine", "fact", "project", "term", "rule", "decision"):
            self.st.put(kind, "x", "X")
        flagged = {}
        for days in (29, 30, 89, 90, 179, 180, 400):
            with self._aged(days):
                flagged[days] = {k for k in ("machine", "fact", "project", "term", "rule", "decision")
                                 if self.st.get(k, "x")["unverified"]}
        self.assertEqual(flagged[29], set())
        self.assertEqual(flagged[30], {"machine"})
        self.assertEqual(flagged[89], {"machine"})
        self.assertEqual(flagged[90], {"machine", "fact", "project"})
        self.assertEqual(flagged[179], {"machine", "fact", "project"})
        self.assertEqual(flagged[180], {"machine", "fact", "project", "term"})
        self.assertEqual(flagged[400], {"machine", "fact", "project", "term"})  # rule and decision never
        with self._aged(12):
            self.assertEqual(self.st.get("fact", "x")["checked_days"], 12)

    def test_an_age_is_never_negative_when_a_clock_runs_ahead(self):
        self.st.put("fact", "ahead", "Ahead")
        self.backdate("fact", "ahead", -1)  # verified_at almost a day in the future, as with a database clock that runs ahead
        e = self.st.get("fact", "ahead")
        self.assertEqual((e["checked_days"], e["unverified"]), (0, False))

    def test_verify_clears_the_flag_and_resets_checked_days(self):
        self.st.put("fact", "old", "Old")
        self.backdate("fact", "old", 100)
        self.assertEqual((self.st.get("fact", "old")["unverified"], self.st.get("fact", "old")["checked_days"]), (True, 100))
        v = self.st.verify("fact", "old")
        self.assertEqual((v["unverified"], v["checked_days"]), (False, 0))
        self.assertEqual((self.st.get("fact", "old")["unverified"], self.st.get("fact", "old")["checked_days"]), (False, 0))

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

    def test_a_spaces_store_keeps_links_whose_far_end_lives_elsewhere(self):
        st = ref.MemoryStore(cross=True)
        st.put("fact", "a", "A")
        self.assertEqual(st.link("fact/a", "about", "fact/in-personal")["to"], "fact/in-personal")
        with self.assertRaises(ref.RefError):
            st.link("fact/nowhere", "about", "fact/a")  # `from` is always its own
        self.st.put("fact", "a", "A")
        with self.assertRaises(ref.RefError):
            self.st.link("fact/a", "about", "fact/in-personal")  # the base's store keeps both ends

    def test_the_newer_of_updated_and_verified_sets_the_age(self):
        self.st.put("fact", "fresh", "Fresh")
        self.st.entries[("fact", "fresh")]["verified_at"] -= timedelta(days=100)  # updated_at stays now
        self.assertEqual(self.st.get("fact", "fresh")["checked_days"], 0)

    def backdate(self, kind, id_, days):
        for k in ("verified_at", "updated_at"):
            self.st.entries[(kind, id_)][k] -= timedelta(days=days, minutes=5)

    def stamp(self, kind, id_, at):
        self.st.entries[(kind, id_)]["updated_at"] = at


class SqliteStoreTest(StoreContract, unittest.TestCase):
    def store(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        return ref.open_store("sqlite", self.dir)

    def backdate(self, kind, id_, days):
        at = (ref._now() - timedelta(days=days, minutes=5)).isoformat()
        with self.st._conn() as c:
            c.execute("UPDATE ref_entries SET verified_at=?, updated_at=? WHERE kind=? AND id=?", (at, at, kind, id_))

    def stamp(self, kind, id_, at):
        with self.st._conn() as c:
            c.execute("UPDATE ref_entries SET updated_at=? WHERE kind=? AND id=?", (at.isoformat(), kind, id_))

    def test_a_spaces_store_keeps_links_whose_far_end_lives_elsewhere(self):
        st = ref.SqliteStore(Path(self.dir) / "reference.sqlite3.work", cross=True)
        st.put("fact", "a", "A")
        self.assertEqual(st.link("fact/a", "about", "fact/in-personal")["to"], "fact/in-personal")
        self.assertEqual(st.get("fact", "a")["links"][0]["to"], "fact/in-personal")
        with self.assertRaises(ref.RefError):
            st.link("fact/nowhere", "about", "fact/a")
        self.st.put("fact", "a", "A")
        with self.assertRaises(ref.RefError):
            self.st.link("fact/a", "about", "fact/in-personal")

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


READ_ONLY = "The reference is read-only on this hub."


class ReadOnlyStoreTest(unittest.TestCase):
    """database_read_only: reads work, every write is refused with a 403 before the database is touched, and
    opening the store never creates a file, a schema or a default rule."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def seeded(self):
        rw = ref.open_store("sqlite", self.dir)
        rw.put("fact", "build-box", "Heavy jobs run on the M4 Pro", "Use it.")
        rw.put("fact", "other", "Other")
        return rw, Path(self.dir) / ".review" / "reference.sqlite3"

    def refused(self, st):
        for call in (lambda: st.put("fact", "new", "t"), lambda: st.put("fact", "build-box", "t", force=True),
                     lambda: st.verify("fact", "build-box"), lambda: st.link("fact/build-box", "see", "fact/other"),
                     lambda: st.unlink("fact/build-box", "see", "fact/other")):
            with self.assertRaises(ref.RefError) as cm:
                call()
            self.assertEqual((cm.exception.code, str(cm.exception)), (403, READ_ONLY))

    def test_sqlite_reads_work_and_every_write_is_refused_without_touching_the_file(self):
        rw, path = self.seeded()
        before = path.read_bytes()
        mtime = path.stat().st_mtime_ns
        st = ref.open_store("sqlite", self.dir, read_only=True)
        self.assertEqual(st.get("fact", "build-box")["title"], "Heavy jobs run on the M4 Pro")
        self.assertEqual(st.search("heavy")[0]["ref"], "fact/build-box")
        self.assertEqual(st.index()["counts"], {"fact": 2})
        self.assertEqual(st.versions("fact", "build-box"), [])
        self.refused(st)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (before, mtime))
        # The SELECT-only connection is the second barrier: even a write that got past the check can't land.
        with self.assertRaises(Exception):
            with st._conn() as c:
                c.execute("DELETE FROM ref_entries")
        self.assertEqual(rw.get("fact", "other")["title"], "Other")

    def test_opening_read_only_creates_nothing_and_seeds_nothing(self):
        path = Path(self.dir) / "sub" / ".review" / "reference.sqlite3"
        with self.assertRaises(Exception):
            ref.open_store(f"sqlite:{path}", self.dir, read_only=True)
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists())
        # A hub's seeding is a write, so the hub skips it; the store refuses it too.
        rw, _ = self.seeded()
        st = ref.open_store("sqlite", self.dir, read_only=True)
        with self.assertRaises(ref.RefError) as cm:
            ref.seed_defaults(st, json.loads(DEFAULTS.read_text(encoding="utf-8")))
        self.assertEqual(cm.exception.code, 403)
        self.assertIsNone(rw.get("rule", "findings-go-on-a-card"))

    def test_memory_store_refuses_writes_too(self):
        st = ref.open_store("memory:", read_only=True)
        self.refused(st)
        self.assertEqual(st.index()["counts"], {})
        ref.MemoryStore().put("fact", "ok", "t")  # not read-only unless asked

    def fake_psycopg(self, trgm: bool):
        log = []

        class Cur:
            def __init__(c, sql): c.sql = sql
            def fetchone(c):
                return {"?column?": 1} if "pg_extension" in c.sql and trgm else None

        class Conn:
            def __enter__(c): return c
            def __exit__(c, *a): return False
            def execute(c, sql, *a):
                log.append(sql)
                return Cur(sql)

        mod = types.ModuleType("psycopg")
        mod.connect = lambda *a, **k: Conn()
        mod.Error = Exception
        rows, js = types.ModuleType("psycopg.rows"), types.ModuleType("psycopg.types.json")
        rows.dict_row, js.Jsonb = object(), lambda v: v
        mods = {"psycopg": mod, "psycopg.rows": rows, "psycopg.types": types.ModuleType("psycopg.types"), "psycopg.types.json": js}
        return mods, log

    def test_postgres_read_only_runs_no_ddl_no_seeding_and_asks_the_catalog_for_pg_trgm(self):
        for trgm in (True, False):
            mods, log = self.fake_psycopg(trgm)
            with mock.patch.dict(sys.modules, mods):
                st = ref.open_store("postgresql://ro@127.0.0.1/db", read_only=True)
                self.assertEqual(st.trgm, trgm)
                self.assertEqual(len(log), 2)
                self.assertIn("pg_extension", log[0])
                self.assertIn("to_regclass('ref_schema')", log[1])  # a sealed layout is refused, never read as plain
                self.assertEqual([q for q in log if any(w in q for w in ("CREATE", "INSERT", "UPDATE", "DELETE"))], [])
                self.refused(st)  # raised before a connection was made: nothing was added to the log
                self.assertEqual(len(log), 2)
        # Not read-only: the schema and the extension are set up as before.
        mods, log = self.fake_psycopg(True)
        with mock.patch.dict(sys.modules, mods):
            ref.PgStore("postgresql://x/db")
        self.assertTrue(any("CREATE TABLE" in q for q in log) and any("CREATE EXTENSION" in q for q in log))

@unittest.skipUnless(PG_URL, "set HIROBA_TEST_DATABASE_URL to a throwaway database to run these")
class PgStoreTest(StoreContract, unittest.TestCase):
    def store(self):
        import psycopg
        with psycopg.connect(PG_URL, autocommit=True) as c:
            c.execute("DROP TABLE IF EXISTS ref_links, ref_history, ref_entries, ref_schema CASCADE")
        st = ref.PgStore(PG_URL)
        self.assertTrue(st.trgm, "pg_trgm should be creatable by the database owner")
        return st

    def backdate(self, kind, id_, days):
        with self.st._conn() as c:  # Postgres stamps its own clock (now()), which a test can't patch
            c.execute("UPDATE ref_entries SET verified_at = now() - make_interval(days => %s, mins => 5), updated_at = now() - make_interval(days => %s, mins => 5) WHERE kind=%s AND id=%s",
                      (days, days, kind, id_))

    def stamp(self, kind, id_, at):
        with self.st._conn() as c:
            c.execute("UPDATE ref_entries SET updated_at=%s WHERE kind=%s AND id=%s", (at, kind, id_))

    def test_fuzzy_ids(self):
        self.st.put("machine", "m4-pro", "M4 Pro")
        self.assertEqual(self.st.search("m4pro")[0]["ref"], "machine/m4-pro")

    def test_read_only_over_an_existing_schema(self):
        self.st.put("machine", "m4-pro", "M4 Pro")
        ro = ref.PgStore(PG_URL, read_only=True)
        self.assertTrue(ro.trgm)
        self.assertEqual(ro.search("m4pro")[0]["ref"], "machine/m4-pro")
        with self.assertRaises(ref.RefError) as cm:
            ro.put("fact", "x", "t")
        self.assertEqual(cm.exception.code, 403)
        self.assertIsNone(self.st.get("fact", "x"))

    def test_a_spaces_schema_is_its_own_and_never_falls_back_to_public(self):
        import psycopg
        with psycopg.connect(PG_URL, autocommit=True) as c:
            c.execute("DROP SCHEMA IF EXISTS hiroba_t CASCADE")
        def drop():
            with psycopg.connect(PG_URL, autocommit=True) as c:
                c.execute("DROP SCHEMA IF EXISTS hiroba_t CASCADE")
        self.addCleanup(drop)
        with self.assertRaises(Exception):  # read-only, before the schema exists: an error, not public's tables
            ref.PgStore(PG_URL, read_only=True, schema="hiroba_t", cross=True)
        self.st.put("fact", "base-only", "In public")
        st = ref.PgStore(PG_URL, schema="hiroba_t", cross=True)
        self.assertIsNone(st.get("fact", "base-only"))
        st.put("fact", "a", "In the space")
        self.assertIsNone(self.st.get("fact", "a"))
        self.assertEqual(st.link("fact/a", "about", "fact/base-only")["to"], "fact/base-only")
        self.assertEqual(ref.PgStore(PG_URL, read_only=True, schema="hiroba_t").get("fact", "a")["title"], "In the space")
        with psycopg.connect(PG_URL) as c:
            self.assertIsNone(c.execute("SELECT 1 FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                                        "WHERE n.nspname = 'hiroba_t'").fetchone())
        with self.assertRaises(ref.RefError):
            ref.PgStore(PG_URL, schema='x"; DROP TABLE ref_entries; --')

    def test_schema_setup_is_repeatable(self):
        self.st.put("fact", "kept", "Kept")
        again = ref.PgStore(PG_URL)  # a restart runs the setup again over existing tables
        self.assertEqual(again.get("fact", "kept")["title"], "Kept")


# ---------- the sealed store (ref_sealed.py) and its keys (refcrypt.py) ----------

import hashlib  # noqa: E402
import hmac  # noqa: E402
import io  # noqa: E402
import socket  # noqa: E402
import stat  # noqa: E402

import refcrypt  # noqa: E402  (imports no cryptography until something is sealed)
import ref_sealed  # noqa: E402

HAS_CRYPTO = not refcrypt.available()
needs_crypto = unittest.skipUnless(HAS_CRYPTO, "the sealed store needs the cryptography package")
FAST_KDF = {"memory_kib": 8 * 1024, "iterations": 1, "lanes": 1}  # tests only: a slot's own parameters open it


def sealed_vault(d, spaces=("work",)):
    """A throwaway master key, keys.json with keys for `spaces`, and a vault that has the key."""
    mk = os.urandom(32)
    kf = refcrypt.KeyFile.create(Path(d) / "keys.json", mk)
    for sp in spaces:
        kf.add_space(mk, sp)
    kf.save()
    return mk, refcrypt.Vault(Path(d) / "keys.json", refcrypt.StaticSource(mk))


def sealed_store(rows, vault, space="work", **kw):
    return ref_sealed.SealedStore(rows, space, lambda: vault.space_keys(space), vault=vault, **kw)


class SealedContract(StoreContract):
    """The whole store contract, against a sealed store; backdate and stamp move an entry in time as the hub would have
    written it then: its times are bound into the seal, so the row is sealed again with them."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.mk, self.vault = sealed_vault(self.dir)
        super().setUp()

    def _set(self, kind, id_, **cols):
        st = self.st
        sk = st._sk()
        tag = sk.tag("entry", kind, id_)
        with st.db.tx(write=True) as t:
            r = t.entry(kind, tag, lock=True)
            e = {**st._full(sk, r), **cols}
            dek, head, body = st._seal_entry(sk, kind, tag, r["version"], r["state"], e)
            t.update_entry({**r, **cols, "dek": dek, "head": head, "body": body})
        st.drop_cache()

    def backdate(self, kind, id_, days):
        at = ref._now() - timedelta(days=days, minutes=5)
        self._set(kind, id_, verified_at=at, updated_at=at)

    def stamp(self, kind, id_, at):
        self._set(kind, id_, updated_at=at)

    def test_a_spaces_store_keeps_links_whose_far_end_lives_elsewhere(self):
        st = self.other(cross=True)
        st.put("fact", "a", "A")
        self.assertEqual(st.link("fact/a", "about", "fact/in-personal", to_space="personal")["to"], "fact/in-personal")
        self.assertEqual(st.get("fact", "a")["links"][0]["to"], "fact/in-personal")
        with self.assertRaises(ref.RefError):
            st.link("fact/nowhere", "about", "fact/a")
        self.st.put("fact", "a", "A")
        with self.assertRaises(ref.RefError):
            self.st.link("fact/a", "about", "fact/in-personal")  # not cross: both ends live here

    def test_a_link_made_again_keeps_its_first_time_and_still_opens(self):
        self.st.put("fact", "a", "A")
        self.st.put("fact", "b", "B")
        self.st.link("fact/a", "about", "fact/b", {"by": "first"})
        time.sleep(0.002)
        self.st.link("fact/a", "about", "fact/b", {"by": "second"})  # the row keeps its created_at; the seal binds it
        self.assertEqual([l["source"] for l in self.st.get("fact", "a")["links"]], [{"by": "second"}])

    def test_a_link_made_again_after_its_far_end_moved_space_still_opens(self):
        # fact/b first lives only in personal; then this space writes its own fact/b and the same link is made again:
        # SpaceView passes to_space=work now. The row must take the new to_space its new ciphertext binds.
        st = self.other(cross=True)
        st.put("fact", "a", "A")
        st.link("fact/a", "see", "fact/b", to_space="personal")
        first = st.dump()["links"][("fact/a", "see", "fact/b")]
        st.put("fact", "b", "B", "this space's b")
        time.sleep(0.002)
        st.link("fact/a", "see", "fact/b", {"by": "again"}, to_space="work")
        st.drop_cache()
        self.assertEqual([(l["to"], l["source"]) for l in st.get("fact", "a")["links"]], [("fact/b", {"by": "again"})])
        again = st.dump()["links"][("fact/a", "see", "fact/b")]
        self.assertEqual((again["to_space"], again["created_at"]), ("work", first["created_at"]))  # the first time kept
        self.vault.RECHECK = 0
        kf = refcrypt.KeyFile.load(Path(self.dir) / "keys.json")
        kf.rotate_dek(self.mk, "work")
        kf.save()
        self.assertEqual(st.reencrypt()["left"], 0)  # every row opens, so the old data key can be retired

    def test_nothing_readable_reaches_the_rows(self):
        self.st.put("fact", "zq-canary-id", "ZQ canary title", "ZQ canary body", {"zq": "canary field"}, {"by": "zq-canary-agent"})
        self.st.put("fact", "zq-canary-id", "ZQ canary title 2", "ZQ canary body 2", version=1)
        self.st.put("decision", "zq-canary-decision", "ZQ canary decision", "Go line: ZQ canary go")
        self.st.link("fact/zq-canary-id", "zq-canary-rel", "decision/zq-canary-decision", {"by": "zq-canary-linker"})
        self.assertEqual(self.st.get("fact", "zq-canary-id")["body"], "ZQ canary body 2")
        raw = self.raw().lower()
        for word in (b"canary", b"zq-c", b"zq c"):
            self.assertNotIn(word, raw)

    def test_a_row_written_between_a_searchs_two_reads_is_opened_with_its_own_clear_columns(self):
        # A search selects the clear columns, then fetches the ciphertexts of rows it hasn't decrypted. Another writer's
        # put can land in between (Postgres at READ COMMITTED sees it; memory here always does): the ciphertext must be
        # opened with the clear columns read with it, never the first read's, and never fail authentication.
        st = self.st
        st.put("fact", "a", "A", "one")
        st.put("fact", "b", "B", "bee")
        cls = ref_sealed.MemoryRows if isinstance(st.db, ref_sealed.MemoryRows) else ref_sealed._SqlTx
        orig, writes = cls.blobs, []

        def blobs(t, keys, with_body):
            if writes:
                writes.pop(0)()
            return orig(t, keys, with_body)
        # Memory and Postgres (READ COMMITTED: each statement sees what committed before it) see the write; SQLite's
        # read transaction keeps its snapshot and may not.
        sees_it = not isinstance(st.db, ref_sealed.SqliteRows)
        for ref_, write, could, sees in (
                ("fact/a", lambda: st.put("fact", "a", "A", "two", version=1), [("fact/a", 1, "one")], [("fact/a", 2, "two")]),
                ("fact/b", lambda: st.put("fact", "b", "B", "bee", version=1, state="retired"), [("fact/b", 1, "bee")], [])):
            st.drop_cache()
            writes.append(write)
            with mock.patch.object(cls, "blobs", blobs):
                got = [(f"{e['kind']}/{e['id']}", e["version"], e["body"]) for e in st.rows()]  # no CryptoError
            self.assertFalse(writes, ref_)  # the write did land between the two reads
            mine = [g for g in got if g[0] == ref_]
            self.assertIn(mine, [sees] if sees_it else [could, sees], ref_)  # one version whole, or (retired) left out
        self.assertEqual([h["ref"] for h in st.search("two")], ["fact/a"])


    def test_reencrypt_seals_older_rows_under_the_current_key_resumes_and_leaves_a_newer_row_alone(self):
        st = self.st
        self.vault.RECHECK = 0  # keys.json read again at once after the rotation below
        st.put("fact", "a", "A", "one", {"f": 1}, {"by": "x"})
        st.put("fact", "a", "A", "two", version=1)
        st.put("fact", "b", "B", "bee", state="retired")
        st.put("decision", "d", "D", "Go line: go " + "x" * 3000)
        for i in "efg":
            st.put("fact", i, i.upper(), i * 3)
        st.link("fact/a", "about", "fact/b", {"by": "l"})
        before = st.dump()
        self.assertEqual(st.dek_use(), {1: 8})  # 6 entries, 1 history row, 1 link
        kf = refcrypt.KeyFile.load(Path(self.dir) / "keys.json")
        kf.rotate_dek(self.mk, "work")
        kf.save()
        st.put("fact", "c", "C")  # a new write takes the new key at once
        self.assertEqual(st.dek_use(), {1: 8, 2: 1})
        # Stopped after two rows: those two stay done, and nothing is half written.
        cls = ref_sealed.MemoryRows if isinstance(st.db, ref_sealed.MemoryRows) else ref_sealed._SqlTx
        real, calls = cls.reseal, []

        def reseal(t, table, old, new):
            if len(calls) == 2:
                raise _Crash()
            calls.append(table)
            return real(t, table, old, new)
        with mock.patch.object(cls, "reseal", reseal), self.assertRaises(_Crash):
            st.reencrypt(batch=1)
        self.assertEqual(st.dek_use(), {1: 6, 2: 3})
        sk, done = st._sk(), []
        ids = {sk.tag("entry", "fact", i): i for i in "abefg"}
        if not isinstance(st.db, ref_sealed.SqliteRows):  # SQLite has one writer at a time: this can't happen there
            # Another writer changes an entry between the read and the write: its newer row is kept, never overwritten.
            real_stale = cls.stale

            def stale(t, table, current, n):
                rows = real_stale(t, table, current, n)
                hit = next((ids[r["tag"]] for r in rows if table == "ref_entries" and r["tag"] in ids), None)
                if hit and not done:
                    done.append(hit)
                    cur = st.get("fact", hit)
                    st.put("fact", hit, cur["title"], "three", version=cur["version"], state=cur["state"])
                return rows
            with mock.patch.object(cls, "stale", stale):
                r = st.reencrypt(batch=50)
            self.assertEqual(len(done), 1)
            self.assertEqual(st.get("fact", done[0])["body"], "three")
        else:
            r = st.reencrypt(batch=50)
        self.assertEqual(r["left"], 0)
        self.assertEqual(set(st.dek_use()), {2})
        after = st.dump()
        for part in ("entries", "history", "links"):
            for k, v in before[part].items():
                if k[:2] != ("fact", done[0] if done else None):
                    self.assertEqual(after[part][k], v, k)
        self.assertEqual(st.reencrypt()["rewritten"], 0)  # nothing left: a second run is a no-op

    def test_reencrypt_never_rewrites_a_row_that_doesnt_open_and_goes_on_with_the_rest(self):
        st = self.st
        self.vault.RECHECK = 0
        st.put("fact", "a", "A", "one")
        for i in "bcd":
            st.put("fact", i, i.upper(), i)
        kf = refcrypt.KeyFile.load(Path(self.dir) / "keys.json")
        kf.rotate_dek(self.mk, "work")
        kf.save()
        sk = st._sk()
        with st.db.tx(write=True) as t:
            r = t.entry("fact", sk.tag("entry", "fact", "a"))
            t.update_entry({**r, "state": "retired"})  # the state flipped in the database: the seal says otherwise
        bad = sk.tag("entry", "fact", "a")[:12]
        cls = ref_sealed.MemoryRows if isinstance(st.db, ref_sealed.MemoryRows) else ref_sealed._SqlTx
        real = cls.stale

        def stale(t, table, current, n):  # the bad row first, in a batch of its own: the run must still go past it
            return sorted(real(t, table, current, 100), key=lambda r: not r["tag"].startswith(bad))[:n]
        for _ in range(2):  # again: the bad row is named again, never in the way of the others
            with mock.patch.object(cls, "stale", stale):
                r = st.reencrypt(batch=1)
            self.assertEqual(r["unreadable"], [f"entry fact/<tag {bad}>"])
            self.assertEqual((r["left"], st.dek_use()), (1, {1: 1, 2: 3}))  # never rewritten; the others were
        with self.assertRaises(refcrypt.CryptoError):
            st.dump()
        got = []
        self.assertEqual(sorted(st.dump(got)["entries"]), [("fact", i) for i in "bcd"])
        self.assertEqual(got, [f"entry fact/<tag {bad}>"])
        self.assertIn(f"entry fact/<tag {bad}>: doesn't open with these keys", ref_seal.compare({"entries": [], "history": [], "links": []},
                                                                                       ref_seal.opened(st)))


@needs_crypto
class SealedMemoryStoreTest(SealedContract, unittest.TestCase):
    def store(self):
        return sealed_store(ref_sealed.MemoryRows(), self.vault)

    def other(self, cross=False):
        return sealed_store(ref_sealed.MemoryRows(), self.vault, cross=cross)

    def raw(self):
        db = self.st.db
        return repr((db.meta, db.entries, db.links, db.history)).encode()


@needs_crypto
class SealedSqliteStoreTest(SealedContract, unittest.TestCase):
    def store(self):
        return sealed_store(ref_sealed.SqliteRows(Path(self.dir) / "reference.sqlite3.work"), self.vault)

    def other(self, cross=False):
        return sealed_store(ref_sealed.SqliteRows(Path(self.dir) / f"reference.sqlite3.other{cross}"), self.vault, cross=cross)

    def raw(self):
        return b"".join(f.read_bytes() for f in Path(self.dir).glob("reference.sqlite3.work*"))

    def test_the_file_is_private_and_survives_a_restart(self):
        self.st.put("fact", "kept", "Kept", "body", {"a": 1})
        path = Path(self.dir) / "reference.sqlite3.work"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        again = sealed_store(ref_sealed.SqliteRows(path), self.vault)
        self.assertEqual((again.get("fact", "kept")["title"], again.get("fact", "kept")["fields"]), ("Kept", {"a": 1}))
        ro = sealed_store(ref_sealed.SqliteRows(path, read_only=True), self.vault, read_only=True)
        self.assertEqual(ro.get("fact", "kept")["title"], "Kept")
        with self.assertRaises(ref.RefError) as cm:
            ro.put("fact", "x", "t")
        self.assertEqual(cm.exception.code, 403)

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

    def test_a_sealed_store_and_a_plain_one_are_never_read_as_each_other(self):
        sealed = Path(self.dir) / "reference.sqlite3.work"
        self.st.put("fact", "x", "X")
        for ro in (False, True):  # the plain store refuses the sealed layout before it creates or reads anything
            with self.assertRaises(ref.LayoutRefused) as cm:
                ref.SqliteStore(sealed, read_only=ro)
            self.assertIn("doesn't mark its space \"encrypted\"", str(cm.exception))
        plain = Path(self.dir) / "plain.sqlite3"
        ref.SqliteStore(plain).put("fact", "p", "Plain")
        before = plain.read_bytes()
        with self.assertRaises(ref.LayoutRefused) as cm:
            sealed_store(ref_sealed.SqliteRows(plain), self.vault)
        self.assertIn("its store is a plain one", str(cm.exception))
        self.assertEqual(plain.read_bytes(), before)
        self.assertEqual(ref.SqliteStore(plain).get("fact", "p")["title"], "Plain")
        # Another space's keys, another hub's keys: refused at open, before a row is read.
        kf = refcrypt.KeyFile.load(Path(self.dir) / "keys.json")
        kf.add_space(self.mk, "other")
        kf.save()
        self.vault.RECHECK = 0
        with self.assertRaises(ref.LayoutRefused) as cm:
            sealed_store(ref_sealed.SqliteRows(sealed), self.vault, "other")
        self.assertIn("belongs to space 'work'", str(cm.exception))
        d2 = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d2, ignore_errors=True)
        _, other_hub = sealed_vault(d2)
        with self.assertRaises(ref.LayoutRefused) as cm:
            sealed_store(ref_sealed.SqliteRows(sealed), other_hub)
        self.assertIn("another hub's keys", str(cm.exception))
        # Same hub and space, other keys (keys.json replaced by hand: save() never drops a space's keys): the key check
        # in ref_meta refuses it.
        kf = refcrypt.KeyFile.load(Path(self.dir) / "keys.json")
        kf.spaces.pop("work")
        kf.add_space(self.mk, "work")
        with self.assertRaises(refcrypt.KeyFileError):
            kf.save()
        (Path(self.dir) / "keys.json").write_text(json.dumps(kf.data))
        with self.assertRaises(ref.LayoutRefused) as cm:
            sealed_store(ref_sealed.SqliteRows(sealed), self.vault)
        self.assertIn("don't open its store", str(cm.exception))

    def test_an_empty_ref_schema_beside_tables_is_never_taken_for_no_store(self):
        import sqlite3
        path = Path(self.dir) / "half.sqlite3"
        ref.SqliteStore(path).put("fact", "p", "Plain")
        with sqlite3.connect(path) as c:
            c.execute("DELETE FROM ref_schema")
        before = path.read_bytes()
        with self.assertRaises(ref.LayoutRefused) as cm:
            sealed_store(ref_sealed.SqliteRows(path), self.vault)
        self.assertIn("no layout version", str(cm.exception))
        self.assertEqual(path.read_bytes(), before)
        # An empty ref_schema and nothing else is no store yet: made sealed.
        empty = Path(self.dir) / "empty.sqlite3"
        with sqlite3.connect(empty) as c:
            c.execute("CREATE TABLE ref_schema (version integer NOT NULL)")
        sealed_store(ref_sealed.SqliteRows(empty), self.vault).put("fact", "x", "X")
        self.assertEqual(sealed_store(ref_sealed.SqliteRows(empty), self.vault).get("fact", "x")["title"], "X")

    def tamper(self, sql, args=()):
        with self.st.db.tx(write=True) as t:
            sql(t) if callable(sql) else t._x(sql, args)
        self.st.drop_cache()

    def test_a_cached_row_whose_clear_columns_changed_is_opened_again_and_fails(self):
        # The cache must never vouch for clear values a row wasn't sealed with: a retired entry flipped active, or its
        # DEK number changed, in the database without a new version, after the hub had read and cached it.
        st = self.st
        st.put("fact", "r", "Retired", "old words", state="retired")
        st.put("fact", "d", "Plain", "words")
        st.put("fact", "u", "Updated", "words")
        self.assertEqual([h["ref"] for h in st.search("old", include_retired=True)], ["fact/r"])
        self.assertEqual(st.get("fact", "d")["body"], "words")
        self.assertEqual(st.get("fact", "u")["body"], "words")
        self.assertEqual(len(st._cache), 3)
        tag = lambda i: st._sk().tag("entry", "fact", i)
        for sql, id_, read in (("UPDATE ref_entries SET state='active' WHERE tag=?", "r", lambda: st.search("old")),
                               ("UPDATE ref_entries SET dek=dek+1 WHERE tag=?", "d", lambda: st.get("fact", "d")),
                               ("UPDATE ref_entries SET updated_at='2020-01-01T00:00:00+00:00' WHERE tag=?", "u", lambda: st.get("fact", "u"))):
            with st.db.tx(write=True) as t:  # straight to the database: the cache isn't told
                t._x(sql, (tag(id_),))
            with self.assertRaises(refcrypt.CryptoError, msg=sql):
                read()

    def test_a_row_moved_swapped_or_flipped_fails_to_open(self):
        """Associated data binds every ciphertext to its space, table, column, kind, tag, version, state, DEK number and
        the times fixed for it (an entry's created_at and updated_at, a link's created_at, a history row's changed_at)."""
        st = self.st
        # Two data keys, so a row renumbered to the other one finds a key and only its associated data refuses it.
        kf = refcrypt.KeyFile.load(Path(self.dir) / "keys.json")
        kf.rotate_dek(self.mk, "work")
        kf.save()
        self.vault.RECHECK = 0
        st.put("fact", "a", "A", "body a")
        st.put("fact", "b", "B", "body b")
        st.put("fact", "r", "Retired", "old", state="retired")
        st.put("fact", "h", "H1", "first")
        st.put("fact", "h", "H2", "second", version=1)
        st.link("fact/a", "about", "fact/b")
        tag = lambda i: st._sk().tag("entry", "fact", i)
        snap = Path(self.dir) / "snap"

        def flip(t, tg):
            b = bytearray(t.entry("fact", tg)["body"])
            b[20] ^= 1
            return bytes(b)
        shutil.copy(Path(self.dir) / "reference.sqlite3.work", snap)

        def restore():
            st.drop_cache()
            shutil.copy(snap, Path(self.dir) / "reference.sqlite3.work")
            for f in Path(self.dir).glob("reference.sqlite3.work-*"):
                f.unlink()

        cases = {
            "head swapped between rows": ("UPDATE ref_entries SET head=(SELECT head FROM ref_entries WHERE tag=?) WHERE tag=?", (tag("b"), tag("a")), lambda: st.get("fact", "a")),
            "head copied into body": ("UPDATE ref_entries SET body=head WHERE tag=?", (tag("a"),), lambda: st.get("fact", "a")),
            "retired flipped to active": ("UPDATE ref_entries SET state='active' WHERE tag=?", (tag("r"),), lambda: st.search("retired")),
            "version bumped": ("UPDATE ref_entries SET version=version+1 WHERE tag=?", (tag("a"),), lambda: st.get("fact", "a")),
            "another dek number": ("UPDATE ref_entries SET dek=1 WHERE tag=?", (tag("a"),), lambda: st.get("fact", "a")),
            "created_at changed": ("UPDATE ref_entries SET created_at='2020-01-01T00:00:00+00:00' WHERE tag=?", (tag("a"),), lambda: st.get("fact", "a")),
            "updated_at changed": ("UPDATE ref_entries SET updated_at='2020-01-01T00:00:00+00:00' WHERE tag=?", (tag("a"),), lambda: st.rows()),
            "a link's created_at changed": ("UPDATE ref_links SET created_at='2020-01-01T00:00:00+00:00'", (), lambda: st.get("fact", "a")),
            "a history row's changed_at changed": ("UPDATE ref_history SET changed_at='2020-01-01T00:00:00+00:00' WHERE tag=?", (tag("h"),), lambda: st.versions("fact", "h")),
            "history put back as live": ("UPDATE ref_entries SET head=(SELECT sealed FROM ref_history WHERE tag=?), version=1 WHERE tag=?", (tag("h"), tag("h")), lambda: st.get("fact", "h")),
            "a row moved to another id": ("UPDATE ref_entries SET tag=? WHERE tag=?", ("0" * 64, tag("a")), lambda: st.rows()),
            "a history row renumbered": ("UPDATE ref_history SET version=7 WHERE tag=?", (tag("h"),), lambda: st.versions("fact", "h")),
            "a link pointed elsewhere": ("UPDATE ref_links SET to_tag=?", (tag("h"),), lambda: st.get("fact", "a")),
            "a link's far space changed": ("UPDATE ref_links SET to_space='personal'", (), lambda: st.get("fact", "a")),
            "a flipped byte": (lambda t: t._x("UPDATE ref_entries SET body=? WHERE tag=?", (flip(t, tag("a")), tag("a"))), (), lambda: st.get("fact", "a")),
        }
        with st.db.tx() as t:
            self.assertEqual({r["dek"] for r in t._x("SELECT dek FROM ref_entries").fetchall()}, {2})
        for why, (sql, args, read) in cases.items():
            restore()
            read()  # untouched, it opens
            self.tamper(sql, args)
            with self.assertRaises(refcrypt.CryptoError, msg=why) as cm:
                read()
            self.assertIn("failed authentication", str(cm.exception), why)  # the seal caught it, not a missing key
        restore()
        self.assertEqual(st.get("fact", "a")["links"][0]["to"], "fact/b")
        # verified_at stays out of the seal: a verify changes it without a new version, and so may the database.
        self.tamper("UPDATE ref_entries SET verified_at='2020-01-01T00:00:00+00:00' WHERE tag=?", (tag("a"),))
        self.assertEqual(st.get("fact", "a")["title"], "A")


@unittest.skipUnless(PG_URL and HAS_CRYPTO, "set HIROBA_TEST_DATABASE_URL to a throwaway database (and install cryptography) to run these")
class SealedPgStoreTest(SealedContract, unittest.TestCase):
    SCHEMAS = ("hiroba_sealed_t", "hiroba_sealed_o")

    def drop(self):
        import psycopg
        with psycopg.connect(PG_URL, autocommit=True) as c:
            for s_ in self.SCHEMAS:
                c.execute(f"DROP SCHEMA IF EXISTS {s_} CASCADE")

    def store(self):
        self.drop()
        self.addCleanup(self.drop)
        return sealed_store(ref_sealed.PgRows(PG_URL, self.SCHEMAS[0]), self.vault)

    def other(self, cross=False):
        return sealed_store(ref_sealed.PgRows(PG_URL, self.SCHEMAS[1]), self.vault, cross=cross)

    def raw(self):
        import psycopg
        with psycopg.connect(PG_URL) as c:
            rows = [c.execute(f"SELECT * FROM {self.SCHEMAS[0]}.{t}").fetchall() for t in ("ref_meta", "ref_entries", "ref_links", "ref_history")]
        return repr(rows).encode()

    def test_the_schema_is_the_spaces_own_and_a_plain_one_is_refused(self):
        import psycopg
        self.st.put("fact", "a", "A")
        with self.assertRaises(ref.LayoutRefused):
            ref.PgStore(PG_URL, schema=self.SCHEMAS[0], cross=True)
        with self.assertRaises(ref.LayoutRefused):
            ref.PgStore(PG_URL, read_only=True, schema=self.SCHEMAS[0], cross=True)
        ref.PgStore(PG_URL, schema=self.SCHEMAS[1], cross=True).put("fact", "p", "Plain")
        with self.assertRaises(ref.LayoutRefused):
            self.other()
        with psycopg.connect(PG_URL) as c:
            cols = {r[0]: r[1] for r in c.execute("SELECT column_name, data_type FROM information_schema.columns "
                                                  "WHERE table_schema=%s AND table_name='ref_entries'", (self.SCHEMAS[0],))}
        self.assertEqual((cols["head"], cols["updated_at"]), ("bytea", "timestamp with time zone"))
        self.assertNotIn("id", cols)


import ref_seal  # noqa: E402


class _Crash(BaseException):
    """A run stopped at a step, as a power cut or a kill would stop it (BaseException: nothing catches it as an error)."""


def plain_fixture(st, backdate):
    """A plain store with what a live one holds: every kind, a retired entry, history, a long decision, non-ASCII text,
    fields and sources, links (one made twice), and times from the past, one entry never verified. backdate(kind, id,
    col, at) sets a timestamp the way the database holds it."""
    st.put("fact", "zq-canary-id", "ZQ canary title", "ZQ canary body", {"zq": "canary field", "n": [1, 2.5, None]}, {"by": "zq-agent"})
    st.put("fact", "zq-canary-id", "ZQ canary title v2", "ZQ canary body v2", version=1)
    st.put("fact", "zq-canary-id", "ZQ canary title v3", "ZQ canary body v3", version=2, state="retired")
    st.put("rule", "route", "Route questions", "Ask the owning session.", source={"by": "hiroba", "default": True})
    st.put("decision", "big", "A decision", "Go line: ship it\n" + "長い本文 " * 4000, max_body=ref.MAX_CARD_BODY)
    st.put("machine", "m4-pro", "M4 Pro 手順", "")
    st.put("project", "hiroba", "Hiroba", "inbox", {"repo": "Iito/hiroba"})
    st.put("term", "space", "Space", "a store")
    st.link("fact/zq-canary-id", "zq-rel", "rule/route", {"by": "zq-linker"})
    st.link("decision/big", "about", "project/hiroba")
    st.link("decision/big", "about", "project/hiroba", {"by": "again"})
    old = datetime(2025, 3, 4, 5, 6, 7, 891011, tzinfo=timezone.utc)
    backdate("machine", "m4-pro", "created_at", old)
    backdate("machine", "m4-pro", "updated_at", old + timedelta(days=1))
    backdate("term", "space", "verified_at", None)


class SealMoveContract:
    """`serve.py keys seal` on a plain store: copied whole, checked, swapped in one step, safe to interrupt anywhere."""

    SPACE = "personal"

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.mk, self.vault = sealed_vault(self.dir, (self.SPACE,))
        self.keys = self.vault.space_keys(self.SPACE)

    def placed(self, rows):
        self.assertEqual(ref_seal.place_links(rows, self.SPACE, None), 0)  # both ends of every link are here
        return rows

    def plain_everything(self, st) -> dict:
        """What the plain store answers for every entry, through its own API, with the exact timestamps."""
        out = {}
        for e in st.rows(None, True):
            g = st.get(e["kind"], e["id"])
            out[(e["kind"], e["id"])] = (g, st.versions(e["kind"], e["id"]))
        return out

    def check_sealed(self, before: dict, plain_rows: dict) -> None:
        """The sealed live store answers as the plain one did, through the sealed store's own API, and holds no byte of
        plaintext; every timestamp is the same to the microsecond."""
        st = self.sealed_live()
        for (kind, id_), (g, vers) in before.items():
            s_ = st.get(kind, id_)
            self.assertEqual({k: v for k, v in s_.items() if k not in ("links", "checked_days", "unverified")},
                             {k: v for k, v in g.items() if k not in ("links", "checked_days", "unverified")}, (kind, id_))
            self.assertEqual(sorted(map(json.dumps, s_["links"])), sorted(map(json.dumps, g["links"])), (kind, id_))
            self.assertEqual(st.versions(kind, id_), vers, (kind, id_))
        self.assertEqual(ref_seal.compare(plain_rows, st.dump()), [])
        self.assertEqual(len(st.dump()["entries"]), len(before))
        raw = self.raw_live().lower()
        for word in ("canary", "長い本文", "route questions", "iito/hiroba"):  # long enough never to turn up in random bytes
            self.assertNotIn(word.encode(), raw)

    def test_a_plain_store_is_sealed_whole_and_swapped_in_and_its_plain_copy_kept_until_purged(self):
        st = self.make_plain()
        plain_fixture(st, self.backdate)
        before, plain_rows = self.plain_everything(st), self.read_plain_live()
        self.assertEqual(ref_seal.check_plain(plain_rows), [])
        self.assertEqual(self.seal(dry_run=True)["state"], "dry-run")  # copies and checks, changes nothing
        self.assertEqual(self.layout(), 1)
        self.assertEqual(self.leftovers(), [])
        r = self.seal()
        self.assertEqual((r["state"], r["counts"]), ("sealed", "6 entries, 2 history rows, 2 links"))
        self.assertEqual(self.layout(), ref_sealed.LAYOUT)
        self.check_sealed(before, plain_rows)
        # The plain store opens no more as plain (the hub refuses it), and the copy kept beside it is the old store.
        with self.assertRaises(ref.LayoutRefused):
            self.open_plain_live()
        self.assertEqual(ref_seal.compare(plain_rows, {"entries": {}, "history": {}, "links": {}}, newer_ok=True)[0], "fact/zq-canary-id: missing")
        self.assertIn(b"canary", self.raw_kept().lower())
        self.assertEqual(self.seal()["state"], "already")  # a second run changes nothing
        # The purge deletes the plain copy only while the sealed store holds every entry of it.
        real = ref_sealed.SealedStore.dump

        def dump(self_, unreadable=None):
            d = real(self_, unreadable)
            d["entries"].pop(("term", "space"))
            return d
        with mock.patch.object(ref_sealed.SealedStore, "dump", dump), self.assertRaises(ref_seal.Refused) as cm:
            self.purge()
        self.assertIn("term/space: missing", str(cm.exception))
        self.assertIn(b"canary", self.raw_kept().lower())
        # The hub writes on: the purge's check takes a newer version as the same entry.
        self.sealed_live(read_only=False).put("rule", "route", "Route questions v2", "", version=1)
        self.assertEqual(self.purge()["counts"], "6 entries, 2 history rows, 2 links")
        self.assertEqual(self.raw_kept(), b"")
        self.assertEqual(self.sealed_live().get("rule", "route")["title"], "Route questions v2")
        with self.assertRaises(ref_seal.Refused):
            self.purge()

    def test_a_run_stopped_at_any_step_leaves_one_whole_store_and_the_next_run_finishes(self):
        for step in ("read", "copied", "checked", "kept", "swapped"):
            with self.subTest(step=step):
                self.reset()
                st = self.make_plain()
                plain_fixture(st, self.backdate)
                before, plain_rows = self.plain_everything(st), self.read_plain_live()

                def stop(name, at=step):
                    if name == at:
                        raise _Crash(name)
                with self.assertRaises(_Crash):
                    self.seal(_step=stop)
                if self.layout() == 1:  # before the swap: the plain store, untouched and whole
                    self.assertEqual(self.plain_everything(self.open_plain_live()), before)
                else:  # past it: the sealed one, whole
                    self.assertEqual(step, self.SWAPPED_AT)
                    self.check_sealed(before, plain_rows)
                self.assertIn(self.seal()["state"], ("sealed", "already"))
                self.check_sealed(before, plain_rows)
                self.assertEqual(self.leftovers(), [])

    def test_a_copy_that_doesnt_read_back_is_never_swapped_in(self):
        st = self.make_plain()
        plain_fixture(st, self.backdate)
        before = self.plain_everything(st)
        real = ref_sealed.SealedStore.restore

        def restore(self_, entries, history, links):
            entries = [dict(e, body=e["body"] + "!") if e["id"] == "route" else e for e in entries]
            return real(self_, entries, history, links)
        with mock.patch.object(ref_sealed.SealedStore, "restore", restore), self.assertRaises(ref_seal.Refused) as cm:
            self.seal()
        self.assertIn("rule/route: body differs", str(cm.exception))
        self.assertEqual(self.layout(), 1)
        self.assertEqual(self.plain_everything(self.open_plain_live()), before)
        self.assertEqual(self.leftovers(), [])

    def test_a_write_from_elsewhere_during_the_copy_is_held_off_never_lost(self):
        # Another hub on the same database (or a process on the file) writes between the read and the swap: it waits on
        # the seal's lock and gives up, so nothing lands in the plain store after it was read.
        st = self.make_plain()
        plain_fixture(st, self.backdate)
        tried = []

        def step(name):
            if name == "copied":
                tried.append(self.write_elsewhere())
        self.assertEqual(self.seal(_step=step)["state"], "sealed")
        self.assertEqual(tried, [False])
        self.assertNotIn(("fact", "late"), self.sealed_live().dump()["entries"])
        self.assertNotIn(b"late write", self.raw_kept().lower())

    def test_a_store_in_use_or_with_rows_the_sealed_layout_cant_hold_is_refused(self):
        st = self.make_plain()
        plain_fixture(st, self.backdate)
        before = self.plain_everything(st)
        with self.in_use(), self.assertRaises(ref_seal.Refused) as cm:
            self.seal()
        self.assertIn("run this again; nothing changed", str(cm.exception))
        self.assertEqual(self.plain_everything(self.open_plain_live()), before)
        self.assertEqual(self.leftovers(), [])
        self.corrupt_history()
        with self.assertRaises(ref_seal.Refused) as cm:
            self.seal()
        self.assertIn("the row inside says another entry or version", str(cm.exception))
        self.assertEqual(self.layout(), 1)


@needs_crypto
class SealMoveSqliteTest(SealMoveContract, unittest.TestCase):
    SWAPPED_AT = "swapped"  # the rename is done when this step is reached

    def test_a_running_hub_holds_lock_files_a_seal_is_refused_on_and_a_hub_started_meanwhile_waits(self):
        state = self.dir / "state"
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}):
            pg = ("pg", "postgresql://hiroba:secret-pw@db.example:5432/hiroba?sslmode=require", "")
            a, b = self.dir / "a", self.dir / "b"
            # The store's own lock names the store, not the folder: a shell whose HIROBA_ROOT isn't the service's
            # finds it. Never the password or the options.
            la, lb = ref_seal.lock_files(a, [pg]), ref_seal.lock_files(b, [("pg", "postgresql://other:pw@DB.example/hiroba", "public")])
            self.assertEqual((la[0], lb[0]), (a / ".review" / "hub.lock", b / ".review" / "hub.lock"))
            self.assertEqual(la[1], lb[1])
            self.assertNotEqual(la[1], ref_seal.lock_files(a, [(*pg[:2], "hiroba_work")])[1])
            self.assertNotIn("secret", str(la[1]))
            # A SQLite file has one too, inside the folder or not: a shell with another root names the same file.
            db = str(a / ".review" / "reference.sqlite3")
            self.assertEqual(ref_seal.lock_files(a, [("sqlite", db)])[1], ref_seal.lock_files(b, [("sqlite", db)])[1])
            # A hub (shared) is refused to a command (exclusive) on either file; two hubs may share them. (A database
            # nothing answers for: its advisory lock is left to the keeper thread; the files still hold.)
            down = ("pg", "postgresql://hiroba:pw@127.0.0.1:1/hiroba", "")
            for loc in (down, ("sqlite", db)):
                hub = ref_seal.hold_running(b, [loc], say=lambda m: None)
                other = ref_seal.hold_running(b, [loc], say=lambda m: None)
                for root in (a, b):  # from a shell with another root: the store's file still says so
                    with self.assertRaises(ref_seal.Refused) as cm:
                        ref_seal.hold_stopped(ref_seal.lock_files(root, [loc]))
                    self.assertIn("a hub is running on this store (it holds ", str(cm.exception))
                ref_seal.release(hub)
                ref_seal.release(other)
            # A command holds them: a hub started now says so and waits until it ends.
            cmd = ref_seal.hold_stopped(ref_seal.lock_files(a, [("sqlite", db)]))
            said, got = [], []
            t = threading.Thread(target=lambda: got.append(ref_seal.hold_running(b, [("sqlite", db)], say=said.append)))
            t.start()
            t.join(0.5)
            self.assertTrue(t.is_alive())
            self.assertIn("waiting: a `serve.py keys` command (seal or retire) holds ", said[0])
            ref_seal.release(cmd)
            t.join(5)
            self.assertFalse(t.is_alive())
            ref_seal.release(got[0])

    def test_a_lock_file_this_user_cant_write_still_locks_and_one_it_cant_open_is_said(self):
        root = self.dir / "r"
        loc = ("sqlite", str(root / ".review" / "reference.sqlite3"))
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.dir / "state")}):
            paths = ref_seal.lock_files(root, [loc])
            paths[0].parent.mkdir(parents=True)
            paths[0].touch()
            paths[0].chmod(0o400)  # left by a run under another user, say: opened read-only, it locks all the same
            hub = ref_seal.hold_running(root, [loc], say=lambda m: None)
            self.assertEqual(len(hub), 2)
            with self.assertRaises(ref_seal.Refused):
                ref_seal.hold_stopped(paths)
            ref_seal.release(hub)
            paths[0].chmod(0o000)  # can't be opened at all: the hub warns, and a seal refuses rather than skip it
            if os.access(paths[0], os.R_OK):
                self.skipTest("this user reads any file (root)")
            said = []
            hub = ref_seal.hold_running(root, [loc], say=said.append)
            self.assertEqual(len(hub), 1)
            self.assertTrue(said and said[0].startswith(f"warning: {paths[0]} exists but can't be opened"), said)
            with self.assertRaises(ref_seal.Refused) as cm:
                ref_seal.hold_stopped(paths)
            self.assertIn("can't take the lock a running hub would hold", str(cm.exception))
            ref_seal.release(hub)
            paths[0].chmod(0o600)
            # No flock on this system: no lock files, and the hub says so; the command goes on (the port probe remains).
            with mock.patch.object(ref_seal, "_flock", lambda: None):
                said = []
                self.assertEqual(ref_seal.hold_running(root, [loc], say=said.append), [])
                self.assertIn("no flock on this system", said[0])
                self.assertEqual(ref_seal.hold_stopped(paths), [])

    def reset(self):
        for f in self.dir.glob("reference.sqlite3*"):
            f.unlink()

    @property
    def path(self):
        return self.dir / "reference.sqlite3"

    def make_plain(self):
        return ref.SqliteStore(self.path)

    def open_plain_live(self):
        return ref.SqliteStore(self.path, read_only=True)

    def backdate(self, kind, id_, col, at):
        import sqlite3
        with contextlib.closing(sqlite3.connect(self.path)) as c, c:
            c.execute(f"UPDATE ref_entries SET {col}=? WHERE kind=? AND id=?", (at.isoformat() if at else None, kind, id_))

    def read_plain_live(self):
        import sqlite3
        with contextlib.closing(sqlite3.connect(self.path)) as c:
            c.row_factory = sqlite3.Row
            return self.placed(ref_seal.read_plain(c))

    def seal(self, dry_run=False, _step=None):
        return ref_seal.seal_sqlite(self.path, self.SPACE, self.keys, None, dry_run, _step=_step)

    def purge(self):
        return ref_seal.purge_sqlite(self.path, self.SPACE, self.keys)

    def layout(self):
        return ref_seal._sqlite_layout(self.path)

    def sealed_live(self, read_only=True):
        return ref_seal._sealed_at_sqlite(self.path, self.SPACE, self.keys, read_only)

    def raw_live(self):
        return b"".join(f.read_bytes() for f in self.dir.glob("reference.sqlite3") if f.exists())

    def raw_kept(self):
        return b"".join(f.read_bytes() for f in self.dir.glob("reference.sqlite3._plain*"))

    def leftovers(self):
        return sorted(f.name for f in self.dir.glob("reference.sqlite3._sealing*"))

    @contextlib.contextmanager
    def in_use(self):
        import sqlite3
        c = sqlite3.connect(self.path)  # the hub, between two of its requests: the file open, in WAL
        c.execute("PRAGMA journal_mode=WAL")
        try:
            c.execute("SELECT 1 FROM ref_entries").fetchall()
            yield
        finally:
            c.close()

    def write_elsewhere(self):
        import sqlite3
        try:
            with contextlib.closing(sqlite3.connect(self.path, timeout=0.3)) as c, c:
                c.execute("INSERT INTO ref_entries (kind, id, title, created_at, updated_at) VALUES ('fact', 'late', 'late write', "
                          "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')")
            return True
        except sqlite3.OperationalError:
            return False

    def corrupt_history(self):
        import sqlite3
        with contextlib.closing(sqlite3.connect(self.path)) as c, c:
            c.execute("UPDATE ref_history SET row = json_set(row, '$.version', 9)")

    def test_a_plain_copy_under_the_kept_name_that_isnt_the_live_file_stops_the_run(self):
        self.make_plain().put("fact", "a", "A")
        (self.dir / "reference.sqlite3._plain").write_bytes(b"something of yours")
        with self.assertRaises(ref_seal.Refused) as cm:
            self.seal()
        self.assertIn("didn't finish as this one expects", str(cm.exception))
        self.assertEqual((self.dir / "reference.sqlite3._plain").read_bytes(), b"something of yours")
        self.assertEqual(self.layout(), 1)
        with self.assertRaises(ref_seal.Refused):
            ref_seal.seal_sqlite(self.dir / "none.sqlite3", self.SPACE, self.keys)


@unittest.skipUnless(PG_URL and HAS_CRYPTO, "set HIROBA_TEST_DATABASE_URL to a throwaway database (and install cryptography) to run these")
class SealMovePgTest(SealMoveContract, unittest.TestCase):
    SWAPPED_AT = None  # the swap is one transaction: a run stopped inside it leaves the plain store
    SCHEMA = "hiroba_sealmove_t"

    def setUp(self):
        super().setUp()
        self.reset()
        self.addCleanup(self.reset)

    def reset(self):
        import psycopg
        with psycopg.connect(PG_URL, autocommit=True) as c:
            for s_ in (self.SCHEMA, *ref_seal.pg_names(self.SCHEMA)[1:]):
                c.execute(f'DROP SCHEMA IF EXISTS "{s_}" CASCADE')

    def make_plain(self):
        return ref.PgStore(PG_URL, schema=self.SCHEMA, cross=True)

    def open_plain_live(self):
        return ref.PgStore(PG_URL, read_only=True, schema=self.SCHEMA, cross=True)

    def conn(self):
        import psycopg
        from psycopg.rows import dict_row
        return psycopg.connect(PG_URL, row_factory=dict_row, options=f"-c search_path={self.SCHEMA}")

    def backdate(self, kind, id_, col, at):
        with self.conn() as c:
            c.execute(f"UPDATE ref_entries SET {col}=%s WHERE kind=%s AND id=%s", (at, kind, id_))

    def read_plain_live(self):
        with self.conn() as c:
            return self.placed(ref_seal.read_plain(c))

    def seal(self, dry_run=False, _step=None):
        return ref_seal.seal_pg(PG_URL, self.SCHEMA, self.SPACE, self.keys, None, dry_run, _step=_step)

    def purge(self):
        return ref_seal.purge_pg(PG_URL, self.SCHEMA, self.SPACE, self.keys)

    def layout(self):
        with self.conn() as c:
            return ref_seal._pg_layout(c, self.SCHEMA)

    def sealed_live(self, read_only=True):
        return ref_seal._sealed_at_pg(PG_URL, self.SCHEMA, self.SPACE, self.keys, read_only)

    def _raw(self, schema):
        import psycopg
        with psycopg.connect(PG_URL) as c:
            tables = [r[0] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname=%s", (schema,)).fetchall()]
            return repr([c.execute(f'SELECT * FROM "{schema}".{t}').fetchall() for t in sorted(tables)]).encode() if tables else b""

    def raw_live(self):
        return self._raw(self.SCHEMA)

    def raw_kept(self):
        return self._raw(ref_seal.pg_names(self.SCHEMA)[2])

    def leftovers(self):
        with self.conn() as c:
            return [r["nspname"] for r in c.execute("SELECT nspname FROM pg_namespace WHERE nspname = %s",
                                                    (ref_seal.pg_names(self.SCHEMA)[1],)).fetchall()]

    @contextlib.contextmanager
    def in_use(self):
        c = self.conn()  # a writer elsewhere (another hub on the database) in the middle of a transaction
        c.execute("INSERT INTO ref_entries (kind, id, title, created_at, updated_at) VALUES ('fact', 'in-flight', 'x', now(), now())")
        try:
            with mock.patch.object(ref_seal, "LOCK_TIMEOUT", "300ms"):
                yield
        finally:
            c.rollback()
            c.close()

    def write_elsewhere(self):
        import psycopg
        try:
            with self.conn() as c:
                c.execute("SET lock_timeout = '300ms'")
                c.execute("INSERT INTO ref_entries (kind, id, title, created_at, updated_at) VALUES ('fact', 'late', 'late write', now(), now())")
            return True
        except psycopg.errors.LockNotAvailable:
            return False

    def corrupt_history(self):
        with self.conn() as c:
            c.execute("UPDATE ref_history SET row = jsonb_set(row, '{version}', '9')")

    def test_a_hub_on_another_machine_holds_the_stores_lock_in_the_database(self):
        # No lock file in common (another machine, a container, another user): the advisory lock in the database still
        # refuses a seal while a hub runs, a hub started during a seal waits, and one whose connection drops takes it again.
        import psycopg
        loc = ("pg", PG_URL, self.SCHEMA)
        hub = ref_seal.hold_running(self.dir / "hub-root", [loc], say=lambda m: None)
        self.assertEqual(sum(isinstance(h, ref_seal.PgHold) and h.conn is not None for h in hub), 1)
        with self.assertRaises(ref_seal.Refused) as cm:
            ref_seal.hold_stopped([], [loc])
        self.assertIn(f"it holds the lock of schema {self.SCHEMA} in database", str(cm.exception))
        ref_seal.release(ref_seal.hold_stopped([], [("pg", PG_URL, "another_schema")]))  # another store: free
        # The connection drops (Postgres restarted, say): the keeper takes the lock again.
        pid = next(h for h in hub if isinstance(h, ref_seal.PgHold)).conn.info.backend_pid
        with psycopg.connect(PG_URL, autocommit=True) as c:
            c.execute("SELECT pg_terminate_backend(%s)", (pid,))
        ref_seal.release(ref_seal.hold_stopped([], [loc]))  # in the gap, a seal could go
        stop = threading.Event()
        with mock.patch.object(ref_seal, "PG_LOCK_WAIT", 0.05):
            ref_seal.keep_running(hub, stop)
            took = next((True for _ in range(100) if self._pg_lock_refused(loc) or time.sleep(0.05)), False)
        stop.set()
        self.assertTrue(took)
        ref_seal.release(hub)
        # A command holds it: a hub started now says so and waits.
        cmd = ref_seal.hold_stopped([], [loc])
        said, got = [], []
        t = threading.Thread(target=lambda: got.append(ref_seal.hold_running(self.dir / "hub-root", [loc], say=said.append)))
        t.start()
        t.join(0.5)
        self.assertTrue(t.is_alive())
        self.assertIn("waiting: a `serve.py keys` command (seal or retire) holds the lock of schema", said[-1])
        ref_seal.release(cmd)
        t.join(5)
        self.assertFalse(t.is_alive())
        ref_seal.release(got[0])

    @staticmethod
    def _pg_lock_refused(loc) -> bool:
        try:
            ref_seal.release(ref_seal.hold_stopped([], [loc]))
            return False
        except ref_seal.Refused:
            return True

    def test_the_undo_in_admin_md_puts_the_plain_store_back_and_a_later_seal_works(self):
        import psycopg
        sql = re.search(r"To undo a finished seal.*?```sql\n(.*?)```", (SERVER.parent / "ADMIN.md").read_text(), re.S).group(1)
        _, _, kept = ref_seal.pg_names(self.SCHEMA)
        aside = "hiroba__sealed_" + self.SCHEMA
        sql = sql.replace("hiroba__plain_public", kept).replace("hiroba__sealed_public", aside)
        sql = sql.replace("public.", f"{self.SCHEMA}.").replace("SCHEMA public;", f"SCHEMA {self.SCHEMA};")
        self.assertNotIn("public", sql)

        def drop_aside():
            with psycopg.connect(PG_URL, autocommit=True) as c:
                c.execute(f'DROP SCHEMA IF EXISTS "{aside}" CASCADE')
        drop_aside()
        self.addCleanup(drop_aside)
        st = self.make_plain()
        plain_fixture(st, self.backdate)
        before = self.read_plain_live()
        self.assertEqual(self.seal()["state"], "sealed")
        with psycopg.connect(PG_URL, autocommit=True) as c:  # as psql runs it: statement by statement
            for stmt in (x.strip() for x in sql.split(";")):
                if stmt:
                    c.execute(stmt)
        self.assertEqual(self.layout(), 1)
        self.assertEqual(self.read_plain_live(), before)
        self.assertEqual(self.raw_kept(), b"")
        with self.conn() as c:
            self.assertIsNone(c.execute("SELECT 1 FROM pg_namespace WHERE nspname=%s", (kept,)).fetchone())
        self.make_plain().put("fact", "after-undo", "Written after the undo")
        r = self.seal()  # sealing again works, and takes what was written meanwhile
        self.assertEqual(r["state"], "sealed")
        self.assertEqual(self.sealed_live().get("fact", "after-undo")["title"], "Written after the undo")

    def test_the_purge_leaves_no_plaintext_in_postgres_statistics_and_analyzes_the_sealed_tables(self):
        import psycopg
        st = self.make_plain()
        plain_fixture(st, self.backdate)
        kept = ref_seal.pg_names(self.SCHEMA)[2]
        with self.conn() as c:
            c.execute("ANALYZE ref_entries")  # as autovacuum does: sample ids and titles go into pg_statistic

        def stats(schemas, word="canary"):
            with psycopg.connect(PG_URL) as c:
                return c.execute("SELECT count(*) FROM pg_stats WHERE schemaname = ANY(%s) AND (coalesce(most_common_vals::text, '') "
                                 "|| coalesce(histogram_bounds::text, '')) ILIKE %s", (list(schemas), f"%{word}%")).fetchone()[0]
        self.assertGreater(stats([self.SCHEMA]), 0)
        self.seal()
        self.assertGreater(stats([kept]), 0)  # the kept plain tables keep theirs until the purge
        self.assertTrue(self.purge()["analyzed"])
        self.assertEqual(stats([self.SCHEMA, kept]), 0)
        with psycopg.connect(PG_URL) as c:  # the sealed tables analyzed afresh: tags and ciphertext only
            self.assertGreater(c.execute("SELECT count(*) FROM pg_stats WHERE schemaname=%s AND tablename='ref_entries'",
                                         (self.SCHEMA,)).fetchone()[0], 0)

    def test_a_stale_half_built_copy_is_thrown_away_and_a_reader_holding_the_tables_stops_only_the_swap(self):
        st = self.make_plain()
        plain_fixture(st, self.backdate)
        before = self.plain_everything(st)
        stage = ref_seal.pg_names(self.SCHEMA)[1]
        r = self.conn()
        r.execute("SELECT count(*) FROM ref_entries").fetchall()  # a reader holds its lock to the end of its transaction
        try:
            with mock.patch.object(ref_seal, "LOCK_TIMEOUT", "300ms"), self.assertRaises(ref_seal.Refused) as cm:
                self.seal()
        finally:
            r.rollback()
            r.close()
        self.assertIn("another session reads the tables", str(cm.exception))
        self.assertEqual(self.layout(), 1)
        self.assertEqual(self.leftovers(), [])
        with self.conn() as c:  # what a run killed mid-copy leaves (Postgres rolls back only the open transaction)
            c.execute(f'CREATE SCHEMA "{stage}"')
            c.execute(f'CREATE TABLE "{stage}".junk (x int)')
        self.assertEqual(self.seal()["state"], "sealed")
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(len(self.sealed_live().dump()["entries"]), len(before))


@needs_crypto
class RefcryptTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    # -- known answers --

    def test_aes_gcm_and_argon2id_known_answers(self):
        # NIST GCM test cases 13 and 14 (AES-256, zero key and nonce), in this store's framing: 0x01 | nonce | ct | tag.
        self.assertEqual(refcrypt.seal(bytes(32), b"", b"", _nonce=bytes(12)), b"\x01" + bytes(12) + bytes.fromhex("530f8afbc74536b9a963b4f1c4cb738b"))
        self.assertEqual(refcrypt.seal(bytes(32), bytes(16), b"", _nonce=bytes(12)),
                         b"\x01" + bytes(12) + bytes.fromhex("cea7403d4d606b6e074ec5d3baf39d18" "d0d1c8a799996bf0265b98b5d48ab919"))
        # RFC 9106, 5.3: Argon2id.
        self.assertEqual(refcrypt.argon2id(b"\x01" * 32, b"\x02" * 16, 32, 3, 4, secret=b"\x03" * 8, ad=b"\x04" * 12).hex(),
                         "0d640df58d78766c08c037a34a8b53c9d01ef0452d75b65eb52520e96b01e659")

    def test_associated_data_and_tags_are_pinned_byte_for_byte(self):
        # Stored rows must open in every later version: the exact bytes of each associated data list and tag input.
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self.assertEqual(refcrypt.wrap_ad("h1", "work", "dek", 2), b'["hiroba-wrap",1,"h1","work","dek",2]')
        self.assertEqual(refcrypt.check_ad("h1"), b'["hiroba-check",1,"h1"]')
        self.assertEqual(refcrypt.slot_ad("h1", "passphrase", "passphrase-1"), b'["hiroba-slot",1,"h1","passphrase","passphrase-1"]')
        ad = refcrypt.row_ad("work", "ref_entries", "head", "fact", "t", 3, "active", 1)
        self.assertEqual(ad, b'["hiroba-ref",1,"work","ref_entries","head","fact","t",3,"active",1]')
        self.assertEqual(refcrypt.canon(["手順"]), b'["\\u624b\\u9806"]')
        with self.assertRaises(TypeError):
            refcrypt.canon([True])
        key, ik = bytes(range(32)), bytes(range(32, 64))
        sk = refcrypt.SpaceKeys("h1", "work", ik, {1: key}, 1)
        dek, blob = sk.seal(b"hello", "ref_entries", "head", "fact", "t", 3, "active")
        self.assertEqual((dek, blob[:1], len(blob)), (1, b"\x01", 1 + 12 + 5 + 16))
        self.assertEqual(AESGCM(key).decrypt(blob[1:13], blob[13:], ad), b"hello")
        self.assertEqual(sk.tag("entry", "fact", "x"),
                         hmac.new(ik, b'["hiroba-tag","work","entry","fact","x"]', hashlib.sha256).hexdigest())
        self.assertEqual(sk.meta_check(), hmac.new(ik, b'["hiroba-meta",1,"h1","work"]', hashlib.sha256).hexdigest())
        # An entry's seal also binds its created_at and updated_at, as whole microseconds since 1970 UTC, whatever form
        # the database keeps them in; a history row binds its changed_at, a link its created_at, the same way.
        t = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(ref_sealed._us(t), 1767225600000000)
        self.assertEqual(ref_sealed._us("2026-01-01T09:00:00.000001+09:00"), 1767225600000001)
        times = ref_sealed.SealedStore._times({"created_at": t, "updated_at": "2026-01-01T00:00:00.000001+00:00"})
        self.assertEqual(times, (1767225600000000, 1767225600000001))
        self.assertEqual(refcrypt.row_ad("work", "ref_entries", "head", "fact", "t", 3, "active", 1, times),
                         b'["hiroba-ref",1,"work","ref_entries","head","fact","t",3,"active",1,1767225600000000,1767225600000001]')

    def test_nonces_come_from_the_os_and_never_repeat(self):
        blobs = {refcrypt.seal(bytes(32), b"same", b"ad")[1:13] for _ in range(2000)}
        self.assertEqual(len(blobs), 2000)
        with mock.patch.object(refcrypt.os, "urandom", lambda n: b"\x07" * n) as _:
            self.assertEqual(refcrypt.seal(bytes(32), b"x", b"")[1:13], b"\x07" * 12)

    # -- tamper --

    def test_a_changed_or_moved_ciphertext_fails(self):
        key = os.urandom(32)
        ad = refcrypt.row_ad("work", "ref_entries", "body", "fact", "t", 1, "active", 1)
        blob = refcrypt.seal(key, b"secret words", ad)
        self.assertEqual(refcrypt.unseal(key, blob, ad), b"secret words")
        others = [refcrypt.row_ad(*a) for a in (
            ("personal", "ref_entries", "body", "fact", "t", 1, "active", 1), ("work", "ref_history", "body", "fact", "t", 1, "active", 1),
            ("work", "ref_entries", "head", "fact", "t", 1, "active", 1), ("work", "ref_entries", "body", "rule", "t", 1, "active", 1),
            ("work", "ref_entries", "body", "fact", "u", 1, "active", 1), ("work", "ref_entries", "body", "fact", "t", 2, "active", 1),
            ("work", "ref_entries", "body", "fact", "t", 1, "retired", 1), ("work", "ref_entries", "body", "fact", "t", 1, "active", 2))]
        others.append(refcrypt.row_ad("work", "ref_entries", "body", "fact", "t", 1, "active", 1, ("x",)))
        for i, other in enumerate(others):
            with self.assertRaises(refcrypt.CryptoError, msg=i):
                refcrypt.unseal(key, blob, other)
        linked = refcrypt.row_ad("work", "ref_links", "sealed", "fact", "l", 0, "", 1, ("f", "work", "fact", "t"))
        self.assertEqual(linked, b'["hiroba-ref",1,"work","ref_links","sealed","fact","l",0,"",1,"f","work","fact","t"]')
        moved = refcrypt.seal(key, b"link", linked)
        with self.assertRaises(refcrypt.CryptoError):
            refcrypt.unseal(key, moved, refcrypt.row_ad("work", "ref_links", "sealed", "fact", "l", 0, "", 1, ("f", "personal", "fact", "t")))
        for i in range(len(blob)):
            bad = bytearray(blob)
            bad[i] ^= 1
            with self.assertRaises(refcrypt.CryptoError, msg=i):
                refcrypt.unseal(key, bytes(bad), ad)
        for bad in (blob[:-1], blob[:20], b"", b"\x02" + blob[1:]):
            with self.assertRaises(refcrypt.CryptoError):
                refcrypt.unseal(key, bad, ad)
        with self.assertRaises(refcrypt.CryptoError):
            refcrypt.unseal(os.urandom(32), blob, ad)

    # -- keys.json --

    def test_keys_json_holds_only_wrapped_keys_and_checks_the_master_key(self):
        mk = os.urandom(32)
        kf = refcrypt.KeyFile.create(self.dir / "keys.json", mk)
        kf.add_space(mk, "work")
        kf.add_passphrase(mk, "correct horse battery", FAST_KDF)
        _, rtext = kf.add_recovery(mk)
        kf.save()
        path = self.dir / "keys.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        kf = refcrypt.KeyFile.load(path)
        sk = kf.space_keys(mk, "work")
        raw = path.read_bytes()
        for secret in (mk, sk._ik, sk._deks[1], refcrypt.recovery_key(rtext)):
            for form in (secret, secret.hex().encode(), refcrypt._b64(secret).encode()):
                self.assertNotIn(form, raw)
        self.assertTrue(kf.check(mk))
        self.assertFalse(kf.check(os.urandom(32)))
        self.assertFalse(kf.check(b"short"))
        with self.assertRaises(refcrypt.CryptoError):
            kf.space_keys(os.urandom(32), "work")  # caught by the check value, before anything is unwrapped
        with self.assertRaises(refcrypt.KeyFileError):
            kf.space_keys(mk, "nope")
        # A wrapped key moved to another space or number doesn't open.
        kf.add_space(mk, "other")
        kf.spaces["other"]["ik"] = kf.spaces["work"]["ik"]
        with self.assertRaises(refcrypt.CryptoError):
            kf.space_keys(mk, "other")
        kf.spaces["work"]["dek"]["2"] = kf.spaces["work"]["dek"]["1"]
        with self.assertRaises(refcrypt.CryptoError):
            kf.space_keys(mk, "work")

    def test_slots_give_the_master_key_back_and_nothing_else(self):
        mk = os.urandom(32)
        kf = refcrypt.KeyFile.create(self.dir / "keys.json", mk)
        sid = kf.add_passphrase(mk, "correct horse battery", FAST_KDF)
        slot = next(s for s in kf.slots if s["id"] == sid)
        self.assertEqual((slot["memory_kib"], slot["iterations"], slot["lanes"], slot["kdf"]), (8192, 1, 1, "argon2id"))
        rid, rtext = kf.add_recovery(mk)
        self.assertEqual((sid, rid), ("passphrase-1", "recovery-1"))
        self.assertEqual(kf.unlock_passphrase("correct horse battery"), mk)
        self.assertIsNone(kf.unlock_passphrase("wrong horse battery"))
        self.assertEqual(kf.unlock_recovery(rtext), mk)
        self.assertEqual(kf.unlock_recovery(rtext.lower().replace("-", " ")), mk)  # retyped loosely
        self.assertIsNone(kf.unlock_recovery(refcrypt.recovery_text(os.urandom(32))))
        self.assertIsNone(kf.unlock_recovery("not a key"))
        self.assertEqual(len(rtext.replace("-", "")), 52)
        # The default parameters are the ones measured on the Pi: 256 MiB, 3 passes, 4 lanes.
        self.assertEqual(refcrypt.ARGON2_DEFAULT, {"memory_kib": 262144, "iterations": 3, "lanes": 4})
        # A slot moved under another id doesn't open; the last slot can't be removed.
        kf.slots[0]["id"] = "passphrase-9"
        self.assertIsNone(kf.unlock_passphrase("correct horse battery"))
        kf.remove_slot("passphrase-9")
        with self.assertRaises(refcrypt.KeyFileError):
            kf.remove_slot("recovery-1")
        with self.assertRaises(refcrypt.CryptoError):
            kf.add_passphrase(mk, "x", {"memory_kib": 1})

    def test_rotation_new_dek_for_new_writes_and_a_new_master_key_rewraps(self):
        mk = os.urandom(32)
        kf = refcrypt.KeyFile.create(self.dir / "keys.json", mk)
        kf.add_space(mk, "work")
        kf.add_passphrase(mk, "correct horse battery", FAST_KDF)
        kf.save()
        vault = refcrypt.Vault(self.dir / "keys.json", refcrypt.StaticSource(mk))
        vault.RECHECK = 0
        st = sealed_store(ref_sealed.MemoryRows(), vault)
        # A store that isn't told by the vault (no vault=) notices new keys by itself.
        alone = ref_sealed.SealedStore(ref_sealed.MemoryRows(), "work", lambda: vault.space_keys("work"))
        for s_ in (st, alone):
            s_.put("fact", "old", "Old", "sealed under DEK 1")
            s_.search("old")
            self.assertEqual(len(s_._cache), 1)
        self.assertEqual(kf.rotate_dek(mk, "work"), 2)
        kf.save()
        st.put("fact", "new", "New", "sealed under DEK 2")
        alone.index()
        self.assertEqual((len(st._cache), len(alone._cache)), (0, 0))  # keys reloaded: what was decrypted under the old ones is gone
        self.assertEqual({r["dek"] for r in st.db.entries.values()}, {1, 2})
        self.assertEqual(st.get("fact", "old")["body"], "sealed under DEK 1")
        # A new master key: the space keys are re-wrapped, the old slots go, the old key is refused.
        new = os.urandom(32)
        self.assertEqual(kf.rewrap(mk, new), 1)
        kf.add_passphrase(new, "another passphrase", FAST_KDF)
        kf.save()
        with self.assertRaises(refcrypt.CryptoError):
            st.get("fact", "old")  # the hub still holds the old key, which keys.json no longer takes
        vault.source = refcrypt.StaticSource(new)
        self.assertEqual(st.get("fact", "new")["body"], "sealed under DEK 2")
        self.assertEqual(refcrypt.KeyFile.load(self.dir / "keys.json").unlock_passphrase("another passphrase"), new)

    def test_a_row_whose_sealed_id_isnt_its_tag_is_refused(self):
        # Beyond the associated data: what a row decrypts to must be the entry, link or version its clear columns name
        # (a writer bug, or a row sealed for another id, never shows as this one).
        _, vault = sealed_vault(self.dir)
        st = sealed_store(ref_sealed.MemoryRows(), vault)
        st.put("fact", "a", "A")
        st.put("fact", "b", "B")
        st.put("fact", "b", "B2", version=1)
        st.link("fact/a", "about", "fact/b")
        sk = st._sk()
        ta, tb = sk.tag("entry", "fact", "a"), sk.tag("entry", "fact", "b")
        row = st.db.entries[("fact", ta)]
        _, row["head"] = sk.seal(json.dumps({"id": "b", "title": "B", "fields": {}, "source": {}}).encode(), "ref_entries", "head", "fact", ta, 1, "active")
        st.drop_cache()
        with self.assertRaises(refcrypt.CryptoError):
            st.get("fact", "a")
        link = next(iter(st.db.links.values()))
        _, link["sealed"] = sk.seal(json.dumps({"from": "fact/a", "rel": "other", "to": "fact/b"}).encode(), "ref_links", "sealed",
                                    "fact", link["tag"], 0, "", st._link_extra(link))
        with self.assertRaises(refcrypt.CryptoError):
            st.get("fact", "b")
        h = st.db.history[("fact", tb)][1]
        _, h["sealed"] = sk.seal(json.dumps({"kind": "fact", "id": "a", "version": 1}).encode(), "ref_history", "sealed", "fact", tb, 1, "")
        with self.assertRaises(refcrypt.CryptoError):
            st.versions("fact", "b")

    def test_the_cache_is_bounded_keyed_by_version_and_dropped_on_lock(self):
        _, vault = sealed_vault(self.dir)
        st = sealed_store(ref_sealed.MemoryRows(), vault)
        st.put("fact", "a", "A", "v1")
        st.search("")
        st.put("fact", "a", "A", "v2", version=1)
        self.assertEqual(st.search("v2")[0]["snippet"], "v2")  # a new version is fetched, never the cached v1
        with mock.patch.object(ref_sealed, "CACHE_MAX", 5):
            for i in range(20):
                st.put("fact", f"f{i}", "F", "x")
            st.search("")
            self.assertEqual(len(st._cache), 5)
        # A decision's 64 KB body is never kept: a search holds its head and excerpt only.
        st.put("decision", "d", "D", "Go line: x\n" + "y" * 60000, max_body=ref.MAX_CARD_BODY)
        st.search("", kind="decision")
        ck = lambda i: st._ckey(st.db.entries[("decision", st._sk().tag("entry", "decision", i))])
        self.assertEqual(ck("d")[:6], ("work", "decision", st._sk().tag("entry", "decision", "d"), 1, "active", 1))
        self.assertIsNone(st._cache[ck("d")]["body"])
        self.assertEqual(len(st.get("decision", "d")["body"]), len("Go line: x\n") + 60000)
        self.assertIsNone(st._cache[ck("d")]["body"])  # nor after a get read it whole
        st.put("decision", "d2", "D2", "Go line: y")
        st.get("decision", "d2")  # read first by a get, not a search
        self.assertIsNone(st._cache[ck("d2")]["body"])
        vault.lock()
        self.assertEqual(len(st._cache), 0)
        vault.source = refcrypt.StaticSource(None)
        with self.assertRaises(refcrypt.Locked):
            st.search("")
        with self.assertRaises(refcrypt.Locked):  # locked at open: the store doesn't open (the hub retries)
            sealed_store(ref_sealed.MemoryRows(), vault)

    def test_a_damaged_or_missing_keys_json_is_refused_with_what_to_do(self):
        path = self.dir / "keys.json"
        with self.assertRaises(refcrypt.KeyFileError) as cm:
            refcrypt.KeyFile.load(path)
        self.assertIn("serve.py keys init", str(cm.exception))
        mk = os.urandom(32)
        kf = refcrypt.KeyFile.create(path, mk)
        kf.add_space(mk, "work")
        kf.save()
        good = json.loads(path.read_text())
        for why, bad in (("not json", "{"), ("format", {**good, "format": 2}), ("no hub", {**good, "hub": ""}),
                         ("check", {**good, "check": "!!"}), ("dek", {**good, "spaces": {"work": {**good["spaces"]["work"], "current": 3}}}),
                         ("slot", {**good, "slots": [{"id": "p", "type": "passphrase", "wrapped": "AA==", "salt": "AA==", "memory_kib": 1, "iterations": 1, "lanes": 1}]})):
            path.write_text(bad if isinstance(bad, str) else json.dumps(bad))
            with self.assertRaises(refcrypt.KeyFileError, msg=why) as cm:
                refcrypt.KeyFile.load(path)
            self.assertIn("damaged", str(cm.exception))

    def test_a_save_never_loses_another_commands_change_nor_drops_a_key(self):
        path = self.dir / "keys.json"
        mk = os.urandom(32)
        kf = refcrypt.KeyFile.create(path, mk)
        kf.add_space(mk, "work")
        kf.save()
        # Two commands read keys.json; one rotates and saves; the other saves its stale copy: refused, DEK 2 stays.
        a, b = refcrypt.KeyFile.load(path), refcrypt.KeyFile.load(path)
        b.rotate_dek(mk, "work")
        b.save()
        a.add_recovery(mk)
        with self.assertRaises(refcrypt.KeyFileError) as cm:
            a.save()
        self.assertIn("changed since this read it", str(cm.exception))
        self.assertEqual(sorted(refcrypt.KeyFile.load(path).spaces["work"]["dek"]), ["1", "2"])
        # Two inits: the second never replaces the first's file.
        other = self.dir / "other.json"
        i1, i2 = refcrypt.KeyFile.create(other, mk), refcrypt.KeyFile.create(other, os.urandom(32))
        i1.save()
        with self.assertRaises(refcrypt.KeyFileError) as cm:
            i2.save()
        self.assertIn("exists already", str(cm.exception))
        self.assertTrue(refcrypt.KeyFile.load(other).check(mk))
        # A save that would drop or replace a data key, an index key or a space is refused; a re-wrap keeps every number.
        for why, change in (("a data key", lambda k: k.spaces["work"]["dek"].pop("1")),
                            ("an index key", lambda k: k.spaces["work"].update(ik=k.spaces["work"]["dek"]["2"])),
                            ("a replaced data key", lambda k: k.spaces["work"]["dek"].update({"2": k.spaces["work"]["dek"]["1"]})),
                            ("a space", lambda k: k.spaces.pop("work"))):
            k = refcrypt.KeyFile.load(path)
            change(k)
            with self.assertRaises(refcrypt.KeyFileError, msg=why) as cm:
                k.save()
            self.assertIn("refusing to save", str(cm.exception))
        k = refcrypt.KeyFile.load(path)
        new = os.urandom(32)
        k.rewrap(mk, new)
        k.save()
        self.assertEqual(sorted(refcrypt.KeyFile.load(path).space_keys(new, "work")._deks), [1, 2])
        # The rename is made durable: the folder is synced after it.
        synced = []
        real = os.fsync
        with mock.patch.object(refcrypt.os, "fsync", lambda fd: (synced.append(stat.S_ISDIR(os.fstat(fd).st_mode)), real(fd))):
            k = refcrypt.KeyFile.load(path)
            k.rotate_dek(new, "work")
            k.save()
        self.assertEqual(synced, [False, True])

    def test_keys_commands_take_turns_on_keys_json(self):
        import subprocess
        pw = "correct horse battery"
        self.assertEqual(self.keys("init", "--kdf-memory", "8", stdin=f"{pw}\n{pw}\n")[0], 0)
        path = self.dir / "keys.json"
        mk = refcrypt.KeyFile.load(path).unlock_passphrase(pw)
        # A command waiting at its passphrase prompt holds the lock: a second command gives up, changing nothing.
        at_prompt, go = threading.Event(), threading.Event()

        class SlowStdin(io.StringIO):
            def readline(self, *a):
                at_prompt.set()
                go.wait(10)
                return super().readline(*a)
        first = []
        t = threading.Thread(target=lambda: first.append(refcrypt.cli(["rotate", "--space", "work"], path, ["work"], None,
                                                                      SlowStdin(pw + "\n"), io.StringIO(), io.StringIO())))
        t.start()
        self.assertTrue(at_prompt.wait(10))
        before = path.read_bytes()
        with mock.patch.object(refcrypt, "LOCK_WAIT", 0.2):
            code, _, err = self.keys("add-recovery", source=refcrypt.StaticSource(mk))
        self.assertEqual(code, 1)
        self.assertIn("another `serve.py keys` command", err)
        held = subprocess.run([sys.executable, "-c", "import fcntl, sys; f = open(sys.argv[1], 'a'); fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)",
                               str(path) + ".lock"], capture_output=True, text=True)
        self.assertNotEqual(held.returncode, 0)  # held across processes too, not only this one's threads
        self.assertEqual(path.read_bytes(), before)
        go.set()
        t.join(10)
        self.assertEqual(first, [0])
        # Another process holding it: refused the same way; released, the command runs.
        hold = subprocess.Popen([sys.executable, "-c", "import fcntl, sys, time; f = open(sys.argv[1], 'a'); "
                                 "fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); sys.stdin.read()", str(path) + ".lock"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: hold.poll() is None and hold.kill())
        self.assertEqual(hold.stdout.readline().strip(), "held")
        with mock.patch.object(refcrypt, "LOCK_WAIT", 0.2):
            self.assertEqual(self.keys("rotate", "--space", "work", source=refcrypt.StaticSource(mk))[0], 1)
            # keys store, rotate --master and init wait for it too.
            fake = self.FakeSecurity()
            code, _, err = self.keys("store", stdin=f"{pw}\n", source=refcrypt.KeychainSource(run=fake))
            self.assertEqual((code, fake.items), (1, {}))
            self.assertIn("another `serve.py keys` command", err)
            code, _, err = self.keys("rotate", "--master", source=refcrypt.StaticSource(mk), stdin="new passphrase!\nnew passphrase!\n")
            self.assertEqual(code, 1)
            self.assertIn("another `serve.py keys` command", err)
            moved = path.with_name("keys.moved")
            path.rename(moved)
            stdin, err = io.StringIO(f"{pw}\n{pw}\n"), io.StringIO()
            code = refcrypt.cli(["init", "--kdf-memory", "8"], path, ["work"], None, stdin, io.StringIO(), err)
            self.assertEqual((code, stdin.tell()), (1, 0))  # it waits for the lock before it asks for a passphrase
            self.assertIn("another `serve.py keys` command", err.getvalue())
            self.assertFalse(path.exists())
            moved.rename(path)
        self.assertEqual(refcrypt.KeyFile.load(path).spaces["work"]["current"], 2)
        self.assertTrue(refcrypt.KeyFile.load(path).check(mk))
        hold.stdin.close()
        hold.wait(10)
        self.assertEqual(self.keys("rotate", "--space", "work", source=refcrypt.StaticSource(mk))[0], 0)
        self.assertEqual(refcrypt.KeyFile.load(path).spaces["work"]["current"], 3)
        self.assertEqual(self.keys("status", source=refcrypt.StaticSource(mk))[0], 0)

    def test_secrets_never_print(self):
        mk = refcrypt.Secret(os.urandom(32))
        for s_ in (repr(mk), str(mk), f"{mk}", f"{mk!r}", repr([mk]), repr(refcrypt.SpaceKeys("h", "work", mk, {1: mk}, 1))):
            self.assertNotIn(mk.hex(), s_)
            self.assertNotIn(repr(bytes(mk)), s_)
        kf = refcrypt.KeyFile.create(self.dir / "keys.json", mk)
        for call in (lambda: kf.space_keys(mk, "work"), lambda: kf.add_space(os.urandom(32), "w"),
                     lambda: refcrypt.unseal(mk, b"\x01" + bytes(40), b"")):
            try:
                call()
            except refcrypt.CryptoError as e:
                self.assertNotIn(mk.hex(), str(e) + repr(e.args))

    # -- key sources --

    def serve_socket(self, payloads):
        """A unix socket that sends each payload to one connection, then closes it, as the host's socket unit does."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        path = os.path.join(d, "k.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(4)
        self.addCleanup(srv.close)

        def run():
            for p in payloads:
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                with c:
                    c.sendall(p)
        threading.Thread(target=run, daemon=True).start()
        return path

    def test_the_socket_source_reads_32_bytes_or_none_and_refuses_the_rest(self):
        key = os.urandom(32)
        path = self.serve_socket([key, b"", b"x" * 31, b"x" * 33, b"x" * 500])
        src = refcrypt.source_from_spec("socket:" + path)
        self.assertEqual(src.fetch(), key)
        self.assertIsNone(src.fetch())  # no key on the host yet: locked
        for n in (31, 33, "too many"):
            with self.assertRaises(refcrypt.KeySourceError) as cm:
                src.fetch()
            self.assertIn(f"sent {n} bytes", str(cm.exception))
        with self.assertRaises(refcrypt.KeySourceError) as cm:
            refcrypt.SocketSource(str(self.dir / "nothing.sock")).fetch()
        self.assertIn("can't reach the key socket", str(cm.exception))
        for bad in ("file:/run/hiroba/mk", "socket:relative", "keychain", ""):
            with self.assertRaises(ValueError):
                refcrypt.source_from_spec(bad)

    def test_the_socket_source_refuses_a_symlink_another_users_socket_and_a_slow_trickle(self):
        key = os.urandom(32)
        path = self.serve_socket([key] * 3)
        link = str(self.dir / "link.sock")
        os.symlink(path, link)
        with self.assertRaises(refcrypt.KeySourceError) as cm:
            refcrypt.SocketSource(link).fetch()
        self.assertIn("isn't a socket (it is a symlink)", str(cm.exception))
        (self.dir / "plain").write_bytes(key)
        with self.assertRaises(refcrypt.KeySourceError) as cm:
            refcrypt.SocketSource(str(self.dir / "plain")).fetch()
        self.assertIn("isn't a socket", str(cm.exception))
        me = os.getuid()
        with mock.patch.object(refcrypt.os, "getuid", lambda: me + 1):
            with self.assertRaises(refcrypt.KeySourceError) as cm:
                refcrypt.SocketSource(path).fetch()
        self.assertIn("belongs to another user", str(cm.exception))
        self.assertEqual(refcrypt.SocketSource(path).fetch(), key)  # its own socket, by its own name
        # One byte every 0.1 s: each read is quick, but the whole exchange has one deadline.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        slow = os.path.join(d, "slow.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(slow)
        srv.listen(1)
        self.addCleanup(srv.close)

        def trickle():
            c, _ = srv.accept()
            with c:
                for b in key:
                    try:
                        c.sendall(bytes([b]))
                    except OSError:
                        return
                    time.sleep(0.1)
        threading.Thread(target=trickle, daemon=True).start()
        t0 = time.monotonic()
        with self.assertRaises(refcrypt.KeySourceError) as cm:
            refcrypt.SocketSource(slow, timeout=0.5).fetch()
        self.assertLess(time.monotonic() - t0, 2)
        self.assertIn("failed mid-read", str(cm.exception))

    def test_the_vault_starts_locked_opens_when_the_key_comes_and_refuses_a_wrong_one(self):
        mk, _ = sealed_vault(self.dir)
        path = self.serve_socket([b"", b"", mk, os.urandom(32)])
        vault = refcrypt.Vault(self.dir / "keys.json", refcrypt.SocketSource(path))
        self.assertEqual(vault.unlock(), "locked")
        with self.assertRaises(refcrypt.Locked):
            vault.space_keys("work")
        self.assertEqual(vault.space_keys("work").space, "work")  # asked again: the key came
        vault.lock()
        with self.assertRaises(refcrypt.CryptoError) as cm:
            vault.unlock()
        self.assertIn("isn't this hub's master key", str(cm.exception))

    # -- the Keychain source (macOS), against a fake `security` --

    class FakeSecurity:
        """`security` as the Keychain answers: find-generic-password -w prints the item, add-generic-password (read
        from stdin by -i) stores it. Records every argv and stdin."""

        def __init__(self, stored=None):
            self.items, self.calls = dict(stored or {}), []

        def __call__(self, argv, input=None, capture_output=True, timeout=None):
            import subprocess
            self.calls.append((list(argv), input))
            if argv[1] == "find-generic-password":
                acct = argv[argv.index("-a") + 1]
                if acct not in self.items:
                    return subprocess.CompletedProcess(argv, 44, b"", b"not found")
                return subprocess.CompletedProcess(argv, 0, self.items[acct] + b"\n", b"")
            if argv[1:] == ["-i"]:
                words = input.decode().split()
                assert words[0] == "add-generic-password" and "-U" in words
                self.items[words[words.index("-a") + 1]] = words[words.index("-w") + 1].encode()
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            return subprocess.CompletedProcess(argv, 1, b"", b"?")

    def test_the_keychain_source_reads_and_stores_the_key_never_in_argv(self):
        mk = os.urandom(32)
        fake = self.FakeSecurity()
        src = refcrypt.source_from_spec("keychain:")
        self.assertIsInstance(src, refcrypt.KeychainSource)
        src._run = fake
        with self.assertRaises(refcrypt.KeySourceError):  # no account yet: keys.json's hub id names it
            src.fetch()
        src.bind("abc123")
        with self.assertRaises(refcrypt.KeySourceError) as cm:  # an absent item is an error, not "locked" (7.7)
            src.fetch()
        self.assertIn("serve.py keys store", str(cm.exception))
        src.store(mk)
        self.assertEqual(src.fetch(), mk)
        for argv, data in fake.calls:  # the key went in on stdin only
            self.assertNotIn(mk.hex(), " ".join(argv))
        self.assertEqual(fake.calls[1][0], [refcrypt.KeychainSource.SECURITY, "-i"])
        self.assertIn(mk.hex().encode(), fake.calls[1][1])
        self.assertIn(["-s", "hiroba-master-key", "-a", "abc123"], [a[2:6] for a, _ in fake.calls if a[1] == "find-generic-password"])
        for bad in (b"zz" * 32, b"ab" * 31, b""):
            fake.items["abc123"] = bad
            with self.assertRaises(refcrypt.KeySourceError) as cm:
                src.fetch()
            self.assertNotIn(bad.decode() or "x", str(cm.exception) if bad else "")
        fixed = refcrypt.source_from_spec("keychain:mine")
        fixed.bind("abc123")
        self.assertEqual(fixed.account, "mine")
        with self.assertRaises(ValueError):
            refcrypt.source_from_spec("keychain:a b")

    def test_the_vault_binds_the_keychain_account_to_the_hub_id(self):
        mk, _ = sealed_vault(self.dir)
        hub = refcrypt.KeyFile.load(self.dir / "keys.json").hub
        src = refcrypt.KeychainSource()
        src._run = self.FakeSecurity({hub: mk.hex().encode()})
        vault = refcrypt.Vault(self.dir / "keys.json", src)
        self.assertEqual(vault.unlock(), "open")
        self.assertEqual(src.account, hub)

    # -- the vault's state, for the locked hub --

    def test_the_vault_records_locked_open_wrong_and_error(self):
        mk, _ = sealed_vault(self.dir)

        class Src(refcrypt.KeySource):
            def __init__(s):
                s.key, s.broken = None, False

            def fetch(s):
                if s.broken:
                    raise refcrypt.KeySourceError("the key socket is gone")
                return s.key
        src = Src()
        vault = refcrypt.Vault(self.dir / "keys.json", src)
        vault.RECHECK = 0
        self.assertEqual((vault.state, vault.was_open), ("unknown", False))
        self.assertEqual(vault.unlock(), "locked")
        self.assertEqual(vault.state, "locked")
        src.key = mk
        self.assertEqual(vault.unlock(), "open")
        self.assertTrue(vault.was_open)
        # recheck: the host still has the key: open; it took it away (hiroba-key lock): the hub forgets it.
        self.assertEqual(vault.recheck(), "open")
        src.broken = True
        self.assertEqual(vault.recheck(), "open")  # a broken source while open changes nothing
        src.broken = False
        src.key = None
        t0 = time.time()
        self.assertEqual(vault.recheck(), "locked")
        self.assertFalse(vault.is_open)
        self.assertGreaterEqual(vault.locked_at, t0)
        src.broken = True
        with self.assertRaises(refcrypt.KeySourceError):
            vault.unlock()
        self.assertEqual(vault.state, "error")
        # A new master key in keys.json (serve.py keys rotate --master) while the host still serves the old one: "wrong".
        src.broken, src.key = False, mk
        self.assertEqual(vault.unlock(), "open")
        kf = refcrypt.KeyFile.load(self.dir / "keys.json")
        kf.rewrap(mk, os.urandom(32))
        time.sleep(0.01)
        kf.save()
        with self.assertRaises(refcrypt.WrongKey) as cm:
            vault.space_keys("work")
        self.assertIn("hiroba-key unlock", str(cm.exception))
        self.assertEqual(vault.state, "wrong")

    # -- refcrypt.py derive: hiroba-key's one-shot container --

    def test_derive_gives_the_master_key_for_a_passphrase_or_recovery_key_and_nothing_else(self):
        pw = "correct horse battery"
        code, out, err = self.keys("init", "--kdf-memory", "8", stdin=f"{pw}\n{pw}\n")
        self.assertEqual(code, 0, err)
        rtext = re.search(r"\n    ([A-Z2-7-]{60,})\n", out).group(1)
        mk = refcrypt.KeyFile.load(self.dir / "keys.json").unlock_passphrase(pw)
        for typed in (pw, rtext.lower()):
            o = io.BytesIO()
            self.assertEqual(refcrypt.derive(self.dir / "keys.json", io.BytesIO(typed.encode() + b"\n"), o), 0)
            self.assertEqual(o.getvalue(), bytes(mk))
        for typed in (b"wrong passphrase\n", b"\n", b""):
            o = io.BytesIO()
            with mock.patch("sys.stderr", io.StringIO()) as e:
                self.assertEqual(refcrypt.derive(self.dir / "keys.json", io.BytesIO(typed), o), 1)
            self.assertEqual(o.getvalue(), b"")
            self.assertNotIn("wrong passphrase", e.getvalue())
        import subprocess
        r = subprocess.run([sys.executable, str(SERVER / "refcrypt.py"), "derive", str(self.dir / "keys.json")],
                           input=pw.encode() + b"\n", capture_output=True, timeout=60, cwd=str(SERVER))
        self.assertEqual((r.returncode, r.stdout), (0, bytes(mk)))

    # -- serve.py keys --

    def keys(self, *argv, stdin="", spaces=("work",), source=None):
        out, err = io.StringIO(), io.StringIO()
        code = refcrypt.cli(list(argv), self.dir / "keys.json", list(spaces), source, io.StringIO(stdin), out, err)
        return code, out.getvalue(), err.getvalue()

    def test_keys_cli_init_status_slots_and_rotation(self):
        pw = "correct horse battery"
        code, out, err = self.keys("init", "--kdf-memory", "8", stdin=f"{pw}\n{pw}\n")
        self.assertEqual(code, 0, err)
        rtext = re.search(r"\n    ([A-Z2-7-]{60,})\n", out).group(1)
        path = self.dir / "keys.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        kf = refcrypt.KeyFile.load(path)
        mk = kf.unlock_passphrase(pw)
        self.assertEqual(kf.unlock_recovery(rtext), mk)
        self.assertEqual(list(kf.spaces), ["work"])
        self.assertEqual(self.keys("init", stdin=f"{pw}\n{pw}\n")[0], 1)  # never over an existing file
        code, out, _ = self.keys("status", source=refcrypt.StaticSource(mk))
        self.assertIn("space work: data keys 1, writing with 1", out)
        self.assertIn("slot passphrase-1: passphrase, argon2id 8 MiB", out)
        self.assertIn("key source: in memory: has the key", out)
        self.assertNotIn(rtext, out)
        self.assertIn("locked: no key yet", self.keys("status", source=refcrypt.StaticSource(None))[1])
        self.assertIn("WRONG KEY", self.keys("status", source=refcrypt.StaticSource(os.urandom(32)))[1])
        # Changes need the key: from the source, else a passphrase or the recovery key on stdin.
        self.assertEqual(self.keys("rotate", "--space", "work", stdin="wrong guess\n")[0], 1)
        code, out, err = self.keys("rotate", "--space", "work", stdin=rtext.lower() + "\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(refcrypt.KeyFile.load(path).spaces["work"]["current"], 2)
        self.assertEqual(self.keys("add-space", "client", source=refcrypt.StaticSource(mk))[0], 0)
        code, out, err = self.keys("add-passphrase", "--kdf-memory", "8", stdin=f"{pw}\nsecond passphrase\nsecond passphrase\n")
        self.assertEqual((code, "passphrase-2" in out), (0, True), err)
        self.assertEqual(self.keys("remove-slot", "passphrase-1")[0], 0)
        self.assertEqual(refcrypt.KeyFile.load(path).unlock_passphrase("second passphrase"), mk)
        code, out, err = self.keys("add-recovery", source=refcrypt.StaticSource(mk))
        self.assertIn("recovery-2", out)
        # A new master key: every space key re-wrapped; the old key and old slots no longer open it.
        with mock.patch.object(refcrypt, "ARGON2_DEFAULT", FAST_KDF):
            code, out, err = self.keys("rotate", "--master", source=refcrypt.StaticSource(mk), stdin="third passphrase\nthird passphrase\n")
        self.assertEqual(code, 0, err)
        kf = refcrypt.KeyFile.load(path)
        new = kf.unlock_passphrase("third passphrase")
        self.assertTrue(new and new != mk and not kf.check(mk))
        self.assertEqual([s["id"] for s in kf.slots], ["passphrase-1", "recovery-1"])
        self.assertEqual(set(kf.spaces), {"work", "client"})
        kf.space_keys(new, "work")
        # Re-encrypting, sealing and retiring work on a store: without the hub's config (serve.py) there is none.
        for argv in (("rotate", "--space", "work", "--reencrypt"), ("seal", "--space", "work"), ("retire", "--space", "work", "--dek", "1")):
            self.assertIn("needs the hub's config", self.keys(*argv)[2])
        self.assertIn("neither", self.keys("init", "--no-passphrase", "--no-recovery")[2])


    def test_a_data_key_is_retired_only_on_purpose_and_only_once_no_row_names_it(self):
        mk = os.urandom(32)
        path = self.dir / "keys.json"
        kf = refcrypt.KeyFile.create(path, mk)
        kf.add_space(mk, "work")
        kf.save()
        kf = refcrypt.KeyFile.load(path)
        with self.assertRaises(refcrypt.KeyFileError):
            kf.retire_dek(mk, "work", 1)  # the key new writes use
        kf.rotate_dek(mk, "work")
        kf.save()

        class Stores:
            use, asked = {1: 3, 2: 4}, []

            def dek_use(self, space, keys):
                self.asked.append((space, keys.numbers))
                return self.use
        stores = Stores()
        run = lambda *a: (lambda o, e: (refcrypt.cli(list(a), path, ["work"], refcrypt.StaticSource(mk), io.StringIO(""), o, e,
                                                     stores), o.getvalue(), e.getvalue()))(io.StringIO(), io.StringIO())
        code, out, err = run("retire", "--space", "work", "--dek", "1")
        self.assertEqual(code, 1)
        self.assertIn("3 row(s) of space work are still sealed under data key 1", err)
        self.assertEqual(stores.asked, [("work", [1, 2])])
        self.assertIn("the one space work writes with", run("retire", "--space", "work", "--dek", "2")[2])
        self.assertIn("has no data key 7", run("retire", "--space", "work", "--dek", "7")[2])
        self.assertEqual(sorted(refcrypt.KeyFile.load(path).spaces["work"]["dek"]), ["1", "2"])
        stores.use = {2: 7}
        code, out, err = run("retire", "--space", "work", "--dek", "1")
        self.assertEqual(code, 0, err)
        self.assertIn("can't be opened with this keys.json", out)
        kf = refcrypt.KeyFile.load(path)
        self.assertEqual(sorted(kf.spaces["work"]["dek"]), ["2"])
        self.assertEqual(kf.space_keys(mk, "work").numbers, [2])
        # Any other drop is still refused: only retire_dek's own key goes, and only in the save that follows it.
        kf.spaces["work"]["dek"].pop("2")
        with self.assertRaises(refcrypt.KeyFileError):
            kf.save()

    def test_keys_init_store_and_rotate_reach_the_keychain_and_warn_about_a_host_key(self):
        pw = "correct horse battery"
        fake = self.FakeSecurity()
        src = refcrypt.KeychainSource()
        src._run = fake
        code, out, err = self.keys("init", "--kdf-memory", "8", stdin=f"{pw}\n{pw}\n", source=src)
        self.assertEqual(code, 0, err)
        kf = refcrypt.KeyFile.load(self.dir / "keys.json")
        mk = kf.unlock_passphrase(pw)
        self.assertEqual(fake.items[kf.hub], bytes(mk).hex().encode())  # init put it in the Keychain itself
        self.assertIn("in the Keychain item", out)
        fake.items.clear()
        code, out, err = self.keys("store", stdin=f"{pw}\n", source=src)
        self.assertEqual(code, 0, err)
        self.assertEqual(fake.items[kf.hub], bytes(mk).hex().encode())
        # A command run afresh (serve.py makes a new, unbound source each time) finds the key in the Keychain under
        # keys.json's hub id: status says so, and a change needs no passphrase.
        fresh = lambda: refcrypt.KeychainSource(run=fake)
        self.assertIn("has the key", self.keys("status", source=fresh())[1])
        code, out, err = self.keys("add-space", "client", source=fresh())
        self.assertEqual(code, 0, err)
        self.assertNotIn("Passphrase", err)
        # rotate --master: the source serves the current key, so it says what happens, and the Keychain gets the new one.
        code, out, err = self.keys("rotate", "--master", source=src, stdin="third passphrase\nthird passphrase\n")
        self.assertEqual(code, 0, err)
        self.assertIn("serves the current master key", err)
        new = refcrypt.KeyFile.load(self.dir / "keys.json").unlock_passphrase("third passphrase")
        self.assertEqual(fake.items[kf.hub], bytes(new).hex().encode())
        # A host keyring behind a socket: the hub can't store there; it says to run hiroba-key unlock.
        sock = refcrypt.StaticSource(new)
        code, out, err = self.keys("rotate", "--master", source=sock, stdin="fourth passphrase\nfourth passphrase\n")
        self.assertEqual(code, 0, err)
        self.assertIn("hiroba-key unlock", err)
        self.assertIn("hiroba-key unlock", out)
        code, out, err = self.keys("store", stdin="fourth passphrase\n", source=sock)
        self.assertEqual(code, 1)
        self.assertIn("hiroba-key unlock", err)


if __name__ == "__main__":
    unittest.main()
