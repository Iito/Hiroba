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
    /// `stored` finds the key kept for a hub url (KeyStore.stored by default; tests pass their own).
    public static func load(from file: URL, environment: [String: String] = ProcessInfo.processInfo.environment,
                            stored: ((String) -> String?)? = nil,
                            prove: ((URL, String) -> Bool)? = nil) throws -> HubConfig {
        var obj: [String: Any] = [:]
        if let data = try? Data(contentsOf: file), !data.isEmpty,
           let parsed = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            obj = parsed
        }
        let legacy = (obj["token"] as? String) ?? ""
        let env = environment["HIROBA_TOKEN"] ?? ""
        let web = try httpURL(obj["web_url"], key: "web_url")
        // JSON true only, as board.py reads it (a 1 isn't true)
        let strict = (obj["https_only"] as? NSNumber).map { CFGetTypeID($0) == CFBooleanGetTypeID() && $0.boolValue } ?? false
        // The hub on this Mac (no url, or a loopback one), reached at 127.0.0.1 where it listens, never ::1: a key goes
        // only to a listener that proved it holds the local agent key (KeyStore.proven), which a program on the hub's
        // port can't: the local key, or HIROBA_TOKEN when set. HIROBA_TOKEN unproven only when this Mac's user can't
        // read a local key (nothing to prove with). Never what pair kept, nor the config's token (the hub's own shared
        // token here). A hub elsewhere: HIROBA_TOKEN, what pair kept, the config's token.
        let check = prove ?? { KeyStore.proven(base: $0, key: $1) }
        let hereToken = { (base: URL) -> String in
            guard let key = KeyStore.localKey(root: (environment["HIROBA_ROOT"].flatMap { $0.isEmpty ? nil : $0 })
                                              ?? (obj["root"] as? String) ?? "~/Documents/drafts") else { return env }
            return check(base, key) ? (env.isEmpty ? key : env) : ""
        }
        if let given = try httpURL(obj["url"], key: "url") {
            if isLoopback(given.host ?? "") {
                let url = pinned(given)
                return HubConfig(url: url, token: hereToken(url), local: true, web: web, httpsOnly: strict)
            }
            let find = stored ?? { KeyStore.stored(url: $0, config: file, environment: environment) }
            return HubConfig(url: given, token: !env.isEmpty ? env : (find(given.absoluteString) ?? legacy), local: false,
                             web: web, httpsOnly: strict)
        }
        let port = (obj["port"] as? Int) ?? Int((obj["port"] as? String) ?? "") ?? 8790
        let url = URL(string: "http://127.0.0.1:\(port)")!
        return HubConfig(url: url, token: hereToken(url), local: true, web: web, httpsOnly: strict)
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

    /// keystore.py's loopback_host(): localhost, *.localhost, 127.x.x.x written as an address, ::1. The same set in
    /// every client; each sends to 127.0.0.1 instead.
    static func isLoopback(_ host: String) -> Bool {
        var h = host.lowercased()
        if h.hasSuffix(".") { h.removeLast() }
        h = h.trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        if h == "localhost" || h == "::1" || h.hasSuffix(".localhost") { return true }
        let parts = h.split(separator: ".", omittingEmptySubsequences: false)
        return parts.count == 4 && parts[0] == "127"
            && parts.allSatisfy { !$0.isEmpty && $0.count <= 3 && $0.allSatisfy(\.isASCII) && $0.allSatisfy(\.isNumber) }
    }

    /// A loopback url with its host made 127.0.0.1.
    static func pinned(_ url: URL) -> URL {
        guard var c = URLComponents(url: url, resolvingAgainstBaseURL: false) else { return url }
        c.host = "127.0.0.1"
        return c.url ?? url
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
