import Foundation

/// Where the hub is and the key to ask it with, from the file `board.py` reads: `~/.config/hiroba/config.json`
/// (or `HIROBA_CONFIG`). `url` and `token` for a hub on another machine; `port` for one on this Mac.
public struct HubConfig: Equatable {
    public var url: URL
    public var token: String
    /// A hub on this Mac: the menu may start, stop and restart it.
    public var local: Bool

    public init(url: URL, token: String, local: Bool) {
        self.url = url
        self.token = token
        self.local = local
    }

    public static func path(environment: [String: String] = ProcessInfo.processInfo.environment) -> URL {
        if let p = environment["HIROBA_CONFIG"], !p.isEmpty {
            return URL(fileURLWithPath: (p as NSString).expandingTildeInPath)
        }
        return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/hiroba/config.json")
    }

    /// The config, or this Mac's hub on its default port when the file is missing, empty or not a JSON object
    /// (as `board.py` reads it). Only an unusable `url` is an error.
    public static func load(from file: URL) throws -> HubConfig {
        var obj: [String: Any] = [:]
        if let data = try? Data(contentsOf: file), !data.isEmpty,
           let parsed = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            obj = parsed
        }
        let token = (obj["token"] as? String) ?? ""
        if let raw = (obj["url"] as? String)?.trimmingCharacters(in: .whitespaces), !raw.isEmpty {
            let trimmed = raw.hasSuffix("/") ? String(raw.dropLast()) : raw
            guard let url = URL(string: trimmed), let scheme = url.scheme?.lowercased(),
                  scheme == "http" || scheme == "https", url.host != nil else {
                throw ConfigError.badURL(raw)
            }
            return HubConfig(url: url, token: token, local: isLoopback(url.host ?? ""))
        }
        let port = (obj["port"] as? Int) ?? Int((obj["port"] as? String) ?? "") ?? 8790
        return HubConfig(url: URL(string: "http://127.0.0.1:\(port)")!, token: token, local: true)
    }

    static func isLoopback(_ host: String) -> Bool {
        ["127.0.0.1", "localhost", "::1", "[::1]"].contains(host.lowercased())
    }
}

public enum ConfigError: Error, Equatable, CustomStringConvertible {
    case badURL(String)

    public var description: String {
        switch self {
        case .badURL(let u): return "The hub address in the config isn't an http(s) URL: \(u)"
        }
    }
}
