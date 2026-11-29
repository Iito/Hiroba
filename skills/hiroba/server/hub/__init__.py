"""The hiroba hub, split out of serve.py."""
# hub.store (and a few others) import a few upper-layer names at the bottom of their file, and those upper modules
# import lower ones at the top, so the modules form a cycle. It only resolves when the lowest module starts first:
# every module body is finished before its bottom imports run. Importing any hub.X runs this file first, so start
# the chain here instead of leaving it to whichever module happened to be imported first.
from hub import store  # noqa: F401,E402
