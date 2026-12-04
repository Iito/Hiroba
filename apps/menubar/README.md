# Hiroba menu bar app

What waits for you on a Hiroba hub, from the macOS menu bar. See the main README, "The menu bar app (macOS)".

```bash
./install.sh           # build, install in ~/Applications, start
./install.sh --build   # build build/Hiroba Menu.app only
swift test             # the tests (config, the hub's summary, what the menu says)
```

- `Sources/HirobaMenuCore`: everything but the menu, Foundation only, so it is tested without a screen.
- `Sources/HirobaMenu`: the SwiftUI `MenuBarExtra`.
- `Tests/HirobaMenuCoreTests/summary.json`: a sample of the hub's `GET /api/summary`. `tests/test_hiroba.py` holds the
  hub to the same shape, so neither side changes it alone.

To point a build at another hub while trying it, run the binary with `HIROBA_CONFIG=/path/to/config.json`.
