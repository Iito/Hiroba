"""Reading a draft and a decision card: parse, rebuild, options, the drafts listing, resolved_line.
Layer: config -> store -> drafts."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import re

from hub.config import ROOT
from hub.store import load_state, sha, snapshot, status_of, visible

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


def drafts() -> list:
    state = load_state()
    items = []
    for f in ROOT.rglob("*.md"):
        if not visible(f):
            continue
        rel = f.relative_to(ROOT).as_posix()
        data = f.read_bytes()
        snapshot(rel, data)
        info = parse(data.decode("utf-8", errors="replace"))
        items.append(
            {
                "rel": rel,
                "name": f.stem,
                "platform": f.relative_to(ROOT).parts[0] if len(f.relative_to(ROOT).parts) > 1 else "",
                "mtime": f.stat().st_mtime,
                "status": status_of(state, rel, data),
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
