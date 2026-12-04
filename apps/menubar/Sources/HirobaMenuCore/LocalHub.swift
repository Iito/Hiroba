import Foundation

/// A hub `install.sh` set up on this Mac: the LaunchAgent `dev.hiroba` and its log. The menu offers Start, Stop,
/// Restart and Open log only when the hub it reads is on this Mac and that LaunchAgent exists.
public struct LocalHub {
    public static let label = "dev.hiroba"
    public let home: URL
    public let uid: uid_t

    public init(home: URL = FileManager.default.homeDirectoryForCurrentUser, uid: uid_t = getuid()) {
        self.home = home
        self.uid = uid
    }

    public var plist: URL { home.appendingPathComponent("Library/LaunchAgents/\(Self.label).plist") }
    public var log: URL { home.appendingPathComponent(".local/share/hiroba/serve.log") }
    public var installed: Bool { FileManager.default.fileExists(atPath: plist.path) }

    public enum Action: String, CaseIterable { case start, stop, restart }

    /// The launchctl arguments for an action, run as /bin/launchctl with no shell in between.
    public func arguments(_ action: Action) -> [String] {
        let domain = "gui/\(uid)"
        switch action {
        case .start: return ["bootstrap", domain, plist.path]
        case .stop: return ["bootout", "\(domain)/\(Self.label)"]
        case .restart: return ["kickstart", "-k", "\(domain)/\(Self.label)"]
        }
    }

    @discardableResult
    public func run(_ action: Action) -> Int32 {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        p.arguments = arguments(action)
        do {
            try p.run()
            p.waitUntilExit()
            return p.terminationStatus
        } catch {
            return -1
        }
    }
}
