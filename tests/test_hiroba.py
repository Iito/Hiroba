import hashlib
import importlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "plugins" / "hiroba" / "skills" / "hiroba" / "server"

DRAFT = """Destination: #team (C1) https://example.slack.com/archives/C1/p1 and https://github.com/o/r/pull/42

## Draft (markdown)

@Ana the fix is in, see https://github.com/o/r/pull/42

## Slack (mrkdwn)

```
<@U9> the fix is in, see <https://github.com/o/r/pull/42|#42>
```
"""

CARD = """Destination: https://github.com/o/r/pull/7

**Go = do the options you pick.**

## Decision

Options:
- **(a) Fix it.** Small change.
- **(b) Close it.** Drop the PR.

**Recommendation: (a).** Cheaper.
"""

MULTI = """Destination: https://github.com/o/r/pull/8

## Decision

**1. Which fix.**

- **(a) Patch.** Small.
- **(b) Rewrite.** Big.

**Recommendation: (b), changed from (a).** It lasts.

**2. Extras (choose any).**

- **(a) Docs.** Write them.
- **(b) Tests.** Add them.
- **(c) Alert.** Page on it.

**Recommendation: (a) and (b).** Cheap.
"""


class HirobaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "slack").mkdir()
        (self.tmp / "decisions").mkdir()
        (self.tmp / ".review").mkdir()
        (self.tmp / "slack" / "[reply] fix.md").write_text(DRAFT)
        (self.tmp / "decisions" / "[decision] pr 7.md").write_text(CARD)
        (self.tmp / "decisions" / "[decision] pr 8.md").write_text(MULTI)
        env = {"HIROBA_ROOT": str(self.tmp), "HIROBA_CONFIG": str(self.tmp / "none.json"),
               "HIROBA_ALLOWED_IPS": "10.0.0.5"}
        self._old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        sys.path.insert(0, str(SERVER))
        import serve
        self.s = importlib.reload(serve)
        self.s._own = (1e18, {"127.0.0.1", "::1"})  # skip ifconfig; this machine = loopback

    def tearDown(self):
        sys.path.remove(str(SERVER))
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def call(self, method, path, body=None, ip="127.0.0.1"):
        s = self.s

        class H(s.Handler):
            def __init__(h):
                raw = json.dumps(body).encode() if body is not None else b""
                h.path, h.client_address, h.wfile = path, (ip, 1), io.BytesIO()
                h.rfile, h.headers = io.BytesIO(raw), {"Content-Length": str(len(raw))}
                h.request_version, h.requestline, h.command, h.close_connection = "HTTP/1.1", method, method, True
                h.mac = ""

            def log_message(h, *a):
                pass

        s.mac_of = lambda _ip: ""
        h = H()
        (h.do_POST if method == "POST" else h.do_GET)()
        out = h.wfile.getvalue()
        return int(out.split(b" ", 2)[1]), out.decode(errors="replace")

    def api(self, path):
        return json.loads(self.call("GET", path)[1].split("\r\n\r\n", 1)[1])

    def sha(self, rel):
        return hashlib.sha256((self.tmp / rel).read_bytes()).hexdigest()

    def log(self):
        return [json.loads(l) for l in (self.tmp / ".review" / "decisions.jsonl").read_text().splitlines()]

    def test_access_defaults_to_this_machine_plus_config(self):
        self.assertEqual(self.call("GET", "/")[0], 200)
        self.assertEqual(self.call("GET", "/", ip="10.0.0.5")[0], 200)
        self.assertEqual(self.call("GET", "/", ip="10.0.0.6")[0], 403)

    def test_dotfiles_and_traversal_are_refused(self):
        self.assertEqual(self.call("GET", "/.review/decisions.jsonl")[0], 404)
        self.assertEqual(self.call("POST", "/api/save", {"path": "../x.md", "sha": "", "content": ""})[0], 404)

    def test_accept_records_exact_sha_and_stale_is_refused(self):
        rel = "slack/[reply] fix.md"
        self.assertEqual(self.call("POST", "/api/decision", {"path": rel, "action": "accepted", "sha": "x"})[0], 409)
        self.assertEqual(self.call("POST", "/api/decision", {"path": rel, "action": "accepted", "sha": self.sha(rel)})[0], 200)
        self.assertEqual(self.log()[-1]["sha"], self.sha(rel))
        self.assertIn("status accepted", self.call("GET", "/" + urllib.parse.quote(rel))[1])

    def test_structured_edit_keeps_header_and_fence(self):
        rel = "slack/[reply] fix.md"
        body = {"path": rel, "sha": self.sha(rel), "draft": "@Ana done", "platform": "<@U9> done"}
        self.assertEqual(self.call("POST", "/api/save", body)[0], 200)
        text = (self.tmp / rel).read_text()
        self.assertTrue(text.startswith("Destination:"))
        self.assertIn("```\n<@U9> done\n```", text)
        self.assertIn("status pending", self.call("GET", "/" + urllib.parse.quote(rel))[1])

    def test_unchanged_rebuild_is_identical(self):
        info = self.s.parse(DRAFT)
        self.assertEqual(self.s.rebuild(DRAFT, info["draft"], info["platform"]), DRAFT)

    def test_decision_card_options_and_recommendation(self):
        d = self.s.parse_decision(CARD)
        self.assertEqual([o[0] for o in d["options"]], ["a", "b"])
        self.assertEqual(d["recommended"], ["a"])
        page = self.call("GET", "/" + urllib.parse.quote("decisions/[decision] pr 7.md"))[1]
        self.assertIn("id='decide'", page)
        self.assertIn("id='dnote'", page)

    def test_choose_with_conditions(self):
        rel = "decisions/[decision] pr 7.md"
        body = {"path": rel, "action": "chose", "note": "a | after 18:00", "sha": self.sha(rel)}
        self.assertEqual(self.call("POST", "/api/decision", body)[0], 200)
        self.assertEqual(self.log()[-1]["note"], "a | after 18:00")
        self.assertIn("status decided", self.call("GET", "/" + urllib.parse.quote(rel))[1])

    def test_markdown_goes_to_the_browser_escaped(self):
        page = self.call("GET", "/" + urllib.parse.quote("decisions/[decision] pr 7.md"))[1]
        self.assertIn("<pre class='md-src'>Destination:", page)
        self.assertIn("**Go = do the options you pick.**", page)
        self.assertIn("<script src='/_static/marked.min.js'>", page)
        (self.tmp / "slack" / "x.md").write_text("<script>alert(1)</script>")
        self.assertNotIn("<script>alert", self.call("GET", "/slack/x.md")[1])

    def test_bundled_marked_is_served_to_allowed_devices_only(self):
        code, body = self.call("GET", "/_static/marked.min.js")
        self.assertEqual(code, 200)
        self.assertIn("marked v15.0.12", body)
        self.assertEqual(self.call("GET", "/_static/marked.min.js", ip="10.0.0.6")[0], 403)

    def test_links_show_pr_number_only(self):
        self.assertEqual(self.s.short_url("https://github.com/o/r/pull/42"), "#42")
        self.assertIn(">#42<", self.s.dest_html("see https://github.com/o/r/pull/42"))
        self.assertNotIn("github.com", self.s.dest_html("see https://github.com/o/r/pull/42", links=False))

    def test_markdown_links_open_in_a_new_tab(self):
        self.assertIn("a.target='_blank';a.rel='noopener'", self.s.JS)
        self.assertIn("target='_blank'", self.s.dest_html("see https://github.com/o/r/pull/42"))

    def test_wait_returns_clicks_past_the_cursor_and_skips_edits(self):
        rel = "slack/[reply] fix.md"
        self.s.record(rel, "edited", "", (self.tmp / rel).read_bytes())
        self.assertEqual(self.api("/api/wait?who=t&after=0&timeout=0"), {"lines": 1, "clicks": []})
        self.call("POST", "/api/decision", {"path": rel, "action": "accepted", "sha": self.sha(rel)})
        d = self.api("/api/wait?who=t&after=1&timeout=0")
        self.assertEqual(d["lines"], 2)
        self.assertEqual([json.loads(c)["action"] for c in d["clicks"]], ["accepted"])
        self.assertEqual(self.call("GET", "/api/wait?after=x")[0], 400)

    def test_wait_wakes_on_a_click(self):
        got = {}
        t = threading.Thread(target=lambda: got.update(self.s.wait_clicks("t", 0, 30)))
        start = time.time()
        t.start()
        time.sleep(0.2)
        self.assertTrue(self.s.listening("t"))
        rel = "slack/[reply] fix.md"
        self.s.record(rel, "rejected", "no", (self.tmp / rel).read_bytes())
        t.join(5)
        self.assertLess(time.time() - start, 5)
        self.assertEqual(len(got["clicks"]), 1)

    def test_banner_shows_while_nobody_listens(self):
        self.assertIn("id='deaf'", self.call("GET", "/slack")[1])
        self.assertEqual(self.api("/api/listening"), {})
        self.s.LISTENERS["agent"] = {"active": 1, "ts": 0}
        self.assertNotIn("id='deaf'", self.call("GET", "/slack")[1])
        self.assertEqual(self.api("/api/listening"), {"agent": True})

    def test_multi_question_card_keeps_answers_per_question(self):
        d = self.s.parse_decision(MULTI)
        self.assertTrue(d["multi"])
        self.assertEqual([g["title"] for g in d["groups"]], ["Which fix", "Extras (choose any)"])
        self.assertEqual([o[0] for o in d["options"]], ["1a", "1b", "2a", "2b", "2c"])
        self.assertEqual(d["recommended"], ["1b", "2a", "2b"])
        self.assertEqual(self.s.fmt_choice(d["recommended"], True), "1:b 2:a+b")
        self.assertEqual(self.s.fmt_choice(["10a", "2c", "2a"], True), "2:a+c 10:a")
        self.assertEqual(self.s.fmt_choice(["c", "a"], False), "a+c")
        page = self.call("GET", "/" + urllib.parse.quote("decisions/[decision] pr 8.md"))[1]
        self.assertIn("Answer each question, then Go.", page)
        self.assertIn("data-multi='1'", page)
        self.assertIn("data-qs='[&quot;1&quot;, &quot;2&quot;]'", page)
        self.assertIn("1:b 2:a+b", page)

    def test_choose_any_makes_options_combinable(self):
        d = self.s.parse_decision(MULTI)
        self.assertEqual([g["combinable"] for g in d["groups"]], [False, True])
        page = self.call("GET", "/" + urllib.parse.quote("decisions/[decision] pr 8.md"))[1]
        self.assertIn("data-l='2a' data-q='2' data-combine='1'", page)
        self.assertIn("data-l='1a' data-q='1' data-combine='0'", page)
        self.assertFalse(self.s.parse_decision(CARD)["groups"][0]["combinable"])
        self.assertIn("Pick one, then Go.", self.call("GET", "/" + urllib.parse.quote("decisions/[decision] pr 7.md"))[1])
        any_card = CARD.replace("Options:", "Options (choose any):")
        self.assertTrue(self.s.parse_decision(any_card)["groups"][0]["combinable"])

    def test_versions_keep_each_distinct_text_and_show_the_diff(self):
        rel = "slack/[reply] fix.md"
        url = "/" + urllib.parse.quote(rel)
        self.call("GET", url)
        self.call("GET", url)  # same text: no new version
        self.assertEqual(len(self.s.versions(rel)), 1)
        self.assertNotIn("id='changes'", self.call("GET", url)[1])
        (self.tmp / rel).write_text(DRAFT.replace("the fix is in", "the fix is out"))
        page = self.call("GET", url)[1]
        vers = self.s.versions(rel)
        self.assertEqual(len(vers), 2)
        self.assertEqual(self.s.version_text(vers[0]["sha"]), DRAFT)
        self.assertIn("What changed (v1 → v2)", page)
        self.assertIn("<div class='del'>-@Ana the fix is in", page)
        self.assertIn("<div class='add'>+@Ana the fix is out", page)
        self.assertIn("History · v2 of 2", page)

    def test_revised_after_a_click_diffs_against_the_version_clicked(self):
        rel = "slack/[reply] fix.md"
        self.call("POST", "/api/decision", {"path": rel, "action": "rejected", "note": "too short", "sha": self.sha(rel)})
        (self.tmp / rel).write_text(DRAFT.replace("see", "details in"))
        page = self.call("GET", "/" + urllib.parse.quote(rel))[1]
        self.assertIn("Revised after your Reject (\u201ctoo short\u201d)", page)
        self.assertIn("<a href='#changes'>see what changed</a>", page)
        self.assertIn("you: <b>rejected</b> on v1", page)

    def test_asked_wakes_the_agent_and_leaves_the_status(self):
        rel = "decisions/[decision] pr 7.md"
        body = {"path": rel, "action": "asked", "note": "About a: does it need a migration?", "sha": self.sha(rel)}
        self.assertEqual(self.call("POST", "/api/decision", body)[0], 200)
        self.assertEqual(self.log()[-1]["action"], "asked")
        self.assertEqual(json.loads(self.api("/api/wait?after=0&timeout=0")["clicks"][0])["note"], body["note"])
        page = self.call("GET", "/" + urllib.parse.quote(rel))[1]
        self.assertIn("status pending", page)
        self.assertIn("decide('asked')", page)
        self.assertIn("decide('asked')", self.call("GET", "/" + urllib.parse.quote("slack/[reply] fix.md"))[1])

    def test_reopened_puts_a_set_aside_card_back_to_pending(self):
        rel = "decisions/[decision] pr 7.md"
        url = "/" + urllib.parse.quote(rel)
        self.call("POST", "/api/decision", {"path": rel, "action": "dismissed", "note": "next week", "sha": self.sha(rel)})
        page = self.call("GET", url)[1]
        self.assertIn("status dismissed", page)
        self.assertIn("Set aside (Not now): next week", page)
        self.assertIn("onclick='reopen()'", page)
        self.assertEqual(self.call("POST", "/api/decision", {"path": rel, "action": "reopened", "sha": self.sha(rel)})[0], 200)
        self.assertNotIn(rel, json.loads((self.tmp / ".review" / "state.json").read_text()))
        self.assertIn("status pending", self.call("GET", url)[1])
        self.assertEqual([json.loads(c)["action"] for c in self.api("/api/wait?after=0&timeout=0")["clicks"]], ["dismissed", "reopened"])

    def test_today_lists_pending_cards_with_inline_actions(self):
        page = self.call("GET", "/")[1]
        self.assertIn("<title>Today (3)</title>", page)
        self.assertLess(page.index("Decisions (2)"), page.index("Messages to send (1)"))
        self.assertIn("data-path='decisions/[decision] pr 8.md'", page)
        self.assertIn("data-multi='1' data-qs='[&quot;1&quot;, &quot;2&quot;]' data-rec='1:b 2:a+b'", page)
        self.assertIn("★ Recommended (1:b 2:a+b)", page)
        self.assertIn("data-act='accepted'", page)
        self.assertIn("&lt;@U9&gt; the fix is in", page)  # the platform text, escaped
        self.assertIn("<div id='lane' class='lane'>", page)
        self.assertIn("<div id='rail' class='lane'>", page)
        self.assertEqual(self.call("GET", "/today")[1], page)
        self.assertIn("<h1>Inbox</h1>", self.call("GET", "/?show=pending")[1])

    def test_today_drops_handled_cards_and_marks_picked_up_clicks(self):
        rel = "slack/[reply] fix.md"
        self.call("POST", "/api/decision", {"path": rel, "action": "accepted", "sha": self.sha(rel)})
        page = self.call("GET", "/")[1]
        self.assertNotIn("Messages to send", page)
        self.assertIn("<span class='q'>…</span>", page)
        (self.tmp / ".review" / ".watch_cursor").write_text("1\n")
        self.assertIn("<span class='ok'>✓</span>", self.call("GET", "/")[1])
        for f in list((self.tmp / "decisions").iterdir()):
            f.unlink()
        self.assertIn("Nothing needs you.", self.call("GET", "/")[1])

    def test_today_refresh_keeps_the_reader_in_place(self):
        js = self.s.T_JS
        self.assertIn("document.hidden||Date.now()-lastTouch<4000", js)
        self.assertIn("n.innerHTML!==o.innerHTML", js)
        self.assertIn("scrollBy(0,a.getBoundingClientRect().top-anchor.top)", js)
        self.assertIn("focus({preventScroll:true})", js)
        self.assertIn("},15000);", js)


if __name__ == "__main__":
    unittest.main()
