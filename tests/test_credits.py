"""tools/credits.py: counts the attribution trailers per model and per agent, agents without
their version, and replaces only what sits between the README's credits markers."""
import importlib.util
import shutil
import subprocess
import tempfile
import unittest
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
        wrote, planned, agents, total, tracked = credits.tally()
        self.assertEqual(dict(wrote), {"Claude Sonnet 5.5": 2, "Claude Opus 5.5": 1, "GPT-5.5": 1})
        self.assertEqual(dict(planned), {"Claude Fable 5.2": 1})
        # Two Claude Code versions are one agent.
        self.assertEqual(dict(agents), {"Claude Code": 2, "Codex": 1})
        self.assertEqual((total, tracked), (4, 3))

    def test_only_the_marked_section_is_replaced(self):
        self.commit("one\n\nModel: Claude Opus 5.5 (claude-opus-5-5)\nAgent: Claude Code 2.1.332")
        text = f"# Title\n\nintro\n\n{credits.START}\nold\n{credits.END}\n\n## License\n"
        new = credits.updated(text, credits.section())
        self.assertTrue(new.startswith("# Title\n\nintro\n\n"))
        self.assertTrue(new.endswith("\n\n## License\n"))
        self.assertNotIn("old", new)
        self.assertIn("| Claude Opus 5.5 | 1 |  |", new)
        self.assertIn("1 of 1 commits", new)


if __name__ == "__main__":
    unittest.main()
