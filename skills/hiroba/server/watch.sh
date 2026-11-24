#!/usr/bin/env bash
# Block until the reviewer takes an action in the inbox, print it (JSON lines) and exit.
# Run it in the background and re-run after each event:
#   watch.sh [root]
# Edits ("edited") don't wake you; only decisions do.
# Long-polls the server, which answers the moment a click lands and shows a "nobody is listening"
# banner while no one waits; falls back to reading the file every 15s if the server is down.
# A cursor in <root>/.review/.watch_cursor keeps the last line printed, so clicks that land
# between two runs come out of the next one instead of being skipped.
cfg() {  # a setting from env, else ~/.config/hiroba/config.json, else the default, as serve.py reads it
  python3 -c 'import json,os,sys
try: c=json.load(open(os.path.expanduser(os.environ.get("HIROBA_CONFIG","~/.config/hiroba/config.json"))))
except Exception: c={}
print(os.environ.get("HIROBA_"+sys.argv[1].upper()) or c.get(sys.argv[1]) or sys.argv[2])' "$1" "$2"
}
root="${1:-$(cfg root "$HOME/Documents/drafts")}"
root="${root/#\~/$HOME}"
port=$(cfg port 8790)
who="${HIROBA_WATCHER:-agent}"
log="$root/.review/decisions.jsonl"
cur="$root/.review/.watch_cursor"
mkdir -p "$(dirname "$log")" && touch "$log"
n=$(cat "$cur" 2>/dev/null || wc -l < "$log"); n=$((n))  # macOS wc pads with spaces, which breaks the URL
while true; do
  if r=$(curl -sf --max-time 1600 "http://127.0.0.1:$port/api/wait?who=$who&after=$n&timeout=1500"); then
    m=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["lines"])' <<<"$r"); m=$((m))
    out=$(python3 -c 'import json,sys; print("\n".join(json.load(sys.stdin)["clicks"]))' <<<"$r")
    [ -n "$out" ] && { echo "$m" > "$cur"; echo "$out"; exit 0; }
    # a shorter log means it was truncated: start over from its end
    [ "$m" -ne "$n" ] && { n=$m; echo "$n" > "$cur"; }
    continue
  fi
  m=$(wc -l < "$log" 2>/dev/null || echo "$n"); m=$((m))
  if [ "$m" -gt "$n" ]; then
    out=$(sed -n "$((n + 1)),${m}p" "$log" | grep -E '"action": "(accepted|rejected|refresh|chose|dismissed|asked|reopened)"')
    [ -n "$out" ] && { echo "$m" > "$cur"; echo "$out"; exit 0; }
  fi
  [ "$m" -ne "$n" ] && { n=$m; echo "$n" > "$cur"; }
  sleep 15
done
