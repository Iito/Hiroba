// swift-tools-version:5.9
// Hiroba's macOS menu bar app. Build and install with ./install.sh; test with `swift test`.
import PackageDescription

let package = Package(
    name: "HirobaMenu",
    platforms: [.macOS(.v13)],
    targets: [
        // Everything but the menu itself: the config, the hub's summary, what the menu says. Foundation only.
        .target(name: "HirobaMenuCore"),
        .executableTarget(name: "HirobaMenu", dependencies: ["HirobaMenuCore"]),
        // summary.json is a sample of the hub's /api/summary; tests/test_hiroba.py holds the hub to its shape.
        .testTarget(name: "HirobaMenuCoreTests", dependencies: ["HirobaMenuCore"], resources: [.copy("summary.json")]),
    ]
)
