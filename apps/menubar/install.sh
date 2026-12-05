#!/bin/bash
# Build Hiroba's menu bar app from source and install it in ~/Applications.
#
#   apps/menubar/install.sh            build, install, and start it
#   apps/menubar/install.sh --build    build build/Hiroba Menu.app only
#
# Needs macOS 13 or later and Swift (Xcode, or the Command Line Tools). The app is signed ad hoc, not with a
# Developer ID: macOS asks once for Local Network access, and again after each rebuild, since to macOS a rebuilt
# app is a new one. It reads the hub from ~/.config/hiroba/config.json, as board.py does.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
name="Hiroba Menu"
app="$here/build/$name.app"
dest="$HOME/Applications/$name.app"
build_only=0
for a in "$@"; do
  case "$a" in
    --build) build_only=1 ;;
    -h|--help) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

[ "$(uname)" = Darwin ] || { echo "the menu bar app is for macOS" >&2; exit 1; }
command -v swift >/dev/null || { echo "needs Swift: install Xcode or the Command Line Tools (xcode-select --install)" >&2; exit 1; }
version="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' "$here/../../skills/hiroba/server/version.json")"

echo "building $name $version"
swift build --package-path "$here" -c release --product HirobaMenu
bin="$(swift build --package-path "$here" -c release --show-bin-path)/HirobaMenu"

rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp "$bin" "$app/Contents/MacOS/HirobaMenu"
# The app icon, from AppIcon.png (Hiroba's logo on the macOS icon grid, 1024 px): every size an .icns holds.
set_dir="$(mktemp -d)/AppIcon.iconset"
mkdir -p "$set_dir"
for s in 16 32 128 256 512; do
  sips -z "$s" "$s" "$here/AppIcon.png" --out "$set_dir/icon_${s}x${s}.png" >/dev/null
  sips -z $((s * 2)) $((s * 2)) "$here/AppIcon.png" --out "$set_dir/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$set_dir" -o "$app/Contents/Resources/AppIcon.icns"
rm -rf "$(dirname "$set_dir")"
cat > "$app/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>dev.hiroba.menubar</string>
  <key>CFBundleName</key><string>$name</string>
  <key>CFBundleDisplayName</key><string>$name</string>
  <key>CFBundleExecutable</key><string>HirobaMenu</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$version</string>
  <key>CFBundleVersion</key><string>$version</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSUIElement</key><true/>
  <key>NSLocalNetworkUsageDescription</key><string>Hiroba Menu reads your Hiroba hub on the local network to show what waits for you.</string>
</dict>
</plist>
EOF
codesign --force --sign - "$app"
echo "built $app"
[ "$build_only" = 1 ] && exit 0

# Quit a running copy before replacing it (by its bundle id, so nothing else is touched).
osascript -e 'tell application id "dev.hiroba.menubar" to quit' >/dev/null 2>&1 || true
mkdir -p "$HOME/Applications"
rm -rf "$dest"
cp -R "$app" "$dest"
open "$dest"
echo "installed $dest and started it: look for Hiroba's logo in the menu bar"
