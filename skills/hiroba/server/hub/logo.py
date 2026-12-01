"""The logo in the reviewer's colour: the menu logo and favicon (SVG, by colour substitution) and the Home
Screen icon (PNG, decoded, recoloured and encoded again with zlib). Nothing is stored per colour: every
variant is made on first request from static/logo.svg, favicon.svg and apple-touch-icon.png and kept in memory.
Layer: none (the palette and the generators; settings.py reads the choice, pages/base.py links it)."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import functools
import hashlib
import re
import struct
import zlib
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# The base art is cream with a red tie. A colour is: label, paper (the mark and the Home Screen background),
# tie (the knot, darker so it reads on the paper), shade (the paper's folded side, only in the menu logo),
# ink (the outline and fold lines: dark, except light on black). Tie and ink keep 3:1 or better against the
# paper (a test checks).
BASE = {"paper": "#f4efe6", "tie": "#c8402a", "shade": "#ddd3be", "ink": "#1f1d1a"}
PALETTE = {
    "cream": {"label": "Cream", "paper": "#f4efe6", "tie": "#c8402a", "shade": "#ddd3be", "ink": "#1f1d1a"},
    "white": {"label": "White", "paper": "#ffffff", "tie": "#c8402a", "shade": "#e5e7eb", "ink": "#1f1d1a"},
    "black": {"label": "Black", "paper": "#18181b", "tie": "#ef4444", "shade": "#2e2e34", "ink": "#f4efe6"},
    "orange": {"label": "Orange", "paper": "#f97316", "tie": "#7c2d12", "shade": "#df6410", "ink": "#1f1d1a"},
    "blue": {"label": "Blue", "paper": "#60a5fa", "tie": "#1e3a8a", "shade": "#4f8fe0", "ink": "#1f1d1a"},
    "green": {"label": "Green", "paper": "#34d399", "tie": "#064e3b", "shade": "#2bb582", "ink": "#1f1d1a"},
    "purple": {"label": "Purple", "paper": "#a78bfa", "tie": "#4c1d95", "shade": "#8f74dc", "ink": "#1f1d1a"},
    "pink": {"label": "Pink", "paper": "#f472b6", "tie": "#831843", "shade": "#d9629e", "ink": "#1f1d1a"},
}
DEFAULT = "cream"
DEV_DEFAULT = "orange"
KINDS = {"logo.svg": "svg", "favicon.svg": "svg", "apple-touch-icon.png": "png"}


def _hex(c: str) -> tuple:
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def _svg(base: str, colour: str) -> bytes:
    text = (STATIC_DIR / base).read_text(encoding="utf-8")
    now = {was: PALETTE[colour][k] for k, was in BASE.items()}  # one pass, so a new value is never replaced again
    return re.sub("|".join(now), lambda m: now[m.group(0)], text).encode("utf-8")


# ---- PNG: 8-bit RGB, the one shape apple-touch-icon.png has ----

def _decode(data: bytes) -> tuple:
    """(width, height, rows of bytearray) of an 8-bit RGB, non-interlaced PNG."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos, idat, w, h = 8, b"", 0, 0
    while pos < len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if kind == b"IHDR":
            w, h, depth, ctype, _, _, inter = struct.unpack(">IIBBBBB", chunk)
            if (depth, ctype, inter) != (8, 2, 0):
                raise ValueError("only 8-bit RGB PNGs")
        elif kind == b"IDAT":
            idat += chunk
    raw, stride, rows, prev = zlib.decompress(idat), w * 3, [], bytearray(w * 3)
    for y in range(h):
        f, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - 3] if i >= 3 else 0
            b = prev[i]
            c = prev[i - 3] if i >= 3 else 0
            if f == 1:
                line[i] = (line[i] + a) & 255
            elif f == 2:
                line[i] = (line[i] + b) & 255
            elif f == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif f == 4:
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(line)
        prev = line
    return w, h, rows


def _encode(w: int, h: int, rows: list) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xffffffff)
    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def _near(p: tuple, q: tuple, tol: int) -> bool:
    return abs(p[0] - q[0]) + abs(p[1] - q[1]) + abs(p[2] - q[2]) <= tol


def _png(colour: str) -> bytes:
    """The Home Screen icon: the background (paper flood-filled from the corners, so the mark's own paper
    stays cream) becomes the colour's paper, the tie its tie, and the anti-aliased edge of the mark's outline
    is blended onto the new background."""
    base = (STATIC_DIR / "apple-touch-icon.png").read_bytes()
    if colour == DEFAULT:  # the art as drawn
        return base
    w, h, rows = _decode(base)
    px = [[tuple(r[x * 3:x * 3 + 3]) for x in range(w)] for r in rows]
    paper, tie, ink = _hex(BASE["paper"]), _hex(BASE["tie"]), _hex(BASE["ink"])
    new_paper, new_tie, new_ink = (_hex(PALETTE[colour][k]) for k in ("paper", "tie", "ink"))
    flip = new_ink != ink  # light ink on a dark colour: the mark's own paper goes dark too, or the lines would vanish
    bg, todo = set(), [(x, y) for x, y in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))]
    while todo:
        x, y = todo.pop()
        if (x, y) in bg or not (0 <= x < w and 0 <= y < h) or not _near(px[y][x], paper, 36):
            continue
        bg.add((x, y))
        todo += [(x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)]
    out = [list(r) for r in px]
    for y in range(h):
        for x in range(w):
            p = px[y][x]
            if (x, y) in bg:
                out[y][x] = new_paper
            elif _near(p, tie, 60):
                out[y][x] = new_tie
            elif flip or any((x + dx, y + dy) in bg for dx in (-1, 0, 1) for dy in (-1, 0, 1)):
                # An edge pixel: ink mixed with paper. Find the mix, then mix the ink with the new paper.
                span = sum((a - b) ** 2 for a, b in zip(paper, ink))
                t = sum((a - b) * (c - b) for a, b, c in zip(paper, ink, p)) / span
                mix = tuple(round(b + t * (a - b)) for a, b in zip(paper, ink))
                if 0 <= t <= 1 and _near(p, mix, 40 if flip else 24):
                    out[y][x] = tuple(round(b + t * (n - b)) for n, b in zip(new_paper, new_ink))
    return _encode(w, h, [bytearray(c for p in r for c in p) for r in out])


@functools.lru_cache(maxsize=None)
def asset(base: str, colour: str) -> bytes | None:
    """The bytes of `base` (logo.svg, favicon.svg or apple-touch-icon.png) in `colour`; None for anything else."""
    if colour not in PALETTE or base not in KINDS:
        return None
    return _png(colour) if KINDS[base] == "png" else _svg(base, colour)


def name_of(base: str, colour: str) -> str:
    """logo.svg + blue -> logo-blue.svg, the name it is served under (/_static/logo-blue.svg)."""
    stem, dot, ext = base.rpartition(".")
    return f"{stem}-{colour}{dot}{ext}"


@functools.lru_cache(maxsize=None)
def _by_name() -> dict:
    return {name_of(b, c): (b, c) for b in KINDS for c in PALETTE}


def lookup(name: str) -> tuple | None:
    """(bytes, content type) of a served name such as favicon-blue.svg, or None."""
    got = _by_name().get(name)
    data = asset(*got) if got else None
    return (data, "image/png" if name.endswith(".png") else "image/svg+xml") if data else None


def url(base: str, colour: str) -> str:
    """/_static/<name>?v=<hash of the bytes>: the colour is in the name and the hash in the query, so a changed
    colour (or release) is a new URL for browsers and for iOS, which keeps Home Screen icons hard."""
    return f"/_static/{name_of(base, colour)}?v={hashlib.sha256(asset(base, colour)).hexdigest()[:10]}"
