"""Reading a draft and a decision card: parse, rebuild, options, the drafts listing, resolved_line.
Layer: config -> store -> drafts."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import re

from hub.config import ROOT
from hub.store import load_state, sha, snapshot, status_of, visible

# The statuses a card can show, in the order the status tabs list them. "tracking" and "closed" belong to
# findings cards (derived, see card_status); "read" to a report marked read.
STATUS_ORDER = ("pending", "updating", "tracking", "decided", "read", "accepted", "dismissed", "rejected", "closed")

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
    urls = re.findall(r"https?://[^\s)>\]]+", header)
    dest_line = next((l for l in header.splitlines() if l.lower().startswith("destination:")), "")
    info = {
        "header": header.strip(),
        "dest_url": urls[0] if urls else "",
        "dest_line": dest_line.split(":", 1)[1].strip() if dest_line else (header.strip().splitlines()[0] if header.strip() and urls and header.strip().splitlines()[0].startswith("http") else ""),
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


def parse_decision(text: str) -> dict:
    """Options are bullets like `- **(a) Title.** ...`; the recommendation line names letters.

    A card can hold several questions, each opened by `**1. Title.**` or `### 1. Title`, with its
    own options and recommendation. Option ids are then "1a", "2b"... so answers stay per question.
    """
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
        if r and not cur["rec_text"]:
            cur["rec_text"] = r.group(1).strip().rstrip(".")
            head = re.split(r",|\b(?:changed|then|from|was|instead|rather|not|so|but|unless|after|before)\b", r.group(1), 1)[0]
            cur["recommended"] = re.findall(r"\(([a-z])\)", head)
    groups.append(cur)
    groups = [g for g in groups if g["options"]]
    multi = len(groups) > 1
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
        per.setdefault(re.match(r"\d+", i).group(0), []).append(i.lstrip("0123456789"))
    return " ".join(f"{q}:{'+'.join(sorted(v))}" for q, v in sorted(per.items(), key=lambda kv: int(kv[0])))


# ---------- findings cards (findings/) ----------

FINDING_HEAD = re.compile(r"^### F(\d{1,3})\.[ \t]*(.*?)[ \t]*$", re.M)
# Any heading that ends a finding's section: the next finding, or a ## / # heading after the findings.
_FINDING_END = re.compile(r"^(?:### F\d{1,3}\.|#{1,2} )", re.M)
SEVERITY = re.compile(r"^Severity:[ \t]*(high|low|normal)\b", re.M | re.I)
# A resolution line: written by the agent, left out of the finding's sha so marking a fix keeps the verdict.
RESOLUTION = re.compile(r"^\*\*(Fixed|Withdrawn|Tracked):\*\*[ \t]*(.*)$", re.M | re.I)
VERDICT_WORDS = ("fix", "later", "wontfix")
ITEM_ID = re.compile(r"^F\d{1,3}$")


def finding_sha(section: str) -> str:
    """sha256 of a finding's section minus its resolution lines, blank runs collapsed and the ends trimmed."""
    body = RESOLUTION.sub("", section)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return sha(body.encode())


def parse_findings(text: str) -> list:
    """The findings of a findings card, in file order: each `### F<n>. Title` section.

    id ("F3"), n, title, severity ("high" / "normal" / "low"), body (the section's text, resolution lines
    included), sha (per finding, resolution lines excluded), resolution ("fixed" / "withdrawn" / "tracked" or
    "") and resolution_text (the last such line's text). A repeated id is skipped: the first one counts.
    """
    out, seen = [], set()
    for m in FINDING_HEAD.finditer(text):
        fid = "F" + str(int(m.group(1)))
        end = _FINDING_END.search(text, m.end())
        section = text[m.start() : end.start() if end else len(text)]
        if fid in seen:
            continue
        seen.add(fid)
        sev = SEVERITY.search(section)
        res = list(RESOLUTION.finditer(section))
        out.append({
            "id": fid,
            "n": int(m.group(1)),
            "title": m.group(2),
            "severity": sev.group(1).lower() if sev else "normal",
            "body": section.strip("\n"),
            "sha": finding_sha(section),
            "resolution": res[-1].group(1).lower() if res else "",
            "resolution_text": res[-1].group(2).strip() if res else "",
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
    """text with `**Fixed|Withdrawn|Tracked:** <ref>` as the last line of finding `item`, replacing any resolution
    line it had (the first finding with that id, as in parse_findings); None when the card has no such
    finding. Resolution lines are left out of a finding's sha, so the finding keeps its verdict."""
    for m in FINDING_HEAD.finditer(text):
        if "F" + str(int(m.group(1))) != item:
            continue
        end = _FINDING_END.search(text, m.end())
        stop = end.start() if end else len(text)
        section = text[m.start():stop]
        body = re.sub(r"^\*\*(?:Fixed|Withdrawn|Tracked):\*\*.*(?:\n|\Z)", "", section, flags=re.M | re.I)
        kept = body.rstrip("\n")
        tail = body[len(kept):]
        new = f"{kept}\n**{kind.title()}:** {ref}" + (tail if tail else "")
        return text[:m.start()] + new + text[stop:]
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
    """The body of a report's `## Questions` section, "" when it has none."""
    m = QUESTIONS_HEAD.search(text)
    if not m:
        return ""
    nxt = SECTION.search(text, m.end())
    return text[m.end() : nxt.start() if nxt else len(text)]


def parse_report(text: str) -> dict:
    """tldr, questions (parse_decision of the Questions section only, so option-like bullets in the
    prose get no buttons) and minutes (reading time at 200 words a minute, at least 1)."""
    tl = TLDR.search(text)
    sec = questions_section(text)
    dec = parse_decision(sec) if sec else {"groups": [], "multi": False, "options": [], "recommended": [], "rec_text": ""}
    return {
        "tldr": re.sub(r"\s+", " ", tl.group(1)).strip() if tl else "",
        "questions": dec,
        "minutes": max(1, round(len(text.split()) / 200)),
    }


def unanswered(dec: dict, note: str) -> list:
    """The question numbers (or "1" for a lone question) a `chose` note leaves without a pick. The pick
    part is what comes before the first "|": "1:a 2:b | conditions", or "a" for one question."""
    picks = note.split("|", 1)[0]
    if dec["multi"]:
        got = set(re.findall(r"(\d+):[a-z]", picks))
        return [g["q"] for g in dec["groups"] if g["q"] not in got]
    return [] if re.search(r"(?:^|[\s+:])[a-z]\b", picks) else [dec["groups"][0]["q"] or "1"]


def drafts() -> list:
    state = load_state()
    items = []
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
        if platform == "findings":
            fs = finding_states(rel, text, state)
            if fs:  # a card with no "### F<n>." section stays a plain card
                status = card_status(fs)
                extra = {"findings": fs}
        elif platform == "reports":
            rep = parse_report(text)
            extra = {"report": {"tldr": rep["tldr"], "minutes": rep["minutes"], "questions": len(rep["questions"]["groups"])}}
        items.append(
            {
                **extra,
                "rel": rel,
                "name": f.stem,
                "platform": platform,
                "mtime": f.stat().st_mtime,
                "status": status,
                "revised": bool(state.get(rel)) and state[rel].get("sha") != sha(data),
                "dest": info["dest_line"] or info["dest_label"] or info["dest_url"],
                "preview": re.sub(r"\s+", " ", info["draft"] or info["header"])[:220],
            }
        )
    items.sort(key=lambda d: -d["mtime"])
    return items


RESOLVED = re.compile(r"^\*\*(outcome|decision|resolved|moot|done|applied)\b", re.M | re.I)


def resolved_line(text: str):
    """The card's own outcome line, read only from the lead (before the first ## section),
    so an "**Outcome:**" inside a sub-check section doesn't mark a live card resolved."""
    return RESOLVED.search(re.split(r"^## ", text, maxsplit=1, flags=re.M)[0])
