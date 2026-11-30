"""The host-side self-updater (server/updater/updater.py), with git and rsync for real and a fake
`docker` on PATH: it records what it was asked to do, and a test can make the test run or the new
hub's start fail."""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UPDATER = ROOT / "skills" / "hiroba" / "server" / "updater" / "updater.py"
SUB = "skills/hiroba/server"

FAKE_DOCKER = """#!/bin/sh
echo "$*" >> "$FAKE_LOG"
case "$*" in
  run*) [ -f "$FAKE_DIR/fail-tests" ] && { echo "FAILED (failures=1)"; exit 1; }
        [ -f "$FAKE_DIR/flaky" ] && { rm "$FAKE_DIR/flaky"; echo "FAILED (failures=1)"; exit 1; } ;;
  compose*) cat .deployed 2>/dev/null > "$FAKE_DIR/live" || echo none > "$FAKE_DIR/live" ;;
esac
exit 0
"""


@unittest.skipUnless(shutil.which("git") and shutil.which("rsync"), "needs git and rsync")
class UpdaterTest(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        self.git_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"}
        work = self.t / "work"
        (work / SUB / "container").mkdir(parents=True)
        self.work = work
        self.g("init", "-q", "-b", "main")
        self.first = self.commit("v1")
        subprocess.run(["git", "clone", "-q", "--bare", str(work), str(self.t / "origin.git")], check=True)
        self.g("remote", "add", "origin", str(self.t / "origin.git"))
        subprocess.run(["git", "clone", "-q", str(self.t / "origin.git"), str(self.t / "src")], check=True)
        # The running server folder: v1, plus a host-only .env the updater must keep.
        deploy = self.t / "hiroba-server"
        shutil.copytree(work / SUB, deploy)
        (deploy / "container" / ".env").write_text("HIROBA_GID=1003\n")
        (deploy / ".deployed").write_text(self.first + "\n")
        self.deploy = deploy
        bin_ = self.t / "bin"
        bin_.mkdir()
        (bin_ / "docker").write_text(FAKE_DOCKER)
        (bin_ / "docker").chmod(0o755)
        self.fake = self.t / "fake"
        self.fake.mkdir()
        self.health = self.serve_health()
        self.env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "FAKE_LOG": str(self.t / "docker.log"),
                    "FAKE_DIR": str(self.fake), "HIROBA_SRC": str(self.t / "src"), "HIROBA_DEPLOY": str(deploy),
                    "HIROBA_DATA": str(self.t / "drafts"), "HIROBA_HEALTH": self.health,
                    "HIROBA_HEALTH_WAIT": "2", "HIROBA_UPDATER_STATE": str(self.t / "state"), "HIROBA_TRACK": "main"}
        self.dir = self.t / "drafts" / ".review" / "update"

    def g(self, *a):
        return subprocess.run(["git", "-C", str(self.work), *a], check=True, capture_output=True, text=True, env=self.git_env).stdout.strip()

    def commit(self, label, updater=None):
        (self.work / SUB / "serve.py").write_text(f"# {label}\n")
        if updater is not None:  # the updater.py this version ships (a stub that records its calls, or the real one)
            (self.work / SUB / "updater").mkdir(exist_ok=True)
            (self.work / SUB / "updater" / "updater.py").write_text(updater)
        (self.work / SUB / "container" / "compose.yml").write_text("services: {}\n")
        self.g("add", "-A")
        self.g("commit", "-q", "-m", f"hub {label}")
        return self.g("rev-parse", "HEAD")

    def push(self, label, updater=None):
        sha = self.commit(label, updater)
        self.g("push", "-q", "origin", "main")
        return sha

    def tag(self, name, sha=None):
        self.g("tag", name, *([sha] if sha else []))
        self.g("push", "-q", "origin", name)

    def serve_health(self):
        fake = self.fake

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(h):
                # Healthy unless the live version is one the test marked broken.
                live = (fake / "live").read_text().strip() if (fake / "live").exists() else ""
                bad = (fake / "broken").read_text().strip() if (fake / "broken").exists() else "-"
                h.send_response(500 if live == bad else 200)
                h.end_headers()

            def log_message(h, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/login"

    def ask(self, action, sha=""):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "request.json").write_text(json.dumps({"id": "r1", "action": action, "sha": sha}))
        subprocess.run([sys.executable, str(UPDATER)], env=self.env, check=True, capture_output=True, timeout=120)
        return json.loads((self.dir / "status.json").read_text())

    def test_check_lists_what_is_newer(self):
        st = self.ask("check")
        self.assertEqual((st["state"], st["latest"]["sha"], st["latest"]["commits"]), ("idle", self.first, []))
        two = self.push("v2")
        st = self.ask("check")
        self.assertEqual(st["running"]["sha"], self.first)
        self.assertEqual([c["subject"] for c in st["latest"]["commits"]], ["hub v2"])
        self.assertEqual(st["latest"]["sha"], two)
        self.assertFalse((self.dir / "request.json").exists())

    def test_apply_tests_switches_and_keeps_host_files(self):
        two = self.push("v2")
        st = self.ask("apply", two)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), two)
        self.assertEqual((self.deploy / "serve.py").read_text(), "# v2\n")
        self.assertEqual((self.deploy / "container" / ".env").read_text(), "HIROBA_GID=1003\n")
        self.assertEqual(st["previous"]["sha"], self.first)
        log = (self.t / "docker.log").read_text()
        self.assertLess(log.index("run --rm --network none"), log.index("compose"))  # tests before the switch
        # Roll back: v1 runs again, and v2 becomes the kept copy.
        st = self.ask("rollback")
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertEqual(st["previous"]["sha"], two)

    # A stand-in for the deployed updater.py: it records how it was called and, when asked to
    # --refresh, adds a field to status.json the way a newer updater's check would.
    STUB = """import json, os, sys
open(os.environ["FAKE_DIR"] + "/refresh.log", "a").write("STUB_LABEL " + " ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["--refresh"]:
    f = os.environ["HIROBA_DATA"] + "/.review/update/status.json"
    st = json.load(open(f))
    st["new_field"] = "STUB_LABEL"
    st["state"] = "checking"
    json.dump(st, open(f, "w"))
sys.exit(EXIT)
"""

    def stub(self, label, exit_code=0):
        return self.STUB.replace("STUB_LABEL", label).replace("EXIT", str(exit_code))

    def refresh_log(self):
        f = self.fake / "refresh.log"
        return f.read_text().splitlines() if f.exists() else []

    def test_after_an_update_the_new_updater_runs_a_check_once(self):
        two = self.push("v2", self.stub("v2"))
        st = self.ask("apply", two)
        self.assertEqual(self.refresh_log(), ["v2 --refresh"])  # once: the refresh doesn't ask for another
        self.assertEqual(st["new_field"], "v2")  # the page sees what the new version's check wrote
        self.assertEqual(st["state"], "done", st.get("log"))  # and keeps the state the switch ended with
        self.assertEqual(st["request"]["action"], "apply")
        self.assertEqual(st["running"]["sha"], two)

    def test_after_a_rollback_the_restored_copy_is_asked_even_when_it_is_older(self):
        old = self.stub("v1", 3)  # an updater that predates --refresh: ignores it and ends non-zero
        (self.deploy / "updater").mkdir()
        (self.deploy / "updater" / "updater.py").write_text(old)
        two = self.push("v2", self.stub("v2"))
        self.ask("apply", two)
        st = self.ask("rollback")
        self.assertEqual(self.refresh_log(), ["v2 --refresh", "v1 --refresh"])
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual(st["running"]["sha"], self.first)
        self.assertTrue(any("exited 3" in l for l in st["log"]))

    def test_a_failed_update_and_a_failed_health_check_ask_nobody(self):
        (self.fake / "fail-tests").write_text("")
        two = self.push("v2", self.stub("v2"))
        self.assertEqual(self.ask("apply", two)["state"], "failed")
        self.assertEqual(self.refresh_log(), [])
        (self.fake / "fail-tests").unlink()
        self.assertEqual(self.ask("check")["state"], "idle")
        self.assertEqual(self.refresh_log(), [])  # a plain check never refreshes

    def test_a_rolled_back_update_asks_the_restored_copy(self):
        (self.deploy / "updater").mkdir()
        (self.deploy / "updater" / "updater.py").write_text(self.stub("v1"))
        two = self.push("v2", self.stub("v2"))
        (self.fake / "broken").write_text(two + "\n")
        st = self.ask("apply", two)
        self.assertEqual(st["state"], "rolled-back", st.get("log"))
        self.assertEqual(self.refresh_log(), ["v1 --refresh"])

    def test_the_real_updater_refreshes_under_the_parents_lock_without_looping(self):
        two = self.push("v2", UPDATER.read_text())
        st = self.ask("apply", two)
        self.assertEqual((st["state"], st["message"].split()[0]), ("done", "running"), st.get("log"))
        log = st["log"]
        at = next(i for i, l in enumerate(log) if "asking the deployed updater" in l)
        self.assertTrue(any("[idle] up to date" in l for l in log[at:]), log[at:])  # the child really checked
        self.assertEqual(sum("asking the deployed updater" in l for l in log), 1)
        self.assertFalse((self.dir / "request.json").exists())

    def test_manual_rollback_keeps_the_host_env(self):
        two = self.push("v2")
        self.ask("apply", two)
        # The operator rotated the host-only env after deploying v2. A rollback restores the previous
        # code but must not overwrite the live container/.env with the old copy's stale one.
        (self.deploy / "container" / ".env").write_text("HIROBA_GID=2004\n")
        st = self.ask("rollback")
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertEqual((self.deploy / "container" / ".env").read_text(), "HIROBA_GID=2004\n")

    def test_prev_copy_only_refreshes_from_a_healthy_deploy(self):
        two = self.push("v2")
        self.ask("apply", two)                     # .prev becomes v1
        three = self.push("v3")
        (self.fake / "broken").write_text(two)     # the running v2 stops answering
        st = self.ask("apply", three)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), three)
        # v2 was unhealthy when v3 deployed, so the kept previous copy stays the last good one (v1), not v2.
        self.assertEqual(st["previous"]["sha"], self.first)

    def test_failing_tests_leave_the_running_hub_alone(self):
        two = self.push("v2")
        (self.fake / "fail-tests").write_text("")
        st = self.ask("apply", two)
        self.assertEqual(st["state"], "failed")
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertNotIn("compose", (self.t / "docker.log").read_text())

    def test_the_new_trees_own_test_list_is_the_one_that_runs(self):
        # The updater that runs is the deployed (old) copy, so the tree it tests says what to test.
        (self.work / SUB / "updater").mkdir()
        (self.work / SUB / "updater" / "tests.txt").write_text("# comment\ntests/test_a.py\n\ntests/test_b.py\n")
        two = self.push("v2")
        st = self.ask("apply", two)
        self.assertEqual(st["state"], "done", st.get("log"))
        log = (self.t / "docker.log").read_text()
        self.assertIn("unittest tests.test_a tests.test_b\n", log)
        self.assertNotIn("test_hiroba", log)

    def test_without_a_test_list_the_built_in_one_runs(self):
        two = self.push("v2")
        st = self.ask("apply", two)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertIn("tests.test_hiroba tests.test_hiroba_ids tests.test_reference_store tests.test_webpush", (self.t / "docker.log").read_text())

    def test_the_shipped_test_list_names_real_files(self):
        sub = ROOT / SUB / "updater" / "tests.txt"
        names = [l.strip() for l in sub.read_text().splitlines() if l.strip() and not l.startswith("#")]
        self.assertTrue(names)
        for n in names:
            self.assertTrue((ROOT / n).is_file(), n)

    def test_a_one_off_test_failure_is_retried_once(self):
        two = self.push("v2")
        (self.fake / "flaky").write_text("")
        st = self.ask("apply", two)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual((self.t / "docker.log").read_text().count("run --rm"), 2)

    def test_a_hub_that_does_not_come_up_is_rolled_back(self):
        two = self.push("v2")
        (self.fake / "broken").write_text(two)
        st = self.ask("apply", two)
        self.assertEqual(st["state"], "rolled-back", st.get("log"))
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertEqual((self.deploy / "container" / ".env").read_text(), "HIROBA_GID=1003\n")

    def test_only_the_tip_of_main_is_deployed(self):
        two = self.push("v2")
        self.push("v3")
        st = self.ask("apply", two)  # main moved on since the page showed v2
        self.assertEqual(st["state"], "failed")
        self.assertIn("check again", st["message"])
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)

    def test_a_linked_update_folder_is_refused(self):
        # The hub's container can write the drafts folder: it must not redirect the updater's writes.
        elsewhere = self.t / "elsewhere"
        elsewhere.mkdir()
        (self.t / "drafts" / ".review").mkdir(parents=True)
        (self.t / "drafts" / ".review" / "update").symlink_to(elsewhere)
        (elsewhere / "request.json").write_text(json.dumps({"action": "check"}))
        r = subprocess.run([sys.executable, str(UPDATER)], env=self.env, capture_output=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), ["request.json"])

    def test_a_rewritten_main_is_refused(self):
        self.g("checkout", "-q", "--orphan", "other")
        other = self.commit("unrelated")
        self.g("push", "-q", "-f", "origin", "other:main")
        st = self.ask("apply", other)
        self.assertEqual(st["state"], "failed")
        self.assertIn("fast-forward", st["message"])


if __name__ == "__main__":
    unittest.main()


class ReleaseTrackTest(UpdaterTest):
    """The default: only the newest vX.Y.Z tag on main is offered and deployed, not every push."""

    def setUp(self):
        super().setUp()
        self.env.pop("HIROBA_TRACK")

    def test_untagged_pushes_are_not_offered(self):
        self.push("v2")
        st = self.ask("check")
        self.assertEqual((st["latest"]["sha"], st["latest"]["commits"], st["message"]),
                         (self.first, [], "no release tagged on main yet"))

    def test_the_newest_release_is_offered_and_deployed(self):
        two = self.push("v2")
        self.tag("v0.9.0", self.first)
        self.tag("v0.10.0", two)  # sorts by version, not as text
        self.push("v3")           # untagged work after the release stays out
        st = self.ask("check")
        self.assertEqual((st["latest"]["sha"], st["latest"]["tag"]), (two, "v0.10.0"))
        self.assertEqual([c["subject"] for c in st["latest"]["commits"]], ["hub v2"])
        st = self.ask("apply", two)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), two)

    def test_the_running_release_is_named_by_its_tag(self):
        two = self.push("v2")  # its subject names no version: the tag does
        self.tag("v0.10.0", two)
        st = self.ask("apply", two)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual((st["running"]["tag"], st["latest"]["tag"]), ("v0.10.0", "v0.10.0"))
        self.assertEqual(self.ask("check")["running"]["tag"], "v0.10.0")

    def test_the_repo_page_is_reported_without_credentials(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("updater_mod", UPDATER)
        u = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(u)
        self.assertEqual(u.web_url("https://x-access-token:abc@github.com/Iito/Hiroba.git"), "https://github.com/Iito/Hiroba")
        self.assertEqual(u.web_url("git@github.com:Iito/Hiroba.git"), "https://github.com/Iito/Hiroba")
        self.assertEqual(u.web_url("/home/iito/repo"), "")
        self.assertEqual(u.web_url('https://evil.example/a/b"><x'), "")

    def test_a_tag_off_main_is_ignored(self):
        self.g("checkout", "-q", "-b", "side")
        side = self.commit("side")
        self.g("push", "-q", "origin", "side")
        self.tag("v9.0.0", side)
        self.g("checkout", "-q", "main")
        st = self.ask("apply", side)
        self.assertEqual(st["state"], "failed")
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)

    def test_running_ahead_of_the_latest_release_offers_nothing(self):
        self.tag("v1.0.0", self.first)
        two = self.push("v2")
        (self.deploy / ".deployed").write_text(two + "\n")  # deployed from main by hand
        st = self.ask("check")
        self.assertTrue(st["latest"]["ahead"])
        self.assertEqual(st["latest"]["sha"], two)
        self.assertIn("ahead of the latest release v1.0.0", st["message"])

    # The inherited tests drive main-tracking; here they would only re-run the same flows.
    for _n in [n for n in dir(UpdaterTest) if n.startswith("test_")]:
        locals()[_n] = None
