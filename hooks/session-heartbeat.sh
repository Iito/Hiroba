#!/usr/bin/env bash
# Thin shim: the heartbeat is a stdlib-only Python port (session-heartbeat.py) so it runs where jq
# isn't installed (a fresh Git Bash on Windows). bash is everywhere; python3/python is guaranteed
# (the plugin's own board.py requires it). hooks.json still invokes this .sh, so nothing else changes.
exec "$(command -v python3 || command -v python)" "$(dirname "$0")/session-heartbeat.py"
