#!/usr/bin/env bash
# Block until the reviewer takes an action in the inbox, print it (JSON line) and exit.
# Run it in the background and re-run after each event:
#   watch.sh [root]
# Edits ("edited") don't wake you; only decisions do.
root="${1:-${HIROBA_ROOT:-$HOME/Documents/drafts}}"
log="$root/.review/decisions.jsonl"
mkdir -p "$(dirname "$log")" && touch "$log"
n=$(wc -l < "$log")
while true; do
  m=$(wc -l < "$log" 2>/dev/null || echo "$n")
  if [ "$m" -gt "$n" ]; then
    tail -n $((m - n)) "$log" | grep -E '"action": "(accepted|rejected|refresh|chose|dismissed)"' && exit 0
    n=$m
  fi
  sleep 15
done
