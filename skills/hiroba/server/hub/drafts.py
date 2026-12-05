"""Reading a draft and a decision card: parse, rebuild, options, the drafts listing, resolved_line.
Layer: config -> store -> drafts."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import bisect
import hashlib
import re
import threading
import unicodedata
from collections import OrderedDict

from hub.config import LATE_FOLDERS, ROOT
from hub.store import load_state, sha, snapshot, status_of, visible

# The statuses a card can show, in the order the status tabs list them. "tracking" and "closed" belong to
# findings cards (derived, see card_status); "read" to a report marked read.
STATUS_ORDER = ("pending", "waiting", "updating", "tracking", "decided", "read", "accepted", "dismissed", "rejected", "closed")

# ---------- draft parsing ----------

SECTION = re.compile(r"^## (.+)$", re.M)
# "Slack (mrkdwn)", "GitHub (GFM)", "WhatsApp (text)": a section holding the exact text to send.
PLATFORM_TITLE = re.compile(r"^[\w .-]+\s+\([\w .-]+\)$")


def parse(text: str) -> dict:
    """Split a draft into header, the markdown draft and the platform-format copy.

    Layout written by the agent: header lines (Destination: ...), "## Draft (markdown)",
    then "## Slack (mrkdwn)" / "## GitHub (GFM)" / ... whose body may be one ``` fence.
    """
    heads = list(SECTION.finditer(text))
    header = text[: heads[0].start()] if heads else text
    sections = []
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        sections.append({"title": m.group(1).strip(), "start": m.start(), "body_start": m.end(), "end": end})
    draft = next((s for s in sections if s["title"].lower().startswith("draft")), None)
    plat = next((s for s in sections if draft and s["start"] > draft["start"]), None)
    # No Draft section: the first "## <Platform> (<format>)" section is still the text that gets sent.
    if not draft:
        plat = next((s for s in sections if PLATFORM_TITLE.match(s["title"])), None)
    where = _skip_records(header)  # a record block an agent put on top of a closed card is not where it goes
    urls = re.findall(r"https?://[^\s)>\]]+", where)
    dest_line = next((l for l in header.splitlines() if l.lower().startswith("destination:")), "")
    info = {
        "header": header.strip(),
        "dest_url": urls[0] if urls else "",
        "dest_line": dest_line.split(":", 1)[1].strip() if dest_line else (where.strip().splitlines()[0] if where.strip() and urls and where.strip().splitlines()[0].startswith("http") else ""),
        "dest_label": re.sub(r"https?://\S+", "", dest_line.split(":", 1)[1]).strip(" ,") if dest_line else "",
        "structured": bool(draft and plat),
        "platform_only": bool(plat and not draft),
        "draft": "",
        "platform_title": "",
        "platform": "",
        "fenced": False,
        "mirror": False,
    }
    if draft:
        dbody = text[draft["body_start"] : draft["end"]].strip("\n")
        dfence = FENCE.fullmatch(dbody.strip())
        info["draft_fenced"] = dfence.group(1) if dfence else ""
        info["draft"] = dfence.group(2) if dfence else dbody
    if plat:
        body = text[plat["body_start"] : plat["end"]].strip("\n")
        fence = FENCE.fullmatch(body.strip())
        info["platform_title"] = plat["title"]
        info["fenced"] = fence.group(1) if fence else ""
        info["platform"] = fence.group(2) if fence else body.strip()
        info["mirror"] = info["platform"].strip().lower().startswith("same text as above")
    return info


# A fenced section body: ``` or ~~~ (optionally with a language), closed by the same marker.
FENCE = re.compile(r"(```|~~~)[a-z]*\n(.*?)\n\1", re.S)


def rebuild(text: str, draft: str, platform: str) -> str:
    """Write edited draft/platform bodies back into the file, keeping everything else."""
    heads = list(SECTION.finditer(text))
    info = parse(text)
    if not info["structured"]:
        raise ValueError("not a structured draft")
    out, last = [], 0
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        title = m.group(1).strip()
        out.append(text[last : m.end()])
        if title.lower().startswith("draft"):
            body = draft.strip("\n")
            f = FENCE.fullmatch(body)
            body = f.group(2) if f else body
            if info.get("draft_fenced"):
                body = info["draft_fenced"] + "\n" + body + "\n" + info["draft_fenced"]
            out.append("\n\n" + body + "\n\n")
        elif title == info["platform_title"]:
            body = platform.strip("\n")
            if info["mirror"]:
                body = text[m.end() : end].strip("\n")
            elif info["fenced"]:
                body = info["fenced"] + "\n" + body + "\n" + info["fenced"]
            out.append("\n\n" + body + "\n" + ("\n" if i + 1 < len(heads) else ""))
        else:
            out.append(text[m.end() : end])
        last = end
    return "".join(out)


def mention_map(draft: str, platform: str) -> dict:
    # Pair "@Name" in the markdown draft with "<@U...>" in the Slack copy, in order of appearance.
    names = re.findall(r"(?<![\w<])@([A-Za-z][\w.-]*)", draft)
    ids = re.findall(r"<@(U[A-Z0-9]+)(?:\|[^>]*)?>", platform)
    return {n: i for n, i in zip(names, ids)}


OPTION = re.compile(r"^\s*[-*] \*\*\(([a-z])\)\s*([^*]+?)\.?\*\*", re.M)
RECO = re.compile(r"\*\*Recommendation:\s*([^*]+)\*\*")
QUESTION = re.compile(r"^\s*(?:#{2,4}\s*|\*\*)(\d+)\.\s*([^*\n]+?)\.?(?:\*\*.*)?$")
COMBINE = re.compile(r"\b(choose any|pick any|select any|any that apply|combinable)\b", re.I)


_LIST_ITEM = re.compile(r"^ {0,3}(?:[-*+]|\d+[.)])[ \t]")


def mask_code(text: str) -> str:
    """`text` with fenced code and indented code blocks turned into spaces (newlines and offsets kept), so a card
    that quotes an example card doesn't grow that card's options. An indented block is 4+ spaces or a tab after a
    blank line, outside a list (an option's own continuation lines are indented too and stay). A CRLF or a lone CR
    ends a line as LF does (CRLF becomes " \n", so offsets stay): a fence closed on a CRLF line closes."""
    if "\r" in text:
        text = text.replace("\r\n", " \n").replace("\r", "\n")
    lines, out, prev_blank, in_list, in_code = mask_fences(text).split("\n"), [], True, False, False
    for line in lines:
        indented = line.startswith("\t") or line.startswith("    ")
        if not line.strip():
            out.append(line)
            prev_blank = True
            continue
        if in_code and indented:
            out.append(re.sub(r"[^\n]", " ", line))
            continue
        in_code = False
        if indented and prev_blank and not in_list:
            in_code = True
            out.append(re.sub(r"[^\n]", " ", line))
            prev_blank = False
            continue
        if not indented:
            in_list = bool(_LIST_ITEM.match(line))
        out.append(line)
        prev_blank = False
    return "\n".join(out)


_TICKS = re.compile(r"`+")


def code_spans(line: str) -> list:
    """The inline `code spans` of a one-line `line`, as sorted (start, end) offsets, the backticks included. A run
    of backticks opens a span closed by the next run of the same length; one with no such run is plain text. A
    backtick after an odd number of backslashes is a literal one and opens nothing (the run's other backticks
    still can), as marked renders it; inside a span a backslash escapes nothing, so any run of the length closes.
    Runs are paired once each, so a line of a thousand backticks costs little more than its length."""
    runs, closers = [], {}
    for m in _TICKS.finditer(line):
        a, b = m.start(), m.end()
        k = a
        while k > 0 and line[k - 1] == "\\":
            k -= 1
        runs.append((a + (a - k) % 2, b))  # an escaped first backtick is text: the opener starts after it
        closers.setdefault(b - a, []).append(len(runs) - 1)
    spans, i = [], 0
    while i < len(runs):
        a, b = runs[i]
        same = closers.get(b - a, []) if b > a else []
        k = bisect.bisect_right(same, i)
        if k == len(same):
            i += 1
            continue
        j = same[k]
        spans.append((a, runs[j][1]))
        i = j + 1
    return spans


def in_spans(spans: list, pos: int) -> bool:
    """True when offset `pos` falls inside one of `spans` (code_spans), after its opening backtick."""
    k = bisect.bisect_left(spans, (pos,)) - 1
    return k >= 0 and spans[k][0] < pos < spans[k][1] - 1


def _in_code_span(line: str, pos: int) -> bool:
    """True when offset `pos` of a one-line `line` is inside an inline `code span`."""
    return "`" in line and in_spans(code_spans(line), pos)


# A card's go line: "Go line: <the change>", or with a short label before the colon ("Go line to type in my tab:
# `...`"). The colon is required, so prose such as 'the go line below is "x"' is not one; and only the words
# "go line" count: a bare "type" also matched kubectl's --type and picked up command fragments.
GO_LINE = re.compile(r"""\bgo line\b[^:\n"“”`]{0,40}+:""", re.I | re.A)  # {0,40}+: a label without its colon fails once
_CLOSERS = {'"': '"”', "“": '”"', "`": "`"}
LINE_MAX = 300  # a longer go line is cut, with an ellipsis


def line_value(rest: str) -> str:
    """What follows a "Go line:" (or "Publish:") label, as the confirm step shows it: the rest of the line without
    the Markdown bold marks and the full stop around it, and without one outer pair of quotes or backticks when the
    closer ends the value, so the quotes inside stay ("git commit -m "x" && git push") and nothing after a closer
    is dropped. For display only: the prod go check reads the raw text."""
    v = re.sub(r"^\*\*", "", rest.strip()).strip()  # "**Go line:** x"
    for end in ("**", ".", "**"):  # 'x".**', '"x"**.', "x**"
        if v.endswith(end):
            v = v[: -len(end)].rstrip()
    if len(v) > 1 and v[0] in _CLOSERS and v[-1] in _CLOSERS[v[0]] and not (v[0] == "`" and "`" in v[1:-1]):
        v = v[1:-1]  # a backtick pair only when it is one code span
    return v.strip()


def _first_label(line: str, label: re.Pattern):
    """The first match of `label` (a pattern for the label alone) on `line` outside an inline code span, or None.
    The line's code spans are found once, whatever the number of matches."""
    spans = None
    for m in label.finditer(line):
        if spans is None:
            spans = code_spans(line) if "`" in line else []
        if not in_spans(spans, m.start()):
            return m
    return None


def cut_line(v: str) -> str:
    return v if len(v) <= LINE_MAX else v[:LINE_MAX].rstrip() + "…"


# ---------- prod go: the cards that need Go, then Confirm prod go ----------

# A decision card's "Publish: push <sha> to fix/x": what the agent publishes on Go, read anywhere outside code. The
# label is any word starting with "publish" ("Publishing:", "Published:"), anywhere on a line, or "Push:" or
# "Merge:" at the start of one; it may carry bold marks and up to 40 characters before its colon ("**Publish**:",
# "Publish (prod):"). A line that starts with such a word but has no such colon is a publish step too, and a
# label with nothing after it takes the list right below it as its steps.
# Mid-line, a label is capitalised and short ("**Go = x.** Publish (prod): ..."), so prose ("nothing published: ...",
# "publish the bundle: ...") is not one; a line's own label may be any case and longer ("Publish to main: ...").
PUBLISH = re.compile(r"\bP(?:ublish|UBLISH)\w*+(\s*+(?:\([^)\n]{0,30}+\)|`[^`\n]{0,20}+`)?\s*+\**+)\s*+:", re.A)
PUBLISH_AT_START = re.compile(r"^[\s>*_+-]*+(?:\d+[.)]\s*+)?[*_]*+publish\w*+([^:\n]{0,40}+):", re.I | re.A)  # a line's own label
_AT_START = r"^[\s>*_+-]*+(?:\d+[.)]\s*+)?[*_]*+"  # possessive: a long run of * or _ costs its length
# "Push:", "**Merge (prod):**", "Push to main:": the word, then a space and up to 40 characters, before the colon
# (not "push.json]:"). The label's words are read with the value ("Push to fix/x: abc1234").
_STEP_LABEL = re.compile(_AT_START + r"""(?:push|merge)(\s*+(?:\([^)\n]{0,30}+\))?\s*+\**+|\s[^:\n"“”`]{0,40}+)\s*+:""", re.I | re.A)
# Any Publish word and a colon, mid-line and in any case: not a label by itself ("nothing published: ..."), but one
# whose text names main fails closed ("... and then publish: push abc to main").
_PUBLISH_ANY = re.compile(r"\bpublish\w*+[^:\n`]{0,40}+:", re.I | re.A)  # a colon in code ("`Publish: x`") is the code's
_PUBLISH_START = re.compile(_AT_START + r"publish\w*", re.I | re.A)
_LIST_STEP = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
# The template's "**Go = what happens on Go**" line, or a "Go: ..." line: a go line too, when it names a verb.
_GO_SAYS = re.compile(r"\bgo\s*[=:]", re.I | re.A)
# A step that moves a branch, and the branch main or master.
_WRITES = re.compile(r"\b(?:push(?:es|ed|ing)?|(?:auto-?)?merg(?:e|es|ed|ing)|fast[- ]?forward(?:s|ed|ing)?|ff)\b", re.I | re.A)
_MAIN = re.compile(r"(?<![\w.-])(?:main|master)(?![\w-])", re.I | re.A)
_STEPS = re.compile(r"[,;]|&&|\b(?:and|then)\b", re.I | re.A)
# Opening a pull request (into main or anywhere) moves no branch.
_PR_OPEN = re.compile(r"\b(?:open|create|raise|file)(?:s|ed|ing)?\b(?:\s+(?:an|a|the|draft|new)\b)*+\s+(?:PRs?|pull\s+requests?|MRs?)\b", re.I | re.A)
# Where a step goes, as a name to check with _branch: "to fix/x", "into `next`", "push origin fix/x", "HEAD:fix/x".
_NAME = r"""([`'"“]?)([^\s`'"”]+)[`'"”]?"""
_TARGETS = (re.compile(r"\b(?:to|into|onto)\s+(?:the\s+)?(?:branch\s+)?" + _NAME, re.I | re.A),
            re.compile(r"\bpush(?:\s+--?[\w-]+)*+\s+[\w.][\w.-]*\s+" + _NAME, re.I | re.A),  # *+: no backtracking into the flags
            re.compile(r"(?<!\S)[\w./^~@-]+:" + _NAME, re.A))
_SHA_WORD = re.compile(r"[0-9a-f]{7,40}", re.I | re.A)
# The tag rule, kept apart so it can be dropped on its own: a line that tags anything needs the second click.
_TAGS = re.compile(r"\btag(?:s|ged|ging)?\b", re.I | re.A)


def _branch(quote: str, name: str) -> bool:
    """Whether a step's target is positively a branch: in quotes or backticks, or with a "/", "-" or "_" in it
    ("fix/x", "release-2"). A plain word ("to land the fix"), a URL, a host path, a PR, a commit sha is not."""
    name = name.rstrip(").,;:!?*") if not quote else name
    if not quote and not re.search(r"[/_-]", name):  # the common case, a plain word, decided first
        return False
    if (not re.fullmatch(r"[A-Za-z0-9][\w./-]*", name) or _SHA_WORD.fullmatch(name) or "." in name.split("/")[0] and "/" in name
            or name.lower() in ("origin", "upstream", "remote", "head")  # a remote or a commit, quoted or not
            or re.search(r"(?:^|/)pulls?/\d", name, re.I) or re.fullmatch(r"PRs?", name, re.I)):
        return False
    return bool(quote) or bool(re.search(r"[/_-]", name))


def _named(step: str, bare: bool) -> bool:
    """Whether a step names its branch positively. `bare`: a step that borrowed its verb ("push to fix/x, fix/y")
    may be the name alone."""
    for pat in _TARGETS:
        for k, m in enumerate(pat.finditer(step)):
            if k == 200:  # a step that names this many candidates names none positively: fail closed
                return False
            if _branch(m.group(1), m.group(2)):
                return True
    m = re.fullmatch(r"\s*" + _NAME + r"\s*", step) if bare else None
    return bool(m and _branch(m.group(1), m.group(2)))


def _label_at_start(line: str, pat: re.Pattern):
    m = pat.match(line)
    return m if m is not None and not _in_code_span(line, m.end() - 1) else None


def moves_main(line: str, publish: bool = False, strict: bool = True, any_main: bool = False, nonpub: bool = True) -> bool:
    """Whether a Publish or go line might push, merge, fast-forward or tag on main or master. The line is split
    into steps (at commas, "and", "then", "&&"); a step without a verb of its own takes the one before it ("push to
    fix/x, main"), and in a Publish line every step publishes. A publishing step counts unless it positively names
    a branch that isn't main or master (fail closed: "merge PR #145", "push to origin"); with `strict` off only one
    that names main or master counts; with `any_main` (a go line) any step that names main or master counts, whatever
    its verb ("land fix/x on main", "reset main"). Opening a pull request, into main or not, moves nothing, nor
    does a step whose only verbs publish nothing (delete a branch, post a comment, close or retarget a PR) unless
    it names main; an opened PR only when it names main in no other way than as the PR's base. With `nonpub` off
    (a Push or Merge label's steps) neither is skipped."""
    if _TAGS.search(line):  # the tag rule
        return True
    writes = publish
    for step in _STEPS.split(line):
        if not step.strip():
            continue
        own = bool(_WRITES.search(step))
        if nonpub and not own and _NONPUB_STEP.match(step) and _PR_OPEN.search(step) and not _MAIN.search(_PR_TO_MAIN.sub(" ", step)):
            writes = publish
            continue
        if nonpub and not own and _NONPUB_STEP.match(step) and not _MAIN.search(step):  # "delete branch x", "post the comment"
            writes = publish
            continue
        if any_main and _MAIN.search(step):
            return True
        writes = writes or own
        if not writes or _TAGS.search(step):
            continue
        if _MAIN.search(step) or (strict and not _named(step, bare=not own)):
            return True
    return False


# A step that is, from its first word, an action that publishes nothing: delete a branch, post a comment, close,
# open, retarget or edit a PR, ask for or give a review. "PR #12 after review" is not one (it only mentions one).
_NONPUB_STEP = re.compile(
    r"^[\s\W\d]*+(?:(?:I|we|then|also|and|first|next)\s+)*"
    r"(?:(?:delete|remove)[sd]?\s+(?:the\s+)?(?:(?:remote|local|merged)\s+)?branch(?:es)?\b"
    r"|(?:post|leave|add)(?:s|ed)?\s+(?:the\s+|a\s+)?comment|comments?\s+on\b|repl(?:y|ies)\s+to\b"
    r"|close[sd]?\s+(?:the\s+)?(?:PR|pull\s+request|issue|#\d)"
    r"|(?:open|create|raise|file)(?:s|ed|ing)?\s+(?:(?:a|an|the|its|draft|new)\s+)*(?:PRs?|pull\s+requests?|MRs?)\b"
    r"|(?:retarget|edit|rename)(?:s|ed|ing)?\s+(?:the\s+)?(?:PR|pull\s+request|#\d)"
    r"|request(?:s|ed)?\s+(?:a\s+)?review|approve[sd]?\s+(?:the\s+)?(?:PR|#\d))", re.I | re.A)
# The prose tier ("**Go = ...**" lines, option bullets): only a positive statement that a step pushes, merges,
# fast-forwards, tags, commits or lands on main counts. Sentences and clauses are read apart; a negated one, main
# as a base ("off main", "from main", "based on main") and a PR into main without a merge say nothing about main.
_PROSE_STEPS = re.compile(r"[,;]|&&|\b(?:and|then|but|once|after|when|since)\b|[.!?]\**\s+", re.I | re.A)
# Present-tense actions only: "#131 merged into main" or "the tag is pushed" tells what happened, not what Go does.
_PROSE_WRITES = re.compile(r"\b(?:push(?:es|ing)?|(?:auto-?)?merg(?:e|es|ing)|fast[- ]?forward(?:s|ing)?|ff|"
                           r"tag(?:s|ging)?|(?:(?<=\bI )|(?<=\bwe ))commit)\b", re.I | re.A)  # "the commit" is a noun: "I commit" is the verb
_NEGATED = re.compile(r"\b(?:no|nothing|never|not|none|without|neither|nor|nobody)\b|n't\b", re.I | re.A)
_MAIN_AS_BASE = re.compile(r"\b(?:off|from|based\s+on|on\s+top\s+of|against|behind|ahead\s+of|than|rebased?\s+on(?:to)?|"
                           r"\d+\s+(?:\w+\s+){0,2}?commits?\s+on(?:\s+top\s+of)?)"
                           r"\s+(?:the\s+)?[`'\"]?(?:origin/)?(?:main|master)\b[`'\"]?"
                           r"|\b(?:main|master)['’]s\b"  # "main's commits"
                           r"|\b(?:main|master)[`'\"]?\s+into\s+[`'\"]?(?!main\b|master\b)[\w./-]+", re.I | re.A)  # "merging main into next"
_PR_TO_MAIN = re.compile(r"\b(?:PRs?|pull\s+requests?|MRs?)\b(?:[^,;.]|\.(?=\S)){0,60}?\b(?:into|to|against|on)\s+[`'\"]?(?:origin/)?(?:main|master)\b",
                         re.I | re.A)


def says_main(text: str) -> bool:
    """Whether prose positively says a step moves main: a push, merge, fast-forward, tag, commit or landing whose
    target or object is main or master ("merge PR #145 (next into main)", "fast-forward main", "push tag v1 on
    main"). Unknown targets, negations ("nothing merges", "no push to main"), main as a base ("branch fix/x off
    main") and "open its PR into main" say nothing."""
    for step in _PROSE_STEPS.split(text):
        if not step or _NEGATED.search(step) or not (verb := _PROSE_WRITES.search(step)):
            continue
        rest = _MAIN_AS_BASE.sub(" ", step)
        if not re.search(r"merg", verb.group(), re.I):
            rest = _PR_TO_MAIN.sub(" ", rest)
        if _MAIN.search(rest):
            return True
    return False


# How much of a card the prod go check keeps: steps read from one label's list (one more past it counts as a step
# that names no branch), lines kept as reasons, and the length of what the confirm step shows.
STEP_CAP = 50
REASONS_CAP = 50
CONFIRM_MAX = 2000


def _line_labels(line: str) -> list:
    """The labels on one masked line, as (kind, label, what follows it): "publish" (a Publish, Push or Merge label,
    or a line that starts with a Publish word), "go" (a go line), "says" (a "Go = ..." or "Go: ..." line) and
    "option" (an option bullet, whose text is the whole line)."""
    out, low = [], line.lower()  # the substring checks skip the patterns on the many lines that can't match
    m = (_label_at_start(line, PUBLISH_AT_START) or _first_label(line, PUBLISH)) if "publish" in low else None
    if m is None and ("push" in low or "merge" in low) and (m := _label_at_start(line, _STEP_LABEL)) is not None:
        # a Push or Merge label keeps its word ("Push to fix/x"): its steps push or merge, whatever else they say
        word = re.search(r"(?i)push|merge", m.group()).group()
        out.append(("publish", (word + m.group(1)).strip(" *_"), line[m.end():]))
    elif m is not None:
        out.append(("publish", m.group(1).strip(" *_"), line[m.end():]))
    elif "publish" in low and (m := _label_at_start(line, _PUBLISH_START)) is not None:
        out.append(("publish", "", line[m.end():]))
    elif "publish" in low and (m := _first_label(line, _PUBLISH_ANY)) is not None and _MAIN.search(line[m.end():]):
        out.append(("publish", "", line[m.end():]))
    if "go" in low:
        if (m := _first_label(line, GO_LINE)) is not None:
            out.append(("go", "", line[m.end():]))
        if (m := _first_label(line, _GO_SAYS)) is not None:  # its label is "=" or ":", which form it is
            out.append(("says", "=" if "=" in m.group() else ":", line[m.end():]))
    if "**(" in line and OPTION.match(line):
        out.append(("option", "", line))
    return out


_DELIMS = "`#"  # the characters that make code spans and headings in the line-by-line reading


def _plain(masked: str) -> str:
    """A masked text in its NFKC form for matching, lines kept: a long s reads as s, fullwidth letters as ASCII.
    Code is masked before this, on the raw text, as the page renders it; and a character whose NFKC form would be
    a backtick or a "#" (a fullwidth one, say) becomes "'" instead, so it can't make a code span or a heading that
    the page doesn't show."""
    if masked.isascii():
        return masked
    odd = {c: "'" for c in set(masked) if ord(c) > 127 and any(d in unicodedata.normalize("NFKC", c) for d in _DELIMS)}
    return unicodedata.normalize("NFKC", masked.translate(str.maketrans(odd)) if odd else masked)


def _list_below(lines: list, i: int, seen: dict) -> tuple:
    """The list items from line `i` on, each with its continuation lines (indented, or lazy: right below it, not
    a list item or a heading), the index of the first line after them, and the items and continuation lines that
    are labelled lines themselves ("- Merge: PR #3 into main"), as (line, labels): such a line is part of the list
    and a label of its own too. Blank lines may sit between items; a label that is neither an item nor a
    continuation ends the list. Every line is read once, and past STEP_CAP items one more step ("") stands for the
    rest."""
    items, inner, gap = [], [], False
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            gap, i = True, i + 1
            continue
        labels = seen.pop(i) if i in seen else _line_labels(line)
        m = _LIST_STEP.match(line)
        if m is not None and len(items) < STEP_CAP:
            items.append(m.group(1))
            if labels:
                inner.append((line, labels))
        elif m is None and items and (line[:1] in " \t" or not gap) and not line.lstrip().startswith("#"):
            items[-1] += " " + line.strip()  # a continuation line, labelled or not: the list goes on after it
            if labels:
                inner.append((line, labels))  # and a label of its own
        else:
            if m is not None:  # past STEP_CAP
                items.append("")
            seen[i] = labels  # the main loop reads this line next
            break
        gap, i = False, i + 1
    return items, i, inner


_WORD = re.compile(r"[A-Za-z0-9]")  # a value with none of these names nothing: bold marks, quotes, ".", "..."


def _step(kind: str, label: str, rest: str, line: str):
    """One label's step as (kind, label, shown, raw, line), or None when the label has nothing after it."""
    shown = line.strip() if kind == "option" else line_value(rest)
    if kind == "says":
        shown = shown.split("**", 1)[0].strip()
    # Whether the label has a step is decided on the raw text, not on what line_value leaves of it, and a value with
    # no letter or digit is no step ("**Publish:**", 'Go line: ""', "Go line: ."): its steps are in the list below.
    empty = kind != "option" and not _WORD.search(rest)
    return None if empty else (kind, label, shown, line if kind == "option" else rest, line)


def _steps(masked: str) -> list:
    """Every step a card's labels name, in order, as (kind, label, shown, raw, line): `raw` is the text the prod go
    check reads, whole; `shown` the same for display (line_value); `line` the label's own line. A Publish, go or
    "Go =" label with nothing after it takes the list right below it; an empty Publish label with none is one step
    that names nothing. A labelled item of such a list is read as an item and as a label of its own (without a list
    of its own, so each line is read once)."""
    lines, out, i, seen = masked.split("\n"), [], 0, {}
    while i < len(lines):
        line = lines[i]
        labels = seen.pop(i) if i in seen else _line_labels(line)
        i += 1
        for kind, label, rest in labels:
            step = _step(kind, label, rest, line)
            if step is not None:
                out.append(step)
                continue
            items, i, inner = _list_below(lines, i, seen)
            out += [(kind, label, line_value(it), it, line) for it in items]
            if not items and kind != "says":  # prose with nothing to read says nothing
                out.append((kind, label, "", "", line))  # an empty label with nothing readable below it: fail closed
            for item_line, item_labels in inner:
                for k, lab, r in item_labels:
                    st = _step(k, lab, r, item_line)
                    if st is not None or k != "says":
                        out.append(st or (k, lab, "", "", item_line))
    return out


def _hit(kind: str, label: str, raw: str) -> bool:
    """Whether one step makes its card a prod go. Explicit declarations fail closed: a Publish step that might touch
    main or names nothing, a go line that names main or moves a branch with no other named. Prose ("Go = ..." lines,
    option bullets) counts only when it says a step moves main (says_main)."""
    if kind in ("says", "option"):
        return says_main(raw)
    if not _WORD.search(raw):  # a step that names nothing: an empty label with no list, or the one past STEP_CAP
        return True
    if kind == "publish":
        # The value on its own, the label, and the two read together: the label's words can add a reason, never
        # take one away. A Push or Merge label's steps get no non-publishing exemption.
        nonpub = not re.match(r"(?i)(?:push|merge)\b", label)
        return (bool(_MAIN.search(label) or _TAGS.search(label)) or moves_main(raw, publish=True, nonpub=nonpub)
                or bool(label) and moves_main(f"{label} {raw}", publish=True, nonpub=nonpub))
    return moves_main(raw, any_main=True)


def _reason(kind: str, label: str, shown: str, raw: str, line: str) -> str:
    """How the confirm step names a step that made its card a prod go: the step, with its label, or the label's
    own line when the step is empty, so it never shows a bare title or a label with no step."""
    if not _WORD.search(raw):
        return line.replace("**", "").strip()
    if kind != "option" and line_value(raw) != shown:  # shown left part of what triggered it out: show the raw text
        shown = raw.strip()
    return f"{label}: {shown}" if label and kind == "publish" else shown


_READ_CACHE, _READ_LOCK = OrderedDict(), threading.Lock()


def _reading(text: str) -> tuple:
    """(reasons, go line, publish lines) of a card's text, each cut for display: the lines that make it a prod go,
    its first go line of 6 characters or more, and its Publish steps. The text is masked and read once, and the
    answer kept for the last 256 texts read, so the Inbox, the card page and the server's check share one reading."""
    key = hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()
    with _READ_LOCK:
        if key in _READ_CACHE:
            _READ_CACHE.move_to_end(key)
            return _READ_CACHE[key]
    steps = _steps(_plain(mask_code(text)))
    reasons = []
    for kind, label, shown, raw, line in steps:
        if _hit(kind, label, raw):
            reasons.append(cut_line(_reason(kind, label, shown, raw, line)))
            if len(reasons) == REASONS_CAP:
                break
    go = next((cut_line(v) for kind, _, v, _, _ in steps if kind == "go" and len(v) >= 6), "")
    shown = tuple(cut_line(f"{label}: {v}" if label else v) for kind, label, v, _, _ in steps if kind == "publish" and v)[:REASONS_CAP]
    got = (tuple(reasons), go, shown)
    with _READ_LOCK:
        _READ_CACHE[key] = got
        while len(_READ_CACHE) > 256:
            _READ_CACHE.popitem(last=False)
    return got


def go_lines(text: str, least: int = 6) -> list:
    """Every go line of a card, whole, in order, outside code; a value under `least` characters is left out."""
    return [v for kind, _, v, _, _ in _steps(_plain(mask_code(text))) if kind == "go" and len(v) >= least]


def publish_lines(text: str) -> list:
    """The card's publish steps, as (label, value), from anywhere in it outside code. A label line gives its label
    and what follows the colon; a line that starts with a Publish word and has no colon gives ("", the rest of it);
    a label with nothing after it gives one step per item of the list right below it, or ("", "") when there is
    none, which counts as a step that names no branch."""
    return [(label, v) for kind, label, v, _, _ in _steps(_plain(mask_code(text))) if kind == "publish"]


def prod_go_reasons(text: str) -> list:
    """The lines of a decision card that make it a prod go (prod_go), in card order, at most REASONS_CAP: Publish
    steps that might touch main (one with no value or a label naming main or a tag included), and go lines, "Go =
    ..." lines and option bullets that do."""
    return list(_reading(text)[0])


def prod_go(rel: str, text: str) -> bool:
    """Whether a card needs Go, then Confirm prod go. `rel` is its path in the drafts folder ("decisions/x.md"),
    `text` its content. A card named "[go] ..." always does, in any folder. A card in decisions/ also does when a
    Publish step, its go line or an option might push, merge, fast-forward or tag on main (prod_go_reasons). The
    server's check, the card page and the Inbox all ask this, so they can't disagree."""
    parts = rel.split("/")
    if parts[-1].lower().startswith("[go]"):
        return True
    return len(parts) > 1 and parts[0] == "decisions" and bool(_reading(text)[0])


def confirm_text(text: str, title: str) -> str:
    """What Confirm prod go says it authorizes: the card's go line and every line that made it a prod go
    (prod_go_reasons), so the step never hides why it is asked; else its Publish lines, else its title. At most
    CONFIRM_MAX characters."""
    reasons, go, shown = _reading(text)
    parts = ([go] if go else []) + [r for r in reasons if r != go]
    out = "; ".join(parts or shown)
    if len(out) > CONFIRM_MAX:
        out = out[:CONFIRM_MAX].rstrip() + "…"
    return out or re.sub(r"^\[(go|done|decision)\]\s*", "", title, flags=re.I)


# A card's go line: "Go line: <the change>", or with a short label before the colon ("Go line to type in my tab:
# `...`"). The colon is required, so prose such as 'the go line below is "x"' is not one; and only the words
# "go line" count: a bare "type" also matched kubectl's --type and picked up command fragments.
GO_LINE = re.compile(r"""\bgo line\b[^:\n"“”`]{0,40}:(.*)""", re.I)
_CLOSERS = {'"': '"”', "“": '”"', "`": "`"}
LINE_MAX = 300  # a longer go line is cut, with an ellipsis


def line_value(rest: str) -> str:
    """What follows a "Go line:" (or "Publish:") label, as the change it names: the rest of the line without the
    Markdown bold marks and the full stop around it, and without one outer pair of quotes or backticks, cut at the
    last matching closer so the quotes and backticks inside stay ("git commit -m "x" && git push")."""
    v = re.sub(r"^\*\*", "", rest.strip()).strip()  # "**Go line:** x"
    for end in ("**", ".", "**"):  # 'x".**', '"x"**.', "x**"
        if v.endswith(end):
            v = v[: -len(end)].rstrip()
    if v[:1] in _CLOSERS:
        last = max(v.rfind(c) for c in _CLOSERS[v[0]])
        if last > 0:
            v = v[1:last]
    return v.strip()


def _labelled(masked: str, label: re.Pattern, least: int) -> list:
    """The value of every `label` line of an already masked text, in order, leaving out one in an inline code span."""
    out = []
    for line in masked.split("\n"):
        pos = 0
        while (m := label.search(line, pos)) is not None:
            if not _in_code_span(line, m.start()):
                v = line_value(m.group(1))
                if len(v) >= least:
                    out.append(v)
                break
            pos = m.start() + 1
    return out


def go_lines(text: str) -> list:
    """Every go line of a card, whole, in order. One in a code block or an inline code span is a quoted example's,
    not this card's. A value under 6 characters is not a go line."""
    return _labelled(mask_code(text), GO_LINE, 6)


def cut_line(v: str) -> str:
    return v if len(v) <= LINE_MAX else v[:LINE_MAX].rstrip() + "…"


# ---------- prod go: the cards that need Go, then Confirm prod go ----------

# A decision card's "Publish: push <sha> to fix/x": what the agent publishes on Go, read from the card's lead. The
# label may carry bold marks and up to 40 characters before its colon ("**Publish**:", "Publish (prod):"), and a
# lead line that starts with the word Publish but has no such colon is a publish step too.
PUBLISH = re.compile(r"""\bpublish\b([^:\n"“”`]{0,40}):(.*)""", re.I)
_PUBLISH_START = re.compile(r"^[\s>*_+-]*(?:\d+[.)]\s*)?[*_]*publish\b", re.I)
# A step that moves a branch, and the branch main or master.
_WRITES = re.compile(r"\b(?:push(?:es|ed|ing)?|merg(?:e|es|ed|ing)|fast[- ]?forward(?:s|ed|ing)?|ff)\b", re.I)
_MAIN = re.compile(r"(?<![\w.-])(?:main|master)(?![\w-])", re.I)
_STEPS = re.compile(r"[,;]|&&|\b(?:and|then)\b", re.I)
# Opening a pull request (into main or anywhere) moves no branch.
_PR_OPEN = re.compile(r"\b(?:open|create|raise|file)(?:s|ed|ing)?\b(?:\s+(?:a|an|the|draft|new))*\s+(?:PRs?|pull\s+requests?|MRs?)\b", re.I)
# Where a step goes, as a name to check with _branch: "to fix/x", "into `next`", "push origin fix/x", "HEAD:fix/x".
_NAME = r"""([`'"“]?)([^\s`'"”]+)[`'"”]?"""
_TARGETS = (re.compile(r"\b(?:to|into|onto)\s+(?:the\s+)?(?:branch\s+)?" + _NAME, re.I),
            re.compile(r"\bpush(?:\s+--?[\w-]+)*\s+[\w.-]+\s+" + _NAME, re.I),
            re.compile(r"(?<!\S)[\w./^~@-]+:" + _NAME))
_SHA_WORD = re.compile(r"[0-9a-f]{7,40}", re.I)
# The tag rule, kept apart so it can be dropped on its own: a line that tags anything needs the second click.
_TAGS = re.compile(r"\btag(?:s|ged|ging)?\b", re.I)


def _branch(quote: str, name: str) -> bool:
    """Whether a step's target is positively a branch: in quotes or backticks, or with a "/", "-" or "_" in it
    ("fix/x", "release-2"). A plain word ("to land the fix"), a URL, a host path, a PR, a commit sha is not."""
    name = name.rstrip(").,;:!?*") if not quote else name
    if (not re.fullmatch(r"[A-Za-z0-9][\w./-]*", name) or _SHA_WORD.fullmatch(name) or "." in name.split("/")[0] and "/" in name
            or re.search(r"(?:^|/)pulls?/\d", name, re.I) or re.fullmatch(r"PRs?", name, re.I)):
        return False
    return bool(quote) or bool(re.search(r"[/_-]", name))


def _named(step: str, bare: bool) -> bool:
    """Whether a step names its branch positively. `bare`: a step that borrowed its verb ("push to fix/x, fix/y")
    may be the name alone."""
    if any(_branch(m.group(1), m.group(2)) for pat in _TARGETS for m in pat.finditer(step)):
        return True
    m = re.fullmatch(r"\s*" + _NAME + r"\s*", step) if bare else None
    return bool(m and _branch(m.group(1), m.group(2)))


def publish_lines(text: str) -> list:
    """The card's publish steps, as (label, value), from its lead (before the first "## " heading; the whole card
    when nothing comes before one), outside code. A "Publish ...:" line gives its label and what follows the colon;
    a lead line that starts with Publish and has no colon gives ("", the rest of it)."""
    masked = mask_code(text)
    lead = re.split(r"^## ", masked, maxsplit=1, flags=re.M)[0]
    out = []
    for line in (lead if lead.strip() else masked).split("\n"):
        pos, m = 0, None
        while (m := PUBLISH.search(line, pos)) is not None and _in_code_span(line, m.start()):
            pos = m.start() + 1
        if m is not None:
            out.append((m.group(1).strip(" *_"), line_value(m.group(2))))
        elif (start := _PUBLISH_START.match(line)) and not _in_code_span(line, start.end() - 1):
            out.append(("", line_value(line[start.end():])))
    return out


def moves_main(line: str, publish: bool = False) -> bool:
    """Whether a Publish or go line might push, merge, fast-forward or tag on main or master. The line is split
    into steps (at commas, "and", "then", "&&"); a step without a verb of its own takes the one before it ("push to
    fix/x, main"), and in a Publish line every step publishes. A publishing step counts unless it positively names
    a branch that isn't main or master (fail closed: "merge PR #145", "push to origin"). Opening a pull request,
    into main or not, moves nothing."""
    if _TAGS.search(line):  # the tag rule
        return True
    writes = publish
    for step in _STEPS.split(line):
        if not step.strip():
            continue
        own = bool(_WRITES.search(step))
        if _PR_OPEN.search(step) and not own:
            writes = publish
            continue
        writes = writes or own
        if not writes or _TAGS.search(step):
            continue
        if _MAIN.search(step) or not _named(step, bare=not own):
            return True
    return False


def prod_go(rel: str, text: str) -> bool:
    """Whether a card needs Go, then Confirm prod go. `rel` is its path in the drafts folder ("decisions/x.md"),
    `text` its content. A card named "[go] ..." always does, in any folder. A card in decisions/ also does when a
    Publish line in its lead, or its go line, pushes, merges, fast-forwards or tags on main (moves_main). The
    server's check, the card page and the Inbox all ask this, so they can't disagree."""
    parts = rel.split("/")
    if parts[-1].lower().startswith("[go]"):
        return True
    if len(parts) < 2 or parts[0] != "decisions":
        return False
    return (any(_MAIN.search(label) or _TAGS.search(label) or moves_main(v, publish=True) for label, v in publish_lines(text))
            or any(moves_main(v) for v in go_lines(text)))


def confirm_text(text: str, title: str) -> str:
    """What Confirm prod go says it authorizes: the card's go line, else its Publish lines, else its title."""
    gl = go_lines(text) or ["; ".join(f"{label}: {v}" if label else v for label, v in publish_lines(text))]
    return cut_line(gl[0]) if gl[0] else re.sub(r"^\[(go|done|decision)\]\s*", "", title, flags=re.I)


def parse_decision(text: str) -> dict:
    """Options are bullets like `- **(a) Title.** ...`; the recommendation line names letters.

    A card can hold several questions, each opened by `**1. Title.**` or `### 1. Title`, with its
    own options and recommendation. Option ids are then "1a", "2b"... so answers stay per question.
    """
    text = mask_code(text)  # options, questions and a Recommendation in code (quoted example cards) aren't this card's
    groups, cur = [], {"q": "", "title": "", "options": [], "recommended": [], "rec_text": ""}
    for line in text.splitlines():
        q = QUESTION.match(line)
        if q and not OPTION.match(line):
            if cur["options"] or cur["q"]:
                groups.append(cur)
            cur = {"q": q.group(1), "title": q.group(2).strip(), "options": [], "recommended": [], "rec_text": ""}
            continue
        o = OPTION.match(line)
        if o:
            cur["options"].append((o.group(1), o.group(2).strip().rstrip(".")))
            continue
        r = RECO.search(line)
        if r and not cur["rec_text"] and not _in_code_span(line, r.start()):
            cur["rec_text"] = r.group(1).strip().rstrip(".")
            head = re.split(r",|\b(?:changed|then|from|was|instead|rather|not|so|but|unless|after|before)\b", r.group(1), 1)[0]
            cur["recommended"] = re.findall(r"\(([a-z])\)", head)
    groups.append(cur)
    groups = [g for g in groups if g["options"]]
    multi = len(groups) > 1
    if multi:  # options before the first numbered question are a question too: give them the first free number,
        used = {g["q"] for g in groups if g["q"]}  # or their picks would carry none and drop out of the answer
        n = 1
        for g in groups:
            if not g["q"]:
                while str(n) in used:
                    n += 1
                g["q"] = str(n)
                used.add(g["q"])
    first_opt = OPTION.search(text)
    lead = text[: first_opt.start()] if first_opt else text
    for g in groups:
        letters = {l for l, _ in g["options"]}
        g["recommended"] = [l for l in g["recommended"] if l in letters]
        pre = g["q"] if multi else ""
        g["ids"] = [(pre + l, l, t) for l, t in g["options"]]
        g["rec_ids"] = [pre + l for l in g["recommended"]]
        # Options are mutually exclusive (pick one) unless the question says so, or the
        # recommendation itself names more than one option (e.g. "(c), with (d)").
        scope = g["title"] if multi else lead
        g["combinable"] = bool(COMBINE.search(scope or ""))
    return {
        "groups": groups,
        "multi": multi,
        "options": [(i, t) for g in groups for i, _, t in g["ids"]],
        "recommended": [i for g in groups for i in g["rec_ids"]],
        "rec_text": " / ".join(g["rec_text"] for g in groups if g["rec_text"]),
    }


def fmt_choice(ids: list, multi: bool) -> str:
    """Single question: "a+c". Several: "1:a 2:b+c"."""
    if not multi:
        return "+".join(sorted(ids))
    per = {}
    for i in ids:
        m = re.match(r"\d+", i)
        # A part without a question number (a plain "a" on a one-question card) is question 1.
        per.setdefault(m.group(0) if m else "1", []).append(i.lstrip("0123456789"))
    return " ".join(f"{q}:{'+'.join(sorted(v))}" for q, v in sorted(per.items(), key=lambda kv: int(kv[0])))


def parse_choice(note: str, multi: bool, known) -> list:
    """The option ids a decision note names ("a+c", "1:a 2:b+c", either with " | conditions" after),
    in the card's own order, leaving out any id the card doesn't have (an edited card, a free-text note)."""
    head = (note or "").split("|", 1)[0].strip()
    known = list(known)
    if multi:
        got = {pre + l for pre, ls in re.findall(r"(\d+):([a-z](?:\+[a-z])*)", head) for l in ls.split("+")}
    else:
        got = set(head.split("+")) if re.fullmatch(r"[a-z](?:\+[a-z])*", head) else set()
    return [i for i in known if i in got]


# ---------- findings cards (findings/) ----------

FINDING_HEAD = re.compile(r"^### F(\d{1,4})\.[^\S\n]*(.*?)[^\S\n]*$", re.M)  # [^\S\n]: any blank but a newline, U+3000 included
# Any heading that ends a finding's section: the next finding, or a ## / # heading after the findings.
_FINDING_END = re.compile(r"^(?:### F\d{1,4}\.|#{1,2} )", re.M)
SEVERITY = re.compile(r"^Severity:[ \t]*(high|low|normal)\b", re.M | re.I)
# A resolution line: written by the agent, left out of the finding's sha so marking a fix keeps the verdict.
RESOLUTION = re.compile(r"^\*\*(Fixed|Withdrawn|Tracked):\*\*[ \t]*(.*)$", re.M | re.I)
VERDICT_WORDS = ("fix", "later", "wontfix")
ITEM_ID = re.compile(r"^F\d{1,4}$")
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def norm_eol(text: str) -> str:
    """CRLF to LF: a card edited on Windows parses, hashes and is written back as the same text."""
    return text.replace("\r\n", "\n")


def fence_spans(text: str) -> list:
    """(start, end, closed) of every fenced code block of a markdown text, the fence lines included: ``` or ~~~
    (at most 3 spaces in), closed by the same character at least as long as the opener; one that never closes
    runs to the end. Offsets are into `text`, end is the end of the closing line (no newline)."""
    spans, pos, cur = [], 0, None
    for line in text.split("\n"):
        end = pos + len(line)
        if cur is None:
            m = _FENCE_OPEN.match(line)
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                cur = (pos, m.group(1)[0], len(m.group(1)))
        else:
            m = re.match(r"^ {0,3}(`{3,}|~{3,})[ \t]*$", line)
            if m and m.group(1)[0] == cur[1] and len(m.group(1)) >= cur[2]:
                spans.append((cur[0], end, True))
                cur = None
        pos = end + 1
    if cur is not None:
        spans.append((cur[0], len(text), False))
    return spans


def mask_fences(text: str) -> str:
    """`text` with every character inside a fenced code block (fence lines too) turned into a space, newlines and
    offsets kept: headings, resolution lines and sections are matched on this, so code is never read as structure."""
    spans = fence_spans(text)
    if not spans:
        return text
    out, last = [], 0
    for a, b, _ in spans:
        out += [text[last:a], re.sub(r"[^\n]", " ", text[a:b])]
        last = b
    return "".join(out + [text[last:]])


def _strip_resolution(section: str) -> str:
    """The section without its resolution lines (the ones outside a fence), each with its newline."""
    out, last = [], 0
    for m in RESOLUTION.finditer(mask_fences(section)):
        e = m.end() + (1 if section[m.end():m.end() + 1] == "\n" else 0)
        out.append(section[last:m.start()])
        last = e
    return "".join(out + [section[last:]])


def finding_sha(section: str) -> str:
    """sha256 of a finding's section minus its resolution lines, blank runs collapsed and the ends trimmed."""
    body = re.sub(r"\n{3,}", "\n\n", _strip_resolution(norm_eol(section))).strip()
    return sha(body.encode())


def _sections(text: str, masked: str):
    """(match, start, stop) of each `### F<n>.` section of a text, in order; stop is the next finding or ##/# heading."""
    for m in FINDING_HEAD.finditer(masked):
        end = _FINDING_END.search(masked, m.end())
        yield m, m.start(), end.start() if end else len(text)


def strip_resolution(section: str) -> str:
    """A finding's text without its resolution lines, for showing it."""
    return _strip_resolution(norm_eol(section))


def parse_findings(text: str) -> list:
    """The findings of a findings card, in file order: each `### F<n>. Title` section. Fenced code is never
    structure: a `# comment` or a `### F2.` inside a ``` block belongs to the finding it is in.

    id ("F3"), n, title, severity ("high" / "normal" / "low"), body (the section's text, resolution lines
    included), sha (per finding, resolution lines excluded), resolution ("fixed" / "withdrawn" / "tracked" or
    "") and resolution_text (the last such line's text). A repeated id is skipped: the first one counts.
    """
    text = norm_eol(text)
    masked = mask_fences(text)
    out, seen = [], set()
    for m, start, stop in _sections(text, masked):
        fid = "F" + str(int(m.group(1)))
        if fid in seen:
            continue
        seen.add(fid)
        section, msec = text[start:stop], masked[start:stop]
        sev = SEVERITY.search(msec)
        res = list(RESOLUTION.finditer(msec))
        out.append({
            "id": fid,
            "n": int(m.group(1)),
            "title": text[m.start(2):m.end(2)],
            "severity": sev.group(1).lower() if sev else "normal",
            "body": section.strip("\n"),
            "sha": finding_sha(section),
            "resolution": res[-1].group(1).lower() if res else "",
            "resolution_text": section[res[-1].start(2):res[-1].end(2)].strip() if res else "",
        })
    return out


def find_finding(text: str, item: str):
    return next((f for f in parse_findings(text) if f["id"] == item), None)


RESOLUTION_KINDS = ("fixed", "withdrawn", "tracked")
RESOLUTION_REF_MAX = 300


def check_ref(ref) -> str:
    """The text of a resolution line, or "" when it can't be one: a string of one line, 1 to 300 characters."""
    if not isinstance(ref, str):
        return ""
    if any(ord(c) < 32 or ord(c) == 127 or c in "\x85\u2028\u2029" for c in ref):  # a newline, a tab, any control
        return ""
    ref = ref.strip()
    return ref if ref and len(ref) <= RESOLUTION_REF_MAX else ""


def set_resolution(text: str, item: str, kind: str, ref: str):
    """text (with LF line endings, whatever it had) with `**Fixed|Withdrawn|Tracked:** <ref>` as the last line of
    finding `item` outside any code fence, replacing any resolution line it had (the first finding with that id, as in
    parse_findings); None when the card has no such finding. Resolution lines are left out of a finding's sha, so
    the finding keeps its verdict. A section whose last fence never closes gets the line before that fence."""
    text = norm_eol(text)
    for m, start, stop in _sections(text, mask_fences(text)):
        if "F" + str(int(m.group(1))) != item:
            continue
        body = _strip_resolution(text[start:stop])
        fence = ""
        spans = fence_spans(body)
        if spans and not spans[-1][2]:
            body, fence = body[:spans[-1][0]], body[spans[-1][0]:]
        kept = body.rstrip("\n")
        tail = body[len(kept):]
        new = f"{kept}\n**{kind.title()}:** {ref}" + (tail if tail else ("\n" if fence else "")) + fence
        return text[:start] + new + text[stop:]
    return None


def finding_states(rel: str, text: str, state: dict) -> list:
    """parse_findings() plus each finding's reviewer state: verdict ("fix", "later", "wontfix" or "" when
    none counts: a verdict only counts for the sha it was made on), closed (Fixed or Withdrawn written
    by the agent, or Won't fix), undecided (no verdict and not closed)."""
    out = []
    for f in parse_findings(text):
        s = state.get(f"{rel}#{f['id']}") or {}
        verdict = s.get("status", "") if s.get("sha") == f["sha"] and s.get("status") in VERDICT_WORDS else ""
        closed = f["resolution"] in ("fixed", "withdrawn") or verdict == "wontfix"
        out.append({**f, "verdict": verdict, "closed": closed, "undecided": not verdict and not closed})
    return out


def card_status(findings: list) -> str:
    """pending: some finding has no verdict and isn't closed; tracking: all have one, some still open;
    closed: nothing left open."""
    if any(f["undecided"] for f in findings):
        return "pending"
    return "tracking" if any(not f["closed"] for f in findings) else "closed"


# ---------- reports (reports/) ----------

QUESTIONS_HEAD = re.compile(r"^## Questions[ \t]*$", re.M | re.I)
TLDR = re.compile(r"^\*\*TL;DR:\*\*[ \t]*(.*?)(?:\n[ \t]*\n|\Z)", re.M | re.S | re.I)


def questions_section(text: str) -> str:
    """The body of a report's `## Questions` section, "" when it has none. Headings inside a code fence don't count."""
    text = norm_eol(text)
    masked = mask_fences(text)
    m = QUESTIONS_HEAD.search(masked)
    if not m:
        return ""
    nxt = SECTION.search(masked, m.end())
    return text[m.end() : nxt.start() if nxt else len(text)]


def parse_report(text: str) -> dict:
    """tldr, questions (parse_decision of the Questions section only, so option-like bullets in the
    prose get no buttons) and minutes (reading time at 200 words a minute, at least 1)."""
    text = norm_eol(text)
    tl = TLDR.search(text)
    sec = questions_section(text)
    dec = parse_decision(sec) if sec else {"groups": [], "multi": False, "options": [], "recommended": [], "rec_text": ""}
    return {
        "tldr": re.sub(r"\s+", " ", tl.group(1)).strip() if tl else "",
        "questions": dec,
        "minutes": max(1, round(len(text.split()) / 200)),
    }


def unanswered(dec: dict, note: str) -> list:
    """The question numbers (or "1" for a lone question) a `chose` note leaves without a valid pick: none, or a
    letter that isn't one of that question's options. The pick part is what comes before the first "|":
    "1:a 2:b+c | conditions", or "a" for one question."""
    picks = note.split("|", 1)[0]
    left = []
    for g in dec["groups"]:
        have = {l for l, _ in g["options"]}
        if dec["multi"]:
            got = [x for m in re.finditer(rf"(?<!\d){g['q']}:([a-z](?:\+[a-z])*)", picks) for x in m.group(1).split("+")]
        else:
            got = re.findall(r"(?:^|[\s+:])([a-z])\b", picks)
        if not got or not set(got) <= have:
            left.append(g["q"] or "1")
    return left


def preview_of(info: dict) -> str:
    """One line for a list row: the draft, else the card's lead without its Destination line and without
    Markdown bold marks (a decision card's lead is its "**Go = ...**" line)."""
    if info["draft"]:
        return re.sub(r"\s+", " ", info["draft"])[:220]
    lead = "\n".join(l for l in info["header"].splitlines() if not l.lower().startswith("destination:"))
    return re.sub(r"\s+", " ", lead.replace("**", "")).strip()[:220]


def drafts() -> list:
    state = load_state()
    items = []
    types = {k: card_type(k) for k in LATE_FOLDERS}  # once per listing: reads the settings
    for f in ROOT.rglob("*.md"):
        if not visible(f):
            continue
        rel = f.relative_to(ROOT).as_posix()
        data = f.read_bytes()
        snapshot(rel, data)
        text = data.decode("utf-8", errors="replace")
        info = parse(text)
        platform = f.relative_to(ROOT).parts[0] if len(f.relative_to(ROOT).parts) > 1 else ""
        status = status_of(state, rel, data)
        extra = {}
        ctype = types.get(platform, "")
        if ctype == "findings":
            fs = finding_states(rel, text, state)
            if fs:  # a card with no "### F<n>." section stays a plain card
                status = card_status(fs)
                extra = {"findings": fs}
        elif ctype == "reports":
            rep = parse_report(text)
            extra = {"report": {"tldr": rep["tldr"], "minutes": rep["minutes"], "questions": len(rep["questions"]["groups"])}}
        items.append(
            {
                **extra,
                "rel": rel,
                "name": f.stem,
                "platform": platform,
                "ctype": ctype,
                "mtime": f.stat().st_mtime,
                "status": status,
                "revised": bool(state.get(rel)) and state[rel].get("sha") != sha(data),
                "dest": info["dest_line"] or info["dest_label"] or info["dest_url"],
                "preview": preview_of(info),
            }
        )
    items.sort(key=lambda d: -d["mtime"])
    return items


RESOLVED = re.compile(r"^\*\*(outcome|decision|resolved|moot|done|applied)\b", re.M | re.I)


def resolved_line(text: str):
    """The card's own outcome line, read only from the lead (before the first ## section),
    so an "**Outcome:**" inside a sub-check section doesn't mark a live card resolved."""
    text = mask_code(text)  # a quoted example card's "**Outcome:**" in a code block is not this card's
    return RESOLVED.search(re.split(r"^## ", text, maxsplit=1, flags=re.M)[0])



# ---------- record lines: what an agent may add to a closed card without reopening it ----------
# INVARIANT: a click is valid only for the exact text the reviewer saw. A card closed by a click keeps its status after
# an edit (store.holds) only when the new text is the clicked text, line for line and byte for byte (code, blank lines
# and trailing spaces included), with nothing but these additions:
# - one block of record lines at the very top, above the clicked text's first line and followed by a blank line, so
#   Markdown can never join one to a clicked paragraph or list item. A record line starts with **Resolved:**,
#   **Outcome:**, **Done:**, **Moot:**, **Applied:**, **Sent:**, **Posted:**, Sent: or Posted:, and is never a go line,
#   an option or a Recommendation line, and holds no < or > (raw HTML would restyle the clicked text);
# - for a click that neither sends nor decides (rejected, a plain Not now, read), links added at the end of the
#   Destination line when it already held one. After an Accept or a pick the Destination line stays as it was: a link
#   there could name another channel or cluster, or turn a post into a thread reply.
# Both texts must also have a "## " section, and parse(), parse_decision(), the go line and the destination shown
# (parse() skips a top record block when it reads a bare-URL first line) must read the same from both.
# A card whose lead may be the message (no Draft or platform section, in a folder whose Accept sends) is never kept.
# Anything else, one character of a Slack fence included, makes the card pending. The click line in decisions.jsonl
# keeps the clicked sha either way, so an agent comparing it with the file sees the edit.
RECORD_LINE = re.compile(r"^(?:\*\*(?:Resolved|Outcome|Done|Moot|Applied|Sent|Posted):\*\*|(?:Sent|Posted):)(?:\s|$)", re.I)
DEST_LINE = re.compile(r"^destination:", re.I)
# What may come with the links appended to a Destination line: separators, numbers and these words.
DEST_WORDS = frozenset(("thread", "pr", "issue", "link", "links", "merged", "commit", "see", "and", "in", "at"))
DEST_LINKS_FOR = ("rejected", "dismissed", "read")  # clicks that neither send nor decide


def _split_lead(text: str):
    """(lead, rest) at the first "## " section outside code, or None when the text has none."""
    m = SECTION.search(mask_fences(text))
    return (text[:m.start()], text[m.start():]) if m else None


def _links_only(extra: str) -> bool:
    """Whether text appended to a Destination line only adds links: at least one URL, and besides URLs and markdown
    link brackets nothing but separators, numbers and DEST_WORDS."""
    if not re.search(r"https?://", extra):
        return False
    rest = re.sub(r"https?://[^\s)>\]]+", " ", extra)
    return all(w.lower() in DEST_WORDS for w in re.findall(r"[^\W\d_]+", rest))


def _go(text: str) -> str:
    from hub.pages.today import go_line  # the page's own reading (pages sit above drafts: imported at run time)
    return go_line(text, "")


def _record_line(line: str) -> bool:
    """A line an agent may add as a record: the colon form, and never a go line, an option or a Recommendation."""
    line = line.rstrip()
    return (bool(RECORD_LINE.match(line)) and "<" not in line and ">" not in line  # no raw HTML to restyle what follows
            and not (_GO_WORDS.search(line) or OPTION.match(line) or RECO.search(line)))


_GO_WORDS = re.compile(r"\bgo line\b", re.I)


def _skip_records(header: str) -> str:
    """`header` without a record block at its very top (record lines, then a blank line): what parse() reads the
    destination from, so a record added to a closed card never stands in for a bare-URL first line."""
    lines = header.split("\n")
    k = 0
    while k < len(lines) and lines[k].strip() and _record_line(lines[k]):
        k += 1
    return "\n".join(lines[k:]) if k and (k == len(lines) or not lines[k].strip()) else header


def _dest_shown(info: dict) -> str:
    """The destination as the listing and the page show it (drafts(): dest)."""
    return info["dest_line"] or info["dest_label"] or info["dest_url"]


def _same_reading(old: str, new: str, dest_links: bool = False) -> bool:
    """Whether parse(), parse_decision() and the go line read the same thing to send, pick or authorize from both, and
    the destination shown is the same (with `dest_links`, it may only gain what follows it)."""
    keys = ("draft", "platform", "platform_title", "fenced", "structured", "platform_only", "mirror")
    po, pn = parse(old), parse(new)
    if any(po.get(k) != pn.get(k) for k in keys):
        return False
    was, now = _dest_shown(po), _dest_shown(pn)
    if was != now and not (dest_links and was and now.startswith(was)):
        return False
    do, dn = parse_decision(old), parse_decision(new)
    if (do["options"], do["recommended"], do["multi"]) != (dn["options"], dn["recommended"], dn["multi"]):
        return False
    return _go(old) == _go(new)


def _same_lines(was: list, now: list, dest_links: bool, lead_end: int, code: set) -> bool:
    """Whether `now` is `was` line for line, except, with `dest_links`, a Destination line in the lead (outside code)
    that only gained links at its end where it already had one."""
    if len(was) != len(now):
        return False
    for i, (w, n) in enumerate(zip(was, now)):
        if w == n:
            continue
        if not (dest_links and i < lead_end and i not in code and DEST_LINE.match(w) and re.search(r"https?://", w)):
            return False
        base = w.rstrip()
        if not (n.startswith(base) and _links_only(n[len(base):].rstrip())):
            return False
    return True


def record_only(old: str, new: str, status: str = "", sends: bool = True) -> bool:
    """Whether `new` is the clicked text `old` plus records only (see the invariant above). `status` is the click's
    state; `sends` says whether an Accept in the card's folder sends its text."""
    a = _split_lead(old)
    dest_links = status in DEST_LINKS_FOR
    if a is None or _split_lead(new) is None or not _same_reading(old, new, dest_links):
        return False
    if sends and not (parse(new)["structured"] or parse(new)["platform_only"]):
        return False  # the lead may be the message
    was, now = old.split("\n"), new.split("\n")
    lead_end = a[0].count("\n")
    masked = mask_fences(old).split("\n")
    code = {i for i, (l, m) in enumerate(zip(was, masked)) if l != m}
    top = 0
    while top < len(now) and now[top].strip() and _record_line(now[top]):
        top += 1
    # No block, or a block of 1..top lines followed by at least one blank line, then the clicked text.
    for k in range(top + 1):
        rest = now[k:]
        if k:
            if not rest or rest[0].strip():
                continue
            while rest and not rest[0].strip() and len(rest) > len(was):
                rest = rest[1:]
        if _same_lines(was, rest, dest_links, lead_end, code):
            return True
    return False


from hub.settings import card_type  # noqa: E402  (settings is above drafts: bound at the end, used at run time)
