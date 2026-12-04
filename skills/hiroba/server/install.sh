#!/usr/bin/env bash
# Install the hiroba server as a service that starts on its own and restarts on crash:
# a LaunchAgent on macOS, a systemd user service on Linux (a Raspberry Pi, say).
#   install.sh [--root DIR] [--port N] [--host ADDR] [--python /path/to/python3]
#   install.sh --container [--name N] ...   a container hub and its updater (see ADMIN.md, "Installer and channels")
# Settings beyond root/port (allowed MACs/IPs) go in ~/.config/hiroba/config.json.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
# The container install (create, remove, adopt, unadopt a hub, and the host updater) is updater/hubctl.py.
# Every argument goes to it as is; it validates them, and nothing is passed through a shell.
for arg in "$@"; do
  case "$arg" in
    --container|--updater-rollback) exec python3 -I "$here/updater/hubctl.py" "$@" ;;
  esac
done
root="${HIROBA_ROOT:-$HOME/Documents/drafts}"
port="${HIROBA_PORT:-8790}"
host="${HIROBA_HOST:-}"
python=""
while [ $# -gt 0 ]; do
  case "$1" in
    --root) root=$2; shift 2 ;;
    --port) port=$2; shift 2 ;;
    --host) host=$2; shift 2 ;;
    --python) python=$2; shift 2 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done

# Python 3.12 or newer. The macOS firewall silently drops LAN connections to unsigned or unknown interpreters,
# so prefer a Python the firewall already allows (Homebrew's or python.org's framework build), then the system's.
new_enough() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; }
if [ -n "$python" ]; then
  new_enough "$python" || { echo "$python isn't Python 3.12 or newer, which the hub needs" >&2; exit 1; }
else
  for p in /opt/homebrew/opt/python@3.14/bin/python3.14 /opt/homebrew/opt/python@3.13/bin/python3.13 \
           /opt/homebrew/opt/python@3.12/bin/python3.12 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    [ -x "$p" ] && new_enough "$p" && { python=$p; break; }
  done
fi
if [ -z "$python" ]; then
  echo "The hub needs Python 3.12 or newer, and this machine has none." >&2
  if [ "$(uname)" = Darwin ]; then
    echo "Install it with Homebrew (brew install python@3.13) and run this again, or pass --python <path>." >&2
  else
    echo "Install your distribution's python3 package (3.12 or newer) and run this again, or pass --python <path>." >&2
  fi
  echo "Or run the hub in Docker: install.sh --container (ADMIN.md, \"Self-update and channels\")." >&2
  exit 1
fi
# The address to listen on: --host, else HIROBA_HOST, else "host" in the config file (as serve.py
# reads it), else every address (0.0.0.0, serve.py's HOST), so this machine reaches the hub by its LAN
# address too. Whether other machines get in is the "Other machines" setting, checked per request.
# The Linux socket unit must use the same address as serve.py or the hub refuses to start.
[ -n "$host" ] || host=$("$python" -c 'import json,os
try: c=json.load(open(os.path.expanduser(os.environ.get("HIROBA_CONFIG","~/.config/hiroba/config.json"))))
except Exception: c={}
print(str(c.get("host") or "").strip() or "0.0.0.0")')

app="$HOME/.local/share/hiroba"
mkdir -p "$app" "$root/.review"
# Whole folders, so a file added to the server needs no edit here. The folders are replaced, not
# merged, so a file dropped from one version doesn't linger.
cp "$here"/*.py "$here"/*.json "$app/"
for d in static vendor hub dev_samples; do
  rm -rf "$app/$d"
  cp -R "$here/$d" "$app/$d"
done
# the standard library is all it needs; earlier versions built a venv for the markdown package
rm -rf "$app/.venv"

# The hooks and board.py read root and port from the config file, not the service's environment:
# a root or port other than the defaults goes there too, or they would look in the wrong place.
"$python" - "$root" "$port" <<'PY'
import json, os, sys
root, port = sys.argv[1], int(sys.argv[2])
path = os.path.expanduser(os.environ.get("HIROBA_CONFIG", "~/.config/hiroba/config.json"))
try:
    c = json.load(open(path))
except Exception:
    c = {}
want = dict(c)
if os.path.realpath(root) != os.path.realpath(os.path.expanduser("~/Documents/drafts")) or "root" in c:
    want["root"] = root
if port != 8790 or "port" in c:
    want["port"] = port
if want != c:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(want, f, indent=2)
    os.replace(path + ".tmp", path)
PY

install_linux() {
  # Two systemd user units. hiroba.socket holds the port; hiroba.service is the process
  # behind it. Restarting the service (an update, a config change) then never closes the port:
  # connections that arrive in between wait in the socket's queue instead of being refused.
  # "Linger" keeps both running after logout and starts them at boot.
  unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  mkdir -p "$unit_dir"
  sock_unit="[Unit]
Description=Hiroba server socket

[Socket]
ListenStream=$host:$port
NoDelay=true

[Install]
WantedBy=sockets.target"
  sock_changed=1
  [ -f "$unit_dir/hiroba.socket" ] && [ "$(cat "$unit_dir/hiroba.socket")" = "$sock_unit" ] && sock_changed=0
  printf '%s\n' "$sock_unit" > "$unit_dir/hiroba.socket"
  cat > "$unit_dir/hiroba.service" <<UNIT
[Unit]
Description=Hiroba server
Requires=hiroba.socket
After=hiroba.socket network-online.target

[Service]
ExecStart=$python $app/serve.py
WorkingDirectory=$app
Environment="HIROBA_ROOT=$root"
Environment="HIROBA_PORT=$port"
Restart=always
RestartSec=1
TimeoutStopSec=10
StandardOutput=append:$app/serve.log
StandardError=append:$app/serve.log

[Install]
WantedBy=default.target
UNIT
  systemctl --user daemon-reload
  systemctl --user enable hiroba.socket hiroba.service >/dev/null
  if [ "$sock_changed" = 1 ]; then
    # First move onto the socket unit, or a new port: a process that bound the port itself
    # still holds it, so this once it stops before the socket takes over (a second or two).
    systemctl --user stop hiroba.service
    systemctl --user restart hiroba.socket
  fi
  systemctl --user restart hiroba.service
  loginctl enable-linger "$USER" 2>/dev/null \
    || echo "To keep it running after logout and start it at boot, run once: sudo loginctl enable-linger $USER"
  ip=$(hostname -I 2>/dev/null | awk '{print $1}')
  echo "hiroba: http://${ip:-127.0.0.1}:$port  (root $root, log $app/serve.log)"
  echo "Update or apply a config change with no downtime: systemctl --user restart hiroba"
}

install_macos() {
  label=dev.hiroba
  plist="$HOME/Library/LaunchAgents/$label.plist"
  cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array><string>$python</string><string>$app/serve.py</string></array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HIROBA_ROOT</key><string>$root</string>
    <key>HIROBA_PORT</key><string>$port</string>
  </dict>
  <key>WorkingDirectory</key><string>$app</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$app/serve.log</string>
  <key>StandardErrorPath</key><string>$app/serve.log</string>
</dict>
</plist>
PLIST

  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  # bootout returns before launchd has removed the old job, and a bootstrap before that fails with
  # "Bootstrap failed: 5: Input/output error": wait until the job is gone (up to 10 s), then retry a few times.
  for _ in $(seq 1 50); do
    launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1 || break
    sleep 0.2
  done
  tries=0
  until launchctl bootstrap "gui/$(id -u)" "$plist"; do
    tries=$((tries + 1))
    if [ "$tries" -ge 5 ]; then
      echo "hiroba: launchctl bootstrap kept failing; the hub isn't running. See $app/serve.log" >&2
      exit 1
    fi
    sleep 1
  done
  ip=$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo 127.0.0.1)
  echo "hiroba: http://$ip:$port  (root $root, log $app/serve.log)"
  echo "First request from another device: allow the macOS prompts (Documents folder, Local Network) for python."
}

case "$(uname -s)" in
  Darwin) install_macos ;;
  Linux) install_linux ;;
  *) echo "unsupported system $(uname -s): run serve.py under your own service manager" >&2; exit 1 ;;
esac
