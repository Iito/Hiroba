"""The fallback bus end to end: a real hub process that goes away and comes back, and the real clients around it
(the heartbeat hook, board.py, wake-hook.py, the Pi extension). test_localbus.py covers the file itself."""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "skills" / "hiroba" / "server"
sys.path.insert(0, str(SERVER))

import localbus  # noqa: E402

NODE = shutil.which("node")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Outage(unittest.TestCase):
    """This machine runs the hub (no "url" in config.json)."""

    remote = False

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.port = free_port()
        # This machine only: a test hub has no business on the network (and naming 0.0.0.0 stalls macOS runners).
        self.cfg = {"root": str(self.tmp / "drafts"), "port": self.port, "host": "127.0.0.1"}
        (self.tmp / "drafts").mkdir()
        if self.remote:
            self.cfg["url"] = f"http://127.0.0.1:{self.port}"
        (self.tmp / "config.json").write_text(json.dumps(self.cfg))
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("HIROBA_", "CLAUDE_", "XDG_")) and k.lower() not in ("http_proxy", "https_proxy")}
        self.env.update(HOME=str(self.tmp), HIROBA_CONFIG=str(self.tmp / "config.json"),
                        XDG_STATE_HOME=str(self.tmp / "state"), HIROBA_KEYSTORE="off")
        self.hub = None
        self.addCleanup(self.hub_down)
        self.hub_up()

    # ---------- the hub ----------

    def hub_up(self):
        log = self.tmp / "hub.log"  # a file, never a pipe nobody reads: the hub logs every request
        with open(log, "ab") as out:
            self.hub = subprocess.Popen([sys.executable, str(SERVER / "serve.py")], env=self.env, stdout=out, stderr=out)
        end = time.time() + 60  # a slow runner: naming its own address alone can take half a minute on macOS
        while time.time() < end and self.hub.poll() is None:
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                return
            except OSError:
                time.sleep(0.05)
        self.fail("the hub did not start: " + log.read_text(errors="replace")[-2000:])

    def hub_down(self):
        if self.hub:
            self.hub.kill()
            self.hub.wait()
            self.hub = None

    # ---------- the clients ----------

    def run_py(self, script, *args, stdin="", sid=None, ok=True):
        env = dict(self.env, **({"CLAUDE_CODE_SESSION_ID": sid} if sid else {}))
        r = subprocess.run([sys.executable, str(script), *args], env=env, input=stdin, capture_output=True, text=True,
                           timeout=90)
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def board(self, *args, sid=None, ok=True):
        return self.run_py(SERVER / "board.py", *args, sid=sid, ok=ok)

    def claude(self, sid, name, event="SessionStart"):
        """A Claude Code session, registered as the plugin does it. Returns its hub id."""
        self.run_py(ROOT / "hooks" / "session-heartbeat.py",
                    stdin=json.dumps({"session_id": sid, "hook_event_name": event, "cwd": str(self.tmp),
                                      "session_title": name}))
        return self.id_of(sid)

    def codex(self, sid, kind):
        r = self.run_py(ROOT / "hooks" / "wake-hook.py", "codex", kind,
                        stdin=json.dumps({"session_id": sid, "cwd": str(self.tmp)}))
        return r.stdout

    def id_of(self, sid):
        recs = [r for r in self.records() if r["sid"] == sid]
        self.assertEqual(len(recs), 1, self.records())
        return recs[0]["id"]

    def records(self):
        return [json.loads(p.read_text()) for p in self.tmp.glob("state/hiroba/bus/*/presence/*.json")]

    def pair(self):
        """Two sessions that met the hub: a Claude Code one and a Codex one."""
        a = self.claude("sid-a", "alpha")
        self.codex("sid-b", "session-start")
        return a, self.id_of("sid-b")

    # ---------- the story ----------

    def test_hub_goes_away_sessions_keep_talking_and_nothing_is_replayed_when_it_returns(self):
        a, b = self.pair()
        self.assertIn("sent #", self.board("send", "--to", b, "over the hub", sid="sid-a").stdout)
        self.assertIn("over the hub", self.board("inbox", "--as", b).stdout)
        self.hub_down()

        r = self.board("send", "--to", b, "the hub is gone", sid="sid-a")
        self.assertIn("sent L1 to", r.stdout)
        self.assertIn("never sent to the hub", r.stdout)
        got = self.board("inbox", "--as", b).stdout
        self.assertIn(f"#L1 from {a}", got)
        self.assertNotIn("over the hub", got)
        self.board("send", "--as", b, "--re", "L1", "heard you")
        got = self.board("wait", "--timeout", "10", sid="sid-a").stdout
        self.assertIn("heard you", got)
        self.assertIn("(re #L1)", got)
        self.board("send", "--to", "*", "--urgent", "all of you", sid="sid-a")
        self.assertIn("to everyone", self.board("inbox", "--as", b).stdout)

        self.board("status", "--task", "during the outage", sid="sid-a")
        listing = self.board("list").stdout
        self.assertIn("during the outage", listing)
        if self.remote:  # a client lists the bus; the hub's own machine reads the hub's files as it always has
            self.assertIn("fallback bus", listing)
            self.assertIn(a, listing)
            self.assertIn(b, listing)

        self.hub_up()
        r = self.board("inbox", "--as", b)
        self.assertEqual(r.stdout.strip(), "no new messages")  # nothing of the bus came back by the hub
        self.assertIn("sent #", self.board("send", "--to", b, "back again", sid="sid-a").stdout)
        self.assertIn("back again", self.board("inbox", "--as", b).stdout)
        kept = [p for p in (self.tmp / "drafts").rglob("*") if p.is_file()]
        self.assertTrue(any(b"back again" in p.read_bytes() for p in kept))  # the hub's own record of messages
        self.assertFalse(any(b"the hub is gone" in p.read_bytes() for p in kept))

    def test_a_wait_started_during_the_outage_gets_the_hubs_message_once_it_returns(self):
        a, b = self.pair()
        self.board("inbox", "--as", b)
        self.hub_down()
        env = self.env
        waiting = subprocess.Popen([sys.executable, str(SERVER / "board.py"), "inbox", "--as", b, "--wait", "60"],
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: waiting.poll() is None and waiting.kill())
        time.sleep(2)
        self.assertIsNone(waiting.poll(), "gave up during the outage")
        self.hub_up()
        self.board("send", "--to", b, "after the restart", sid="sid-a")
        out, err = waiting.communicate(timeout=45)
        self.assertEqual(waiting.returncode, 0, err)
        self.assertIn("after the restart", out)

    def test_a_codex_session_is_told_of_a_bus_message_at_its_turns_end(self):
        a, b = self.pair()
        self.codex("sid-b", "stop")
        self.hub_down()
        self.board("send", "--to", b, "wake up", sid="sid-a")
        out = self.codex("sid-b", "stop")
        self.assertIn(f"wait --as {b} --timeout 0", out)
        self.assertNotIn("wake up", out)  # a notice, not the body
        self.assertIn("wake up", self.board("wait", "--as", b, "--timeout", "0").stdout)

    def test_many_senders_at_once_lose_and_repeat_nothing(self):
        a, b = self.pair()
        self.hub_down()
        code = ("import sys, json; sys.path.insert(0, sys.argv[1]); import localbus\n"
                "cfg = json.loads(open(sys.argv[2]).read())\n"
                "me = localbus.find(cfg, who=sys.argv[3])\n"
                "for i in range(25): localbus.post(cfg, me, sys.argv[4], f'{sys.argv[5]}-{i}')\n")
        procs = [subprocess.Popen([sys.executable, "-c", code, str(SERVER), str(self.tmp / "config.json"), a, b, str(n)],
                                  env=self.env, stderr=subprocess.PIPE, text=True) for n in range(8)]
        for p in procs:
            _, err = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, err)
        got = [json.loads(line) for line in self.board("inbox", "--as", b, "--json").stdout.splitlines()]
        self.assertEqual(sorted(m["id"] for m in got), sorted(f"L{i}" for i in range(1, 201)))
        self.assertEqual(len({m["body"] for m in got}), 200)

    def test_the_off_switch_stops_the_bus_and_the_client_still_says_why(self):
        a, b = self.pair()
        (self.tmp / "config.json").write_text(json.dumps({**self.cfg, "bus": False}))
        self.hub_down()
        r = self.board("send", "--to", b, "x", sid="sid-a", ok=False)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertFalse(list(self.tmp.glob("state/hiroba/bus/*/messages.jsonl")))

    @unittest.skipUnless(NODE, "needs node")
    def test_the_pi_extension_delivers_a_bus_message_while_the_hub_is_down(self):
        a = self.claude("sid-a", "alpha")
        started = time.time()
        js = """
const ext = (await import(process.argv[1])).default;
const handlers = {};
ext({ on: (n, f) => { handlers[n] = f; }, registerCommand: () => {},
      sendUserMessage: async (t) => { console.log("SENT " + JSON.stringify(t)); process.exit(0); } });
await handlers.session_start({}, { sessionManager: { getSessionId: () => "pi-1" }, ui: {
  notify: () => {}, setStatus: () => {} }, isIdle: () => true });
setTimeout(() => process.exit(3), 60000);
"""
        pi = subprocess.Popen([NODE, "--experimental-strip-types", "--input-type=module", "-e", js,
                               str(ROOT / "hosts" / "pi" / "index.ts")], env=self.env, cwd=str(self.tmp),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: pi.poll() is None and pi.kill())
        for _ in range(600):
            rec = [r for r in self.records() if r["host"] == "pi"]
            if rec or pi.poll() is not None:
                break
            time.sleep(0.1)
        self.assertTrue(rec, "the Pi session never got onto the bus: " + (pi.stderr.read() if pi.poll() is not None else ""))
        self.assertLess(time.time() - started, 20, "only after its first long poll")
        self.hub_down()
        self.board("send", "--to", rec[0]["id"], "--urgent", "for pi", sid="sid-a")
        out, err = pi.communicate(timeout=75)
        self.assertEqual(pi.returncode, 0, err)
        self.assertIn("for pi", out)
        self.assertIn(f"from {a}", out)


class OutageForAClient(Outage):
    """The same, as a machine that reaches the hub by "url"."""

    remote = True
    # The same either way round: run once, on the hub's machine.
    test_a_codex_session_is_told_of_a_bus_message_at_its_turns_end = None
    test_many_senders_at_once_lose_and_repeat_nothing = None
    test_the_off_switch_stops_the_bus_and_the_client_still_says_why = None


if __name__ == "__main__":
    unittest.main()
