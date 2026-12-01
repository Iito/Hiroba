"""The card search index: an in-memory inverted index over the cards drafts() lists.

Freshness without reading: before a query the caller hands over the cards' paths; each is stat()ed
and only a new file, or one whose (mtime_ns, size) changed, is read and tokenised again. A file that is
gone leaves the index. Nothing runs in the background. Statuses and severities change without the file
changing, so the page takes those from the drafts() items, not from here.

Tokens are lowercase words, folded so "Café" and "cafe" meet (the fold keeps every character one
character long, so a match found in the folded text points at the same place in the original).
Words under 2 characters are not indexed, except CJK: a run of CJK characters is indexed as single
characters and as overlapping pairs, so a Japanese substring of 2 or more characters matches (a run
of 3 or more can match two separate pairs; the snippet then shows the card's opening lines)."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import os
import re
import threading
import unicodedata
from bisect import bisect_left
from functools import lru_cache
from pathlib import Path

from hub.config import ROOT

QUERY_MAX = 200  # characters of a query that count
READ_MAX = 256 * 1024  # bytes of one card that are indexed or shown

_CJK = "぀-ヿ㐀-䶿一-鿿가-힯ｦ-ﾟ"
SEGMENT = re.compile(rf"[{_CJK}]+|(?:(?![{_CJK}])\w)+")


@lru_cache(maxsize=None)
def _fold1(ch: str) -> str:
    if ord(ch) < 128:
        return ch.lower()
    n = unicodedata.normalize("NFKC", ch)
    if len(n) != 1:
        n = ch
    if 0xC0 <= ord(n) <= 0x24F or 0x1E00 <= ord(n) <= 0x1EFF:
        n = unicodedata.normalize("NFD", n)[0]
    c = n.casefold()
    return c if len(c) == 1 else n.lower() if len(n.lower()) == 1 else n


def fold(s: str) -> str:
    """Lowercase, accents off, width normalised; always the same length as `s`."""
    return "".join(map(_fold1, s))


def _is_cjk(seg: str) -> bool:
    return bool(re.match(rf"[{_CJK}]", seg))


def tokens(text: str) -> set:
    """What a document is indexed under."""
    out = set()
    for seg in SEGMENT.findall(fold(text)):
        if _is_cjk(seg):
            out.update(seg)
            out.update(seg[i:i + 2] for i in range(len(seg) - 1))
        elif len(seg) >= 2:
            out.add(seg)
    return out


def parse_query(q: str) -> tuple:
    """(needs, terms). `needs` is one (tokens, prefix) pair per word: every token of every pair must hit,
    and `prefix` lets the token be the start of a longer one (the last word, as it is being typed).
    `terms` are the folded strings to highlight."""
    segs = [s for s in SEGMENT.findall(fold(q[:QUERY_MAX]))]
    needs, terms = [], []
    for i, s in enumerate(segs):
        if _is_cjk(s):
            needs.append(([s] if len(s) == 1 else [s[j:j + 2] for j in range(len(s) - 1)], False))
            terms.append(s)
        elif len(s) >= 2:
            needs.append(([s], i == len(segs) - 1))
            terms.append(s)
    return needs, terms


class Index:
    def __init__(self):
        self.lock = threading.Lock()
        self.docs = {}  # rel -> (mtime_ns, size, title, token set)
        self.post = {}  # token -> set of rels
        self._sorted = None

    def read(self, path: Path) -> str:
        """The only place a card is opened for the index or a snippet. Refuses anything that resolves
        outside the drafts folder (a symlink out)."""
        real = path.resolve()
        if ROOT.resolve() not in real.parents:
            return ""
        with open(real, "rb") as f:
            return f.read(READ_MAX).decode("utf-8", errors="replace")

    def _drop(self, rel: str):
        old = self.docs.pop(rel, None)
        if old:
            for t in old[3]:
                s = self.post.get(t)
                if s is not None:
                    s.discard(rel)
                    if not s:
                        del self.post[t]
            self._sorted = None

    def sync(self, items: list):
        """Bring the index up to date with `items` (drafts()): stat each, re-read what changed."""
        with self.lock:
            live = set()
            for d in items:
                rel = d["rel"]
                live.add(rel)
                try:
                    st = os.stat(ROOT / rel)
                except OSError:
                    continue
                old = self.docs.get(rel)
                if old and old[0] == st.st_mtime_ns and old[1] == st.st_size and old[2] == d["name"]:
                    continue
                try:
                    text = self.read(ROOT / rel)
                except OSError:
                    continue
                self._drop(rel)
                toks = tokens(d["name"] + "\n" + text)
                self.docs[rel] = (st.st_mtime_ns, st.st_size, d["name"], toks)
                for t in toks:
                    self.post.setdefault(t, set()).add(rel)
                self._sorted = None
            for rel in [r for r in self.docs if r not in live]:
                self._drop(rel)

    def match(self, needs: list) -> set:
        """The cards that have every word. No words: nothing (the caller handles "no query")."""
        if not needs:
            return set()
        with self.lock:
            hit = None
            for toks, prefix in needs:
                for t in toks:
                    if prefix:
                        if self._sorted is None:
                            self._sorted = sorted(self.post)
                        i = bisect_left(self._sorted, t)
                        got = set()
                        while i < len(self._sorted) and self._sorted[i].startswith(t):
                            got |= self.post[self._sorted[i]]
                            i += 1
                    else:
                        got = self.post.get(t, set())
                    hit = set(got) if hit is None else hit & got
                    if not hit:
                        return set()
            return hit or set()


INDEX = Index()
