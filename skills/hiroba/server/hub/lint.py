"""Lint a card when it is posted: plain sentences about what the hub will do with a card as written, and how to write
it so it does what the author meant. Warnings only: nothing is refused and nothing is changed. The rules read the
parser's own patterns and prod-go functions (hub.drafts), so a rule and the parser can't drift apart.
Layer: config -> store -> drafts -> settings -> lint."""
from __future__ import annotations

import bisect
import re

from hub.config import SYSTEM_FOLDERS
from hub.drafts import COMBINE, OPTION, PLATFORM_TITLE, QUESTION, RECO, SECTION, confirm_text, fence_spans, mask_code, moves_main, \
    norm_eol, parse, parse_decision, prod_go, publish_lines, resolved_line
from hub.settings import platform_table

MAX_WARNINGS = 10

# A bullet that is meant as an option: "- **(a)", "* **A)", "1. **(a)".
_LOOKS_LIKE_OPTION = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\*\*\(?[A-Za-z]\)")
# "**Recommendation:", "**Recommended (b)": the word followed by a colon or an option letter; "the **recommended** setting" isn't.
_BOLD_RECO = re.compile(r"\*\*\s*Recommend(?:ation|ed)\b(?=\s*(?:[:\uff1a]|\**\s*[-\u2013\u2014]?\s*\(?[A-Za-z]\)))", re.I)
# A question heading in a form QUESTION may not read: "### Question 1:", "**Q1.**", "**1) Title**", "### 1) Title".
_QUESTION_LIKE = re.compile(r"^\s*(?:#{2,4}\s*|\*\*\s*)(?:(?:Question|Q)\s*)?\d+\s*[.:)]", re.I)
_BOLD_DEST = re.compile(r"^\s*\*\*\s*Destination\s*:?\s*\*\*", re.I | re.M)


def _line_no(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _mask_parens(text: str) -> str:
    """`text` with each "(...)" on one line turned into spaces, in one pass (a run of "(" with no ")" costs no more)."""
    out, open_at = list(text), -1
    for i, c in enumerate(text):
        if c == "(" and open_at < 0:
            open_at = i
        elif c == "\n":
            open_at = -1
        elif c == ")" and open_at >= 0:
            out[open_at:i + 1] = " " * (i + 1 - open_at)
            open_at = -1
    return "".join(out)


def _starts_sentence(before: str) -> bool:
    """True when the words that follow `before` open a line or a sentence ("Choose any that apply:")."""
    before = before.rstrip(" \t>*-")
    return not before or before[-1] in ".!?:\n"


def _go_line_warning(name: str, text: str, masked: str) -> list:
    """Rule 7, kept apart so it follows the click path's reader: a [go] card (prod_go is true for it whatever its text)
    whose confirm step has nothing to name but the title: confirm_text with no title to fall back on is empty, that is,
    no go line, no Publish step and no line that made it a prod go. One reading of the card, cached by the click path."""
    if not prod_go(f"decisions/{name}.md", "") or confirm_text(text, ""):
        return []
    if re.search(r"\bgo line\b", masked, re.I):
        return ["A line mentions the go line but the hub cannot read it, so the confirm step names only the card's title: "
                "write `Go line: <the exact change>` with at least 6 characters after the colon."]
    return ["This card needs a second click to go but has no `Go line: <the exact change>` line, so the confirm step names "
            "only the card's title: add one line with the exact command or change."]


def _publish_warning(publish: list) -> list:
    """Rule 10: an explicit Publish, Push or Merge step that takes Confirm prod go only because its branch is a plain
    word the hub cannot tell from main. Asked as the click path asks it: moves_main on the value and on the label with
    the value, every step publishing, a Push or Merge label's steps with no non-publishing exemption; and it still
    counts with `strict` off only if it names main or a tag, which is not this case."""
    for label, v in publish:
        short = bool(re.match(r"(?i)(?:push|merge)\b", label)) or not label or label.startswith("(")
        if not v or not short or re.search(r"\b(?:main|master)\b", label, re.I):
            continue  # nothing to read, a long label (prose that uses the word), or a label that names main
        texts = [v] + ([f"{label} {v}"] if label else [])
        nonpub = not re.match(r"(?i)(?:push|merge)\b", label)
        if any(moves_main(t, publish=True, nonpub=nonpub) for t in texts) \
                and not any(moves_main(t, publish=True, strict=False, nonpub=nonpub) for t in texts):
            return [f"The publish step \"{v[:40]}\" names no branch the hub can tell from main, so Go takes a second click: "
                    "write the branch in backticks or with a / - _ (fix/x), unless main is meant."]
    return []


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

        # 2. A bold Recommendation that preselects nothing (only on a card that has options to preselect).
        if has_options:
            unread = [i + 1 for i, l in enumerate(lines) if _BOLD_RECO.search(l) and not RECO.search(l)]
            no_letter = [g for g in dec["groups"] if g["rec_text"] and not g["recommended"]]
            if unread or no_letter:
                where = f"Line {unread[0]}" if unread else "A recommendation"
                out.append(f"{where} names no option letter the hub can read, so nothing is preselected: write "
                           "`**Recommendation: (a).**` with the letter of an option.")

        # 3. Several letters recommended on a pick-one question.
        for g in dec["groups"]:
            if len(g["recommended"]) > 1 and not g["combinable"]:
                letters = ", ".join(f"({l})" for l in g["recommended"])
                fix = "put (choose any) inside the bold question title" if dec["multi"] else "write (choose any) before the options"
                out.append(f"The recommendation names {letters} on a pick-one question, so the hub preselects them all: "
                           f"name one letter, or {fix}.")
                break

        # 4. Question headings the parser does not read, at least two that each open their own options.
        cands, opens = [], []
        for l in lines:
            if _QUESTION_LIKE.match(l) and not OPTION.match(l):
                cands.append(l)
                opens.append(False)
            elif cands and OPTION.match(l):
                opens[-1] = True
        if sum(opens) > 1 and not any(QUESTION.match(l) for l in cands):
            out.append(f"Headings like \"{cands[0].strip()[:40]}\" are not read as questions, so the questions merge into one: "
                       "write `**1. Title.**` or `### 1. Title`.")

        # 5. Combine words that make the options combinable by accident, or that the hub does not read.
        if not dec["multi"] and dec["groups"] and dec["groups"][0]["combinable"]:
            first = OPTION.search(masked)
            scope = _mask_parens(masked[: first.start()] if first else masked)
            hit = next((m for m in COMBINE.finditer(scope) if not _starts_sentence(scope[max(0, m.start() - 80):m.start()])), None)
            if hit:
                out.append(f"The words \"{hit.group(1)}\" inside a sentence before the options make them combinable, so the "
                           "reviewer can pick several: reword them, or write (choose any) if that is meant.")
        if dec["multi"]:
            for l in lines:
                q = QUESTION.match(l)
                if q and not OPTION.match(l):
                    tail = COMBINE.search(l[q.end(2):])
                    if tail:
                        out.append(f"The words \"{tail.group(1)}\" after a question's bold title are not read, so its options stay "
                                   "pick-one: put (choose any) inside the bold title.")
                        break

    # 6. A card that will show as already resolved, with no buttons.
    r = resolved_line(text)
    if r and tag != "done" and (has_options or tag in ("go", "decision")):
        out.append(f"A line in the lead starts with \"{r.group(0)[:20]}\", so the hub lists this card as already resolved with no "
                   "buttons: if the card is still open, start that line with another word.")

    # 7. A card that needs Go, then Confirm prod go, with nothing for the confirm step to name.
    if tag != "done":
        out += _go_line_warning(name, text, masked)
        # 10. A publish step that fails closed only because its branch is a plain word.
        if tag != "go":
            out += _publish_warning(publish_lines(text))
    return out


def _platform_words(platform: str) -> set:
    """Lower-case first words that name a platform section's heading: every folder's key and label."""
    words = {platform.lower(), "slack", "github", "email", "markdown", "text", "whatsapp", "linear", "jira", "teams"}
    for k, v in platform_table().items():
        words.add(k.lower())
        words.add(str(v["label"]).split(" ")[0].lower())
    return words


def _message_warnings(platform: str, text: str) -> list:
    out = []
    text = norm_eol(text)
    info = parse(text)
    heads = list(SECTION.finditer(text))
    # 8. A "## " heading inside the draft ends it there: parse() reads the first section after the Draft heading as
    # the text to send, whatever its title, and a fence does not hide a heading from it.
    inside = {}
    draft = next((i for i, m in enumerate(heads) if m.group(1).strip().lower().startswith("draft")), None)
    if draft is not None:
        words = _platform_words(platform)
        rest = heads[draft + 1:]
        end = next((i for i, m in enumerate(rest) if PLATFORM_TITLE.match(m.group(1).strip())
                    or re.split(r"[\s(]", m.group(1).strip().lower(), maxsplit=1)[0] in words), max(len(rest) - 1, 0))
        inside = {m.start(): m for m in rest[:end]}
    starts = [a for a, _, _ in fence_spans(text)]
    ends = [b for _, b, _ in fence_spans(text)]
    for m in heads:  # fence spans are in order: one bisect each
        i = bisect.bisect_right(starts, m.start()) - 1
        if i >= 0 and m.start() < ends[i]:
            inside[m.start()] = m
    if inside:
        m = inside[min(inside)]
        out.append(f"The line \"## {m.group(1).strip()[:40]}\" (line {_line_no(text, m.start())}) ends the draft there, so the text "
                   "under it is read as what to send: use ### or lower headings inside a message.")
    # 9. The Destination line: a header with a link or a label shows as the destination too.
    if not (info["dest_line"] or info["dest_label"] or info["dest_url"]):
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
        out = _message_warnings(platform, text)
    return [w[:199] for w in out[:MAX_WARNINGS]]
