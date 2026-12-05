"""Lint a card when it is posted: plain sentences about what the hub will do with a card as written, and how to write
it so it does what the author meant. Warnings only: nothing is refused and nothing is changed. The rules read the
parser's own patterns (hub.drafts, hub.pages.today), so a rule and the parser can't drift apart.
Layer: config -> store -> drafts -> pages -> lint."""
from __future__ import annotations

import re

from hub.config import SYSTEM_FOLDERS
from hub.drafts import COMBINE, OPTION, PLATFORM_TITLE, QUESTION, RECO, SECTION, fence_spans, mask_code, norm_eol, parse, \
    parse_decision, resolved_line
from hub.pages.today import GO_LINE

MAX_WARNINGS = 10

# A bullet that is meant as an option: "- **(a)", "* **A)", "1. **(a)".
_LOOKS_LIKE_OPTION = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\*\*\(?[A-Za-z]\)")
_BOLD_RECO = re.compile(r"\*\*\s*Recommend(?:ation|ed)\b", re.I)
# A question heading in a form QUESTION may not read: "### Question 1:", "**Q1.**", "**1) Title**", "### 1) Title".
_QUESTION_LIKE = re.compile(r"^\s*(?:#{2,4}\s*|\*\*\s*)(?:(?:Question|Q)\s*)?\d+\s*[.:)]", re.I)
_BOLD_DEST = re.compile(r"^\s*\*\*\s*Destination\s*:?\s*\*\*", re.I | re.M)
_PARENS = re.compile(r"\([^)]*\)")


def _line_no(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _decision_warnings(name: str, text: str) -> list:
    out = []
    tag = re.match(r"\[(go|decision|done)\]", name, re.I)
    tag = tag.group(1).lower() if tag else ""
    masked = mask_code(text)
    lines = masked.split("\n")
    dec = parse_decision(text)
    has_options = bool(dec["options"])

    if tag != "done":
        # 1. A bullet that looks like an option but gets no button.
        bad = [i + 1 for i, l in enumerate(lines) if _LOOKS_LIKE_OPTION.match(l) and not OPTION.match(l)]
        if bad:
            out.append(f"Line {bad[0]} looks like an option but gets no button: the hub reads only `- **(a) Title.**` "
                       "(a dash, a lower-case letter, no `*` inside the title); write it that way.")

        # 2. A bold Recommendation that preselects nothing.
        unread = [i + 1 for i, l in enumerate(lines) if _BOLD_RECO.search(l) and not RECO.search(l)]
        no_letter = [g for g in dec["groups"] if g["rec_text"] and not g["recommended"]]
        if unread or no_letter:
            n = unread[0] if unread else 0
            where = f"Line {n}" if n else "A recommendation"
            out.append(f"{where} names no option letter the hub can read, so nothing is preselected: write "
                       "`**Recommendation: (a).**` with the letter of an option.")

        # 3. Several letters recommended on a pick-one question.
        for g in dec["groups"]:
            if len(g["recommended"]) > 1 and not g["combinable"]:
                letters = ", ".join(f"({l})" for l in g["recommended"])
                out.append(f"The recommendation names {letters} on a pick-one question, so the hub preselects them all: "
                           "name one letter, or write (choose any) before the options.")
                break

        # 4. Question headings the parser does not read.
        cands = [l for l in lines if _QUESTION_LIKE.match(l) and not OPTION.match(l)]
        if len(cands) > 1 and not any(QUESTION.match(l) for l in cands):
            out.append(f"Headings like \"{cands[0].strip()[:40]}\" are not read as questions, so the questions merge into one: "
                       "write `**1. Title.**` or `### 1. Title`.")

        # 5. COMBINE matched in running text: the options become combinable.
        for g in dec["groups"]:
            if g["combinable"]:
                first = OPTION.search(masked)
                scope = g["title"] if dec["multi"] else (masked[: first.start()] if first else masked)
                m = COMBINE.search(_PARENS.sub(lambda p: " " * len(p.group(0)), scope or ""))
                if m:
                    out.append(f"The words \"{m.group(1)}\" before the options make them combinable, so the reviewer can pick "
                               "several: reword them, or put (choose any) in parentheses if that is meant.")
                    break

    # 6. A card that will show as already resolved, with no buttons.
    r = resolved_line(text)
    if r and tag != "done" and (has_options or tag in ("go", "decision")):
        out.append(f"A line in the lead starts with \"{r.group(0)[:20]}\", so the hub lists this card as already resolved "
                   "with no buttons: start that line another way (the first word of a plain sentence, not Outcome or Decision).")

    # 7. A go card with no go line.
    if tag == "go" and not GO_LINE.search(masked):
        out.append("This [go] card has no `Go line: \"<the exact change>\"` line, so the confirm step names only the card's "
                   "title: add one line with the exact command or change.")
    return out


def _message_warnings(text: str) -> list:
    out = []
    text = norm_eol(text)
    info = parse(text)
    # 8. A "## " heading inside the draft splits it there; fenced or not, parse() cuts at it.
    heads = list(SECTION.finditer(text))
    inside = []
    draft = next((i for i, m in enumerate(heads) if m.group(1).strip().lower().startswith("draft")), None)
    if draft is not None:
        for m in heads[draft + 1:]:
            if PLATFORM_TITLE.match(m.group(1).strip()):
                break
            inside.append(m)
    spans = fence_spans(text)
    inside += [m for m in heads if m not in inside and any(a <= m.start() < b for a, b, _ in spans)]
    if inside:
        m = min(inside, key=lambda x: x.start())
        out.append(f"The line \"## {m.group(1).strip()[:40]}\" (line {_line_no(text, m.start())}) splits the draft there, so the "
                   "text after it is not sent: use ### or lower headings inside a draft.")
    # 9. The Destination line.
    if not info["dest_line"]:
        if _BOLD_DEST.search(info["header"]):
            out.append("The destination is in bold (\"**Destination:**\"), so the hub shows no destination: write "
                       "`Destination: <where>` with no asterisks.")
        else:
            out.append("The draft has no `Destination: <where>` line at the top, so the hub shows no destination: add one.")
    return out


def lint_card(platform: str, name: str, text: str) -> list:
    """Warnings (at most 10, each one sentence) about a card as written, [] when it reads as intended. `platform` is the
    folder, `name` the file's title without ".md"."""
    text = norm_eol(text)
    if platform == "decisions":
        out = _decision_warnings(name, text)
    elif platform in SYSTEM_FOLDERS:
        out = []
    else:
        out = _message_warnings(text)
    return [w[:199] for w in out[:MAX_WARNINGS]]
