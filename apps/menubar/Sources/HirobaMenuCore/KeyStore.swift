import CryptoKit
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
        var u = url.trimmingCharacters(in: .whitespacesAndNewlines)  // Python's strip()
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

    /// The Keychain's key for an account, or nil. Gives up after `timeout` seconds (a Keychain that hangs must not hold
    /// the menu): the key is a few bytes, so the pipe never fills before `security` exits.
    public static func keychain(_ account: String, timeout: TimeInterval = 2) -> String? {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/security")
        p.arguments = keychainArguments(account)
        let out = Pipe()
        p.standardOutput = out
        p.standardError = FileHandle.nullDevice
        let done = DispatchSemaphore(value: 0)
        p.terminationHandler = { _ in done.signal() }
        do {
            try p.run()
        } catch {
            return nil
        }
        guard done.wait(timeout: .now() + timeout) == .success else {
            p.terminate()
            return nil
        }
        let data = out.fileHandleForReading.readDataToEndOfFile()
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

    /// The hub's local agent key, `<root>/.review/local-agent/key`, which only the hub's user can read; nil without one.
    public static func localKey(root: String) -> String? {
        let base = URL(fileURLWithPath: (root as NSString).expandingTildeInPath)
        let f = base.appendingPathComponent(".review/local-agent/key")
        guard let text = try? String(contentsOf: f, encoding: .utf8) else { return nil }
        let key = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return key.isEmpty ? nil : key
    }

    /// keystore.py's proof(): HMAC-SHA256 of the nonce under the local agent key.
    /// keystore.py's proof(): HMAC-SHA256 under the local agent key of the nonce and the port the hub was asked at, so
    /// a proof a squatter relays from the hub on another port never matches.
    public static func proof(key: String, nonce: String, port: Int) -> String {
        let mac = HMAC<SHA256>.authenticationCode(for: Data("hiroba local-agent proof v2\n\(nonce)\n\(port)".utf8),
                                                  using: SymmetricKey(data: Data(key.utf8)))
        return mac.map { String(format: "%02x", $0) }.joined()
    }

    private static var proofs: [String: (ok: Bool, at: Date)] = [:]

    /// Forget every proven listener, after a connection error: the next key goes only after a new proof.
    public static func forgetProofs() {
        lock.lock()
        proofs.removeAll()
        lock.unlock()
    }

    /// Whether a proven yes is held for this listener and key (for tests).
    public static func isProven(base: URL, key: String) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return proofs[base.absoluteString + " " + key]?.ok == true
    }

    /// Record an answer as if asked (for tests).
    public static func remember(base: URL, key: String, ok: Bool) {
        lock.lock()
        proofs[base.absoluteString + " " + key] = (ok, Date())
        lock.unlock()
    }

    /// Whether whatever answers at `base` holds the local key: GET /api/local-proof with a fresh nonce and no key,
    /// 2 s at most. Asked at every refresh; a no stands for a minute. Blocks: call it off the main actor.
    public static func proven(base: URL, key: String) -> Bool {
        let id = base.absoluteString + " " + key
        lock.lock()
        let hit = proofs[id]
        lock.unlock()
        // A no stands for a minute; a yes is never reused: every refresh proves again, as the hub may have stopped
        // and something else taken its port in between.
        if let hit, !hit.ok, Date().timeIntervalSince(hit.at) < 60 { return false }
        var bytes = [UInt8](repeating: 0, count: 16)
        _ = SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes)
        let nonce = bytes.map { String(format: "%02x", $0) }.joined()
        var req = URLRequest(url: base.appendingPathComponent("api/local-proof"), cachePolicy: .reloadIgnoringLocalCacheData,
                             timeoutInterval: 2)
        req.url = URL(string: req.url!.absoluteString + "?nonce=" + nonce)
        var got: String?
        let done = DispatchSemaphore(value: 0)
        // straight to the hub: no proxy, no redirect (a squatter could send the question on to the real hub)
        NoRedirect.session.dataTask(with: req) { data, resp, _ in
            if (resp as? HTTPURLResponse)?.statusCode == 200, let data,
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                got = obj["proof"] as? String
            }
            done.signal()
        }.resume()
        _ = done.wait(timeout: .now() + 3)
        let want = proof(key: key, nonce: nonce, port: base.port ?? (base.scheme == "https" ? 443 : 80))
        let ok = got.map { Data($0.utf8).count == Data(want.utf8).count
            && zip(Data($0.utf8), Data(want.utf8)).reduce(UInt8(0)) { $0 | ($1.0 ^ $1.1) } == 0 } ?? false
        lock.lock()
        proofs[id] = (ok, Date())
        lock.unlock()
        return ok
    }

    private static var cache: [String: (key: String?, at: Date)] = [:]

    private static let lock = NSLock()

    /// The stored key for a hub url: the Keychain, then the key file; asked at most once a minute per hub (the menu
    /// refreshes every 30 s). `HIROBA_KEYSTORE=off` leaves the Keychain out. It runs a program: call it off the main
    /// actor (the app loads its config in a detached task). The lock guards the cache only, never the program.
    public static func stored(url: String, config: URL,
                              environment: [String: String] = ProcessInfo.processInfo.environment) -> String? {
        let acct = account(url)
        lock.lock()
        let hit = cache[acct]
        lock.unlock()
        if let hit, Date().timeIntervalSince(hit.at) < 60 { return hit.key }
        let off = environment["HIROBA_KEYSTORE"]?.trimmingCharacters(in: .whitespaces).lowercased() == "off"
        let key = (off ? nil : keychain(acct)) ?? keyFile(beside: config, acct)
        lock.lock()
        cache[acct] = (key, Date())
        lock.unlock()
        return key
    }
}

/// A URLSession for this Mac's hub that uses no proxy and follows no redirect: a 3xx is the answer, never a new
/// request that could carry the key elsewhere.
public final class NoRedirect: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    public static let session: URLSession = {
        let c = URLSessionConfiguration.ephemeral
        c.connectionProxyDictionary = [:]
        return URLSession(configuration: c, delegate: NoRedirect(), delegateQueue: nil)
    }()

    public func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                           newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}
