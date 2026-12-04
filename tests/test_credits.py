"""tools/credits.py: counts the attribution trailers per model and per agent (agents without
their version), and draws them as an SVG with every trailer value escaped."""
import importlib.util
import shutil
import subprocess
import tempfile
import unittest
import xml.dom.minidom
from pathlib import Path

spec = importlib.util.spec_from_file_location("credits", Path(__file__).resolve().parents[1] / "tools" / "credits.py")
credits = importlib.util.module_from_spec(spec)
spec.loader.exec_module(credits)


@unittest.skipUnless(shutil.which("git"), "needs git")
class CreditsTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.org")
        self.git("config", "user.name", "t")
        credits.ROOT = self.dir

    def git(self, *a):
        subprocess.run(["git", "-C", str(self.dir), *a], check=True, capture_output=True)

    def commit(self, msg):
        self.git("commit", "-q", "--allow-empty", "-m", msg)

    def test_counts_models_planners_and_agents(self):
        self.commit("by hand")
        self.commit("one\n\nModel: Claude Sonnet 5.5 (claude-sonnet-5-5)\nAgent: Claude Code 2.1.332\n"
                    "Planned-by: Claude Fable 5.2 (claude-fable-5-2)")
        self.commit("two\n\nModel: Claude Sonnet 5.5 (claude-sonnet-5-5)\nModel: Claude Opus 5.5 (claude-opus-5-5)\n"
                    "Agent: Claude Code 2.1.400")
        self.commit("three\n\nModel: GPT-5.5 (gpt-5.5)\nAgent: Codex 0.169.0")
        d = credits.data()
        self.assertEqual([(m["name"], m["wrote"], m["planned"]) for m in d["models"]],
                         [("Claude Sonnet 5.5", 2, 0), ("Claude Fable 5.2", 0, 1),
                          ("Claude Opus 5.5", 1, 0), ("GPT-5.5", 1, 0)])
        # Two Claude Code versions are one agent.
        self.assertEqual([(a["name"], a["commits"]) for a in d["agents"]], [("Claude Code", 2), ("Codex", 1)])
        self.assertEqual((d["commits"], d["tracked"]), (4, 3))

    def test_the_svg_escapes_whatever_a_trailer_says(self):
        self.commit('x\n\nModel: <script>alert(1)</script> & "q" (id)\nAgent: Evil <a href="x">1.0')
        out = credits.svg(credits.data())
        xml.dom.minidom.parseString(out)  # well-formed
        self.assertNotIn("<script", out)
        self.assertNotIn("<a ", out)
        self.assertIn("&lt;script&gt;", out)

    def test_each_theme_has_its_own_colours(self):
        self.commit("x\n\nModel: Claude Opus 5.5 (claude-opus-5-5)\nAgent: Claude Code 2.1.332")
        light, dark = credits.svg(credits.data()), credits.svg(credits.data(), "dark")
        self.assertIn(credits.THEMES["light"]["fg"], light)
        self.assertIn(credits.THEMES["dark"]["fg"], dark)
        # No media query: inside an <img> it would follow the OS, not GitHub's theme.
        self.assertNotIn("prefers-color-scheme", light + dark)
        # Each paints its own background under the text, so the light one is still readable on a dark page
        # (GitHub set to dark, the operating system to light: <picture> picks by the system).
        for out, theme in ((light, "light"), (dark, "dark")):
            bg = out.index(f'fill="{credits.THEMES[theme]["bg"]}"')
            self.assertLess(bg, out.index("<text"), theme)

    def test_a_long_name_is_cut(self):
        self.commit("x\n\nModel: " + "M" * 300 + "\nAgent: Claude Code 2.1.332")
        name = credits.data()["models"][0]["name"]
        self.assertEqual(len(name), credits.NAME_MAX)
        self.assertTrue(name.endswith("…"))


if __name__ == "__main__":
    unittest.main()
