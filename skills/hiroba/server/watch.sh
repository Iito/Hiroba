#!/usr/bin/env bash
# Kept for sessions that still call it. `board.py wait` does the work now, and needs no bash or curl:
#   watch.sh [root]   is   board.py wait     (every click, the shared cursor <root>/.review/.watch_cursor)
# New sessions run `board.py wait --as <name>` instead: only the clicks on their own cards, plus
# their messages, from one background process, against a local or a remote inbox.
[ -n "${1:-}" ] && export HIROBA_ROOT="${1/#\~/$HOME}"
exec python3 "$(cd "$(dirname "$0")" && pwd)/board.py" wait
