#!/usr/bin/env python3
"""Counts the Model:, Planned-by: and Agent: trailers in the commit history (AGENTS.md,
"Attribution") and writes them into README.md between the credits markers.

    python3 tools/credits.py            # print the section
    python3 tools/credits.py --write    # update README.md
    python3 tools/credits.py --check    # exit 1 if README.md is out of date

Agents are counted by name, without their version, so a Claude Code update doesn't split one
row into many. Models keep their version: Opus 5.5 and Opus 5.6 are different models.
"""
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
START, END = "<!-- credits:start -->", "<!-- credits:end -->"
SEP = "\x1e"
# "Claude Opus 5.5 (claude-opus-5-5)" -> "Claude Opus 5.5"; the id is for machines, not readers.
ID = re.compile(r"\s*\([^)]*\)\s*$")
# "Claude Code 2.1.332" -> "Claude Code": drop a trailing version number.
VERSION = re.compile(r"\s+v?\d+(?:\.\d+)*(?:[-+][\w.]+)?\s*$")


def commits(rev="HEAD"):
    fmt = "%(trailers:key=Model,valueonly,separator=%x1f)%x1d%(trailers:key=Planned-by,valueonly,separator=%x1f)" \
          "%x1d%(trailers:key=Agent,valueonly,separator=%x1f)" + SEP
    out = subprocess.run(["git", "-C", str(ROOT), "log", "--no-merges", f"--format={fmt}", rev],
                         capture_output=True, text=True, check=True).stdout
    # Each record ends with SEP, so the split leaves one empty piece after the last commit.
    for rec in out.split(SEP)[:-1]:
        rec = rec.strip("\n")
        parts = (rec.split("\x1d") + ["", "", ""])[:3]
        yield [[v.strip() for v in p.split("\x1f") if v.strip()] for p in parts]


def tally(rev="HEAD"):
    wrote, planned, agents = Counter(), Counter(), Counter()
    total = tracked = 0
    for models, planners, agent in commits(rev):
        total += 1
        if models or planners or agent:
            tracked += 1
        for m in set(ID.sub("", m) for m in models):
            wrote[m] += 1
        for m in set(ID.sub("", m) for m in planners):
            planned[m] += 1
        for a in set(VERSION.sub("", a) for a in agent):
            agents[a] += 1
    return wrote, planned, agents, total, tracked


def section(rev="HEAD"):
    wrote, planned, agents, total, tracked = tally(rev)
    models = sorted(set(wrote) | set(planned), key=lambda m: (-(wrote[m] + planned[m]), m))
    lines = [START, "", "Counted from the `Model:`, `Planned-by:` and `Agent:` lines in each commit "
             "(see [AGENTS.md](AGENTS.md#attribution-who-built-what)); `python3 tools/credits.py --write` "
             "updates it.", ""]
    if models:
        lines += ["| Model | Wrote | Planned |", "|---|--:|--:|"]
        lines += [f"| {m} | {wrote[m] or ''} | {planned[m] or ''} |" for m in models]
        lines.append("")
    if agents:
        lines += ["| Agent | Commits |", "|---|--:|"]
        lines += [f"| {a} | {n} |" for a, n in sorted(agents.items(), key=lambda x: (-x[1], x[0]))]
        lines.append("")
    lines += [f"{tracked} of {total} commits say who built them. The rest were made before "
              "these lines existed, or by hand.", "", END]
    return "\n".join(lines)


def updated(text, sec):
    if START in text and END in text:
        head, rest = text.split(START, 1)
        return head + sec + rest.split(END, 1)[1]
    return text.rstrip("\n") + "\n\n## Built with\n\n" + sec + "\n"


def main(argv):
    sec = section()
    if "--write" in argv or "--check" in argv:
        old = README.read_text()
        new = updated(old, sec)
        if "--check" in argv:
            if new != old:
                print("README.md's credits are out of date: run python3 tools/credits.py --write")
                return 1
            return 0
        README.write_text(new)
        return 0
    print(sec)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
