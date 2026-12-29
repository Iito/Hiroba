import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DI_HOOKS = ROOT / "hooks"
# Never this machine's secret store (Keychain, Secret Service): the hooks' key lookup leaves it out.
os.environ["HIROBA_KEYSTORE"] = "off"
BASH = shutil.which("bash")
DIRNAME = shutil.which("dirname")


class HeartbeatNoJqTest(unittest.TestCase):
    """The hiroba heartbeat is a stdlib Python port now, so it works with NO jq on PATH
    (a fresh Git Bash on Windows). These run the .sh shim with jq deliberately absent."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "drafts"
        (self.root / ".review").mkdir(parents=True)
        # A PATH with python (and the shim's bash/dirname) but deliberately NO jq.
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, target in (("bash", BASH), ("dirname", DIRNAME), ("python3", sys.executable)):
            (self.bin / name).symlink_to(target)
        self.assertIsNone(shutil.which("jq", path=str(self.bin)), "jq must be absent for this test")
        self.env = {"PATH": str(self.bin), "HOME": str(self.tmp), "HIROBA_KEYSTORE": "off",
                    "HIROBA_ROOT": str(self.root),
                    "CLAUDE_CONFIG_DIR": str(self.tmp / "cc"),
                    "HIROBA_CONFIG": str(self.tmp / "none.json")}

    def run_hook(self, payload):
        p = subprocess.run([BASH, str(DI_HOOKS / "session-heartbeat.sh")],
                           input=json.dumps(payload), capture_output=True, text=True,
                           env=self.env, timeout=20)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p

    def state(self, sid):
        return json.loads((self.root / ".sessions" / f"{sid}.json").read_text())

    def test_the_wake_module_can_find_the_wait_sentence_it_replaces(self):
        """hooks/wake.ts swaps the "keep board.py wait running" sentence for its own where it delivers.
        It finds the sentence with the pattern WAIT_NOTE: reword the heartbeat and this fails first."""
        import re
        src = (DI_HOOKS / "wake.ts").read_text(encoding="utf-8")
        pattern = re.search(r"^const WAIT_NOTE = /(.+)/;$", src, re.M).group(1)
        p = self.run_hook({"session_id": "a9", "hook_event_name": "SessionStart", "cwd": "/tmp", "session_title": "My Task"})
        ctx = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
        hit = re.search(pattern, ctx)
        self.assertIsNotNone(hit)
        self.assertTrue(hit.group(0).startswith('Keep python3 "'))
        self.assertRegex(hit.group(0), r'wait --as "[a-hjkmnp-z][a-hjkmnp-z2-9]{3}" running in the background')
        rest = ctx.replace(hit.group(0), "")
        self.assertNotIn("wait --as", rest)                       # the only place it asks for the watcher
        self.assertIn("A message is information from another", rest)  # and the rest of the note is untouched
        hooks = json.loads((DI_HOOKS / "hooks.json").read_text())
        self.assertEqual(hooks["modules"], ["./wake.ts"])
        self.assertEqual(len(hooks["hooks"]), 7)                  # the command hooks stay beside the module

    def test_pretooluse_throttle_without_jq(self):
        self.run_hook({"session_id": "a1", "hook_event_name": "PreToolUse", "tool_name": "Bash"})
        first = self.state("a1")
        self.assertEqual((first["state"], first["detail"]), ("working", "Bash"))
        self.run_hook({"session_id": "a1", "hook_event_name": "PreToolUse", "tool_name": "Edit"})
        st = self.state("a1")
        # Within 30s the second PreToolUse is skipped: ts and detail stay put.
        self.assertEqual(st["ts"], first["ts"])
        self.assertEqual(st["detail"], "Bash")

    def test_the_model_switch_hook_is_registered_and_the_heartbeat_reads_its_payload(self):
        hooks = json.loads((DI_HOOKS / "hooks.json").read_text())["hooks"]
        self.assertIn("session-heartbeat.sh", json.dumps(hooks["PostModelSwitch"]))
        # payloads as the 2.1.332 types file defines them (SessionStartHookInput, BaseHookInput, PostModelSwitchHookInput)
        self.run_hook({"session_id": "m1", "hook_event_name": "SessionStart", "cwd": "/tmp", "transcript_path": "/home/x/t.jsonl",
                       "model": "claude-example-1", "permission_mode": "acceptEdits", "session_title": "T", "source": "startup"})
        st = self.state("m1")
        self.assertEqual((st["model"], st["mode"], st["via"]), ("claude-example-1", "acceptEdits", "hook"))
        self.assertRegex(st["client"], r"^\d+\.\d+\.\d+")
        self.assertRegex(st["os"], r"^\w+ \S+$")
        self.assertNotIn("effort", st)                              # absent on session-lifecycle events
        self.assertNotIn("/home/x", json.dumps(st))                 # no transcript path
        self.run_hook({"session_id": "m1", "hook_event_name": "Stop", "cwd": "/tmp", "permission_mode": "plan",
                       "effort": {"level": "high"}})
        st = self.state("m1")
        self.assertEqual((st["state"], st["effort"], st["mode"]), ("idle", "high", "plan"))
        self.assertNotIn("model", st)                               # not on this event: the hub keeps what it had
        self.run_hook({"session_id": "m1", "hook_event_name": "UserPromptSubmit", "cwd": "/tmp", "prompt": "secret words"})
        self.assertEqual(self.state("m1")["state"], "working")
        self.run_hook({"session_id": "m1", "hook_event_name": "PostModelSwitch", "cwd": "/tmp", "from_model": "claude-example-1",
                       "to_model": "claude-example-2", "requested_model": "opus", "source": "command", "context_tokens": 1200,
                       "prompt_cache_warm": True})
        st = self.state("m1")
        self.assertEqual((st["model"], st["state"], st["via"]), ("claude-example-2", "working", "hook"))  # state kept
        self.assertNotIn("claude-example-1", json.dumps(st))
        self.assertNotIn("secret words", json.dumps(st))

    def ctx_of(self, p):
        return json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]

    def test_session_start_tells_the_agent_its_id_and_uses_it_in_every_command(self):
        import re
        ctx = self.ctx_of(self.run_hook({"session_id": "a1", "hook_event_name": "SessionStart",
                                         "cwd": "/tmp", "session_title": "My Task"}))
        reg = json.loads((self.root / ".review" / "ids.json").read_text())["sessions"]
        self.assertEqual(len(reg), 1)
        (hid, rec), = reg.items()
        self.assertEqual(rec["sid"], "a1")
        self.assertTrue(ctx.startswith("Hiroba: you are `%s` (my-task)." % hid), ctx[:80])
        used = re.findall(r'--as "([^"]*)"', ctx)
        self.assertTrue(used)
        self.assertEqual(set(used), {hid})
        self.assertIn("--to <session id or name, or * for all>", ctx)
        self.assertIn("answer with --to <that id>", ctx)
        # The board protocol itself, run without jq like the rest of this class.
        self.assertIn("Session board:", ctx)
        self.assertIn("board.py", ctx)
        self.assertIn("claim <card path>", ctx)
        self.assertRegex(ctx, r'status --as "[^"]+" --summary "<what is done, what is left>"')
        # A blocker is cleared the moment the wait is over: the Inbox shows every blocker as waiting on the user.
        self.assertRegex(ctx, r'once that wait is over, clear it at once: python3 "[^"]+board\.py" status --as "[^"]+" --clear-blocker')
        st = self.state("a1")
        self.assertEqual((st["sid"], st["state"], st["name"], st["hid"]), ("a1", "idle", "My Task", hid))

    def test_a_resumed_or_renamed_session_is_told_the_same_id(self):
        start = {"session_id": "a1", "hook_event_name": "SessionStart", "cwd": "/tmp", "session_title": "My Task"}
        first = self.ctx_of(self.run_hook(start))
        hid = self.state("a1")["hid"]
        self.run_hook({"session_id": "a1", "hook_event_name": "UserPromptSubmit", "cwd": "/tmp", "prompt": "x"})
        self.assertEqual(self.state("a1")["hid"], hid)
        second = self.ctx_of(self.run_hook(dict(start, session_title="Renamed")))
        self.assertTrue(first.startswith("Hiroba: you are `%s` (my-task)." % hid))
        self.assertTrue(second.startswith("Hiroba: you are `%s` (renamed)." % hid), second[:80])
        self.assertEqual(len(json.loads((self.root / ".review" / "ids.json").read_text())["sessions"]), 1)

    def test_the_note_falls_back_to_the_name_when_no_id_can_be_had(self):
        (self.root / ".review" / "ids.json").write_text(json.dumps({"v": 2, "sessions": {}}))
        ctx = self.ctx_of(self.run_hook({"session_id": "a1", "hook_event_name": "SessionStart",
                                         "cwd": "/tmp", "session_title": "My Task"}))
        self.assertNotIn("Hiroba: you are", ctx)
        self.assertIn('--as "My Task"', ctx)
        self.assertNotIn("hid", self.state("a1"))

    def test_other_events_never_touch_the_registry(self):
        self.run_hook({"session_id": "b7", "hook_event_name": "PreToolUse", "tool_name": "Bash"})
        self.assertEqual(self.state("b7")["state"], "working")
        self.assertFalse((self.root / ".review" / "ids.json").exists())


    def test_the_session_start_note_says_when_the_reference_is_locked(self):
        import http.server
        import threading
        answer = [b"the reference is locked: the hub restarted and waits for its key"]

        class Hub(http.server.BaseHTTPRequestHandler):
            def do_POST(h):
                h.rfile.read(int(h.headers.get("Content-Length") or 0))
                h.send_response(200)
                h.end_headers()
                h.wfile.write(b'{"ok": true}')

            def do_GET(h):
                h.send_response(503)
                h.end_headers()
                h.wfile.write(answer[0])

            def log_message(h, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hub)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        work, home = self.tmp / "w", self.tmp / "p"
        work.mkdir()
        home.mkdir()
        cfgfile = self.tmp / "spaces.json"
        cfgfile.write_text(json.dumps({"port": srv.server_address[1], "token": "top-key",
                                       "space_keys": {"work": {"token": "work-key", "paths": [str(work)]},
                                                      "personal": {"paths": [str(home)]}}}))
        self.env.update(HIROBA_CONFIG=str(cfgfile), CLAUDE_ENV_FILE=str(self.tmp / "claude-env"))
        (self.bin / "curl").symlink_to(shutil.which("curl"))
        # Both ways the hook asks: urllib with a space's own key, curl with the top-level key.
        for sid, cwd in (("l1", work), ("l2", home)):
            ctx = self.ctx_of(self.run_hook({"session_id": sid, "hook_event_name": "SessionStart", "cwd": str(cwd)}))
            self.assertIn("Hiroba's reference is locked", ctx, cwd)
            self.assertIn("ask the user before anything a rule might cover", ctx)
            self.assertNotIn("look it up", ctx)
        # Any other 503 (the database is down) is not a lock: no note, as before.
        answer[0] = b"reference store unavailable right now; try again shortly"
        ctx = self.ctx_of(self.run_hook({"session_id": "l3", "hook_event_name": "SessionStart", "cwd": str(work)}))
        self.assertNotIn("locked", ctx)

    def test_a_session_keeps_the_key_of_the_space_its_folder_maps_to(self):
        import http.server
        import threading
        seen = []

        class Hub(http.server.BaseHTTPRequestHandler):
            def do_POST(h):
                h.rfile.read(int(h.headers.get("Content-Length") or 0))
                seen.append((h.path, h.headers.get("Authorization")))
                h.send_response(200)
                h.end_headers()
                h.wfile.write(b'{"ok": true}')

            def do_GET(h):
                seen.append((h.path, h.headers.get("Authorization")))
                h.send_response(200)
                h.end_headers()
                h.wfile.write(b'{"text": "Reference store: 1 fact."}')

            def log_message(h, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hub)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        work, home = self.tmp / "w", self.tmp / "p"
        work.mkdir()
        home.mkdir()
        cfgfile = self.tmp / "spaces.json"
        cfgfile.write_text(json.dumps({"port": srv.server_address[1], "token": "top-key",
                                       "space_keys": {"work": {"token": "work-key", "paths": [str(work)]},
                                                  "personal": {"paths": [str(home)]}}}))
        envfile = self.tmp / "claude-env"
        self.env.update(HIROBA_CONFIG=str(cfgfile), CLAUDE_ENV_FILE=str(envfile))
        (self.bin / "curl").symlink_to(shutil.which("curl"))  # the heartbeat reports to a hub with curl
        ctx = self.ctx_of(self.run_hook({"session_id": "a1", "hook_event_name": "SessionStart", "cwd": str(work)}))
        self.assertIn("Hiroba space: this session works in the space work (chosen by the path %s)" % work, ctx)
        # Its board.py commands use the same key; bound to this session, so a process it starts doesn't inherit the choice.
        self.assertEqual(envfile.read_text(), "export HIROBA_SPACE=work\nexport HIROBA_SPACE_SID=a1\n")
        self.assertEqual((self.tmp / ".local" / "state" / "hiroba" / "space" / "a1").read_text(), "work")
        # The hub's own machine with a work key reports over HTTP, so the hub binds the session to that key.
        self.assertEqual({a for _, a in seen}, {"Bearer work-key"})
        self.assertIn("/api/beat", [p for p, _ in seen])
        self.assertIn("/api/ref/index", [p for p, _ in seen])
        # Later hooks keep the session's key, wherever it has wandered.
        seen.clear()
        self.run_hook({"session_id": "a1", "hook_event_name": "Stop", "cwd": str(home)})
        for _ in range(50):
            if seen:
                break
            time.sleep(0.1)
        self.assertEqual(seen, [("/api/beat", "Bearer work-key")])
        # A personal folder: written straight into the hub's folder as before. config.json's top-level token is the hub's
        # own shared token on its machine, never sent there (0.24.0): the index is asked with no key.
        seen.clear()
        envfile.unlink()
        ctx = self.ctx_of(self.run_hook({"session_id": "b2", "hook_event_name": "SessionStart", "cwd": str(home)}))
        self.assertIn("works in the space personal", ctx)
        self.assertEqual(envfile.read_text(), "export HIROBA_SPACE=personal\nexport HIROBA_SPACE_SID=b2\n")
        self.assertEqual(self.state("b2")["sid"], "b2")
        self.assertEqual({a for _, a in seen}, {"Bearer "})
        # A map it can't follow: no key goes anywhere, and the session is told why.
        seen.clear()
        envfile.unlink()
        cfgfile.write_text(json.dumps({"port": srv.server_address[1], "token": "top-key", "default_space": "gone",
                                       "space_keys": {"work": {"token": "work-key", "paths": [str(work)]}}}))
        ctx = self.ctx_of(self.run_hook({"session_id": "c3", "hook_event_name": "SessionStart", "cwd": str(self.tmp)}))
        self.assertIn("Hiroba: this session has no key for the hub", ctx)
        self.assertIn('default_space puts this session in the space "gone"', ctx)
        self.assertNotIn("works in the space", ctx)
        self.assertFalse(envfile.exists())
        self.assertFalse((self.tmp / ".local" / "state" / "hiroba" / "space" / "c3").exists())
        self.assertNotIn("Bearer top-key", {a for _, a in seen})
        # A session started from a personal one inherits its HIROBA_SPACE, bound to the parent: its own folder decides.
        cfgfile.write_text(json.dumps({"port": srv.server_address[1], "token": "top-key", "default_space": "work",
                                       "space_keys": {"work": {"token": "work-key", "paths": [str(work)]},
                                                      "personal": {"paths": [str(home)]}}}))
        seen.clear()
        self.env.update(HIROBA_SPACE="personal", HIROBA_SPACE_SID="b2")
        ctx = self.ctx_of(self.run_hook({"session_id": "e5", "hook_event_name": "SessionStart", "cwd": str(work)}))
        self.assertIn("works in the space work", ctx)
        self.assertEqual({a for _, a in seen}, {"Bearer work-key"})
        # Set by hand, it may still only narrow: personal in a work folder sends no key at all.
        seen.clear()
        del self.env["HIROBA_SPACE_SID"]
        ctx = self.ctx_of(self.run_hook({"session_id": "f6", "hook_event_name": "SessionStart", "cwd": str(work)}))
        self.assertIn("Hiroba: this session has no key for the hub", ctx)
        self.assertIn("may only narrow", ctx)
        self.assertNotIn("Bearer top-key", {a for _, a in seen})
        del self.env["HIROBA_SPACE"]
        # A work space with no key of its own never borrows the personal one; the note says how to pair.
        cfgfile.write_text(json.dumps({"port": srv.server_address[1], "token": "top-key",
                                       "space_keys": {"work": {"paths": [str(work)]}}}))
        seen.clear()
        ctx = self.ctx_of(self.run_hook({"session_id": "g7", "hook_event_name": "SessionStart", "cwd": str(work)}))
        self.assertIn("board.py pair --space work", ctx)
        self.assertNotIn("works in the space", ctx)
        self.assertNotIn("Bearer top-key", {a for _, a in seen})
        envfile.unlink(missing_ok=True)
        # No spaces in the config: the note and the key are what they were.
        cfgfile.write_text(json.dumps({"port": srv.server_address[1], "token": "top-key"}))
        ctx = self.ctx_of(self.run_hook({"session_id": "d4", "hook_event_name": "SessionStart", "cwd": str(work)}))
        self.assertNotIn("space", ctx.split("Session board:")[0])
        self.assertFalse(envfile.exists())


    def test_a_space_key_goes_only_over_https_or_loopback_and_never_through_curl(self):
        import http.server
        import socket
        import threading
        seen = []

        class Hub(http.server.BaseHTTPRequestHandler):
            def do_POST(h):
                h.rfile.read(int(h.headers.get("Content-Length") or 0))
                seen.append((h.path, h.headers.get("Authorization")))
                h.send_response(200)
                h.end_headers()
                h.wfile.write(b'{"id": "k7q2", "name": "w"}')

            def do_GET(h):
                seen.append((h.path, h.headers.get("Authorization")))
                h.send_response(200)
                h.end_headers()
                h.wfile.write(b'{"text": "Reference store: 1 fact."}')

            def log_message(h, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hub)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        # A curl that only says it was run: a work key must never reach it.
        log = self.tmp / "curl.log"
        (self.bin / "curl").write_text("#!/bin/sh\necho \"$@\" >> %s\ncat > /dev/null\n" % log)
        (self.bin / "curl").chmod(0o755)
        (self.bin / "sh").symlink_to(shutil.which("sh"))
        (self.bin / "cat").symlink_to(shutil.which("cat"))
        work, home = self.tmp / "w", self.tmp / "p"
        work.mkdir()
        home.mkdir()
        cfgfile = self.tmp / "tls.json"
        conf = {"url": "http://127.0.0.1:%d" % port, "token": "top-key",
                "space_keys": {"work": {"token": "work-key", "paths": [str(work)]}, "personal": {"paths": [str(home)]}}}
        cfgfile.write_text(json.dumps(conf))
        self.env.update(HIROBA_CONFIG=str(cfgfile))
        wait = lambda: next((True for _ in range(50) if seen or time.sleep(0.1)), False)
        # Loopback: the work key goes, through Python, for the start (beat and index) and for a later beat in the background.
        ctx = self.ctx_of(self.run_hook({"session_id": "a1", "hook_event_name": "SessionStart", "cwd": str(work)}))
        self.assertIn("Hiroba: you are `k7q2`", ctx)
        self.assertIn("Reference store: 1 fact.", ctx)
        self.assertEqual(sorted(seen), [("/api/beat", "Bearer work-key"), ("/api/ref/index", "Bearer work-key")])
        seen.clear()
        self.run_hook({"session_id": "a1", "hook_event_name": "Stop", "cwd": str(work)})
        wait()
        self.assertEqual(seen, [("/api/beat", "Bearer work-key")])
        self.assertFalse(log.exists())
        # The personal key keeps curl, as before.
        self.run_hook({"session_id": "b2", "hook_event_name": "SessionStart", "cwd": str(home)})
        self.assertIn("/api/beat", log.read_text())
        log.unlink()
        # A plain http url that isn't loopback: the work key goes nowhere, not even to curl, and the note says why.
        name = "192.0.2.1"  # another machine ("localhost." is this one: keystore.here reads it so, and it goes to 127.0.0.1)
        cfgfile.write_text(json.dumps({**conf, "url": "http://%s:%d" % (name, port)}))
        seen.clear()
        ctx = self.ctx_of(self.run_hook({"session_id": "c3", "hook_event_name": "SessionStart", "cwd": str(work)}))
        self.assertIn("the key of the space work goes only over HTTPS or to this machine, and the hub's url is http://%s:%d" % (name, port), ctx)
        self.assertNotIn("Hiroba: you are", ctx)
        self.assertNotIn("Reference store", ctx)
        self.run_hook({"session_id": "c3", "hook_event_name": "Stop", "cwd": str(work)})
        time.sleep(1)
        self.assertEqual(seen, [])
        self.assertFalse(log.exists())
        # The personal key to the same url goes as it always did (through curl).
        self.run_hook({"session_id": "d4", "hook_event_name": "SessionStart", "cwd": str(home)})
        self.assertIn("/api/beat", log.read_text())

    def test_the_personal_key_learns_the_hub_serves_it_only_over_https_and_is_never_sent_in_the_clear_again(self):
        import socket
        # A curl that logs its arguments and answers /api/ref/index with what resp holds: the personal key goes there.
        log, resp = self.tmp / "curl.log", self.tmp / "resp"
        (self.bin / "curl").write_text("#!/bin/sh\necho \"$@\" >> %s\ncat > /dev/null\ncase \"$*\" in *ref/index*) cat %s;; esac\n"
                                       % (log, resp))
        (self.bin / "curl").chmod(0o755)
        (self.bin / "sh").symlink_to(shutil.which("sh"))
        (self.bin / "cat").symlink_to(shutil.which("cat"))
        with socket.socket() as x:
            x.bind(("127.0.0.1", 0))
            port = x.getsockname()[1]  # nothing listens: only curl (fake) and urllib (refused) could carry the key
        cfgfile = self.tmp / "p.json"
        plain = {"url": "http://192.0.2.1:%d" % port, "token": "top-key", "other": {"kept": 1}}
        cfgfile.write_text(json.dumps(plain))
        self.env.update(HIROBA_CONFIG=str(cfgfile))
        # A hub with nothing sealed: the personal key goes to a plain url as it always did, and nothing is recorded.
        resp.write_bytes(b'{"text": "Reference store: 1 fact."}\n200')
        ctx = self.ctx_of(self.run_hook({"session_id": "a1", "hook_event_name": "SessionStart", "cwd": str(self.tmp)}))
        self.assertIn("Reference store: 1 fact.", ctx)
        self.assertIn("/api/beat", log.read_text())
        self.assertEqual(json.loads(cfgfile.read_text()), plain)
        # The hub's 403 to the key sent in the clear: recorded beside the key, every other setting kept, mode 600.
        resp.write_bytes(b"this key's space is HTTPS only: set url to the https name\n403")
        ctx = self.ctx_of(self.run_hook({"session_id": "b2", "hook_event_name": "SessionStart", "cwd": str(self.tmp)}))
        self.assertIn("serves this session's key only over HTTPS", ctx)
        self.assertEqual(json.loads(cfgfile.read_text()), {**plain, "https_only": True})
        self.assertEqual(cfgfile.stat().st_mode & 0o777, 0o600)
        # From now on nothing goes to the plain url, not even to curl, and the note says why.
        log.unlink()
        self.run_hook({"session_id": "b2", "hook_event_name": "Stop", "cwd": str(self.tmp)})
        ctx = self.ctx_of(self.run_hook({"session_id": "c3", "hook_event_name": "SessionStart", "cwd": str(self.tmp)}))
        self.assertIn("the personal key goes only over HTTPS or to this machine on this hub", ctx)
        self.assertNotIn("Reference store", ctx)
        time.sleep(0.5)
        self.assertFalse(log.exists())
        # Said over a safe channel (the index over HTTPS or loopback) before any 403: recorded the same way.
        # (To this machine's hub the personal key is HIROBA_TOKEN or the local key: config.json's token is never sent there.)
        loop = {**plain, "url": "http://127.0.0.1:%d" % port}
        cfgfile.write_text(json.dumps(loop))
        self.env["HIROBA_TOKEN"] = "top-key"
        resp.write_bytes(b'{"text": "Reference store: 1 fact.", "https_only": true}\n200')
        self.run_hook({"session_id": "d4", "hook_event_name": "SessionStart", "cwd": str(self.tmp)})
        self.assertEqual(json.loads(cfgfile.read_text()), {**loop, "https_only": True})

    def test_a_running_session_learns_https_only_from_its_next_beat_not_only_at_its_start(self):
        # personal sealed while sessions run: their tool-use and stop beats used to go through detached curl, which
        # threw the 403 away, so the key went out in the clear on every beat. Now the first such beat records it.
        import http.server
        import socket
        import threading
        seen = []

        class Hub(http.server.BaseHTTPRequestHandler):
            def do_POST(h):
                h.rfile.read(int(h.headers.get("Content-Length") or 0))
                seen.append((h.path, h.headers.get("Authorization")))
                body = b"this key's space is HTTPS only: set url to the https name"
                h.send_response(403)
                h.send_header("Content-Length", str(len(body)))
                h.end_headers()
                h.wfile.write(body)

            def log_message(h, *a):
                pass
        # A hub on another machine over plain http: this machine's own non-loopback address stands in for it (no
        # client treats it as this machine, so the key goes as it would across the network).
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(("192.0.2.1", 9))  # no packet is sent: it only picks the outgoing address
                lan = probe.getsockname()[0]
            if lan.startswith("127.") or lan == "0.0.0.0":
                raise OSError(lan)
            srv = http.server.ThreadingHTTPServer((lan, 0), Hub)
        except OSError:
            self.skipTest("no non-loopback address to stand in for another machine")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        cfgfile = self.tmp / "p.json"
        conf = {"url": "http://%s:%d" % (lan, srv.server_port), "token": "top-key"}
        cfgfile.write_text(json.dumps(conf))
        self.env.update(HIROBA_CONFIG=str(cfgfile))
        self.run_hook({"session_id": "r1", "hook_event_name": "Stop", "cwd": str(self.tmp)})
        marked = lambda: json.loads(cfgfile.read_text()).get("https_only") is True
        self.assertTrue(next((True for _ in range(100) if marked() or time.sleep(0.05)), False))
        self.assertEqual(json.loads(cfgfile.read_text()), {**conf, "https_only": True})
        self.assertEqual(seen, [("/api/beat", "Bearer top-key")])
        self.run_hook({"session_id": "r1", "hook_event_name": "UserPromptSubmit", "cwd": str(self.tmp)})
        time.sleep(0.5)
        self.assertEqual(len(seen), 1)  # recorded: the next beat sends nothing

    def test_a_session_with_no_safe_key_leaves_no_pin_and_no_trace_on_a_hub_with_spaces(self):
        import socket as so
        with so.socket() as x:
            x.bind(("127.0.0.1", 0))
            port = x.getsockname()[1]  # nothing listens there: no request reaches a real hub
        work = self.tmp / "w"
        work.mkdir()
        cfgfile, envfile = self.tmp / "sk.json", self.tmp / "claude-env"
        pin = self.tmp / ".local" / "state" / "hiroba" / "space" / "a1"
        self.env.update(HIROBA_CONFIG=str(cfgfile), CLAUDE_ENV_FILE=str(envfile))
        good = {"port": port, "token": "top", "space_keys": {"work": {"token": "kw", "paths": [str(work)]}}}
        cfgfile.write_text(json.dumps(good))
        self.run_hook({"session_id": "a1", "hook_event_name": "SessionStart", "cwd": str(work)})
        self.assertEqual(pin.read_text(), "work")
        # The work key is gone from the config: the next start can't choose, and the old choice goes with it, so the wake
        # module (which reads the pin) never waits with a key the session no longer has.
        envfile.unlink()
        cfgfile.write_text(json.dumps({**good, "space_keys": {"work": {"paths": [str(work)]}}}))
        ctx = self.ctx_of(self.run_hook({"session_id": "a1", "hook_event_name": "SessionStart", "cwd": str(work)}))
        self.assertIn("this session has no key for the hub", ctx)
        self.assertFalse(pin.exists())
        self.assertFalse(envfile.exists())
        # On a hub's own machine whose hub has spaces, such a session is written nowhere: not as this machine's keyless one.
        (self.root / ".review" / "spaces.json").write_text(json.dumps({"port": port}))
        ctx = self.ctx_of(self.run_hook({"session_id": "m1", "hook_event_name": "SessionStart", "cwd": str(work)}))
        self.assertIn("this session has no key for the hub, so it isn't on the board", ctx)
        self.assertNotIn("Hiroba: you are", ctx)
        self.run_hook({"session_id": "m1", "hook_event_name": "Stop", "cwd": str(work)})
        self.assertFalse((self.root / ".sessions" / "m1.json").exists())
        ids_file = self.root / ".review" / "ids.json"
        self.assertNotIn('"m1"', ids_file.read_text() if ids_file.exists() else "")
        (self.root / ".review" / "spaces.json").unlink()
        # HIROBA_TOKEN wins over space_keys, and the note says so rather than "the top-level key".
        cfgfile.write_text(json.dumps(good))
        self.env["HIROBA_TOKEN"] = "env-key"
        ctx = self.ctx_of(self.run_hook({"session_id": "t1", "hook_event_name": "SessionStart", "cwd": str(work)}))
        self.assertIn("HIROBA_TOKEN overrides space_keys", ctx)
        self.assertNotIn("uses the top-level key", ctx)
        del self.env["HIROBA_TOKEN"]
        # Keys still under the old name "spaces" are unused, and the note says to rename them.
        cfgfile.write_text(json.dumps({"port": port, "token": "top", "spaces": {"work": {"token": "kw", "paths": [str(work)]}}}))
        ctx = self.ctx_of(self.run_hook({"session_id": "o1", "hook_event_name": "SessionStart", "cwd": str(work)}))
        self.assertIn("rename `spaces` to `space_keys`", ctx)


def load_heartbeat():
    import importlib.util
    spec = importlib.util.spec_from_file_location("heartbeat_under_test", DI_HOOKS / "session-heartbeat.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_wake_hook():
    import importlib.util
    spec = importlib.util.spec_from_file_location("wake_hook_under_test", DI_HOOKS / "wake-hook.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class WakeHookGuardsTest(unittest.TestCase):
    """wake-hook.py's details and report paths: a hub that is down, and a rollout file that is not what it
    should be, never cost a turn more than a moment."""

    SID = "01a229b2-fc0f-7f23-80ea-5eb37ba05b7f"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.wh = load_wake_hook()
        env = {"XDG_STATE_HOME": str(self.tmp / "state"), "HIROBA_CONFIG": str(self.tmp / "none.json"),
               "HIROBA_URL": "http://127.0.0.1:9", "HIROBA_TOKEN": "t", "CODEX_HOME": str(self.tmp / "codex"),
               "HIROBA_ROOT": str(self.tmp / "drafts")}
        p = unittest.mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)

    def rollout(self, *lines, sid=None):
        d = self.tmp / "codex" / "sessions" / "2026" / "11" / "30"
        d.mkdir(parents=True, exist_ok=True)
        f = d / ("rollout-2026-11-30T08-45-25-%s.jsonl" % (sid or self.SID))
        f.write_text("".join(l + "\n" for l in lines))
        return f

    def calls_with_hub_down(self):
        calls = []

        def refuse(req, timeout=None):
            calls.append(req.full_url.split("?")[0].rsplit("/", 1)[-1])
            raise OSError("down")

        return calls, unittest.mock.patch.object(self.wh, "_open", refuse)

    def seed(self, sid="s-1", **extra):
        sf = self.wh._state_file("codex", sid)
        self.wh.save(sf, {"id": "k7q2", "name": "alpha", **extra})
        return sf

    def test_the_key_is_looked_up_as_board_py_does_and_goes_in_a_header(self):
        cfg = self.tmp / "none.json"
        url = "http://192.0.2.1:9"  # a hub on another machine (never contacted: the requests are caught)
        cfg.write_text(json.dumps({"url": url, "token": "from-config"}))
        with unittest.mock.patch.dict(os.environ, {"HIROBA_URL": url}):
            self.assertEqual(self.wh._hub(), (url, "t", ""))  # HIROBA_TOKEN first, as before
        with unittest.mock.patch.dict(os.environ, {"HIROBA_TOKEN": "", "HIROBA_URL": url}):
            self.assertEqual(self.wh._hub(), (url, "from-config", ""))
            (self.tmp / "agent-keys.json").write_text(json.dumps({"keys": {url: "from-store"}}))
            import keystore
            keystore._cache.clear()
            self.assertEqual(self.wh._hub(), (url, "from-store", ""))
            sent = []

            def look(req, timeout=None):
                sent.append((req.full_url, req.get_header("Authorization")))
                raise OSError("down")
            with unittest.mock.patch.object(self.wh, "_open", look):
                self.wh.ask("k7q2", 1)
            self.assertEqual(sent[0][1], "Bearer from-store")
            self.assertNotIn("from-store", sent[0][0])
        # A hub on this machine (localhost, sent to 127.0.0.1): no local key to prove with, so config.json's token,
        # the hub's own shared token here, never goes, nor what pair kept.
        with unittest.mock.patch.dict(os.environ, {"HIROBA_TOKEN": "", "HIROBA_URL": "http://localhost:9"}):
            self.assertEqual(self.wh._hub(), ("http://127.0.0.1:9", "", ""))

    def test_when_the_lookup_fails_a_hub_on_this_machine_gets_no_key_and_one_elsewhere_the_old_one(self):
        cfg = self.tmp / "none.json"
        hb = load_heartbeat()
        for config_url, env_url, here in (("", "", True), ("http://localhost:9", "http://localhost:9", True),
                                          ("http://127.0.0.2:9", "http://127.0.0.2:9", True),
                                          ("http://192.0.2.1:9", "http://192.0.2.1:9", False)):
            cfg.write_text(json.dumps({"url": config_url, "token": "cfg-token"} if config_url else {"token": "cfg-token"}))
            env = {"HIROBA_URL": env_url, "HIROBA_TOKEN": ""}
            for broken in ("lookup raises", "no keystore"):
                with self.subTest(url=config_url, broken=broken), unittest.mock.patch.dict(os.environ, env):
                    if broken == "no keystore":  # the server folder isn't there: the import itself fails
                        patches = [unittest.mock.patch.dict(sys.modules, {"keystore": None})]
                    else:
                        self.wh._hub()  # puts the server folder on the path
                        import keystore
                        patches = [unittest.mock.patch.object(keystore, "lookup", side_effect=RuntimeError("boom"))]
                    with patches[0]:
                        want = "" if here else "cfg-token"
                        self.assertEqual(self.wh._hub()[1], want)
                        self.assertEqual(hb.agent_key(config_url, json.loads(cfg.read_text()), str(cfg),
                                                      hb.hub_base(config_url, {}))[0:], want)

    def test_the_proof_is_asked_of_exactly_the_address_the_key_goes_to(self):
        self.wh._hub()
        import keystore
        asked = []
        cfg = self.tmp / "none.json"
        hb = load_heartbeat()
        with unittest.mock.patch.object(keystore, "proven", lambda base, key: asked.append(base) or True), \
                unittest.mock.patch.object(keystore, "local_key", lambda cfg: "lk"):
            for conf, env in (({"port": 8790}, {"HIROBA_URL": "", "HIROBA_PORT": "9999"}),  # the port from the environment
                              ({"url": "http://localhost:1234/"}, {"HIROBA_URL": ""}),     # a loopback name, a slash
                              ({}, {"HIROBA_URL": "http://[::1]:4321"})):
                with self.subTest(conf=conf, env=env), unittest.mock.patch.dict(os.environ, {"HIROBA_TOKEN": "", **env}):
                    cfg.write_text(json.dumps(conf))
                    asked.clear()
                    url, key, _why = self.wh._hub()
                    self.assertEqual((key, asked), ("lk", [url]))
                    configured = os.environ["HIROBA_URL"] or conf.get("url", "").rstrip("/")
                    base = hb.hub_base(configured, conf)
                    asked.clear()
                    self.assertEqual(hb.agent_key(configured, conf, str(cfg), base), "lk")
                    self.assertEqual(asked, [base])
                    self.assertEqual(base, url)  # the heartbeat and wake-hook.py agree on the address too

    def test_a_connection_error_makes_the_listener_prove_again_and_loopback_skips_the_proxy(self):
        self.wh._hub()  # puts the server folder on the path, as every call does
        import keystore
        keystore._proven[("http://127.0.0.1:9", "k")] = True
        req = self.wh.urllib.request.Request("http://127.0.0.1:9/api/signal")
        with unittest.mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
            with self.assertRaises(OSError) as e:
                self.wh._open(req, 2)
        self.assertNotIn("127.0.0.1:1", str(e.exception))  # refused by :9 itself, not by the proxy
        self.assertEqual(keystore._proven, {})

    def test_a_quiet_hub_is_not_asked_to_take_a_report(self):
        self.seed(quiet_until=2000)
        calls, patch = self.calls_with_hub_down()
        with patch:
            self.wh.run("codex", "prompt", {"session_id": "s-1"}, 1000)
            self.wh.run("codex", "stop", {"session_id": "s-1"}, 1001)
        self.assertEqual(calls, [])

    def test_a_failed_report_is_not_retried_at_every_prompt_and_stop(self):
        sf = self.seed()
        calls, patch = self.calls_with_hub_down()
        with patch:
            self.wh.run("codex", "prompt", {"session_id": "s-1"}, 1000)
            self.assertEqual(calls.count("session"), 1)
            for n, kind in enumerate(("stop", "prompt", "stop")):
                st = self.wh.load(sf)
                st.pop("quiet_until", None)   # only the report's own back-off is under test
                self.wh.save(sf, st)
                self.wh.run("codex", kind, {"session_id": "s-1"}, 1010 + n)
            self.assertEqual(calls.count("session"), 1)
            st = self.wh.load(sf)
            st.pop("quiet_until", None)
            self.wh.save(sf, st)
            self.wh.run("codex", "prompt", {"session_id": "s-1"}, 1000 + self.wh.BACKOFF + 1)   # a minute on: one more try
            self.assertEqual(calls.count("session"), 2)

    def test_a_garbled_rollout_costs_the_details_and_never_the_wake_check(self):
        for lines in (["[1,2]"], ["null"], ['"text"', "7"], ['{"type":"session_meta","payload":[1]}', "[]", "null", '{"type":"turn_con'],
                      ['{"type":"session_meta","payload":{"cli_version":"0.1.0"}}', '[1]\n{"type":"turn_context","x":', '["turn_context"]',
                       'null "turn_context"', '{"type":"turn_context","payload":"x"}'], ["\x00\x01 not json"]):
            f = self.rollout(*lines)
            got = self.wh.codex_details(self.SID)
            self.assertIsInstance(got, dict, lines)
            self.assertLessEqual(set(got), {"agent_version", "model", "effort", "mode"})
            d = self.wh.details("codex", self.SID)
            self.assertEqual(d["via"], "hook")
            f.unlink()
        self.rollout("[1]")
        self.seed(self.SID)
        calls, patch = self.calls_with_hub_down()
        with patch:
            self.wh.run("codex", "prompt", {"session_id": self.SID}, 1000)
        self.assertIn("signal", calls)   # the wake check ran
        # Even a reader that raises outright costs only the details: the bare label comes back, and a stop still
        # runs the wake check and saves the state.
        raises = unittest.mock.patch.object(self.wh, "codex_details", side_effect=AttributeError("list"))
        with raises:
            self.assertEqual(self.wh.details("codex", self.SID), {"via": "hook"})
        sf = self.wh._state_file("codex", self.SID)
        self.wh.save(sf, {"id": "k7q2", "name": "alpha"})
        calls, patch = self.calls_with_hub_down()
        with patch, raises:
            self.wh.run("codex", "stop", {"session_id": self.SID}, 1000)
        self.assertIn("signal", calls)
        self.assertTrue(sf.exists())   # and the state was saved

    def test_only_a_uuid_session_id_inside_the_sessions_folder_names_a_rollout(self):
        f = self.rollout('{"type":"session_meta","payload":{"cli_version":"0.1.0"}}')
        self.assertEqual(self.wh._rollout(self.SID), f)
        self.assertEqual(self.wh.codex_details(self.SID), {"agent_version": "0.1.0"})
        for bad in ("*", "01a229b2", self.SID[:-1], self.SID + "0", "..", self.SID.replace("-", "?"), "s-1"):
            self.assertIsNone(self.wh._rollout(bad), bad)
        loose = self.rollout("{}", sid="abcd1234")   # a file for an id that is not a UUID is not read
        self.assertIsNone(self.wh._rollout("abcd1234"))
        loose.unlink()
        f.unlink()
        outside = self.tmp / "elsewhere.jsonl"
        outside.write_text('{"type":"session_meta","payload":{"cli_version":"6.6.6"}}\n')
        link = f.parent / f.name
        link.symlink_to(outside)
        self.assertIsNone(self.wh._rollout(self.SID))
        self.assertEqual(self.wh.codex_details(self.SID), {})


if __name__ == "__main__":
    unittest.main()
