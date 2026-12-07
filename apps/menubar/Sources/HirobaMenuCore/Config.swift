import Foundation

/// Where the hub is and the key to ask it with, from the file `board.py` reads: `~/.config/hiroba/config.json`
/// (or `HIROBA_CONFIG`). `url` and `token` for a hub on another machine; `port` for one on this Mac. `web_url`, which
/// only this app reads, is where the browser opens the hub's pages, when that isn't `url`: the name behind an HTTPS
/// proxy, say, where the passkeys and the sign-in are, while agents keep the LAN address.
public struct HubConfig: Equatable {
    public var url: URL
    public var token: String
    /// A hub on this Mac: the menu may start, stop and restart it.
    public var local: Bool
    /// `web_url`, if set.
    public var web: URL?
    /// `"https_only": true`: the hub serves this key only over HTTPS (set by hand, or recorded by board.py and the
    /// hooks when the hub said so). The key then never goes to a plain http:// url on another machine.
    public var httpsOnly: Bool

    public init(url: URL, token: String, local: Bool, web: URL? = nil, httpsOnly: Bool = false) {
        self.url = url
        self.token = token
        self.local = local
        self.web = web
        self.httpsOnly = httpsOnly
    }

    /// Why the key may not go to `url`, or nil: marked HTTPS only, and a plain http:// url that isn't this Mac.
    public var clearKeyProblem: String? {
        guard httpsOnly, !token.isEmpty, url.scheme?.lowercased() != "https", !local else { return nil }
        return "The hub serves this Mac's key only over HTTPS (\"https_only\" in the config): set \"url\" to its https name"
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
    public static func load(from file: URL) throws -> HubConfig {
        var obj: [String: Any] = [:]
        if let data = try? Data(contentsOf: file), !data.isEmpty,
           let parsed = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            obj = parsed
        }
        let token = (obj["token"] as? String) ?? ""
        let web = try httpURL(obj["web_url"], key: "web_url")
        // JSON true only, as board.py reads it (a 1 isn't true)
        let strict = (obj["https_only"] as? NSNumber).map { CFGetTypeID($0) == CFBooleanGetTypeID() && $0.boolValue } ?? false
        if let url = try httpURL(obj["url"], key: "url") {
            return HubConfig(url: url, token: token, local: isLoopback(url.host ?? ""), web: web, httpsOnly: strict)
        }
        let port = (obj["port"] as? Int) ?? Int((obj["port"] as? String) ?? "") ?? 8790
        return HubConfig(url: URL(string: "http://127.0.0.1:\(port)")!, token: token, local: true, web: web, httpsOnly: strict)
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
