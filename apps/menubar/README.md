# Hiroba menu bar app

What waits for you on a Hiroba hub, from the macOS menu bar. See the main README, "The menu bar app (macOS)".

```bash
./install.sh           # build, install in ~/Applications, start
./install.sh --build   # build build/Hiroba Menu.app only
swift test             # the tests (config, the hub's summary, what the menu says)
```

- `Sources/HirobaMenuCore`: everything but the menu, Foundation only, so it is tested without a screen.
- `Sources/HirobaMenu`: the SwiftUI `MenuBarExtra`, and `Logo.swift`, Hiroba's logo drawn as the menu bar icon.
- `AppIcon.png`: the app icon, the plugin's `.claude-plugin/icon.png` on the macOS icon grid. `install.sh` makes the
  `.icns` from it.
- `Tests/HirobaMenuCoreTests/summary.json`: a sample of the hub's `GET /api/summary`. `tests/test_hiroba.py` holds the
  hub to the same shape, so neither side changes it alone.

The key comes from where `board.py pair` keeps it: the login Keychain (service `dev.hiroba.agent-key`, the hub url as
the account), read through `/usr/bin/security` so it never asks for the Keychain password, else `agent-keys.json`
beside the config, else a `token` left in the config file (`HIROBA_TOKEN` first, as everywhere). See
`Sources/HirobaMenuCore/KeyStore.swift`.

Links (Open Inbox, Open Sessions, Settings → More…) open at `web_url` in the same config file when it is set, say
`"web_url": "https://inbox.example.com"` for a hub behind an HTTPS proxy, where the browser's sign-in and passkeys
are; the counts still come from `url`. Without it they open at `url`.

With `"https_only": true` in that file (written by `board.py` and the hooks when the hub serves the key only over
HTTPS, or by hand), the app never sends the key to a plain `http://` url on another machine: it shows why instead.

To point a build at another hub while trying it, run the binary with `HIROBA_CONFIG=/path/to/config.json`.
