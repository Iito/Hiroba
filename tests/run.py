#!/usr/bin/env python3
"""Run test modules in parallel: python3 tests/run.py [-j N] [module ...]

The tests split into small chunks, interleaved so the slow ones spread out, and N workers (default: one per CPU)
each take the next chunk as `python3 -m unittest <test ids>` in its own process. A chunk's output is printed only
when it fails. "{worker}" in an environment variable becomes the worker's number (0, 1, ...), so workers that
need their own resource get one: HIROBA_TEST_DATABASE_URL=postgresql://.../hiroba_{worker} gives each worker
its own database, since the reference store's tests drop and recreate its tables. Exit 0 when every chunk passed. With no module named, it runs every tests/test_*.py.

The source is compiled to bytecode once first: many tests start a fresh board.py, serve.py or hook, and with no
.pyc each of those starts recompiles the hub. The bytecode goes to a temporary folder (PYTHONPYCACHEPREFIX), never
beside the source: a self-update runs this as root in a container over a copy the host must delete afterwards.
Standard library only, like the hub.
"""
from __future__ import annotations  # "list[str]" hints on Python 3.9

import argparse
import compileall
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAN = re.compile(r"^Ran (\d+) tests? in", re.M)
SKIPPED = re.compile(r"skipped=(\d+)")


def test_ids(modules: list[str]) -> tuple[list[str], list[str]]:
    """Every test id, and those marked serial (a `serial` attribute on the test method): run alone, after the rest."""
    out: list[str] = []
    alone: list[str] = []

    def walk(s):
        for t in s:
            if isinstance(t, unittest.TestSuite):
                walk(t)
            elif getattr(getattr(t, getattr(t, "_testMethodName", ""), None), "serial", False):
                alone.append(t.id())
            else:
                out.append(t.id())
    sys.path.insert(0, str(ROOT))
    walk(unittest.TestLoader().loadTestsFromNames(modules))
    # A module that fails to import becomes one "failed import" test: running it by its id shows the error.
    return out, alone


def chunks(ids: list[str], n: int) -> list[list[str]]:
    """n chunks, test i in chunk i % n: tests of one area sit together in the files, and so do the slow ones."""
    return [c for c in (ids[i::n] for i in range(n)) if c]


def run_chunk(ids: list[str], env: dict, slots: queue.Queue) -> tuple[int, str]:
    worker = slots.get()  # one per worker: no two running chunks share a number
    try:
        mine = {k: v.replace("{worker}", str(worker)) for k, v in env.items()}
        r = subprocess.run([sys.executable, "-m", "unittest", *ids], cwd=ROOT, env=mine, capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr
    finally:
        slots.put(worker)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 2, help="workers (default: one per CPU)")
    ap.add_argument("modules", nargs="*", help="e.g. tests.test_hiroba (default: every tests/test_*.py)")
    a = ap.parse_args()
    modules = a.modules or sorted(f"tests.{p.stem}" for p in (ROOT / "tests").glob("test_*.py"))
    start = time.monotonic()
    cache = tempfile.mkdtemp(prefix="hiroba-pyc-")
    try:
        return run(modules, a.jobs, cache, start)
    finally:
        shutil.rmtree(cache, ignore_errors=True)


def run(modules: list[str], jobs: int, cache: str, start: float) -> int:
    sys.pycache_prefix = cache  # this process's compile and imports use it; the workers get it below
    compileall.compile_dir(str(ROOT / "skills"), quiet=1)
    compileall.compile_dir(str(ROOT / "tests"), quiet=1)
    ids, alone = test_ids(modules)
    jobs = max(1, jobs)
    parts = chunks(ids, jobs * 6)  # more chunks than workers: a worker that drew fast tests takes another
    # PYTHONDONTWRITEBYTECODE may stay set (a self-update sets it): the workers then only read what was compiled here.
    env = {**os.environ, "PYTHONPYCACHEPREFIX": cache}
    print(f"{len(ids)} tests in {len(parts)} chunks on {jobs} workers" + (f", then {len(alone)} alone" if alone else ""),
          flush=True)
    failed, ran, skipped = 0, 0, 0
    slots: queue.Queue = queue.Queue()
    for w in range(jobs):
        slots.put(w)
    def tally(code: int, out: str) -> None:
        nonlocal failed, ran, skipped
        m = RAN.search(out)
        ran += int(m.group(1)) if m else 0
        skipped += sum(int(x) for x in SKIPPED.findall(out.splitlines()[-1] if out.strip() else ""))
        if code:
            failed += 1
            print(out, flush=True)

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for code, out in pool.map(lambda c: run_chunk(c, env, slots), parts):
            tally(code, out)
    for one in alone:  # with nothing else running: they time real restarts
        tally(*run_chunk([one], env, slots))
    parts += [[one] for one in alone]
    ids += alone
    took = time.monotonic() - start
    print(f"Ran {ran} tests in {took:.1f}s on {jobs} workers" + (f", {skipped} skipped" if skipped else ""))
    if ran != len(ids) and not failed:
        print(f"FAILED: {len(ids)} tests were found but {ran} ran")
        return 1
    print("OK" if not failed else f"FAILED: {failed} of {len(parts)} chunks")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
