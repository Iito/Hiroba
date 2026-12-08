import Foundation

/// Where the hub is and the key to ask it with, as `board.py` finds them: `~/.config/hiroba/config.json` (or
/// `HIROBA_CONFIG`), `url` for a hub on another machine, `port` for one on this Mac. The key: `HIROBA_TOKEN`, else for a
/// `url` the one `board.py pair` kept in the Keychain (KeyStore), else a `token` left in the config file. `web_url`, which
/// only this app reads, is where the browser opens the hub's pages, when that isn't `url`: the name behind an HTTPS
/// proxy, say, where the passkeys and the sign-in are, while agents keep the LAN address.
public struct HubConfig: Equatable {
    public var url: URL
    public var token: String
    /// A hub on this Mac: the menu may start, stop and restart it.
    public var local: Bool
    /// `web_url`, if set.
    public var web: URL?

    public init(url: URL, token: String, local: Bool, web: URL? = nil) {
        self.url = url
        self.token = token
        self.local = local
        self.web = web
    }

    /// Where Open Inbox, Open Sessions and More… go: `web_url`, else the agents' `url`. Never sent the token.
    public var pages: URL { web ?? url }

    public static func path(environment: [String: String] = ProcessInfo.processInfo.environment) -> URL {
        if let p = environment["HIROBA_CONFIG"], !p.isEmpty {
            return URL(fileURLWithPath: (p as NSString).expandingTildeInPath)
        }
        return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/hiroba/config.json")
    }

    /// The config, or this Mac's hub on its default port when the file is missing, empty or not a JSON object
    /// (as `board.py` reads it). Only an unusable `url` is an error.
    /// `stored` finds the key kept for a hub url (KeyStore.stored by default; tests pass their own).
    public static func load(from file: URL, environment: [String: String] = ProcessInfo.processInfo.environment,
                            stored: ((String) -> String?)? = nil) throws -> HubConfig {
        var obj: [String: Any] = [:]
        if let data = try? Data(contentsOf: file), !data.isEmpty,
           let parsed = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            obj = parsed
        }
        let legacy = (obj["token"] as? String) ?? ""
        let env = environment["HIROBA_TOKEN"] ?? ""
        let web = try httpURL(obj["web_url"], key: "web_url")
        // The hub on this Mac (no url, or a loopback one): the local agent key it keeps, read at every refresh, so a
        // rotation is picked up. A hub elsewhere: the key `board.py pair` kept.
        let local = { KeyStore.localKey(root: (environment["HIROBA_ROOT"].flatMap { $0.isEmpty ? nil : $0 })
                                             ?? (obj["root"] as? String) ?? "~/Documents/drafts") }
        if let url = try httpURL(obj["url"], key: "url") {
            let here = isLoopback(url.host ?? "")
            let find = stored ?? { KeyStore.stored(url: $0, config: file, environment: environment) }
            let token = !env.isEmpty ? env : ((here ? local() : nil) ?? find(url.absoluteString) ?? legacy)
            return HubConfig(url: url, token: token, local: here, web: web)
        }
        let port = (obj["port"] as? Int) ?? Int((obj["port"] as? String) ?? "") ?? 8790
        return HubConfig(url: URL(string: "http://127.0.0.1:\(port)")!, token: !env.isEmpty ? env : (local() ?? legacy),
                         local: true, web: web)
    }

    /// An http(s) URL with a host, its trailing slash dropped; nil when the key is missing or empty.
    static func httpURL(_ value: Any?, key: String) throws -> URL? {
        guard let raw = (value as? String)?.trimmingCharacters(in: .whitespaces), !raw.isEmpty else { return nil }
        let trimmed = raw.hasSuffix("/") ? String(raw.dropLast()) : raw
        guard let url = URL(string: trimmed), let scheme = url.scheme?.lowercased(),
              scheme == "http" || scheme == "https", url.host != nil else {
            throw ConfigError.badURL(key, raw)
        }
        return url
    }

    static func isLoopback(_ host: String) -> Bool {
        ["127.0.0.1", "localhost", "::1", "[::1]"].contains(host.lowercased())
    }
}

public enum ConfigError: Error, Equatable, CustomStringConvertible {
    case badURL(String, String)

    public var description: String {
        switch self {
        case .badURL(let key, let u): return "\(key) in the config isn't an http(s) URL: \(u)"
        }
    }
}
