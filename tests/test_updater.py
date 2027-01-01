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
                    "HIROBA_HEALTH_WAIT": "2", "HIROBA_UPDATER_STATE": str(self.t / "state"), "HIROBA_TRACK": "main",
                    "HIROBA_BUILD_LOCK": str(self.t / "build.lock")}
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
        # The new tree carries a stand-in updater, so the refresh log shows whether anyone was asked to refresh.
        two = self.push("v2", self.stub("v2"))
        (self.fake / "fail-tests").write_text("")
        st = self.ask("apply", two)
        self.assertEqual(st["state"], "failed")
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertNotIn("compose", (self.t / "docker.log").read_text())
        # Tests that fail stop the update before anything is deployed, so no updater is asked to refresh. (A failed
        # health check is different: the update rolls back and the restored copy is asked; see
        # test_a_rolled_back_update_asks_the_restored_copy.)
        self.assertEqual(self.refresh_log(), [])
        (self.fake / "fail-tests").unlink()
        self.assertEqual(self.ask("check")["state"], "idle")
        self.assertEqual(self.refresh_log(), [])  # a plain check never refreshes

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

    def test_a_tree_with_the_parallel_runner_runs_its_tests_through_it(self):
        (self.work / "tests").mkdir(exist_ok=True)
        (self.work / "tests" / "run.py").write_text("# the tree's own runner\n")
        two = self.push("v2")
        self.assertEqual(self.ask("apply", two)["state"], "done")
        log = (self.t / "docker.log").read_text()
        self.assertIn("hiroba-test python3 tests/run.py tests.test_hiroba tests.test_hiroba_ids", log)
        self.assertIn("--network none", log)
        self.assertNotIn("-m unittest", log)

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


def load_updater():
    import importlib.util
    spec = importlib.util.spec_from_file_location("updater_branch_mod", UPDATER)
    u = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(u)
    return u


class BuildLockTest(UpdaterTest):
    """Prod's and dev's updaters share one blocking lock around the tests and the build."""

    def test_tests_and_builds_wait_for_the_shared_build_lock(self):
        import fcntl
        import time
        two = self.push("v2")
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "request.json").write_text(json.dumps({"id": "r1", "action": "apply", "sha": two}))
        with open(self.t / "build.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)  # another updater is building
            proc = subprocess.Popen([sys.executable, str(UPDATER)], env=self.env, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            time.sleep(1.5)
            self.assertIsNone(proc.poll())  # still waiting, not failed and not running
            log = self.t / "docker.log"
            self.assertFalse(log.exists() and "run --rm" in log.read_text())
        proc.wait(timeout=60)
        st = json.loads((self.dir / "status.json").read_text())
        self.assertEqual(st["state"], "done", st.get("log"))

    def test_only_the_builds_hold_the_lock_not_the_test_runs(self):
        # The fake docker tries the lock itself on every call and notes whether it was free.
        probe = ('python3 -c "import fcntl,os,sys\n'
                 'f=open(os.environ[\'HIROBA_BUILD_LOCK\'],\'w\')\n'
                 'try:\n fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB); print(\'free\')\n'
                 'except OSError: print(\'held\')" ')
        (self.t / "bin" / "docker").write_text(FAKE_DOCKER.replace(
            'echo "$*" >> "$FAKE_LOG"', 'echo "$* => $(' + probe + ')" >> "$FAKE_LOG"'))
        two = self.push("v2")
        self.assertEqual(self.ask("apply", two)["state"], "done")
        calls = [l.split(" => ") for l in (self.t / "docker.log").read_text().splitlines()]
        state = {c[0].split(" ")[0] + (" --build" if "--build" in c[0] else ""): c[1] for c in calls}
        self.assertEqual(state["build"], "held")
        self.assertEqual(state["run"], "free")  # the test runs (up to 2 x 30 min) don't hold up prod's rollback
        self.assertEqual(state["compose --build"], "held")

    def test_a_rollback_goes_on_when_another_updater_holds_the_lock(self):
        import fcntl
        two = self.push("v2")
        self.assertEqual(self.ask("apply", two)["state"], "done")
        self.env["HIROBA_ROLLBACK_LOCK_WAIT"] = "1"
        with open(self.t / "build.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)  # the dev updater is building, for a long time
            st = self.ask("rollback")
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertTrue(any("restoring without it" in l for l in st["log"]), st["log"])
        self.assertIn("up -d --build", (self.t / "docker.log").read_text().splitlines()[-1])

    def test_the_test_image_is_named_by_the_environment(self):
        self.env["HIROBA_TEST_IMAGE"] = "hiroba-dev-test"
        two = self.push("v2")
        self.assertEqual(self.ask("apply", two)["state"], "done")
        log = (self.t / "docker.log").read_text()
        self.assertIn("build -q -t hiroba-dev-test", log)
        self.assertIn("-w /src hiroba-dev-test python3", log)

    def test_prod_compose_calls_name_the_project_and_are_otherwise_unchanged(self):
        two = self.push("v2")
        self.assertEqual(self.ask("apply", two)["state"], "done")
        calls = [l for l in (self.t / "docker.log").read_text().splitlines() if l.startswith("compose")]
        self.assertEqual(calls, ["compose -p container -f container/compose.yml up -d --build"])
        # A project name the real hub already sets in its .env is the one passed, as compose would have used it.
        (self.deploy / "container" / ".env").write_text("HIROBA_GID=1003\nCOMPOSE_PROJECT_NAME=\"mine\"\n")
        (self.t / "docker.log").unlink()
        self.assertEqual(self.ask("rollback")["state"], "done")
        self.assertIn("compose -p mine -f container/compose.yml up -d --build\n", (self.t / "docker.log").read_text())

    def test_the_default_channel_has_no_branch_requests(self):
        for action in ("branches", "copy"):
            st = self.ask(action)
            self.assertEqual((st["state"], st["message"]), ("failed", "unknown request"))
        self.assertNotIn("branches", self.ask("check"))
        self.assertNotIn("image prune", (self.t / "docker.log").read_text() if (self.t / "docker.log").exists() else "")

    for _n in [n for n in dir(UpdaterTest) if n.startswith("test_")]:
        locals()[_n] = None


GIT_WRAPPER = """#!/bin/sh
echo "$*" >> "$FAKE_DIR/git.log"
"$REAL_GIT" "$@"; rc=$?
# A remote that answers ls-remote with more than heads: the updater must not trust the flag alone.
case "$*" in *ls-remote*) [ -f "$FAKE_DIR/extra-refs" ] && cat "$FAKE_DIR/extra-refs" ;; esac
exit $rc
"""


class BranchTrackTest(UpdaterTest):
    """HIROBA_TRACK=branch: a dev hub deploys any branch of the repo chosen on its page."""

    def setUp(self):
        super().setUp()
        self.env.update(HIROBA_TRACK="branch", REAL_GIT=shutil.which("git"), HIROBA_COPY_FROM=str(self.t / "prod"))
        bin_ = self.t / "bin"
        (bin_ / "git").write_text(GIT_WRAPPER)
        (bin_ / "git").chmod(0o755)
        # The fake docker also notes whether the cards had been copied when the hub was stopped or started.
        (bin_ / "docker").write_text(FAKE_DOCKER.replace(
            "  compose*) ", '  compose*) case "$*" in *--no-build*) [ -f "$FAKE_DIR/no-image" ] && { echo "no such image"; exit 1; } ;; esac; ', 1).replace(
            "  compose*) ", '  compose*) echo "$* | card=$(cat "$HIROBA_DATA/card.md" 2>/dev/null)" >> "$FAKE_DIR/events"; '))
        self.env["HIROBA_APPLY_INTERVAL"] = "0"
        self.write_env()
        self.make_prod()

    # -- fixtures
    def write_env(self, **override):
        """The dev hub's hand-written container/.env; a value of None leaves the line out."""
        vals = {"HIROBA_GID": "1003", "COMPOSE_PROJECT_NAME": "hiroba-dev", "HIROBA_NAME": "hiroba-dev",
                "HIROBA_IMAGE": "hiroba-dev:latest", "HIROBA_DEV": "1", "HIROBA_DATA": str(self.t / "drafts"),
                "HIROBA_CONFIG_DIR": str(self.t / "cfg-dev"), **override}
        (self.deploy / "container" / ".env").write_text("".join(f"{k}={v}\n" for k, v in vals.items() if v is not None))

    def make_prod(self):
        prod = self.t / "prod"
        (prod / ".review" / "update").mkdir(parents=True)
        (prod / ".review" / "local-agent").mkdir()
        for name, text in {"card.md": "prod card\n", ".review/state.json": "{}\n", ".review/decisions.jsonl": "{\"a\":1}\n",
                           ".review/reviewer.json": "PROD-PASSCODE", ".review/devices.json": "PROD-DEVICES",
                           ".review/push.json": "PROD-PUSH", ".review/vapid.json": "PROD-VAPID",
                           ".review/polls.json": "PROD-POLLS", ".review/reference.sqlite3": "PROD-DB",
                           ".review/reference.sqlite3-wal": "PROD-WAL", ".review/update/request.json": "PROD-REQUEST",
                           ".review/update/status.json": "PROD-STATUS", ".watch_cursor": "9", "half.tmp": "x",
                           ".review/keys.json": "PROD-KEYS", ".review/ref_pending.jsonl": "PROD-PENDING",
                           ".review/space_sort.json": "PROD-SORT", ".review/local-agent/key": "PROD-LOCAL-KEY"}.items():
            (prod / name).write_text(text)
        (prod / "outside-link").symlink_to("/etc/hosts")
        dev = self.t / "drafts"
        (dev / ".review" / "update").mkdir(parents=True)
        for name, text in {".review/reviewer.json": "DEV-PASSCODE", ".review/devices.json": "DEV-DEVICES",
                           ".review/keys.json": "DEV-THROWAWAY-KEYS", "old.md": "stale dev card\n"}.items():
            (dev / name).write_text(text)
        self.prod = prod

    def tree(self, root):
        out = {}
        for p in sorted(root.rglob("*")):
            st = p.lstat()
            out[str(p.relative_to(root))] = (st.st_mtime_ns, st.st_ino, st.st_nlink, p.read_bytes() if p.is_file() and not p.is_symlink() else b"")
        return out

    def branch(self, name, label=None, base=None):
        """A branch on origin with one commit of its own; returns the sha."""
        self.g("checkout", "-q", "-B", name, *([base] if base else []))
        sha = self.commit(label or name)
        self.g("push", "-q", "-f", "origin", f"{name}:refs/heads/{name}")
        self.g("checkout", "-q", "main")
        return sha

    UNSET = object()

    def ask_b(self, action, branch=UNSET, sha=None, **extra):
        self.dir.mkdir(parents=True, exist_ok=True)
        req = {"id": "r1", "action": action, **extra}
        if branch is not self.UNSET:
            req["branch"] = branch
        if sha is not None:
            req["sha"] = sha
        (self.dir / "request.json").write_text(json.dumps(req))
        subprocess.run([sys.executable, str(UPDATER)], env=self.env, check=True, capture_output=True, timeout=120)
        return json.loads((self.dir / "status.json").read_text())

    def git_log(self):
        f = self.fake / "git.log"
        return f.read_text().splitlines() if f.exists() else []

    def docker_log(self):
        f = self.t / "docker.log"
        return f.read_text() if f.exists() else ""

    # -- listing
    def test_branches_lists_heads_only_and_checks_every_name(self):
        self.env["HIROBA_BRANCH_PREFIX"] = "*"  # this test is about arbitrary names (heads, pull refs, odd characters), not the prefix
        fx = self.branch("dev/x")
        self.g("push", "-q", "origin", f"{fx}:refs/pull/1/head")  # a pull request: never deployable
        self.branch("é-branch")                                   # git allows it, the updater's pattern doesn't
        (self.fake / "extra-refs").write_text(f"{fx}\trefs/pull/2/head\n{fx}\trefs/tags/v1\n{fx}\trefs/remotes/o/x\n{fx}\tHEAD\n")
        st = self.ask_b("branches")
        self.assertEqual(st["state"], "idle", st.get("log"))
        self.assertEqual(st["track"], "branch")
        self.assertEqual(st["branches"], [{"name": "dev/x", "sha": fx}, {"name": "main", "sha": self.first}])
        self.assertTrue(any(l.endswith(" ls-remote --heads origin") for l in self.git_log()), self.git_log())
        self.assertEqual(st["branch"], "")  # nothing deployed from a branch yet

    def test_the_default_prefix_hides_and_refuses_every_other_branch(self):
        fx = self.branch("dev/x")
        others = {n: self.branch(n) for n in ("feature/y", "release/1.0", "next-0.22", "credits")}
        st = self.ask_b("branches")
        self.assertEqual([b["name"] for b in st["branches"]], ["dev/x"])  # not main, not the release or feature branches
        self.assertEqual(st["branch_prefix"], "dev/")
        before = len(self.git_log())  # listing the branches above ran ls-remote; refusing one must not
        for name, sha in {**others, "main": self.first}.items():
            st = self.ask_b("apply", name, sha)
            self.assertEqual(st["state"], "failed", name)
            self.assertIn("only branches named dev/", st["message"], name)
        # Refused before any fetch or ls-remote, and before docker.
        self.assertFalse([l for l in self.git_log() if " fetch " in l])
        self.assertEqual([l for l in self.git_log()[before:] if "ls-remote" in l], [])
        self.assertEqual(self.docker_log(), "")
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertEqual(self.ask_b("apply", "dev/x", fx)["state"], "done")  # the prefixed one still deploys

    def test_the_status_carries_the_prefix_and_the_environment_sets_it(self):
        self.branch("dev/x")
        st = self.ask_b("check")  # a plain check lists the branches too, not only "branches"
        self.assertEqual((st["branch_prefix"], [b["name"] for b in st["branches"]]), ("dev/", ["dev/x"]))  # not main
        self.env["HIROBA_BRANCH_PREFIX"] = "next/"
        a = self.branch("next/a", base="main")
        st = self.ask_b("branches")
        self.assertEqual((st["branch_prefix"], [b["name"] for b in st["branches"]]), ("next/", ["next/a"]))
        self.assertEqual(self.ask_b("apply", "dev/x", self.g("rev-parse", "dev/x"))["state"], "failed")
        self.assertEqual(self.ask_b("apply", "next/a", a)["state"], "done")
        self.env["HIROBA_BRANCH_PREFIX"] = "*"  # the one way to "any branch": on purpose, in the environment form
        st = self.ask_b("branches")
        self.assertEqual((st["branch_prefix"], sorted(b["name"] for b in st["branches"])), ("", ["dev/x", "main", "next/a"]))
        for junk in ("", "dev", "/", "a/b/", "-x/", "x" * 40 + "/", "a b/", "dev/\n"):
            self.env["HIROBA_BRANCH_PREFIX"] = junk  # a bad or blank value never means "any branch"
            st = self.ask_b("branches")
            self.assertEqual((st["branch_prefix"], [b["name"] for b in st["branches"]]), ("dev/", ["dev/x"]), junk)

    def test_branch_offered_is_case_sensitive_and_needs_a_name_after_the_prefix(self):
        # Called directly: a remote that lists "DEV/x" would otherwise be the only thing in the way. apply checks
        # branch_offered before any git or docker call, and the default-prefix test shows a refusal there stops
        # the deploy, so a prefix alone or a look-alike is refused here once rather than through 14 deploys.
        u = load_updater()
        self.assertTrue(u.branch_offered("dev/x"))
        for name in ("DEV/x", "Dev/x", "dev/", "dev", "devx", "dev//x", "dev/../x", "main", None, 5, " dev/x", "dev/x\n",
                     "xdev/x", "dev\\x", "/dev/x", "refs/heads/dev/x", "dev/.x"):
            self.assertFalse(u.branch_offered(name), name)

    def test_the_credits_branch_is_not_listed_and_cannot_be_deployed(self):
        # `credits` holds only the README's generated table: it is never a hub.
        self.env["HIROBA_BRANCH_PREFIX"] = "*"  # so only the skip list stands between `credits` and the picker
        c = self.branch("credits")
        st = self.ask_b("branches")
        self.assertEqual([b["name"] for b in st["branches"]], ["main"])
        st = self.ask_b("apply", "credits", c)
        self.assertEqual(st["state"], "failed", st.get("log"))
        self.assertEqual(self.docker_log(), "")

    def test_the_list_is_cut_at_100(self):
        for i in range(103):
            self.g("push", "-q", "origin", f"{self.first}:refs/heads/dev/b{i:03d}")
        st = self.ask_b("branches")
        self.assertEqual(len(st["branches"]), 100)
        self.assertIn("103 in all", st["message"])

    # -- deploying
    def test_apply_deploys_the_branch_after_the_tests_and_records_it(self):
        fx = self.branch("dev/x")
        st = self.ask_b("apply", "dev/x", fx)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), fx)
        self.assertEqual((self.deploy / "container" / ".env").read_text().split()[0], "HIROBA_GID=1003")
        self.assertEqual((st["branch"], st["running"]["sha"], st["previous"]["sha"]), ("dev/x", fx, self.first))
        self.assertEqual(json.loads((self.t / "state" / "branch.json").read_text()), {"branch": "dev/x", "sha": fx})  # v1's branch isn't known
        fetch = [l for l in self.git_log() if l.startswith("-C") and " fetch " in l]
        self.assertEqual(len(fetch), 1)
        self.assertTrue(fetch[0].endswith("fetch --quiet --no-tags --force origin +refs/heads/dev/x:refs/remotes/origin/dev/x"), fetch)
        log = self.docker_log()
        self.assertLess(log.index("run --rm --network none"), log.index("compose"))
        self.assertEqual(self.ask_b("check")["branch"], "dev/x")  # a later check still names it
        # Roll back: the branch name is only claimed while its commit runs.
        st = self.ask_b("rollback")
        self.assertEqual((st["state"], st["branch"], st["running"]["sha"]), ("done", "", self.first))

    def test_a_force_pushed_or_unrelated_branch_is_deployable(self):
        # No fast-forward rule on this channel: switching to a branch from other history is normal.
        self.g("checkout", "-q", "--orphan", "rewrite")
        other = self.commit("unrelated")
        self.g("push", "-q", "-f", "origin", "rewrite:refs/heads/dev/rewrite")
        st = self.ask_b("apply", "dev/rewrite", other)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual(st["branch"], "dev/rewrite")

    def test_the_deployed_copy_of_the_updater_is_never_run_on_the_host(self):
        # The branch's own updater.py is branch code: the dev updater runs only released code on the host.
        fx = self.push_branch_with_stub()
        st = self.ask_b("apply", "dev/stub", fx)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual(self.refresh_log(), [])

    def push_branch_with_stub(self):
        self.g("checkout", "-q", "-B", "dev/stub")
        sha = self.commit("stub", self.stub("branch"))
        self.g("push", "-q", "origin", "dev/stub:refs/heads/dev/stub")
        self.g("checkout", "-q", "main")
        return sha

    def test_the_sha_must_equal_the_fetched_tip(self):
        fx = self.branch("dev/x")
        for sha in (self.first, fx[:7], fx.upper(), "", None):
            st = self.ask_b("apply", "dev/x", sha)
            self.assertEqual(st["state"], "failed", (sha, st.get("log")))
        moved = self.branch("dev/x", "x2")  # pushed again after the page listed fx
        st = self.ask_b("apply", "dev/x", fx)
        self.assertEqual(st["state"], "failed")
        self.assertIn(moved[:7], st["message"])
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertNotIn("compose", self.docker_log())

    def test_a_pull_request_ref_or_an_unknown_branch_is_not_deployable(self):
        # With the default dev/ prefix every name below fails the prefix check first: "*" lets them reach the check
        # this test is about, that a name must be a branch head of the repo (a pull request ref isn't one).
        self.env["HIROBA_BRANCH_PREFIX"] = "*"
        fx = self.branch("dev/x")
        self.g("push", "-q", "origin", f"{fx}:refs/pull/1/head")
        for name in ("pull/1/head", "refs/pull/1/head", "no-such-branch", "DEV/x"):
            st = self.ask_b("apply", name, fx)
            self.assertEqual(st["state"], "failed", (name, st.get("log")))
            self.assertIn("isn't a branch of the repo", st["message"], name)
        self.assertFalse([l for l in self.git_log() if " fetch " in l])
        self.assertNotIn("compose", self.docker_log())

    HOSTILE = ["../x", "a/../b", "a..b", "a//b", "a/", "x.lock", "a.lock/b", "a/.hidden", ".hidden", "-x", "--upload-pack=touch /tmp/pwn",
               "a b", "a@{b", "@{-1}", "HEAD", "a/b.", "main\n", "main;id", "$(id)", "`id`", "a\\b", "é", "a" * 101, "feature.", "", None, 5, ["main"], {"a": 1}]

    def test_hostile_branch_names_stop_before_git(self):
        self.env["HIROBA_BRANCH_PREFIX"] = "*"  # name validation on its own: with the prefix most of these fail on that first
        fx = self.branch("dev/x")
        for name in self.HOSTILE:
            st = self.ask_b("apply", name, fx)
            self.assertEqual(st["state"], "failed", (name, st.get("log")))
            self.assertIn("branch name", st["message"], name)
        self.assertEqual([l for l in self.git_log() if " fetch " in l or "ls-remote" in l], [])
        self.assertEqual(self.docker_log(), "")
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)

    def test_each_name_guard_stands_on_its_own(self):
        import re
        u = load_updater()
        real_run, real_re = u.subprocess.run, u.BRANCH_RE

        class Accepts:  # git check-ref-format, patched to accept everything
            returncode = 0

        def stage(regex, git):
            u.BRANCH_RE = regex if regex is not None else real_re
            u.subprocess.run = (lambda *a, **k: Accepts()) if git else real_run

        try:
            # 1. Only this file's own rules answer (the pattern and git both patched open).
            stage(re.compile(r".*", re.S), True)
            for name in ("dev/x-1.2", "main", "a" * 100, "fix_1/ok"):
                self.assertTrue(u.valid_branch(name), name)
            for name in ("a..b", "a//b", "a/", "x.lock", "a.lock/b", "a/.b", "a@{b", None, 7):
                self.assertFalse(u.valid_branch(name), name)
            # 2. The pattern alone (git patched open).
            stage(None, True)
            for name in ("a b", "-x", "--upload-pack=x", "é", "a\n", "$(id)", ";ls", "`id`", "a\\b", "a" * 101, ""):
                self.assertFalse(u.valid_branch(name), name)
            # 3. git's own check alone: names the rules above let through.
            stage(re.compile(r".*", re.S), False)
            self.assertTrue(u.valid_branch("dev/x"))
            for name in ("feature.", "a/b.", "a~b", "a^b", "a:b", "a b"):
                self.assertFalse(u.valid_branch(name), name)
        finally:
            u.BRANCH_RE, u.subprocess.run = real_re, real_run

    def test_min_base_refuses_a_branch_without_the_tag(self):
        self.env["HIROBA_MIN_BASE"] = "v0.19.0"
        self.branch("dev/old")                      # forks from v1
        self.g("checkout", "-q", "main")
        released = self.push("release")
        self.tag("v0.19.0", released)
        new = self.branch("dev/new", base="main")
        old_sha = self.g("rev-parse", "dev/old")
        st = self.ask_b("apply", "dev/old", old_sha)
        self.assertEqual(st["state"], "failed")
        self.assertIn("v0.19.0", st["message"])
        self.assertNotIn("compose", self.docker_log())
        # A minimum base tag that does not exist refuses every branch, even one the real tag would let through.
        self.env["HIROBA_MIN_BASE"] = "v9.9.9"
        self.assertEqual(self.ask_b("apply", "dev/new", new)["state"], "failed")
        self.assertNotIn("compose", self.docker_log())
        self.env["HIROBA_MIN_BASE"] = "v0.19.0"
        st = self.ask_b("apply", "dev/new", new)
        self.assertEqual(st["state"], "done", st.get("log"))

    def test_a_min_base_tag_that_moved_is_fetched_again(self):
        # After a history rewrite the tag names a new commit; the hub's copy still had the old one, which no
        # new branch contains, so every branch was refused with "doesn't contain v0.19.0".
        self.env["HIROBA_MIN_BASE"] = "v0.19.0"
        side = self.branch("dev/side")
        self.tag("v0.19.0", side)
        self.assertEqual(self.ask_b("apply", "dev/side", side)["state"], "done")  # the hub's copy now has the tag
        self.g("checkout", "-q", "main")
        released = self.push("release")  # main doesn't contain the old tag's commit
        self.g("tag", "-f", "v0.19.0", released)
        self.g("push", "-q", "-f", "origin", "v0.19.0")
        new = self.branch("dev/new", base="main")
        st = self.ask_b("apply", "dev/new", new)
        self.assertEqual(st["state"], "done", st.get("log"))

    def test_failing_tests_leave_the_dev_hub_and_its_branch_alone(self):
        fx = self.branch("dev/x")
        (self.fake / "fail-tests").write_text("")
        st = self.ask_b("apply", "dev/x", fx)
        self.assertEqual(st["state"], "failed")
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertEqual(st.get("branch", ""), "")
        self.assertFalse((self.t / "state" / "branch.json").exists())
        self.assertNotIn("compose", self.docker_log())
        self.assertFalse((self.t / "drafts" / "card.md").exists())  # no copy before the tests passed

    def test_a_branch_that_does_not_come_up_is_rolled_back(self):
        fx = self.branch("dev/x")
        (self.fake / "broken").write_text(fx)
        st = self.ask_b("apply", "dev/x", fx)
        self.assertEqual(st["state"], "rolled-back", st.get("log"))
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertFalse((self.t / "state" / "branch.json").exists())
        self.assertNotEqual(st.get("branch"), "dev/x")

    def test_dangling_images_of_the_project_are_pruned_after_a_deploy(self):
        fx = self.branch("dev/x")
        self.ask_b("apply", "dev/x", fx)
        self.assertIn("image prune -f --filter label=com.docker.compose.project=hiroba-dev", self.docker_log())

    # -- the copy
    def test_a_deploy_copies_the_cards_before_the_hub_starts_and_keeps_the_dev_files(self):
        before = self.tree(self.prod)
        fx = self.branch("dev/x")
        st = self.ask_b("apply", "dev/x", fx)
        self.assertEqual(st["state"], "done", st.get("log"))
        dev = self.t / "drafts"
        self.assertEqual((dev / "card.md").read_text(), "prod card\n")
        self.assertEqual((dev / ".review" / "decisions.jsonl").read_text(), "{\"a\":1}\n")
        self.assertFalse((dev / "old.md").exists())  # --delete: dev is a copy of prod, not a mix
        # Nothing secret or device-bound came across, and the dev files of those names survived --delete.
        self.assertEqual((dev / ".review" / "reviewer.json").read_text(), "DEV-PASSCODE")
        self.assertEqual((dev / ".review" / "devices.json").read_text(), "DEV-DEVICES")
        for name in ("push.json", "vapid.json", "polls.json", "reference.sqlite3", "reference.sqlite3-wal",
                     "ref_pending.jsonl", "space_sort.json", "local-agent"):
            self.assertFalse((dev / ".review" / name).exists(), name)
        # No production key material (design 8.6): the dev hub's own throwaway keys.json stays as it was.
        self.assertEqual((dev / ".review" / "keys.json").read_text(), "DEV-THROWAWAY-KEYS")
        for name in (".watch_cursor", "half.tmp", "outside-link"):
            self.assertFalse((dev / name).exists(), name)
        self.assertNotIn("PROD-REQUEST", "".join(p.read_text() for p in (dev / ".review" / "update").iterdir() if p.is_file()))
        self.assertFalse((dev / ".review" / "update" / "request.json").exists())  # it would start the dev updater
        # The cards were there before the hub was stopped-and-started again, and the hub was stopped first.
        events = (self.fake / "events").read_text().splitlines()
        stop = next(i for i, l in enumerate(events) if " stop " in f" {l.split('|')[0]} ")
        up = next(i for i, l in enumerate(events) if " up " in f" {l.split('|')[0]} ")
        self.assertLess(stop, up)
        self.assertTrue(events[up].endswith("card=prod card"), events[up])
        self.assertTrue(events[stop].endswith("card="), events[stop])
        self.assertEqual(self.tree(self.prod), before)  # the real hub's folder: not touched at all, no hard links
        self.assertTrue(all(v[2] == 1 for k, v in self.tree(self.prod).items() if (self.prod / k).is_file()))
        self.assertTrue(all(v[2] == 1 for k, v in self.tree(dev).items() if (dev / k).is_file()))

    def test_the_copy_action_refreshes_the_cards_without_a_build(self):
        fx = self.branch("dev/x")
        self.ask_b("apply", "dev/x", fx)
        (self.prod / "card.md").write_text("newer prod card\n")
        (self.t / "drafts" / "dev-only.md").write_text("made on dev\n")
        (self.t / "docker.log").unlink()
        st = self.ask_b("copy")
        self.assertEqual((st["state"], st["message"]), ("done", "copied the cards again"), st.get("log"))
        self.assertEqual((self.t / "drafts" / "card.md").read_text(), "newer prod card\n")
        self.assertFalse((self.t / "drafts" / "dev-only.md").exists())
        log = self.docker_log()
        self.assertIn("compose -p hiroba-dev -f container/compose.yml stop", log)
        self.assertIn("compose -p hiroba-dev -f container/compose.yml up -d --no-build\n", log)
        self.assertNotIn(" --build", log)
        self.assertNotIn("run --rm", log)  # no tests for a copy
        self.assertEqual((self.prod / "card.md").read_text(), "newer prod card\n")

    def test_run_tests_on_demand_tests_what_runs_and_switches_nothing(self):
        fx = self.branch("dev/x")
        self.ask_b("apply", "dev/x", fx)
        (self.t / "docker.log").unlink()
        st = self.ask_b("test", sha="f" * 40)  # nothing in the request picks what is tested
        self.assertEqual((st["state"], st["message"]), ("done", f"tests passed for {fx[:7]}"), st.get("log"))
        self.assertTrue(st["tests_available"])
        log = self.docker_log()
        self.assertEqual(log.count("run --rm --network none"), 1)
        self.assertNotIn("compose", log)
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), fx)

    def test_run_tests_on_demand_reports_a_failure_and_a_one_off(self):
        fx = self.branch("dev/x")
        self.ask_b("apply", "dev/x", fx)
        (self.fake / "flaky").write_text("")
        st = self.ask_b("test")
        self.assertEqual((st["state"], st["message"]), ("done", f"tests passed for {fx[:7]}, but the first run failed: see the log"))
        (self.fake / "fail-tests").write_text("")
        self.assertEqual(self.ask_b("test")["state"], "failed")
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), fx)

    def test_the_tests_never_read_a_host_file_through_the_branch(self):
        secret = self.t / "host-secret"
        secret.write_text("tests/hunter2.py\nhunter2\n")
        for i, rel in enumerate(("updater/tests.txt", "container/Dockerfile.test", "updater")):
            self.g("checkout", "-q", "-B", f"dev/link{i}", "main")
            path = self.work / SUB / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_dir():
                shutil.rmtree(path)
            path.unlink(missing_ok=True)
            path.symlink_to(secret)
            sha = self.commit(f"link {i}")
            self.g("push", "-q", "origin", f"dev/link{i}")
            self.g("checkout", "-q", "main")
            (self.deploy / ".deployed").write_text(sha + "\n")
            (self.t / "src").exists() and subprocess.run(["git", "-C", str(self.t / "src"), "fetch", "-q", "origin"], check=True)
            st = self.ask_b("test")
            self.assertEqual(st["state"], "failed", (rel, st.get("log")))
            self.assertIn("symbolic link", st["message"])
            self.assertNotIn("hunter2", json.dumps(st))
            self.assertNotIn("build -q", self.docker_log() if (self.t / "docker.log").exists() else "")

    def test_the_copy_refuses_a_source_that_overlaps_the_dev_folder(self):
        (self.t / "drafts" / "keep.md").write_text("mine\n")
        for src in (self.t / "drafts", self.t, self.t / "drafts" / ".review"):
            self.env["HIROBA_COPY_FROM"] = str(src)
            st = self.ask_b("copy")
            self.assertEqual(st["state"], "failed", (src, st.get("log")))
            self.assertIn("inside each other", st["message"])
            self.assertEqual((self.t / "drafts" / "keep.md").read_text(), "mine\n")
        self.assertNotIn(" stop", self.docker_log())

    def test_the_copy_refuses_without_a_source_or_a_hub(self):
        self.env["HIROBA_COPY_FROM"] = str(self.t / "nowhere")
        self.assertIn("isn't a folder", self.ask_b("copy")["message"])
        del self.env["HIROBA_COPY_FROM"]
        self.assertIn("HIROBA_COPY_FROM", self.ask_b("copy")["message"])

    def test_a_deploy_without_a_copy_source_copies_nothing(self):
        del self.env["HIROBA_COPY_FROM"]
        fx = self.branch("dev/x")
        self.assertEqual(self.ask_b("apply", "dev/x", fx)["state"], "done")
        self.assertTrue((self.t / "drafts" / "old.md").exists())

    # -- the dev hub's .env is checked before anything is run
    def refused_everywhere(self, why):
        fx = self.branch("dev/x")
        (self.t / "drafts" / "keep.md").write_text("mine\n")
        for action in ("apply", "copy", "rollback"):
            st = self.ask_b(action, "dev/x", fx) if action == "apply" else self.ask_b(action)
            self.assertEqual(st["state"], "failed", (why, action, st.get("log")))
            self.assertIn("refusing", st["message"], (why, action))
        self.assertEqual(self.docker_log(), "", why)  # no docker call of any kind: no stop, up, build, run or prune
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertEqual([l for l in self.git_log() if " fetch " in l or "ls-remote" in l], [], why)
        self.assertEqual((self.t / "drafts" / "keep.md").read_text(), "mine\n")
        self.assertTrue((self.t / "drafts" / "old.md").exists())  # no rsync --delete ran

    def test_a_dev_env_that_could_reach_the_real_hub_refuses_before_any_docker_call(self):
        home = Path.home()
        link = self.t / "link"
        link.symlink_to(home / ".config" / "hiroba")
        bad = {"COMPOSE_PROJECT_NAME": [None, "container", "Container", ""], "HIROBA_NAME": [None, "hiroba"],
               "HIROBA_IMAGE": [None, "hiroba:latest", "hiroba"], "HIROBA_DEV": [None, "0", ""],
               "HIROBA_CONFIG_DIR": [None, "~/.config/hiroba", str(home / ".config" / "hiroba"), "${HOME}/.config/hiroba",
                                     str(home / ".config" / "hiroba") + "/", str(link)],
               }
        for key, values in bad.items():
            for v in values:
                with self.subTest(key=key, value=v):
                    self.write_env(**{key: v})
                    if self.docker_log():
                        (self.t / "docker.log").unlink()
                    self.refused_everywhere(f"{key}={v}")
        self.write_env()
        st = self.ask_b("copy")  # a correct .env goes through
        self.assertEqual(st["state"], "done", st.get("log"))

    def test_the_mounted_drafts_folder_must_be_the_dev_one(self):
        # Compose lets the updater's own HIROBA_DATA beat the .env, so this is checked in-process, without it.
        u = load_updater()
        for k in [k for k in os.environ if k.startswith(("HIROBA_", "COMPOSE_"))]:
            self.addCleanup(os.environ.__setitem__, k, os.environ[k])
            del os.environ[k]
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("HIROBA_DATA",)])
        u.DEPLOY, u.DATA = self.deploy, self.t / "drafts"
        for data in (None, str(Path.home() / "drafts"), str(self.prod), str(self.t / "elsewhere"), "~/drafts"):
            self.write_env(HIROBA_DATA=data)
            with self.assertRaises(RuntimeError, msg=data) as cm:
                u.dev_guard()
            self.assertIn("HIROBA_DATA", str(cm.exception))
        self.write_env()
        self.assertEqual(u.dev_guard(), "hiroba-dev")

    def test_the_process_environment_overrides_the_env_file_as_compose_does(self):
        self.env["HIROBA_NAME"] = "hiroba"
        self.refused_everywhere("HIROBA_NAME in the updater's own environment")

    def test_the_dev_updater_refuses_the_real_hubs_server_folder(self):
        self.env["HIROBA_PROD_DEPLOY"] = str(self.deploy)
        self.refused_everywhere("DEPLOY is prod's")
        self.env["HIROBA_PROD_DEPLOY"] = str(self.t)  # prod's folder around the dev drafts
        self.refused_everywhere("drafts overlap prod's deploy")

    def test_every_dev_compose_call_names_the_project(self):
        fx = self.branch("dev/x")
        self.assertEqual(self.ask_b("apply", "dev/x", fx)["state"], "done")
        self.assertEqual(self.ask_b("copy")["state"], "done")
        self.assertEqual(self.ask_b("rollback")["state"], "done")
        calls = [l for l in self.docker_log().splitlines() if l.startswith("compose")]
        self.assertGreaterEqual(len(calls), 5)
        for c in calls:
            self.assertTrue(c.startswith("compose -p hiroba-dev -f container/compose.yml "), c)

    def test_a_copy_does_not_build_and_says_so_when_the_image_is_missing(self):
        fx = self.branch("dev/x")
        self.ask_b("apply", "dev/x", fx)
        (self.fake / "no-image").write_text("")
        (self.t / "docker.log").unlink()
        st = self.ask_b("copy")
        self.assertEqual(st["state"], "failed")
        self.assertIn("without a build", st["message"])
        self.assertIn("up -d --no-build", self.docker_log())
        self.assertNotIn(" --build", self.docker_log())

    def test_branch_deploys_are_rate_limited(self):
        self.env["HIROBA_APPLY_INTERVAL"] = "60"
        fx = self.branch("dev/x")
        fy = self.branch("dev/y")
        self.assertEqual(self.ask_b("apply", "dev/x", fx)["state"], "done")
        runs = self.docker_log().count("run --rm")
        st = self.ask_b("apply", "dev/y", fy)
        self.assertEqual(st["state"], "failed")
        self.assertIn("wait", st["message"])
        self.assertEqual(self.docker_log().count("run --rm"), runs)  # refused before the tests
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), fx)
        (self.t / "state" / "last-apply").write_text(str(__import__("time").time() - 61))
        self.assertEqual(self.ask_b("apply", "dev/y", fy)["state"], "done")

    def test_branch_json_keeps_the_last_two_so_a_rollback_still_names_the_branch(self):
        fx = self.branch("dev/x")
        fy = self.branch("dev/y")
        self.ask_b("apply", "dev/x", fx)
        st = self.ask_b("apply", "dev/y", fy)
        self.assertEqual(json.loads((self.t / "state" / "branch.json").read_text()),
                         {"branch": "dev/y", "sha": fy, "previous": {"branch": "dev/x", "sha": fx}})
        st = self.ask_b("rollback")
        self.assertEqual((st["state"], st["branch"], st["running"]["sha"]), ("done", "dev/x", fx))
        self.assertEqual(self.ask_b("check")["branch"], "dev/x")
        st = self.ask_b("rollback")  # and forward again
        self.assertEqual((st["branch"], st["running"]["sha"]), ("dev/y", fy))

    def test_the_hub_and_the_updater_refuse_the_same_hostile_names(self):
        sys.path.insert(0, str(UPDATER.parent.parent))
        self.addCleanup(sys.path.remove, str(UPDATER.parent.parent))
        hub_update = __import__("hub.update", fromlist=["valid_branch"])
        u = load_updater()
        for name in self.HOSTILE + ["a/b.", "feature.", "HEAD", "main", "dev/x-1.2", "a./b", "fix_1/ok"]:
            self.assertEqual(hub_update.valid_branch(name), u.valid_branch(name), repr(name))
        for name in ("a/b.", "feature.", "HEAD"):
            self.assertFalse(hub_update.valid_branch(name), name)

    # The inherited tests drive the main channel; this class has its own.
    for _n in [n for n in dir(UpdaterTest) if n.startswith("test_")]:
        locals()[_n] = None


FAKE_DOCKER_ENV = FAKE_DOCKER.replace(
    "  compose*) ", '  compose*) echo "$COMPOSE_PROJECT_NAME|$HIROBA_NAME|$HIROBA_IMAGE|$HIROBA_DEV|$HIROBA_DATA|$HIROBA_CONFIG_DIR" '
                   '>> "$FAKE_DIR/composeenv"; echo "$COMPOSE_FILE|$COMPOSE_PROFILES|$COMPOSE_ENV_FILES|$COMPOSE_PATH_SEPARATOR" '
                   '>> "$FAKE_DIR/composeextra"; ', 1)


class HubModeTest(UpdaterTest):
    """`updater.py --hub NAME`: everything comes from ~/.config/hiroba-updater/NAME.json (HOME is the temp folder)."""

    def setUp(self):
        super().setUp()
        self.rt = Path(os.path.realpath(self.t))
        self.cfgdir = self.t / ".config" / "hiroba-updater"
        self.cfgdir.mkdir(parents=True)
        self.cfgdir.chmod(0o700)
        (self.t / "bin" / "docker").write_text(FAKE_DOCKER_ENV)
        self.port = int(self.health.rsplit(":", 1)[1].split("/")[0])
        # Decoys: with --hub the environment's hub settings are ignored. (HIROBA_DATA stays: the stub updater reads it.)
        self.env = {k: v for k, v in self.env.items() if k not in ("HIROBA_SRC", "HIROBA_DEPLOY", "HIROBA_HEALTH", "HIROBA_UPDATER_STATE")}
        self.env.update(HOME=str(self.t), HIROBA_TRACK="main", HIROBA_SRC="/nonexistent", HIROBA_DEPLOY="/nonexistent",
                        HIROBA_APPLY_INTERVAL="0", HIROBA_HEALTH="http://127.0.0.1:1/login", COMPOSE_PROJECT_NAME="evil")
        self.write_cfg()
        self.dir.mkdir(parents=True, exist_ok=True)

    # -- fixtures
    def cfg_dict(self, name="default", **over):
        d = {"name": name, "port": self.port, "src": str(self.rt / "src"), "deploy": str(self.rt / "hiroba-server"),
             "data": str(self.rt / "drafts"), "config_dir": str(self.rt / f"cfg-{name}"), "state": str(self.rt / "state"),
             "project": "container", "container": "hiroba", "image": "hiroba:latest", "test_image": "hiroba-test",
             "allow_channels": ["releases", "main", "branch"], "min_base": "", "dev": False}
        d.update(over)
        return {k: v for k, v in d.items() if v is not None}

    def write_cfg(self, name="default", mode=0o600, **over):
        f = self.cfgdir / f"{name}.json"
        f.write_text(json.dumps(self.cfg_dict(name, **over)))
        f.chmod(mode)
        return f

    def second(self, name="dev", **over):
        """A second registered hub, distinct in everything unless `over` says otherwise."""
        base = dict(port=self.port + 1, src=str(self.rt / f"hiroba-{name}-src"), deploy=str(self.rt / f"hiroba-{name}-server"),
                    data=str(self.rt / f"drafts-{name}"), config_dir=str(self.rt / f"cfg-{name}"), state=str(self.rt / f"state-{name}"),
                    project=f"hiroba-{name}", container=f"hiroba-{name}", image=f"hiroba-{name}:latest", test_image=f"hiroba-{name}-test")
        base.update(over)
        return self.write_cfg(name, **base)

    def run_hub(self, *args, name="default", env=None):
        return subprocess.run([sys.executable, str(UPDATER), "--hub", name, *args], env=env or self.env,
                              capture_output=True, text=True, timeout=120)

    def ask_hub(self, action, hub="default", drafts=None, **fields):
        d = Path(drafts) if drafts else self.dir
        d.mkdir(parents=True, exist_ok=True)
        (d / "request.json").write_text(json.dumps({"id": "r1", "action": action, **fields}))
        r = self.run_hub(name=hub)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads((d / "status.json").read_text())

    def docker_log(self):
        f = self.t / "docker.log"
        return f.read_text() if f.exists() else ""

    def composeenv(self):
        f = self.fake / "composeenv"
        return f.read_text().splitlines() if f.exists() else []

    def channel_file(self):
        f = self.t / "state" / "channel.json"
        return json.loads(f.read_text()) if f.exists() else None

    def release(self, label, tag, updater=None):
        sha = self.push(label, updater)
        self.tag(tag, sha)
        return sha

    def push_compose(self, label, text):
        self.commit(label)
        (self.work / SUB / "container" / "compose.yml").write_text(text)
        self.g("add", "-A")
        self.g("commit", "-q", "--amend", "--no-edit")
        self.g("push", "-q", "origin", "main")
        return self.g("rev-parse", "HEAD")

    def go_to(self, channel):
        st = self.ask_hub("channel", channel=channel)
        self.assertEqual((st["state"], st["channel"]), ("idle", channel), st.get("log"))

    # -- package 1: --hub and the host config
    def test_the_config_decides_and_the_environment_is_ignored(self):
        two = self.release("v2", "v0.2.0")
        st = self.ask_hub("check")
        self.assertEqual((st["state"], st["hub"], st["channel"], st["track"]), ("idle", "default", "releases", "releases"), st.get("log"))
        self.assertEqual(st["allow_channels"], ["releases", "main", "branch"])
        self.assertEqual(st["latest"]["sha"], two)  # HIROBA_TRACK=main and a bogus HIROBA_SRC in the environment changed nothing
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), two)
        self.assertEqual(self.composeenv(), ["container|hiroba|hiroba:latest||" + f"{self.rt}/drafts|{self.rt}/cfg-default"])
        self.assertIn("compose -p container -f container/compose.yml up -d --build", self.docker_log())

    def test_compose_files_and_profiles_from_our_environment_do_not_reach_compose(self):
        two = self.release("v2", "v0.2.0")
        self.env.update(COMPOSE_FILE="/etc/evil.yml", COMPOSE_PROFILES="x", COMPOSE_ENV_FILES="/etc/passwd", COMPOSE_PATH_SEPARATOR=":",
                        HIROBA_NAME="evil", HIROBA_IMAGE="evil", HIROBA_CONFIG_DIR="/etc")
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")
        self.assertEqual((self.fake / "composeextra").read_text().strip(), "|||")
        self.assertEqual(self.composeenv()[0].split("|")[1:3], ["hiroba", "hiroba:latest"])

    def test_the_guard_also_stands_in_front_of_compose_itself(self):
        self.second(project="container")  # collides with the default hub
        u = load_updater()
        u.HOME = self.t
        u.configure_hub = None
        u.HUB_NAME, u.HUB = "default", u.read_config("default", self.t)
        ran = []
        u.run = lambda *a, **k: ran.append(a)
        with self.assertRaises(RuntimeError) as cm:
            u.compose(self.deploy, "up", "-d")
        self.assertIn("isn't isolated", str(cm.exception))
        self.assertEqual(ran, [])
        (self.cfgdir / "dev.json").unlink()
        u.compose(self.deploy, "up", "-d")
        self.assertEqual(len(ran), 1)
        self.write_cfg(allow_channels=["releases"])  # the config changed after this run started
        with self.assertRaises(RuntimeError) as cm:
            u.compose(self.deploy, "up", "-d")
        self.assertIn("changed since", str(cm.exception))
        self.assertEqual(len(ran), 1)

    def test_a_dev_hub_passes_dev_and_its_own_names_to_compose(self):
        self.write_cfg(dev=True, allow_channels=["releases", "branch"])
        two = self.release("v2", "v0.2.0")
        self.assertEqual(self.ask_hub("check")["channel"], "releases")  # a dev hub starts on Releases too, like any hub
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")
        self.assertEqual(self.composeenv()[-1].split("|")[3], "1")
        self.assertEqual(self.composeenv()[-1].split("|")[0], "container")  # the env wins over the evil COMPOSE_PROJECT_NAME

    def test_no_config_or_a_bad_one_stops_before_anything_runs(self):
        bad = {
            "unknown key": {"surprise": 1},
            "relative path": {"deploy": "hiroba-server"},
            "dotdot": {"data": f"{self.rt}/x/../drafts"},
            "outside home": {"data": "/tmp/drafts"},
            "the home folder": {"data": str(self.rt)},
            "space in a path": {"data": f"{self.rt}/my drafts"},
            "shell in a path": {"src": f"{self.rt}/$(id)"},
            "bad port": {"port": 0},
            "string port": {"port": "8790"},
            "bool port": {"port": True},
            "bad project": {"project": "A b"},
            "bad container": {"container": "a b"},
            "bad image": {"image": "x y"},
            "bad test image": {"test_image": "$(id)"},
            "image with a shell": {"image": "x;rm"},
            "bad channel": {"allow_channels": ["releases", "nightly"]},
            "bad min_base": {"min_base": "main"},
            "bad ssh command": {"git_ssh_command": "ssh\nrm -rf /"},
            "name mismatch": {"name": "other"},
            "dev as a string": {"dev": "yes"},
        }
        for label, over in bad.items():
            self.write_cfg(**over)
            r = self.run_hub()
            self.assertNotEqual(r.returncode, 0, label)
            self.assertIn("hiroba-updater:", r.stderr, label)
        self.assertEqual(self.docker_log(), "")
        (self.cfgdir / "default.json").unlink()
        self.assertNotEqual(self.run_hub().returncode, 0)
        self.assertNotEqual(self.run_hub(name="../x").returncode, 0)
        r = subprocess.run([sys.executable, str(UPDATER), "--hub"], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)

    def test_a_config_that_isnt_ours_alone_is_refused(self):
        f = self.write_cfg(mode=0o664)
        self.assertNotEqual(self.run_hub().returncode, 0)  # group-writable
        f.chmod(0o600)
        self.assertEqual(self.run_hub().returncode, 0)
        real = self.t / "real.json"
        f.rename(real)
        f.symlink_to(real)
        self.assertNotEqual(self.run_hub().returncode, 0)  # a symlink is not followed
        f.unlink()
        real.rename(f)
        self.cfgdir.chmod(0o770)
        self.assertNotEqual(self.run_hub().returncode, 0)  # a folder others can write to
        self.cfgdir.chmod(0o700)

    def test_a_path_that_links_out_of_home_is_refused(self):
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, ignore_errors=True)
        (self.t / "linked").symlink_to(out)
        self.write_cfg(data=str(self.rt / "linked"))
        r = self.run_hub()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("isn't inside", r.stderr)
        self.write_cfg(data=str(self.rt / "linked" / "sub"))
        self.assertNotEqual(self.run_hub().returncode, 0)

    def test_the_config_can_be_turned_down_but_releases_stays_allowed(self):
        self.write_cfg(allow_channels=[])
        st = self.ask_hub("check")
        self.assertEqual(st["allow_channels"], ["releases"])
        st = self.ask_hub("channel", channel="releases")
        self.assertEqual(st["state"], "idle")

    def test_git_ssh_command_comes_from_the_config(self):
        (self.t / "bin" / "git").write_text('#!/bin/sh\necho "$GIT_SSH_COMMAND" >> "$FAKE_DIR/ssh.log"\nexec "$REAL_GIT" "$@"\n')
        (self.t / "bin" / "git").chmod(0o755)
        self.env["REAL_GIT"] = shutil.which("git")
        self.env["GIT_SSH_COMMAND"] = "from-the-environment"
        self.write_cfg(git_ssh_command="ssh -i /k -o BatchMode=yes")
        self.ask_hub("check")
        self.assertEqual(set((self.fake / "ssh.log").read_text().splitlines()), {"ssh -i /k -o BatchMode=yes"})

    def test_without_hub_a_channel_request_is_unknown(self):
        env = {k: v for k, v in self.env.items() if k != "HOME"}
        env.update(HIROBA_SRC=str(self.t / "src"), HIROBA_DEPLOY=str(self.deploy), HIROBA_HEALTH=self.health,
                   HIROBA_UPDATER_STATE=str(self.t / "legacy-state"), HIROBA_TRACK="releases")
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "request.json").write_text(json.dumps({"id": "r", "action": "channel", "channel": "main"}))
        subprocess.run([sys.executable, str(UPDATER)], env=env, check=True, capture_output=True, timeout=60)
        st = json.loads((self.dir / "status.json").read_text())
        self.assertEqual((st["state"], st["message"]), ("failed", "unknown request"))
        self.assertEqual((st["channel"], st["allow_channels"], st["copy_available"]), ("releases", ["releases"], False))
        self.assertNotIn("hub", st)
        self.assertEqual(st["hidden_branches"], ["credits"])

    # -- package 2: the isolation guard
    def problems(self, name="default", others=(), **over):
        u = load_updater()
        raw = self.cfg_dict(name, **over)
        cfg = u.validate_config(raw, name, self.t)
        reg = {}
        for oname, oover in others:
            reg[oname] = u.validate_config(self.cfg_dict(oname, **oover), oname, self.t)
        return u.isolation_problems(cfg, reg, self.t)

    def dev_over(self, **over):
        name = over.pop("name", "dev")
        base = dict(port=self.port + 1, src=str(self.rt / f"hiroba-{name}-src"), deploy=str(self.rt / f"hiroba-{name}-server"),
                    data=str(self.rt / f"drafts-{name}"), config_dir=str(self.rt / f"cfg-{name}"), state=str(self.rt / f"state-{name}"),
                    project=f"hiroba-{name}", container=f"hiroba-{name}", image=f"hiroba-{name}:latest", test_image=f"hiroba-{name}-test")
        base.update(over)
        return base

    def test_every_collision_between_two_hubs_is_refused(self):
        # The baseline first: two hubs distinct in everything have no problems, whichever is checked.
        self.assertEqual(self.problems("default", others=[("dev", self.dev_over())]), [])
        self.assertEqual(self.problems("dev", others=[("default", {})], **self.dev_over()), [])
        rt = self.rt
        cases = {
            "project": {"project": "container"}, "container": {"container": "hiroba"}, "port": {"port": self.port},
            "image": {"image": "hiroba:latest"}, "image without a tag": {"image": "hiroba"}, "image as their test image": {"image": "hiroba-test"},
            "test image": {"test_image": "hiroba-test"}, "test image as their image": {"test_image": "hiroba:latest"},
            "src": {"src": str(rt / "src")}, "deploy": {"deploy": str(rt / "hiroba-server")}, "data": {"data": str(rt / "drafts")},
            "config_dir": {"config_dir": str(rt / "cfg-default")}, "state": {"state": str(rt / "state")},
            "data inside theirs": {"data": str(rt / "drafts" / "dev")}, "deploy inside theirs": {"deploy": str(rt / "hiroba-server" / "dev")},
            "config inside theirs": {"config_dir": str(rt / "cfg-default" / "dev")},
            "state inside theirs": {"state": str(rt / "state" / "dev")}, "src inside theirs": {"src": str(rt / "src" / "dev")},
            "theirs inside data": {"data": str(rt)}.copy() and {"data": str(rt / "dr")},  # replaced below
            "their .prev": {"deploy": str(rt / "hiroba-server.prev")}, "their .swap": {"deploy": str(rt / "hiroba-server.swap")},
            "their snapshot": {"data": str(rt / "drafts.before-main")},
            "my data in my deploy": {"data": str(rt / "hiroba-dev-server" / "d")},
            "the updater's config": {"config_dir": str(rt / ".config" / "hiroba-updater")},
            "inside the updater's config": {"state": str(rt / ".config" / "hiroba-updater" / "s")},
            "the host updater's folder": {"src": str(rt / ".local" / "share" / "hiroba-updater")},
        }
        cases["theirs inside data"] = {"data": str(rt / "drafts-dev"), "src": str(rt / "drafts-dev" / "src")}  # my src inside my data
        for label, over in cases.items():
            if label == "theirs inside data":
                continue
            found = self.problems("dev", others=[("default", {})], **self.dev_over(**over))
            self.assertTrue(found, label)
        # My folder holding theirs: the default hub's data sits inside dev's.
        found = self.problems("dev", others=[("default", {"data": str(self.rt / "dd" / "drafts")})], **self.dev_over(data=str(self.rt / "dd")))
        self.assertTrue(found)
        self.assertTrue(self.problems("dev", **self.dev_over(src=str(self.rt / "drafts-dev" / "src"))))  # my own folders nested

    def test_every_collision_between_two_named_hubs_is_refused_on_its_own(self):
        # Neither hub is the default one, so only the pairwise rules can answer here.
        first = self.dev_over(name="a")
        self.assertEqual(self.problems("b", others=[("a", first)], **self.dev_over(name="b", port=self.port + 2)), [])
        for key in ("project", "container", "port", "image", "test_image", "src", "deploy", "data", "config_dir", "state"):
            over = self.dev_over(name="b", port=self.port + 2)
            over[key] = first[key]
            self.assertTrue(self.problems("b", others=[("a", first)], **over), key)
        over = self.dev_over(name="b", port=self.port + 2, image="hiroba-a-test:latest")  # my image is their test image
        self.assertTrue(self.problems("b", others=[("a", first)], **over))
        self.assertTrue(self.problems("b", others=[("a", first)], **self.dev_over(name="b", port=self.port + 2, image="hiroba-a")))  # no tag means :latest

    def test_a_named_hub_may_not_use_the_default_names_even_when_no_default_is_registered(self):
        for label, over in {"project": {"project": "container"}, "container": {"container": "hiroba"},
                            "image": {"image": "hiroba:latest"}, "image notag": {"image": "hiroba"}, "test image": {"test_image": "hiroba-test"},
                            "deploy": {"deploy": str(self.rt / "hiroba-server")}, "data": {"data": str(self.rt / "drafts")},
                            "src": {"src": str(self.rt / "hiroba-src")}, "config": {"config_dir": str(self.rt / ".config" / "hiroba")},
                            "state": {"state": str(self.rt / ".cache" / "hiroba-updater")},
                            "inside the default's data": {"data": str(self.rt / "drafts" / "x")}}.items():
            self.assertTrue(self.problems("dev", **self.dev_over(**over)), label)
        self.assertEqual(self.problems("default"), [])  # the default hub itself may

    def test_copy_from_is_checked_only_on_a_dev_hub_and_may_name_the_real_hubs_data(self):
        rt = self.rt
        dev = self.dev_over(dev=True)
        self.assertEqual(self.problems("dev", others=[("default", {})], **{**dev, "copy_from": str(rt / "drafts")}), [])
        for label, src in {"my data": rt / "drafts-dev", "inside my data": rt / "drafts-dev" / "x", "my deploy": rt / "hiroba-dev-server",
                           "their deploy": rt / "hiroba-server", "their config": rt / "cfg-default", "their src": rt / "src",
                           "holding their data": rt, "inside their data": rt / "drafts" / "x", "updater config": rt / ".config" / "hiroba-updater"}.items():
            over = {**dev, "copy_from": str(src)}
            if label == "holding their data":
                continue  # the home folder itself is refused by the config validator, below
            self.assertTrue(self.problems("dev", others=[("default", {})], **over), label)
        with self.assertRaises(Exception) as cm:  # the home folder itself is no copy source
            self.problems("dev", others=[("default", {})], **{**dev, "copy_from": str(rt)})
        self.assertEqual(type(cm.exception).__name__, "ConfigError")
        # Not dev: the key is ignored (and never checked), because it is never used.
        self.assertEqual(self.problems("dev", others=[("default", {})], **{**self.dev_over(), "copy_from": str(rt / "drafts-dev")}), [])

    def test_a_collision_stops_every_request_before_docker(self):
        two = self.release("v2", "v0.2.0")
        self.second(project="container")
        st = self.ask_hub("apply", sha=two)
        self.assertEqual(st["state"], "failed")
        self.assertIn("refusing", st["message"])
        self.assertEqual(self.docker_log(), "")
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        (self.cfgdir / "dev.json").unlink()
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")

    def test_a_neighbour_that_cannot_be_read_stops_the_hub(self):
        two = self.release("v2", "v0.2.0")
        (self.cfgdir / "dev.json").write_text("{not json")
        (self.cfgdir / "dev.json").chmod(0o600)
        st = self.ask_hub("apply", sha=two)
        self.assertEqual(st["state"], "failed")
        self.assertIn("dev.json", st["message"])
        self.assertEqual(self.docker_log(), "")
        (self.cfgdir / "dev.json").unlink()
        (self.cfgdir / "backup-20261202-000000-dev").mkdir()  # a backup folder isn't a hub
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")

    def test_container_env_must_agree_with_the_config(self):
        two = self.release("v2", "v0.2.0")
        env = self.deploy / "container" / ".env"
        for line in ("COMPOSE_PROJECT_NAME=other", "HIROBA_NAME=other", "HIROBA_IMAGE=other:1", "HIROBA_DEV=1",
                     f"HIROBA_DATA={self.rt}/elsewhere", f"HIROBA_CONFIG_DIR={self.rt}/elsewhere"):
            env.write_text("HIROBA_GID=1003\n" + line + "\n")
            st = self.ask_hub("apply", sha=two)
            self.assertEqual(st["state"], "failed", line)
            self.assertIn("container/.env", st["message"], line)
        self.assertEqual(self.docker_log(), "")
        # The other way too: a dev hub's config with HIROBA_DEV blank in the env file.
        self.write_cfg(dev=True)
        env.write_text("HIROBA_GID=1003\n")  # no HIROBA_DEV line at all is fine, so the channel can be set
        self.go_to("releases")
        env.write_text("HIROBA_DEV=\n")
        st = self.ask_hub("apply", sha=two)
        self.assertEqual(st["state"], "failed")
        self.assertIn("HIROBA_DEV", st["message"])
        self.write_cfg()
        env.write_text(f"HIROBA_GID=1003\nCOMPOSE_PROJECT_NAME=container\nHIROBA_NAME=hiroba\nHIROBA_DEV=\nHIROBA_DATA={self.rt}/drafts\n")
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")

    def test_copy_works_on_a_dev_hub_with_a_source_and_is_unknown_otherwise(self):
        prod = self.t / "drafts-prod"
        prod.mkdir()
        (prod / "card.md").write_text("prod card\n")
        self.write_cfg(copy_from=str(self.rt / "drafts-prod"))
        self.assertEqual(self.ask_hub("copy")["message"], "unknown request")  # not a dev hub: copy_from is not honoured
        self.assertFalse((self.t / "drafts" / "card.md").exists())
        two = self.release("v2", "v0.2.0")
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")  # and a deploy doesn't copy either
        self.assertFalse((self.t / "drafts" / "card.md").exists())
        self.assertFalse(any("rsync" in l and "drafts-prod" in l for l in self.docker_log().splitlines()))
        (self.deploy / ".deployed").write_text(self.first + "\n")
        self.write_cfg(dev=True, copy_from=str(self.rt / "drafts-prod"))
        self.go_to("releases")  # any channel
        st = self.ask_hub("copy")
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertTrue(st["copy_available"])
        self.assertEqual((self.t / "drafts" / "card.md").read_text(), "prod card\n")
        self.write_cfg(dev=True)
        st = self.ask_hub("copy")
        self.assertEqual(st["state"], "failed")
        self.assertFalse(st["copy_available"])

    def test_tests_on_demand_are_unknown_on_a_real_hub(self):
        st = self.ask_hub("test")
        self.assertEqual(st["message"], "unknown request")
        self.assertFalse(st["tests_available"])
        self.assertNotIn("run --rm", self.docker_log() if (self.t / "docker.log").exists() else "")

    # -- package 3: the channel
    def test_a_channel_outside_allow_channels_is_refused_and_releases_never_is(self):
        self.write_cfg(allow_channels=["releases", "main"])
        for bad in ("branch", "nightly", "", None, 5, ["main"], "main\n", "MAIN", {"a": 1}):
            st = self.ask_hub("channel", channel=bad)
            self.assertEqual(st["state"], "failed", bad)
            self.assertIsNone(self.channel_file(), bad)
        self.go_to("main")
        self.assertEqual(self.channel_file()["channel"], "main")
        st = self.ask_hub("channel", channel="branch")
        self.assertEqual((st["state"], st["channel"]), ("failed", "main"))
        self.go_to("releases")
        self.assertEqual(self.channel_file()["channel"], "releases")

    def test_a_request_cannot_set_a_path_a_port_or_a_name(self):
        two = self.release("v2", "v0.2.0")
        evil = {"deploy": "/etc", "data": "/etc", "src": "/etc", "port": 1, "project": "x", "container": "x", "image": "x", "name": "x",
                "state": "/etc", "config_dir": "/etc", "min_base": "v0.0.1", "copy_from": "/", "dev": True, "allow_channels": ["branch"],
                "allow_compose_changes": True, "supplies_updater": True, "HOME": "/x", "env": {"HIROBA_DATA": "/etc"}}
        st = self.ask_hub("apply", sha=two, **evil)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual(self.composeenv(), ["container|hiroba|hiroba:latest||" + f"{self.rt}/drafts|{self.rt}/cfg-default"])
        self.assertEqual(st["allow_channels"], ["releases", "main", "branch"])
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), two)
        st = self.ask_hub("channel", channel="main", **evil)
        self.assertEqual(st["channel"], "main")
        self.assertEqual(self.composeenv()[-1:], self.composeenv()[:1])

    def test_the_channel_lives_on_the_host_and_a_stale_one_falls_back_to_releases(self):
        self.go_to("main")
        self.assertEqual(self.ask_hub("check")["channel"], "main")
        self.write_cfg(allow_channels=["releases"])  # the admin turned Main off
        st = self.ask_hub("check")
        self.assertEqual((st["channel"], st["allow_channels"]), ("releases", ["releases"]))
        (self.t / "state" / "channel.json").write_text("garbage")
        self.assertEqual(self.ask_hub("check")["channel"], "releases")
        self.write_cfg(dev=True)
        self.assertEqual(self.ask_hub("check")["channel"], "releases")  # a dev hub has no default of its own
        # With no channel file at all, a real and a dev hub both start on Releases, and each may choose any of the three.
        for dev in (False, True):
            (self.t / "state" / "channel.json").unlink(missing_ok=True)
            self.write_cfg(dev=dev, allow_channels=["releases", "main", "branch"])
            self.assertEqual(self.ask_hub("check")["channel"], "releases", dev)
            for channel in ("branch", "main", "releases"):
                self.go_to(channel)
        # Nothing the hub can write holds it: the data folder has no channel file.
        self.assertEqual([p.name for p in (self.t / "drafts").rglob("channel*")], [])

    def test_a_release_that_does_not_descend_from_what_runs_is_refused(self):
        # A rewritten history: main and its tags move to new commits that don't descend from what the hub runs. The
        # hub refuses the release and changes nothing, until someone points .deployed at the new commit by hand.
        two = self.release("v2", "v0.2.0")
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")
        self.g("checkout", "-q", "-B", "main", f"{two}~1")
        other = self.commit("v3 on a rewritten history")
        self.g("push", "-q", "-f", "origin", "main")
        self.tag("v0.3.0", other)
        st = self.ask_hub("check")
        self.assertEqual((st["latest"]["sha"], st["latest"]["fast_forward"]), (other, False), st.get("log"))
        deploys = self.docker_log().count("compose ")
        st = self.ask_hub("apply", sha=other)
        self.assertEqual(st["state"], "failed")
        self.assertIn("isn't a fast-forward", st["message"])
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), two)
        self.assertEqual(self.docker_log().count("compose "), deploys)  # nothing built or started

    def test_main_follows_the_tip(self):
        two = self.release("v2", "v0.2.0")
        self.go_to("main")
        three = self.push("v3")
        st = self.ask_hub("check")
        self.assertEqual((st["track"], st["latest"]["sha"]), ("main", three))
        st = self.ask_hub("apply", sha=three)
        self.assertEqual(st["state"], "done", st.get("log"))  # compose.yml equals the release's
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), three)

    def test_switching_back_to_releases_allows_one_non_fast_forward(self):
        two = self.release("v2", "v0.2.0")
        self.go_to("main")
        three = self.push("v3")
        self.assertEqual(self.ask_hub("apply", sha=three)["state"], "done")
        st = self.ask_hub("channel", channel="releases")
        self.assertEqual((st["state"], st["latest"]["sha"], st["latest"]["switch_back"], st["latest"]["fast_forward"]), ("idle", two, True, False), st.get("log"))
        st = self.ask_hub("apply", sha=two)  # without the explicit switch it is still a non-fast-forward
        self.assertEqual(st["state"], "failed")
        st = self.ask_hub("apply", sha=two, allow_non_ff=True)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), two)
        self.assertFalse(self.channel_file()["switch_back"])  # spent
        self.assertNotIn("switch_back", self.ask_hub("check")["latest"])

    def test_switch_is_ignored_on_a_hub_that_never_left_releases(self):
        two = self.release("v2", "v0.2.0")
        self.g("checkout", "-q", "--orphan", "other")
        other = self.commit("unrelated")
        (self.deploy / ".deployed").write_text(other + "\n")  # what runs isn't an ancestor of the release
        self.g("checkout", "-q", "main")
        st = self.ask_hub("apply", sha=two, allow_non_ff=True)
        self.assertEqual(st["state"], "failed")
        self.assertIn("fast-forward", st["message"])
        self.assertEqual(self.docker_log(), "")

    def test_leaving_releases_snapshots_review_for_a_real_hub_only(self):
        rev = self.t / "drafts" / ".review"
        (rev / "update").mkdir(parents=True, exist_ok=True)
        (rev / "reviewer.json").write_text("PASSCODE")
        (rev / "state.json").write_text("{}")
        (rev / "update" / "old.json").write_text("x")
        (rev / "link").symlink_to("/etc/hosts")
        (self.t / "drafts" / "card.md").write_text("not in the snapshot")
        self.go_to("main")
        snap = self.t / "drafts.before-main" / ".review"
        self.assertEqual(sorted(p.name for p in snap.iterdir()), ["reviewer.json", "state.json"])
        self.assertEqual((snap / "reviewer.json").read_text(), "PASSCODE")
        self.assertEqual(oct((self.t / "drafts.before-main").stat().st_mode & 0o777), "0o700")
        self.go_to("branch")  # Main to Branch isn't leaving Releases
        self.assertFalse((self.t / "drafts.before-branch").exists())
        (rev / "state.json").write_text('{"later": 1}')
        self.go_to("releases")
        self.go_to("main")  # leaving again takes a fresh snapshot
        self.assertEqual((snap / "state.json").read_text(), '{"later": 1}')
        # A dev hub has nothing to protect.
        shutil.rmtree(self.t / "drafts.before-main")
        self.write_cfg(dev=True)
        self.ask_hub("channel", channel="releases")
        self.go_to("main")
        self.assertFalse((self.t / "drafts.before-main").exists())

    def test_a_snapshot_that_fails_leaves_the_channel_alone(self):
        (self.t / "bin" / "rsync").write_text("#!/bin/sh\nexit 23\n")
        (self.t / "bin" / "rsync").chmod(0o755)
        st = self.ask_hub("channel", channel="main")
        self.assertEqual((st["state"], st["channel"]), ("failed", "releases"))
        self.assertIsNone(self.channel_file())
        # and .review as a link, swapped in after the status folder was opened, is not copied
        u = load_updater()
        u.DATA = self.t / "d2"
        (u.DATA).mkdir()
        (self.t / "elsewhere").mkdir()
        (u.DATA / ".review").symlink_to(self.t / "elsewhere")
        u.step = lambda *a: None
        with self.assertRaises(RuntimeError):
            u.snapshot_review("main")
        self.assertFalse((self.t / "d2.before-main").exists())

    def test_off_releases_a_changed_compose_file_is_refused_unless_the_config_allows_it(self):
        two = self.release("v2", "v0.2.0")
        self.go_to("main")
        evil = self.push_compose("v3", "services: {hiroba: {volumes: ['/:/host']}}\n")
        st = self.ask_hub("apply", sha=evil)
        self.assertEqual(st["state"], "failed")
        self.assertIn("compose.yml", st["message"])
        self.assertEqual(self.docker_log(), "")
        self.write_cfg(allow_compose_changes=True)
        st = self.ask_hub("apply", sha=evil)
        self.assertEqual(st["state"], "done", st.get("log"))
        # On Releases the tag is the trust, so there is no such check there.
        self.write_cfg()
        self.go_to("releases")
        newer = self.push_compose("v4", "services: {}\n# a release may change it\n")
        self.tag("v0.3.0", newer)
        self.assertEqual(self.ask_hub("apply", sha=newer, allow_non_ff=True)["state"], "done")

    def test_a_branch_with_a_changed_compose_file_is_refused_and_an_unchanged_one_deploys(self):
        self.release("v2", "v0.2.0")
        self.write_cfg(dev=True)
        self.go_to("branch")
        self.g("checkout", "-q", "-B", "dev/ok")
        ok = self.commit("ok")
        self.g("push", "-q", "origin", "dev/ok:refs/heads/dev/ok")
        self.g("checkout", "-q", "-B", "dev/mount", "main")
        mount = self.push_compose_branch("dev/mount", "services: {hiroba: {volumes: ['/:/host']}}\n")
        self.g("checkout", "-q", "main")
        st = self.ask_hub("apply", branch="dev/mount", sha=mount)
        self.assertEqual((st["state"], st["branch"] if "branch" in st else ""), ("failed", ""))
        self.assertIn("compose.yml", st["message"])
        self.assertEqual(self.docker_log(), "")
        st = self.ask_hub("apply", branch="dev/ok", sha=ok)
        self.assertEqual((st["state"], st["branch"]), ("done", "dev/ok"), st.get("log"))

    def test_a_dev_hub_deploys_without_the_tests_unless_its_config_asks_for_them(self):
        self.release("v2", "v0.2.0")
        self.write_cfg(dev=True)
        self.go_to("branch")
        self.g("checkout", "-q", "-B", "dev/broken")
        broken = self.commit("broken")
        self.g("push", "-q", "origin", "dev/broken:refs/heads/dev/broken")
        self.g("checkout", "-q", "main")
        (self.fake / "fail-tests").write_text("")  # the suite would fail: a dev hub deploys it anyway
        st = self.ask_hub("apply", branch="dev/broken", sha=broken)
        self.assertEqual((st["state"], st["branch"]), ("done", "dev/broken"), st.get("log"))
        self.assertNotIn("unittest", self.docker_log())
        self.assertTrue(any("not running the tests" in l for l in st["log"]), st["log"])
        # run_tests in the host config brings them back, and a failure then stops the deploy as before.
        self.write_cfg(dev=True, run_tests=True)
        self.g("checkout", "-q", "dev/broken")
        again = self.commit("again")
        self.g("push", "-q", "origin", "dev/broken:refs/heads/dev/broken")
        self.g("checkout", "-q", "main")
        st = self.ask_hub("apply", branch="dev/broken", sha=again)
        self.assertEqual(st["state"], "failed", st.get("log"))
        self.assertIn("unittest", self.docker_log())
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), broken)

    def test_a_real_hub_always_tests_and_run_tests_must_be_a_boolean(self):
        two = self.release("v2", "v0.2.0")
        (self.fake / "fail-tests").write_text("")
        st = self.ask_hub("apply", sha=two)
        self.assertEqual(st["state"], "failed")  # dev false: run_tests defaults to on
        self.write_cfg(run_tests="no")
        r = self.run_hub()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("run_tests must be true or false", r.stderr + r.stdout)

    def push_compose_branch(self, branch, text):
        self.commit(branch)
        (self.work / SUB / "container" / "compose.yml").write_text(text)
        self.g("add", "-A")
        self.g("commit", "-q", "--amend", "--no-edit")
        self.g("push", "-q", "-f", "origin", f"{branch}:refs/heads/{branch}")
        return self.g("rev-parse", "HEAD")

    def test_off_releases_with_no_release_at_all_the_compose_file_cannot_be_checked(self):
        self.go_to("main")
        three = self.push("v3")
        st = self.ask_hub("apply", sha=three)
        self.assertEqual(st["state"], "failed")

    def test_min_base_now_holds_on_main_and_branch(self):
        self.write_cfg(min_base="v0.5.0")
        released = self.release("v2", "v0.2.0")
        self.g("checkout", "-q", "-B", "side", self.first)
        side = self.commit("side")
        self.g("push", "-q", "origin", "side:refs/heads/side")
        self.tag("v0.5.0", side)  # exists, but main doesn't contain it
        self.g("checkout", "-q", "main")
        self.go_to("main")
        three = self.push("v3")
        st = self.ask_hub("apply", sha=three)
        self.assertEqual(st["state"], "failed")
        self.assertIn("v0.5.0", st["message"])
        self.assertEqual(self.docker_log(), "")

    def test_branches_are_listed_without_the_hidden_one_on_the_branch_channel_only(self):
        self.g("checkout", "-q", "-B", "credits")
        self.commit("credits")
        self.g("push", "-q", "origin", "credits:refs/heads/credits")
        self.g("checkout", "-q", "main")
        self.assertEqual(self.ask_hub("branches")["message"], "unknown request")  # on Releases
        self.go_to("branch")
        self.g("checkout", "-q", "-B", "dev/x")
        self.commit("x")
        self.g("push", "-q", "origin", "dev/x:refs/heads/dev/x")
        self.g("checkout", "-q", "main")
        st = self.ask_hub("branches")
        self.assertEqual([b["name"] for b in st["branches"]], ["dev/x"])  # neither main nor credits
        cred = self.g("rev-parse", "credits")
        st = self.ask_hub("apply", branch="credits", sha=cred)
        self.assertEqual(st["state"], "failed")

    def test_the_branch_prefix_in_the_host_config_is_validated_and_can_never_be_empty(self):
        u = load_updater()
        raw = self.cfg_dict()
        self.assertEqual(u.validate_config(raw, "default", self.t)["branch_prefix"], "dev/")  # the default
        for good in ("dev/", "next/", "a/", "Dev.x-1_y/", "a" * 31 + "/"):
            self.assertEqual(u.validate_config({**raw, "branch_prefix": good}, "default", self.t)["branch_prefix"], good)
        for bad in ("", "dev", "/", "//", "dev//", "a/b/", "../", "-x/", ".x/", "a b/", "dev/\n", "a" * 32 + "/", None, 5, ["dev/"], True):
            with self.assertRaises(u.ConfigError, msg=repr(bad)):
                u.validate_config({**raw, "branch_prefix": bad}, "default", self.t)
        for bad in ("", "dev", "a b/"):  # and a running updater stops on it
            self.write_cfg(branch_prefix=bad)
            r = self.run_hub()
            self.assertNotEqual(r.returncode, 0, repr(bad))
            self.assertIn("branch_prefix", r.stderr)
        self.assertEqual(self.docker_log(), "")

    def test_in_hub_mode_the_config_sets_the_prefix_and_the_environment_cannot_empty_it(self):
        def push(name):
            self.g("checkout", "-q", "-B", name)
            sha = self.commit(name)
            self.g("push", "-q", "origin", f"{name}:refs/heads/{name}")
            self.g("checkout", "-q", "main")
            return sha
        push("dev/x")
        n = push("next/a")
        self.env["HIROBA_BRANCH_PREFIX"] = "*"  # a decoy: --hub ignores it
        self.go_to("branch")
        st = self.ask_hub("branches")
        self.assertEqual((st["branch_prefix"], [b["name"] for b in st["branches"]]), ("dev/", ["dev/x"]))
        self.assertEqual(self.ask_hub("apply", branch="next/a", sha=n)["state"], "failed")
        self.assertEqual(self.docker_log(), "")
        self.write_cfg(branch_prefix="next/")
        st = self.ask_hub("branches")
        self.assertEqual((st["branch_prefix"], [b["name"] for b in st["branches"]]), ("next/", ["next/a"]))
        self.assertEqual(self.ask_hub("check")["branch_prefix"], "next/")

    def test_the_rate_limit_and_branch_state_live_in_the_state_folder(self):
        self.release("v2", "v0.2.0")
        self.go_to("branch")
        self.env["HIROBA_APPLY_INTERVAL"] = "600"
        self.g("checkout", "-q", "-B", "dev/a")
        a = self.commit("a")
        self.g("push", "-q", "origin", "dev/a:refs/heads/dev/a")
        self.g("checkout", "-q", "main")
        self.assertEqual(self.ask_hub("apply", branch="dev/a", sha=a)["state"], "done")
        self.assertTrue((self.t / "state" / "last-apply").exists())
        self.assertEqual(json.loads((self.t / "state" / "branch.json").read_text())["branch"], "dev/a")
        self.assertEqual(self.ask_hub("apply", branch="dev/a", sha=a)["message"], "already running that version")

    # -- which updater runs
    def host_updater(self, text, version="0.1.0"):
        share = self.t / ".local" / "share" / "hiroba-updater"
        share.mkdir(parents=True, exist_ok=True)
        (share / "updater.py").write_text(text)
        (share / "updater.version").write_text(version + "\n")
        return share

    def test_a_healthy_release_promotes_its_updater_and_keeps_the_old_one(self):
        share = self.host_updater(self.stub("host"))
        two = self.release("v2", "v0.2.0", updater=self.stub("v2"))
        st = self.ask_hub("apply", sha=two)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual((share / "updater.py").read_text(), self.stub("v2"))
        self.assertEqual((share / "updater.py.prev").read_text(), self.stub("host"))
        self.assertEqual((share / "updater.version").read_text().strip(), "0.2.0")
        self.assertEqual(oct((share / "updater.py").stat().st_mode & 0o777), "0o755")
        self.assertEqual(self.refresh_log(), ["v2 --hub default --refresh"])  # the new host copy checks, once
        self.assertEqual(st["host_updater"], "0.2.0")

    def test_promotion_needs_a_releases_hub_that_supplies_the_updater(self):
        share = self.host_updater(self.stub("host"))
        two = self.release("v2", "v0.2.0", updater=self.stub("v2"))
        # a hub that doesn't supply it
        self.write_cfg(supplies_updater=False)
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")
        self.assertEqual((share / "updater.py").read_text(), self.stub("host"))
        # a dev hub can't, even if its config says so
        (self.deploy / ".deployed").write_text(self.first + "\n")
        self.write_cfg(supplies_updater=True, dev=True)
        self.go_to("releases")
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")
        self.assertEqual((share / "updater.py").read_text(), self.stub("host"))
        # a hub on Main or Branch never supplies host code, even when it runs the tagged commit
        self.write_cfg(supplies_updater=True)
        (self.deploy / ".deployed").write_text(self.first + "\n")
        (self.t / "state" / "channel.json").unlink(missing_ok=True)
        self.go_to("main")
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done", )
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), two)
        self.assertEqual((share / "updater.py").read_text(), self.stub("host"))
        self.assertEqual(self.refresh_log(), ["host --hub default --refresh"] * len(self.refresh_log()))

    def test_a_rolled_back_updater_is_not_promoted_again(self):
        share = self.host_updater(self.stub("host"), version="0.1.0")
        (share / "updater.hold").write_text("0.2.0\n")  # install.sh --updater-rollback left this
        two = self.release("v2", "v0.2.0", updater=self.stub("v2"))
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")
        self.assertEqual((share / "updater.py").read_text(), self.stub("host"))
        three = self.release("v3", "v0.3.0", updater=self.stub("v3"))
        self.assertEqual(self.ask_hub("apply", sha=three)["state"], "done")
        self.assertEqual((share / "updater.py").read_text(), self.stub("v3"))  # a newer release is

    def test_a_rollback_never_promotes(self):
        share = self.host_updater(self.stub("host"), version="0.1.0")
        two = self.release("v2", "v0.2.0")  # no updater in it
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")
        three = self.release("v3", "v0.3.0", updater=self.stub("v3"))
        self.go_to("main")
        four = self.push("v4")
        (self.deploy / ".deployed").write_text(three + "\n")  # as if v0.3.0 ran, then a commit on main replaced it
        self.assertEqual(self.ask_hub("apply", sha=four)["state"], "done")
        self.go_to("releases")
        st = self.ask_hub("rollback")  # lands exactly on the newest release, on Releases
        self.assertEqual((st["state"], st["running"]["sha"]), ("done", three), st.get("log"))
        self.assertEqual((share / "updater.py").read_text(), self.stub("host"))
        self.assertEqual((share / "updater.version").read_text().strip(), "0.1.0")

    def test_promotion_never_goes_down_or_sideways(self):
        share = self.host_updater(self.stub("host"), version="9.0.0")
        two = self.release("v2", "v0.2.0", updater=self.stub("v2"))
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")
        self.assertEqual((share / "updater.py").read_text(), self.stub("host"))
        self.assertFalse((share / "updater.py.prev").exists())
        (share / "updater.version").write_text("0.2.0\n")  # the same version again
        (self.deploy / ".deployed").write_text(self.first + "\n")
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "done")
        self.assertEqual((share / "updater.py").read_text(), self.stub("host"))

    def test_a_release_that_does_not_come_up_or_has_a_broken_updater_is_not_promoted(self):
        share = self.host_updater(self.stub("host"))
        two = self.release("v2", "v0.2.0", updater=self.stub("v2"))
        (self.fake / "broken").write_text(two + "\n")
        self.assertEqual(self.ask_hub("apply", sha=two)["state"], "rolled-back")
        self.assertEqual((share / "updater.py").read_text(), self.stub("host"))
        (self.fake / "broken").unlink()
        three = self.release("v3", "v0.3.0", updater="def broken(:\n")
        st = self.ask_hub("apply", sha=three)
        self.assertEqual(st["state"], "done")
        self.assertEqual((share / "updater.py").read_text(), self.stub("host"))
        self.assertTrue(any("doesn't compile" in l for l in st["log"]))

    def test_the_deployed_updater_never_runs_on_the_host_on_any_channel(self):
        self.host_updater(self.stub("host"))
        self.release("v2", "v0.2.0")
        self.go_to("main")
        three = self.push("v3", self.stub("deployed-main"))
        self.assertEqual(self.ask_hub("apply", sha=three)["state"], "done")
        (self.deploy / "updater").mkdir(exist_ok=True)
        (self.deploy / "updater" / "updater.py").write_text(self.stub("deployed-main"))
        st = self.ask_hub("rollback")
        self.assertEqual(st["state"], "done", st.get("log"))
        log = self.refresh_log()
        self.assertTrue(log)
        self.assertEqual({l.split()[0] for l in log}, {"host"})  # today's HIROBA_TRACK=main ran the deployed copy
        self.go_to("branch")
        self.g("checkout", "-q", "-B", "dev/stub")
        sha = self.commit("stub", self.stub("deployed-branch"))
        self.g("push", "-q", "origin", "dev/stub:refs/heads/dev/stub")
        self.g("checkout", "-q", "main")
        self.assertEqual(self.ask_hub("apply", branch="dev/stub", sha=sha)["state"], "done")
        self.assertEqual({l.split()[0] for l in self.refresh_log()}, {"host"})

    def test_without_a_host_copy_the_refresh_is_done_in_process(self):
        self.write_cfg(supplies_updater=False)
        two = self.release("v2", "v0.2.0", updater=self.stub("v2"))
        st = self.ask_hub("apply", sha=two)
        self.assertEqual((st["state"], st["running"]["sha"]), ("done", two))
        self.assertEqual(self.refresh_log(), [])
        self.assertIn("latest", st)

    for _n in [n for n in dir(UpdaterTest) if n.startswith("test_")]:
        locals()[_n] = None

    # -- a dev hub using its branch's updater
    def key(self, name):
        k = self.t / name
        if not k.exists():
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(k)], check=True)
        return k

    def list_maintainer(self, name="alice"):
        f = self.cfgdir / "maintainers"
        f.write_text(f"{name}@example.org " + Path(f"{self.key(name)}.pub").read_text())
        f.chmod(0o600)

    def dev_hub(self):
        """A dev hub on the Branch channel, with the released updater installed on the host."""
        self.release("v2", "v0.2.0")
        self.write_cfg(dev=True)
        share = self.t / ".local" / "share" / "hiroba-updater"
        share.mkdir(parents=True)
        shutil.copy(UPDATER, share / "updater.py")
        self.go_to("branch")
        self.copy_dir = share / "dev" / "default"
        self.host_updater = share / "updater.py"

    def updater_branch(self, signed_by=None, tag_by=None, body=None):
        mark = 'status["updated"] = int(time.time())'
        body = body or UPDATER.read_text().replace(mark, mark + '\n    status["ran"] = "the branch" if DEV_COPY else "the host"', 1)
        self.g("checkout", "-q", "-B", "dev/up")
        self.commit("up", body)
        if signed_by:
            self.g("-c", "gpg.format=ssh", "-c", f"user.signingkey={self.key(signed_by)}", "commit", "-q", "--amend", "--no-edit", "-S")
        sha = self.g("rev-parse", "HEAD")
        self.g("push", "-q", "-f", "origin", "dev/up:refs/heads/dev/up")
        if tag_by:
            self.g("-c", "gpg.format=ssh", "-c", f"user.signingkey={self.key(tag_by)}", "tag", "-s", "-m", "ok", "ok-up")
            self.g("push", "-q", "origin", "ok-up")
        self.g("checkout", "-q", "main")
        return sha

    def deploy_up(self, sha, tick=True):
        return self.ask_hub("apply", branch="dev/up", sha=sha, **({"dev_updater": True} if tick else {}))

    def test_a_signed_branch_updater_runs_the_dev_hubs_requests_until_a_deploy_without_it(self):
        self.dev_hub()
        self.list_maintainer()
        sha = self.updater_branch(signed_by="alice")
        st = self.ask_hub("branches")
        self.assertEqual([b["updater"] for b in st["branches"]], [True], st.get("log"))
        self.assertTrue(st["dev_updater_ready"])
        st = self.deploy_up(sha)
        self.assertEqual((st["state"], st["dev_updater"], st["ran"]), ("done", sha[:7], "the branch"), st.get("log"))
        (self.dir / "status.json").unlink()
        st = self.ask_hub("branches")
        self.assertEqual(st["ran"], "the branch")  # the other requests run on the copy too
        st = self.deploy_up(sha, tick=False)
        self.assertFalse(self.copy_dir.exists())
        self.assertEqual(st["dev_updater"], "")

    def test_a_signed_tag_counts_too(self):
        self.dev_hub()
        self.list_maintainer()
        sha = self.updater_branch(tag_by="alice")
        st = self.deploy_up(sha)
        self.assertEqual((st["state"], st["dev_updater"]), ("done", sha[:7]), st.get("log"))

    def test_the_tick_alone_never_installs_a_branch_updater(self):
        self.dev_hub()
        sha = self.updater_branch(signed_by="mallory")
        for listed, why in ((None, "no maintainer key is listed"), ("alice", "isn't signed by a listed maintainer")):
            if listed:
                self.list_maintainer(listed)
            st = self.deploy_up(sha)
            self.assertEqual(st["state"] in ("done", "idle"), True, st.get("log"))  # the branch still deploys
            self.assertIn(why, st["message"])
            self.assertFalse(self.copy_dir.exists())
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), sha)
        # A list that others can write is no list.
        self.list_maintainer("mallory")
        (self.cfgdir / "maintainers").chmod(0o666)
        self.assertIn("no maintainer key is listed", self.deploy_up(sha)["message"])

    def test_a_pgp_signature_dressed_as_ssh_is_refused(self):
        self.dev_hub()
        self.list_maintainer()
        # A gpg that accepts anything, as a keyring holding the signer's key would: git must never reach it.
        gpg = self.t / "bin" / "fake-gpg"
        gpg.write_text("#!/bin/sh\ncat >/dev/null\nprintf '[GNUPG:] NEWSIG\\n[GNUPG:] GOODSIG 1 m\\n[GNUPG:] TRUST_ULTIMATE\\n'\n")
        gpg.chmod(0o755)
        (self.t / ".gitconfig").write_text(f"[gpg]\n\tprogram = {gpg}\n")
        self.updater_branch()
        head, body = self.g("cat-file", "commit", "dev/up").split("\n\n", 1)
        sigs = "".join(f"\ngpgsig -----BEGIN {k} SIGNATURE-----\n x\n -----END {k} SIGNATURE-----" for k in ("PGP", "SSH"))
        sha = subprocess.run(["git", "-C", str(self.work), "hash-object", "-t", "commit", "-w", "--stdin"], check=True,
                             input=f"{head}{sigs}\n\n{body}\n", capture_output=True, text=True).stdout.strip()
        self.g("push", "-q", "-f", "origin", f"{sha}:refs/heads/dev/up")
        st = self.deploy_up(sha)
        self.assertIn("isn't signed by a listed maintainer", st["message"], st.get("log"))
        self.assertFalse(self.copy_dir.exists())

    def test_removing_a_maintainer_key_removes_the_copy(self):
        self.dev_hub()
        self.list_maintainer()
        self.assertEqual(self.deploy_up(self.updater_branch(signed_by="alice"))["state"], "done")
        self.list_maintainer("bob")
        self.ask_hub("branches")
        self.assertFalse(self.copy_dir.exists())

    def test_the_copy_goes_when_its_commit_no_longer_runs(self):
        self.dev_hub()
        self.list_maintainer()
        self.assertEqual(self.deploy_up(self.updater_branch(signed_by="alice"))["state"], "done")
        (self.deploy / ".deployed").write_text(self.first + "\n")  # deployed by hand since
        self.ask_hub("branches")
        self.assertFalse(self.copy_dir.exists())

    def test_replacing_the_host_updater_supersedes_the_copy(self):
        self.dev_hub()
        self.list_maintainer()
        self.assertEqual(self.deploy_up(self.updater_branch(signed_by="alice"))["state"], "done")
        self.host_updater.write_text(self.host_updater.read_text() + "# the next release\n")
        (self.dir / "status.json").unlink()
        st = self.ask_hub("branches")
        self.assertFalse(self.copy_dir.exists())
        self.assertNotIn("ran", st)

    def test_a_branch_updater_that_fails_is_removed(self):
        self.dev_hub()
        self.list_maintainer()
        sha = self.updater_branch(signed_by="alice", body="import sys\n# HIROBA_DEV_COPY\nsys.exit(1)\n")
        st = self.deploy_up(sha)
        self.assertIn("doesn't start", st["message"], st.get("log"))
        self.assertFalse(self.copy_dir.exists())

    def test_a_real_hub_refuses_a_branch_updater(self):
        self.dev_hub()
        self.list_maintainer()
        sha = self.updater_branch(signed_by="alice")
        self.write_cfg(dev=False)
        st = self.deploy_up(sha)
        self.assertIn("only a dev hub", st["message"], st.get("log"))
        self.assertFalse(self.copy_dir.exists())


if __name__ == "__main__":
    unittest.main()
