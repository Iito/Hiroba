"""Dev sample cards: one card of each kind, put back to their shipped text every time a dev hub starts.
Layer: config -> store -> samples (called from serve.main, before serving)."""
from __future__ import annotations  # "list | None" hints on Python 3.9

import json
import os
import threading
from pathlib import Path

from hub import config
from hub.store import load_state

SAMPLES = Path(__file__).resolve().parent.parent / "dev_samples"  # mirrors the drafts folder: dev_samples/<folder>/<card>.md


def _no_link(p: Path, top: Path) -> bool:
    """No symlink on the way from `top` down to `p` (p included; a path that doesn't exist yet is fine)."""
    q = p
    while q != top and q != q.parent:
        if q.is_symlink():
            return False
        q = q.parent
    return True


def seed_dev_samples() -> int:
    """On a DEV hub only: copy every sample into the drafts folder (overwriting an edited one) and clear its
    state, so each is pending again; the cards' own entries only: whole-card keys and `<card>#F<n>` finding keys.
    Nothing else in the folder is read or written. A folder that can't be written logs one line and carries on.
    Returns how many samples were put back."""
    if not config.DEV or not SAMPLES.is_dir():
        return 0
    root, done = config.ROOT, []
    try:
        for src in sorted(SAMPLES.rglob("*.md")):
            if not src.is_file() or not _no_link(src, SAMPLES):
                continue
            rel = src.relative_to(SAMPLES)
            dst = root / rel
            if len(rel.parts) != 2 or not _no_link(dst, root):
                continue  # one folder deep, like every card; never through or onto a symlink
            dst.parent.mkdir(exist_ok=True)
            tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_bytes(src.read_bytes())
            os.replace(tmp, dst)
            done.append(rel.as_posix())
        if done:
            with config.LOCK:
                state = load_state()
                keep = {k: v for k, v in state.items() if k.split("#", 1)[0] not in done}
                if keep != state:
                    tmp = config.STATE.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
                    tmp.write_text(json.dumps(keep, indent=1, ensure_ascii=False))
                    os.replace(tmp, config.STATE)
    except OSError as e:
        print(f"dev samples: not seeded ({e})", flush=True)
        return 0
    print(f"dev samples: {len(done)} cards put back to their shipped text", flush=True)
    return len(done)
