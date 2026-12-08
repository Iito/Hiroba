import Foundation

/// This Mac's agent key for a hub, where `board.py pair` keeps it (skills/hiroba/server/keystore.py): the login
/// Keychain, a generic password with service `dev.hiroba.agent-key` and the hub's url as the account, else
/// `agent-keys.json` beside the config file when the key was kept there with `--key-file`.
///
/// The Keychain is read through /usr/bin/security, not the Security framework: the item trusts /usr/bin/security, the
/// program that created it, so that read never asks; this app reading it natively would show a prompt.
public enum KeyStore {
    public static let service = "dev.hiroba.agent-key"

    /// keystore.py's account(): the url with its scheme and host in lower case and no trailing slash.
    public static func account(_ url: String) -> String {
        var u = url.trimmingCharacters(in: .whitespaces)
        while u.hasSuffix("/") { u.removeLast() }
        guard let at = u.range(of: "://") else { return u }
        let scheme = u[..<at.lowerBound].lowercased()
        let rest = u[at.upperBound...]
        let cut = rest.firstIndex(of: "/") ?? rest.endIndex
        return scheme + "://" + rest[..<cut].lowercased() + rest[cut...]
    }

    /// The arguments for /usr/bin/security that print the key for an account, and nothing else, on stdout.
    public static func keychainArguments(_ account: String) -> [String] {
        ["find-generic-password", "-s", service, "-a", account, "-w"]
    }

    /// The Keychain's key for an account, or nil.
    public static func keychain(_ account: String) -> String? {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/security")
        p.arguments = keychainArguments(account)
        let out = Pipe()
        p.standardOutput = out
        p.standardError = FileHandle.nullDevice
        do {
            try p.run()
        } catch {
            return nil
        }
        let data = out.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        guard p.terminationStatus == 0 else { return nil }
        let key = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        return key.isEmpty ? nil : key
    }

    /// The key file's key for an account, or nil.
    public static func keyFile(beside config: URL, _ account: String) -> String? {
        let f = config.deletingLastPathComponent().appendingPathComponent("agent-keys.json")
        guard let data = try? Data(contentsOf: f),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let keys = obj["keys"] as? [String: Any], let key = keys[account] as? String, !key.isEmpty
        else { return nil }
        return key
    }

    private static var cache: [String: (key: String?, at: Date)] = [:]
    private static let lock = NSLock()

    /// The stored key for a hub url: the Keychain, then the key file; asked at most once a minute per hub (the menu
    /// refreshes every 30 s). `HIROBA_KEYSTORE=off` leaves the Keychain out.
    public static func stored(url: String, config: URL,
                              environment: [String: String] = ProcessInfo.processInfo.environment) -> String? {
        let acct = account(url)
        lock.lock()
        defer { lock.unlock() }
        if let hit = cache[acct], Date().timeIntervalSince(hit.at) < 60 { return hit.key }
        let off = environment["HIROBA_KEYSTORE"]?.trimmingCharacters(in: .whitespaces).lowercased() == "off"
        let key = (off ? nil : keychain(acct)) ?? keyFile(beside: config, acct)
        cache[acct] = (key, Date())
        return key
    }
}
