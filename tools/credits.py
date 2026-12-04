#!/usr/bin/env python3
"""Counts the Model:, Planned-by: and Agent: trailers in the commit history (AGENTS.md,
"Attribution") and draws them as the "Built with" table the README shows.

    python3 tools/credits.py                          # print the counts
    python3 tools/credits.py --svg out/credits.svg    # the table as an image (light theme)
    python3 tools/credits.py --svg-dark out/credits-dark.svg  # the same for a dark page
    python3 tools/credits.py --json out/credits.json  # the same counts as data

CI (.github/workflows/credits.yml) runs it on every push to main and publishes both files on
the `credits` branch, so the README's table is always current without a commit to main.

Agents are counted by name, without their version, so a Claude Code update doesn't split one
row into many. Models keep their version: Opus 5.5 and Opus 5.6 are different models.
"""
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parents[1]
SEP = "\x1e"
# "Claude Opus 5.5 (claude-opus-5-5)" -> "Claude Opus 5.5"; the id is for machines, not readers.
ID = re.compile(r"\s*\([^)]*\)\s*$")
# "Claude Code 2.1.332" -> "Claude Code": drop a trailing version number.
VERSION = re.compile(r"\s+v?\d+(?:\.\d+)*(?:[-+][\w.]+)?\s*$")
# Trailers are free text from whoever wrote the commit: keep a row's name short.
NAME_MAX = 40


def commits(rev="HEAD"):
    fmt = "%(trailers:key=Model,valueonly,separator=%x1f)%x1d%(trailers:key=Planned-by,valueonly,separator=%x1f)" \
          "%x1d%(trailers:key=Agent,valueonly,separator=%x1f)" + SEP
    out = subprocess.run(["git", "-C", str(ROOT), "log", "--no-merges", f"--format={fmt}", rev],
                         capture_output=True, text=True, check=True).stdout
    # Each record ends with SEP, so the split leaves one empty piece after the last commit.
    for rec in out.split(SEP)[:-1]:
        rec = rec.strip("\n")
        parts = (rec.split("\x1d") + ["", "", ""])[:3]
        yield [[v.strip()[:200] for v in p.split("\x1f") if v.strip()] for p in parts]


def _name(s, pattern):
    s = pattern.sub("", s).strip()
    return s if len(s) <= NAME_MAX else s[:NAME_MAX - 1] + "…"


def tally(rev="HEAD"):
    wrote, planned, agents = Counter(), Counter(), Counter()
    total = tracked = 0
    for models, planners, agent in commits(rev):
        total += 1
        if models or planners or agent:
            tracked += 1
        for m in {_name(m, ID) for m in models}:
            wrote[m] += 1
        for m in {_name(m, ID) for m in planners}:
            planned[m] += 1
        for a in {_name(a, VERSION) for a in agent}:
            agents[a] += 1
    return wrote, planned, agents, total, tracked


def data(rev="HEAD"):
    wrote, planned, agents, total, tracked = tally(rev)
    models = sorted(set(wrote) | set(planned), key=lambda m: (-(wrote[m] + planned[m]), m))
    return {
        "models": [{"name": m, "wrote": wrote[m], "planned": planned[m]} for m in models],
        "agents": [{"name": a, "commits": n} for a, n in sorted(agents.items(), key=lambda x: (-x[1], x[0]))],
        "commits": total,
        "tracked": tracked,
    }


def text(d):
    lines = [f"{m['name']}: wrote {m['wrote']}, planned {m['planned']}" for m in d["models"]]
    lines += [f"{a['name']}: {a['commits']} commits" for a in d["agents"]]
    lines.append(f"{d['tracked']} of {d['commits']} commits say who built them.")
    return "\n".join(lines)


THEMES = {
    # GitHub's own colours. An image can't see GitHub's theme (prefers-color-scheme inside the SVG follows
    # the operating system), so the README picks one of two images with <picture>; but <picture> follows the
    # operating system too, so with GitHub set to dark and the Mac to light the light image lands on a dark
    # page. Each image therefore paints its own background ("bg"): either one is readable on any page.
    "light": {"fg": "#1f2328", "mute": "#59636e", "rule": "#d1d9e0", "bg": "#ffffff"},
    "dark": {"fg": "#f0f6fc", "mute": "#9198a1", "rule": "#3d444d", "bg": "#0d1117"},
}


def svg(d, theme="light"):
    """The table as an SVG in one theme's colours. Everything from a trailer is escaped: the
    image is plain text and shapes, with no script or link."""
    w, row, pad = 520, 26, 16
    c1, c2, c3 = pad, 380, 500  # name, then right-aligned numbers
    out, y = [], pad + 14

    def line(cells, cls=""):
        nonlocal y
        name, a, b = cells
        out.append(f'<text x="{c1}" y="{y}" class="{cls}">{escape(name)}</text>')
        if a != "":
            out.append(f'<text x="{c2}" y="{y}" class="n {cls}">{escape(str(a))}</text>')
        if b != "":
            out.append(f'<text x="{c3}" y="{y}" class="n {cls}">{escape(str(b))}</text>')
        y += row

    def rule():
        nonlocal y
        out.append(f'<line x1="{pad}" x2="{w - pad}" y1="{y - row + 8}" y2="{y - row + 8}"/>')

    if d["models"]:
        line(("Model", "Wrote", "Planned"), "h")
        rule()
        for m in d["models"]:
            line((m["name"], m["wrote"] or "", m["planned"] or ""))
        y += 8
    if d["agents"]:
        line(("Agent", "", "Commits"), "h")
        rule()
        for a in d["agents"]:
            line((a["name"], "", a["commits"]))
        y += 8
    line((f"{d['tracked']} of {d['commits']} commits say who built them.", "", ""), "f")
    h = y - row + pad
    c = THEMES[theme]
    style = (f"text{{font:14px -apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;fill:{c['fg']}}}"
             f".n{{text-anchor:end;font-variant-numeric:tabular-nums}}.h{{font-weight:600}}.f{{fill:{c['mute']};font-size:12px}}"
             f"line{{stroke:{c['rule']}}}")
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
            f'role="img" aria-label="Models and agents that built Hiroba"><style>{style}</style>'
            f'<rect x="0.5" y="0.5" width="{w - 1}" height="{h - 1}" rx="6" fill="{c["bg"]}" stroke="{c["rule"]}"/>'
            + "".join(out) + "</svg>\n")


def main(argv):
    d = data()
    wrote = False
    for flag, render in (("--svg", svg), ("--svg-dark", lambda x: svg(x, "dark")),
                         ("--json", lambda x: json.dumps(x, indent=1) + "\n")):
        if flag in argv:
            i = argv.index(flag)
            if i + 1 >= len(argv):
                print(f"{flag} needs a file path", file=sys.stderr)
                return 2
            p = Path(argv[i + 1])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(render(d))
            wrote = True
    if not wrote:
        print(text(d))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
