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
        for name, text in {"card.md": "prod card\n", ".review/state.json": "{}\n", ".review/decisions.jsonl": "{\"a\":1}\n",
                           ".review/reviewer.json": "PROD-PASSCODE", ".review/devices.json": "PROD-DEVICES",
                           ".review/push.json": "PROD-PUSH", ".review/vapid.json": "PROD-VAPID",
                           ".review/polls.json": "PROD-POLLS", ".review/reference.sqlite3": "PROD-DB",
                           ".review/reference.sqlite3-wal": "PROD-WAL", ".review/update/request.json": "PROD-REQUEST",
                           ".review/update/status.json": "PROD-STATUS", ".watch_cursor": "9", "half.tmp": "x"}.items():
            (prod / name).write_text(text)
        (prod / "outside-link").symlink_to("/etc/hosts")
        dev = self.t / "drafts"
        (dev / ".review" / "update").mkdir(parents=True)
        for name, text in {".review/reviewer.json": "DEV-PASSCODE", ".review/devices.json": "DEV-DEVICES",
                           "old.md": "stale dev card\n"}.items():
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
        fx = self.branch("feature/x")
        self.g("push", "-q", "origin", f"{fx}:refs/pull/1/head")  # a pull request: never deployable
        self.branch("é-branch")                                   # git allows it, the updater's pattern doesn't
        (self.fake / "extra-refs").write_text(f"{fx}\trefs/pull/2/head\n{fx}\trefs/tags/v1\n{fx}\trefs/remotes/o/x\n{fx}\tHEAD\n")
        st = self.ask_b("branches")
        self.assertEqual(st["state"], "idle", st.get("log"))
        self.assertEqual(st["track"], "branch")
        self.assertEqual(st["branches"], [{"name": "feature/x", "sha": fx}, {"name": "main", "sha": self.first}])
        self.assertTrue(any(l.endswith(" ls-remote --heads origin") for l in self.git_log()), self.git_log())
        self.assertEqual(st["branch"], "")  # nothing deployed from a branch yet

    def test_the_credits_branch_is_not_listed_and_cannot_be_deployed(self):
        # `credits` holds only the README's generated table: it is never a hub.
        c = self.branch("credits")
        st = self.ask_b("branches")
        self.assertEqual([b["name"] for b in st["branches"]], ["main"])
        st = self.ask_b("apply", "credits", c)
        self.assertEqual(st["state"], "failed", st.get("log"))
        self.assertEqual(self.docker_log(), "")

    def test_the_list_is_cut_at_100(self):
        for i in range(103):
            self.g("push", "-q", "origin", f"{self.first}:refs/heads/b{i:03d}")
        st = self.ask_b("branches")
        self.assertEqual(len(st["branches"]), 100)
        self.assertIn("104 in all", st["message"])

    def test_a_check_lists_the_branches_too(self):
        self.assertEqual([b["name"] for b in self.ask_b("check")["branches"]], ["main"])

    # -- deploying
    def test_apply_deploys_the_branch_after_the_tests_and_records_it(self):
        fx = self.branch("feature/x")
        st = self.ask_b("apply", "feature/x", fx)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), fx)
        self.assertEqual((self.deploy / "container" / ".env").read_text().split()[0], "HIROBA_GID=1003")
        self.assertEqual((st["branch"], st["running"]["sha"], st["previous"]["sha"]), ("feature/x", fx, self.first))
        self.assertEqual(json.loads((self.t / "state" / "branch.json").read_text()), {"branch": "feature/x", "sha": fx})  # v1's branch isn't known
        fetch = [l for l in self.git_log() if l.startswith("-C") and " fetch " in l]
        self.assertEqual(len(fetch), 1)
        self.assertTrue(fetch[0].endswith("fetch --quiet --no-tags --force origin +refs/heads/feature/x:refs/remotes/origin/feature/x"), fetch)
        log = self.docker_log()
        self.assertLess(log.index("run --rm --network none"), log.index("compose"))
        self.assertEqual(self.ask_b("check")["branch"], "feature/x")  # a later check still names it
        # Roll back: the branch name is only claimed while its commit runs.
        st = self.ask_b("rollback")
        self.assertEqual((st["state"], st["branch"], st["running"]["sha"]), ("done", "", self.first))

    def test_a_force_pushed_or_unrelated_branch_is_deployable(self):
        # No fast-forward rule on this channel: switching to a branch from other history is normal.
        self.g("checkout", "-q", "--orphan", "rewrite")
        other = self.commit("unrelated")
        self.g("push", "-q", "-f", "origin", "rewrite:refs/heads/rewrite")
        st = self.ask_b("apply", "rewrite", other)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual(st["branch"], "rewrite")

    def test_the_deployed_copy_of_the_updater_is_never_run_on_the_host(self):
        # The branch's own updater.py is branch code: the dev updater runs only released code on the host.
        fx = self.push_branch_with_stub()
        st = self.ask_b("apply", "feature/stub", fx)
        self.assertEqual(st["state"], "done", st.get("log"))
        self.assertEqual(self.refresh_log(), [])

    def push_branch_with_stub(self):
        self.g("checkout", "-q", "-B", "feature/stub")
        sha = self.commit("stub", self.stub("branch"))
        self.g("push", "-q", "origin", "feature/stub:refs/heads/feature/stub")
        self.g("checkout", "-q", "main")
        return sha

    def test_the_sha_must_equal_the_fetched_tip(self):
        fx = self.branch("feature/x")
        for sha in (self.first, fx[:7], fx.upper(), "", None):
            st = self.ask_b("apply", "feature/x", sha)
            self.assertEqual(st["state"], "failed", (sha, st.get("log")))
        moved = self.branch("feature/x", "x2")  # pushed again after the page listed fx
        st = self.ask_b("apply", "feature/x", fx)
        self.assertEqual(st["state"], "failed")
        self.assertIn(moved[:7], st["message"])
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertNotIn("compose", self.docker_log())

    def test_a_pull_request_ref_or_an_unknown_branch_is_not_deployable(self):
        fx = self.branch("feature/x")
        self.g("push", "-q", "origin", f"{fx}:refs/pull/1/head")
        for name in ("pull/1/head", "refs/pull/1/head", "no-such-branch", "Feature/x"):
            st = self.ask_b("apply", name, fx)
            self.assertEqual(st["state"], "failed", (name, st.get("log")))
        self.assertFalse([l for l in self.git_log() if " fetch " in l])
        self.assertNotIn("compose", self.docker_log())

    HOSTILE = ["../x", "a/../b", "a..b", "a//b", "a/", "x.lock", "a.lock/b", "a/.hidden", ".hidden", "-x", "--upload-pack=touch /tmp/pwn",
               "a b", "a@{b", "@{-1}", "HEAD", "a/b.", "main\n", "main;id", "$(id)", "`id`", "a\\b", "é", "a" * 101, "feature.", "", None, 5, ["main"], {"a": 1}]

    def test_hostile_branch_names_stop_before_git(self):
        fx = self.branch("feature/x")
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
            for name in ("feature/x-1.2", "main", "a" * 100, "fix_1/ok"):
                self.assertTrue(u.valid_branch(name), name)
            for name in ("a..b", "a//b", "a/", "x.lock", "a.lock/b", "a/.b", "a@{b", None, 7):
                self.assertFalse(u.valid_branch(name), name)
            # 2. The pattern alone (git patched open).
            stage(None, True)
            for name in ("a b", "-x", "--upload-pack=x", "é", "a\n", "$(id)", ";ls", "`id`", "a\\b", "a" * 101, ""):
                self.assertFalse(u.valid_branch(name), name)
            # 3. git's own check alone: names the rules above let through.
            stage(re.compile(r".*", re.S), False)
            self.assertTrue(u.valid_branch("feature/x"))
            for name in ("feature.", "a/b.", "a~b", "a^b", "a:b", "a b"):
                self.assertFalse(u.valid_branch(name), name)
        finally:
            u.BRANCH_RE, u.subprocess.run = real_re, real_run

    def test_min_base_refuses_a_branch_without_the_tag(self):
        self.env["HIROBA_MIN_BASE"] = "v0.19.0"
        self.branch("old")                      # forks from v1
        self.g("checkout", "-q", "main")
        released = self.push("release")
        self.tag("v0.19.0", released)
        new = self.branch("new", base="main")
        old_sha = self.g("rev-parse", "old")
        st = self.ask_b("apply", "old", old_sha)
        self.assertEqual(st["state"], "failed")
        self.assertIn("v0.19.0", st["message"])
        self.assertNotIn("compose", self.docker_log())
        st = self.ask_b("apply", "new", new)
        self.assertEqual(st["state"], "done", st.get("log"))

    def test_a_min_base_tag_that_does_not_exist_refuses(self):
        self.env["HIROBA_MIN_BASE"] = "v9.9.9"
        fx = self.branch("feature/x")
        self.assertEqual(self.ask_b("apply", "feature/x", fx)["state"], "failed")
        self.assertNotIn("compose", self.docker_log())

    def test_failing_tests_leave_the_dev_hub_and_its_branch_alone(self):
        fx = self.branch("feature/x")
        (self.fake / "fail-tests").write_text("")
        st = self.ask_b("apply", "feature/x", fx)
        self.assertEqual(st["state"], "failed")
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertEqual(st.get("branch", ""), "")
        self.assertFalse((self.t / "state" / "branch.json").exists())
        self.assertNotIn("compose", self.docker_log())
        self.assertFalse((self.t / "drafts" / "card.md").exists())  # no copy before the tests passed

    def test_a_branch_that_does_not_come_up_is_rolled_back(self):
        fx = self.branch("feature/x")
        (self.fake / "broken").write_text(fx)
        st = self.ask_b("apply", "feature/x", fx)
        self.assertEqual(st["state"], "rolled-back", st.get("log"))
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), self.first)
        self.assertFalse((self.t / "state" / "branch.json").exists())
        self.assertNotEqual(st.get("branch"), "feature/x")

    def test_dangling_images_of_the_project_are_pruned_after_a_deploy(self):
        fx = self.branch("feature/x")
        self.ask_b("apply", "feature/x", fx)
        self.assertIn("image prune -f --filter label=com.docker.compose.project=hiroba-dev", self.docker_log())

    # -- the copy
    def test_a_deploy_copies_the_cards_before_the_hub_starts_and_keeps_the_dev_files(self):
        before = self.tree(self.prod)
        fx = self.branch("feature/x")
        st = self.ask_b("apply", "feature/x", fx)
        self.assertEqual(st["state"], "done", st.get("log"))
        dev = self.t / "drafts"
        self.assertEqual((dev / "card.md").read_text(), "prod card\n")
        self.assertEqual((dev / ".review" / "decisions.jsonl").read_text(), "{\"a\":1}\n")
        self.assertFalse((dev / "old.md").exists())  # --delete: dev is a copy of prod, not a mix
        # Nothing secret or device-bound came across, and the dev files of those names survived --delete.
        self.assertEqual((dev / ".review" / "reviewer.json").read_text(), "DEV-PASSCODE")
        self.assertEqual((dev / ".review" / "devices.json").read_text(), "DEV-DEVICES")
        for name in ("push.json", "vapid.json", "polls.json", "reference.sqlite3", "reference.sqlite3-wal"):
            self.assertFalse((dev / ".review" / name).exists(), name)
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
        fx = self.branch("feature/x")
        self.ask_b("apply", "feature/x", fx)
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
        fx = self.branch("feature/x")
        self.assertEqual(self.ask_b("apply", "feature/x", fx)["state"], "done")
        self.assertTrue((self.t / "drafts" / "old.md").exists())

    # -- the dev hub's .env is checked before anything is run
    def refused_everywhere(self, why):
        fx = self.branch("feature/x")
        (self.t / "drafts" / "keep.md").write_text("mine\n")
        for action in ("apply", "copy", "rollback"):
            st = self.ask_b(action, "feature/x", fx) if action == "apply" else self.ask_b(action)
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
        fx = self.branch("feature/x")
        self.assertEqual(self.ask_b("apply", "feature/x", fx)["state"], "done")
        self.assertEqual(self.ask_b("copy")["state"], "done")
        self.assertEqual(self.ask_b("rollback")["state"], "done")
        calls = [l for l in self.docker_log().splitlines() if l.startswith("compose")]
        self.assertGreaterEqual(len(calls), 5)
        for c in calls:
            self.assertTrue(c.startswith("compose -p hiroba-dev -f container/compose.yml "), c)

    def test_a_copy_does_not_build_and_says_so_when_the_image_is_missing(self):
        fx = self.branch("feature/x")
        self.ask_b("apply", "feature/x", fx)
        (self.fake / "no-image").write_text("")
        (self.t / "docker.log").unlink()
        st = self.ask_b("copy")
        self.assertEqual(st["state"], "failed")
        self.assertIn("without a build", st["message"])
        self.assertIn("up -d --no-build", self.docker_log())
        self.assertNotIn(" --build", self.docker_log())

    def test_branch_deploys_are_rate_limited(self):
        self.env["HIROBA_APPLY_INTERVAL"] = "60"
        fx = self.branch("feature/x")
        fy = self.branch("feature/y")
        self.assertEqual(self.ask_b("apply", "feature/x", fx)["state"], "done")
        runs = self.docker_log().count("run --rm")
        st = self.ask_b("apply", "feature/y", fy)
        self.assertEqual(st["state"], "failed")
        self.assertIn("wait", st["message"])
        self.assertEqual(self.docker_log().count("run --rm"), runs)  # refused before the tests
        self.assertEqual((self.deploy / ".deployed").read_text().strip(), fx)
        (self.t / "state" / "last-apply").write_text(str(__import__("time").time() - 61))
        self.assertEqual(self.ask_b("apply", "feature/y", fy)["state"], "done")

    def test_branch_json_keeps_the_last_two_so_a_rollback_still_names_the_branch(self):
        fx = self.branch("feature/x")
        fy = self.branch("feature/y")
        self.ask_b("apply", "feature/x", fx)
        st = self.ask_b("apply", "feature/y", fy)
        self.assertEqual(json.loads((self.t / "state" / "branch.json").read_text()),
                         {"branch": "feature/y", "sha": fy, "previous": {"branch": "feature/x", "sha": fx}})
        st = self.ask_b("rollback")
        self.assertEqual((st["state"], st["branch"], st["running"]["sha"]), ("done", "feature/x", fx))
        self.assertEqual(self.ask_b("check")["branch"], "feature/x")
        st = self.ask_b("rollback")  # and forward again
        self.assertEqual((st["branch"], st["running"]["sha"]), ("feature/y", fy))

    def test_the_hub_and_the_updater_refuse_the_same_hostile_names(self):
        sys.path.insert(0, str(UPDATER.parent.parent))
        self.addCleanup(sys.path.remove, str(UPDATER.parent.parent))
        hub_update = __import__("hub.update", fromlist=["valid_branch"])
        u = load_updater()
        for name in self.HOSTILE + ["a/b.", "feature.", "HEAD", "main", "feature/x-1.2", "a./b", "fix_1/ok"]:
            self.assertEqual(hub_update.valid_branch(name), u.valid_branch(name), repr(name))
        for name in ("a/b.", "feature.", "HEAD"):
            self.assertFalse(hub_update.valid_branch(name), name)

    def test_the_rollback_error_names_the_configured_container(self):
        u = load_updater()
        (self.t / "d" / "container").mkdir(parents=True)
        (self.t / "d" / "container" / ".env").write_text("HIROBA_NAME=hiroba-dev-x\n")
        u.DEPLOY, u.PREV = self.t / "d", self.t / "d.prev"
        u.copy_tree = lambda *a, **k: None
        u.compose_up = lambda *a, **k: None
        u.healthy = lambda: False
        with self.assertRaises(RuntimeError) as cm:
            u.restore()
        self.assertIn("docker logs hiroba-dev-x", str(cm.exception))
        (self.t / "d" / "container" / ".env").unlink()
        with self.assertRaises(RuntimeError) as cm:
            u.restore()
        self.assertIn("docker logs hiroba`", str(cm.exception))

    # The inherited tests drive the main channel; this class has its own.
    for _n in [n for n in dir(UpdaterTest) if n.startswith("test_")]:
        locals()[_n] = None
