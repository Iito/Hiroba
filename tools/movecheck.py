#!/usr/bin/env python3
"""Check that splitting serve.py only moved code. Every top-level def/class in the base serve.py
(default: the one at commit fba98fd, before any move) must appear exactly once across the server folder's serve.py and
hub/**/*.py, with the same ast.dump. Moved code reads the nine module-level names that tests assign
or rebind as config.X / net.X; those prefixes are stripped before comparing, nothing else is.

  tools/movecheck.py [--base FILE] [--server DIR]

Exits 1 with a list of what is missing, duplicated or changed. Names that are new are not an error. Stdlib only."""
import argparse
import ast
import collections
import difflib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE_REF = "fba98fd:skills/hiroba/server/serve.py"  # P1: the last serve.py before names moved to hub/
# Assigned through the module by tests (TOKEN ... _own) or rebound with `global` (_own, _dev_cache, BORN).
MUTABLE = {"TOKEN", "HOST_NAMES", "TRUSTED_PROXIES", "DATABASE_URL", "REF_ASYNC", "PROC_ARP", "_own", "_dev_cache", "BORN"}
PREFIXES = {"config", "net", "sessions"}
ONLY = {"sessions": {"BORN"}}  # hub.sessions rebinds BORN; no other name is read through it


class Unprefix(ast.NodeTransformer):
    def visit_Attribute(self, node):
        self.generic_visit(node)
        v = node.value
        if isinstance(v, ast.Name) and v.id in PREFIXES and node.attr in MUTABLE \
                and node.attr in ONLY.get(v.id, MUTABLE):
            return ast.copy_location(ast.Name(id=node.attr, ctx=node.ctx), node)
        return node


def defs(source: str, name: str, normalize: bool) -> list:
    """[(name, ast.dump lines)] for each top-level def/class."""
    out = []
    for node in ast.parse(source, name).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if normalize:
                node = ast.fix_missing_locations(Unprefix().visit(node))
            out.append((node.name, ast.dump(node, indent=1).splitlines(), name, node.lineno))
    return out


def sources(server: Path) -> list:
    files = [server / "serve.py"] + sorted((server / "hub").rglob("*.py"))
    return [f for f in files if f.is_file() and "__pycache__" not in f.parts]


def check(base_src: str, server: Path) -> list:
    base = collections.defaultdict(list)
    for name, dump, _, _ in defs(base_src, "base serve.py", False):
        base[name].append(dump)
    new = collections.defaultdict(list)
    for f in sources(server):
        for name, dump, _, line in defs(f.read_text(), str(f.relative_to(server)), True):
            new[name].append((dump, f"{f.relative_to(server)}:{line}"))
    problems = []
    for name, dumps in base.items():
        found = new.get(name, [])
        if not found:
            problems.append(f"missing: {name}")
        elif len(found) != len(dumps):
            problems.append(f"{name}: {len(dumps)} in base, {len(found)} now ({', '.join(w for _, w in found)})")
        for want, (got, where) in zip(dumps, found):
            if want != got:
                diff = difflib.unified_diff(want, got, "base", where, lineterm="", n=1)
                problems.append(f"changed: {name} ({where})\n" + "\n".join(list(diff)[:40]))
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", help=f"base serve.py (default: git show {BASE_REF})")
    ap.add_argument("--server", default=str(ROOT / "skills" / "hiroba" / "server"), help="the server folder to check")
    a = ap.parse_args()
    if a.base:
        base_src = Path(a.base).read_text()
    else:
        r = subprocess.run(["git", "-C", str(ROOT), "show", BASE_REF], capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"movecheck: git show {BASE_REF} failed: {r.stderr.strip()}")
        base_src = r.stdout
    problems = check(base_src, Path(a.server))
    if problems:
        print("\n".join(problems))
        print(f"movecheck: {len(problems)} difference(s)")
        return 1
    print("movecheck: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
