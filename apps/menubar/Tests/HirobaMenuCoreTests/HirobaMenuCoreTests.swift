import Foundation
import XCTest
@testable import HirobaMenuCore

final class HirobaMenuCoreTests: XCTestCase {
    var dir: URL!

    override func setUpWithError() throws {
        dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: dir)
    }

    /// The config as the app reads it, with no environment and an empty Keychain unless a test passes one: no test
    /// ever reads this Mac's real Keychain.
    func config(_ text: String?, environment: [String: String] = [:], stored: @escaping (String) -> String? = { _ in nil },
                prove: @escaping (URL, String) -> Bool = { _, _ in true }) throws -> HubConfig {
        let f = dir.appendingPathComponent("config.json")
        if let text { try text.write(to: f, atomically: true, encoding: .utf8) }
        // the drafts folder is the test's own: never this Mac's ~/Documents/drafts and its local agent key
        return try HubConfig.load(from: f, environment: ["HIROBA_ROOT": dir.path].merging(environment) { $1 }, stored: stored,
                                  prove: prove)
    }

    func sample() throws -> Summary {
        let url = try XCTUnwrap(Bundle.module.url(forResource: "summary", withExtension: "json"))
        return try JSONDecoder().decode(Summary.self, from: Data(contentsOf: url))
    }

    // MARK: config

    func testARemoteHubComesFromUrlAndToken() throws {
        let c = try config(#"{"url": "http://192.168.11.33:8790/", "token": "k"}"#)
        XCTAssertEqual(c, HubConfig(url: URL(string: "http://192.168.11.33:8790")!, token: "k", local: false))
    }

    func testTheKeyComesFromTheEnvironmentThenTheKeychainThenTheConfigFile() throws {
        var asked: [String] = []
        let keychain: (String) -> String? = { asked.append($0); return "kc" }
        let text = #"{"url": "http://Jerry.Local:8790/", "token": "old"}"#
        XCTAssertEqual(try config(text, stored: keychain).token, "kc")
        XCTAssertEqual(asked, ["http://Jerry.Local:8790"])
        XCTAssertEqual(KeyStore.account(asked[0]), "http://jerry.local:8790")  // the account board.py pair wrote
        XCTAssertEqual(try config(text, environment: ["HIROBA_TOKEN": "env"], stored: keychain).token, "env")
        XCTAssertEqual(try config(text).token, "old")  // nothing kept: a token left in config.json, as before 0.24.0
        // This Mac's own hub: its local agent key, never the Keychain; a token left in the file until there is one.
        asked = []
        // no local key to prove with: no key at all (the config's token is the hub's own shared token here)
        XCTAssertEqual(try config(#"{"port": 8790, "token": "hub-shared"}"#, stored: keychain).token, "")
        XCTAssertEqual(try config(#"{"port": 8790}"#, environment: ["HIROBA_TOKEN": "env"], stored: keychain).token, "env")
        let lk = dir.appendingPathComponent(".review/local-agent")
        try FileManager.default.createDirectory(at: lk, withIntermediateDirectories: true)
        try "lk-1\n".write(to: lk.appendingPathComponent("key"), atomically: true, encoding: .utf8)
        XCTAssertEqual(try config(#"{"port": 8790, "token": "hub-shared"}"#, stored: keychain).token, "lk-1")
        XCTAssertEqual(try config(#"{"url": "http://127.0.0.1:8790"}"#, stored: keychain).token, "lk-1")
        XCTAssertEqual(try config(#"{"url": "http://127.0.0.1.evil.example:8790"}"#, stored: keychain).token, "kc")
        XCTAssertEqual(asked, ["http://127.0.0.1.evil.example:8790"])
        // A loopback url goes to 127.0.0.1, and the local key only to a listener that proved it holds it.
        var proved: [String] = []
        let c = try config(#"{"url": "http://localhost:8790", "token": "hub-shared"}"#, stored: { _ in nil },
                           prove: { base, _ in proved.append(base.absoluteString); return false })
        XCTAssertEqual(c.url.absoluteString, "http://127.0.0.1:8790")
        XCTAssertEqual(c.token, "")  // no proof, no key: not the local key, not the config's token
        XCTAssertEqual(try config(#"{"url": "http://localhost:8790"}"#, environment: ["HIROBA_TOKEN": "env"],
                                  prove: { _, _ in false }).token, "")
        XCTAssertEqual(proved, ["http://127.0.0.1:8790"])
    }

    func testAConnectionErrorForgetsTheProofAndThisMacsHubIsReachedWithNoProxy() async {
        let base = URL(string: "http://127.0.0.1:9")!
        KeyStore.remember(base: base, key: "k", ok: true)
        XCTAssertTrue(KeyStore.isProven(base: base, key: "k"))
        let r = await Client.fetch(HubConfig(url: base, token: "k", local: true))
        guard case .failure(.unreachable) = r else { return XCTFail("\(r)") }
        XCTAssertFalse(KeyStore.isProven(base: base, key: "k"))  // asked again before the next key
        XCTAssertEqual(Client.direct.configuration.connectionProxyDictionary?.count, 0)
        // and a yes is never reused, error or not: the listener is asked again (here nobody answers)
        KeyStore.remember(base: base, key: "k", ok: true)
        XCTAssertFalse(KeyStore.proven(base: base, key: "k"))
    }

    /// A one-request-at-a-time HTTP listener on 127.0.0.1 answering `reply(path)`; its port.
    func serve(_ reply: @escaping (_ path: String, _ port: Int) -> String) -> Int {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        var yes: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, socklen_t(MemoryLayout<Int32>.size))
        var addr = sockaddr_in()
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        addr.sin_port = 0
        _ = withUnsafePointer(to: &addr) { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) } }
        Darwin.listen(fd, 8)
        var len = socklen_t(MemoryLayout<sockaddr_in>.size)
        _ = withUnsafeMutablePointer(to: &addr) { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { getsockname(fd, $0, &len) } }
        let port = Int(UInt16(bigEndian: addr.sin_port))
        addTeardownBlock { close(fd) }
        Thread.detachNewThread {
            while true {
                let c = accept(fd, nil, nil)
                if c < 0 { return }
                var buf = [UInt8](repeating: 0, count: 4096)
                let n = read(c, &buf, buf.count)
                let line = String(decoding: buf.prefix(max(n, 0)), as: UTF8.self).split(separator: " ")
                let out = Array(reply(line.count > 1 ? String(line[1]) : "/", port).utf8)
                _ = out.withUnsafeBytes { write(c, $0.baseAddress, out.count) }
                close(c)
            }
        }
        return port
    }

    func testAProofRelayedOrRedirectedFromTheHubOnAnotherPortIsNotProven() {
        let key = String(repeating: "k", count: 64)
        func answer(_ path: String, forPort port: Int) -> String {
            let nonce = URLComponents(string: path)?.queryItems?.first { $0.name == "nonce" }?.value ?? ""
            let body = "{\"proof\": \"\(KeyStore.proof(key: key, nonce: nonce, port: port))\"}"
            return "HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: \(body.utf8.count)\r\n\r\n\(body)"
        }
        let hub = serve { path, port in answer(path, forPort: port) }
        let relay = serve { path, _ in answer(path, forPort: hub) }  // the hub's answer, for the hub's own port
        let followed = NSLock()
        var targetHits = 0
        let target = serve { path, port in followed.lock(); targetHits += 1; followed.unlock(); return answer(path, forPort: port) }
        let redirect = serve { path, _ in "HTTP/1.0 302 Found\r\nLocation: http://127.0.0.1:\(target)\(path)\r\nContent-Length: 0\r\n\r\n" }
        XCTAssertTrue(KeyStore.proven(base: URL(string: "http://127.0.0.1:\(hub)")!, key: key))
        XCTAssertFalse(KeyStore.proven(base: URL(string: "http://127.0.0.1:\(relay)")!, key: key))
        XCTAssertFalse(KeyStore.proven(base: URL(string: "http://127.0.0.1:\(redirect)")!, key: key))
        followed.lock()
        XCTAssertEqual(targetHits, 0)  // the redirect was not followed at all
        followed.unlock()
        XCTAssertEqual(Client.direct, NoRedirect.session)  // the summary of this Mac's hub goes the same way
    }

    func testTheLoopbackSetAndTheProofAgreeWithKeystorePy() {
        for h in ["localhost", "LOCALHOST", "hub.localhost", "127.0.0.1", "127.1.2.3", "::1", "[::1]"] {
            XCTAssertTrue(HubConfig.isLoopback(h), h)
        }
        for h in ["127.0.0.1.evil.example", "jerry.local", "192.168.1.2", "127.0.0", "localhost.evil.example", ""] {
            XCTAssertFalse(HubConfig.isLoopback(h), h)
        }
        XCTAssertEqual(HubConfig.pinned(URL(string: "http://[::1]:8790/x")!).absoluteString, "http://127.0.0.1:8790/x")
        // keystore.proof("lk-1", "0123456789abcdef" * 2, 8790), computed in Python
        XCTAssertEqual(KeyStore.proof(key: "lk-1", nonce: "0123456789abcdef0123456789abcdef", port: 8790),
                       "0be4c231c07cd909af6e616004e61fdace34fc52421d9f3799fce1db74465e6d")
        XCTAssertFalse(KeyStore.proven(base: URL(string: "http://127.0.0.1:9")!, key: "k"))  // nobody there
    }

    func testTheKeychainIsReadThroughSecurityWithTheKeyOnStdoutOnly() throws {
        XCTAssertEqual(KeyStore.keychainArguments("http://h:8790"),
                       ["find-generic-password", "-s", "dev.hiroba.agent-key", "-a", "http://h:8790", "-w"])
        XCTAssertEqual(KeyStore.account("HTTPS://Inbox.Example.com/Hub/"), "https://inbox.example.com/Hub")
        XCTAssertEqual(KeyStore.account(" http://h:1/\n"), "http://h:1")  // trimmed like Python's strip()
        // With HIROBA_KEYSTORE=off the Keychain is left alone and the key file beside the config answers.
        let f = dir.appendingPathComponent("config.json")
        try #"{"keys": {"http://kf.test:8790": "kf"}}"#.write(to: dir.appendingPathComponent("agent-keys.json"), atomically: true, encoding: .utf8)
        XCTAssertEqual(KeyStore.stored(url: "http://KF.test:8790/", config: f, environment: ["HIROBA_KEYSTORE": "off"]), "kf")
        XCTAssertNil(KeyStore.stored(url: "http://other.test:8790", config: f, environment: ["HIROBA_KEYSTORE": "off"]))
    }

    func testPagesOpenAtWebUrlWhileAgentsKeepUrl() throws {
        let c = try config(#"{"url": "http://192.168.11.33:8790", "web_url": "https://inbox.example.com/", "token": "k"}"#)
        XCTAssertEqual(c.url, URL(string: "http://192.168.11.33:8790")!)  // the summary, with the key
        XCTAssertEqual(c.pages, URL(string: "https://inbox.example.com")!)
        XCTAssertEqual(Client.request(c).url?.host, "192.168.11.33")
        XCTAssertEqual(try config(#"{"url": "http://h:8790"}"#).pages, URL(string: "http://h:8790")!)  // none: url
        XCTAssertEqual(try config(#"{"web_url": "https://hub.local"}"#).pages, URL(string: "https://hub.local")!)
        XCTAssertThrowsError(try config(#"{"url": "http://h", "web_url": "javascript:alert(1)"}"#)) {
            XCTAssertEqual($0 as? ConfigError, .badURL("web_url", "javascript:alert(1)"))
        }
    }

    func testNoUsableConfigMeansThisMacsHubLikeBoardPy() throws {
        let here = HubConfig(url: URL(string: "http://127.0.0.1:8790")!, token: "", local: true)
        for text in [nil, "", "{}", "[]", "null", "{not json"] as [String?] {
            XCTAssertEqual(try config(text), here, "\(String(describing: text))")
        }
        XCTAssertEqual(try config(#"{"port": 8800}"#).url, URL(string: "http://127.0.0.1:8800")!)
        XCTAssertTrue(try config(#"{"url": "http://localhost:8790"}"#).local)
    }

    func testAUrlThatIsntHttpIsAnError() {
        for bad in ["file:///etc/passwd", "javascript:alert(1)", "192.168.11.33:8790", "http://"] {
            XCTAssertThrowsError(try config(#"{"url": "\#(bad)"}"#), bad)
        }
    }

    func testTheConfigPathFollowsHirobaConfig() {
        XCTAssertEqual(HubConfig.path(environment: ["HIROBA_CONFIG": "/tmp/x.json"]).path, "/tmp/x.json")
        XCTAssertTrue(HubConfig.path(environment: [:]).path.hasSuffix("/.config/hiroba/config.json"))
    }

    // MARK: client

    func testTheKeyGoesInTheHeaderNeverTheUrl() {
        let r = Client.request(HubConfig(url: URL(string: "http://h:8790")!, token: "secret-abc", local: false))
        XCTAssertEqual(r.url?.absoluteString, "http://h:8790/api/summary")
        XCTAssertEqual(r.value(forHTTPHeaderField: "Authorization"), "Bearer secret-abc")
        XCTAssertNil(Client.request(HubConfig(url: URL(string: "http://h")!, token: "", local: false))
            .value(forHTTPHeaderField: "Authorization"))
    }

    func testAKeyMarkedHttpsOnlyNeverGoesToAPlainUrlOnAnotherMachine() async throws {
        let marked = try config(#"{"url": "http://192.168.11.33:8790", "token": "secret-abc", "https_only": true}"#)
        XCTAssertTrue(marked.httpsOnly)
        XCTAssertNotNil(marked.clearKeyProblem)
        XCTAssertFalse(marked.clearKeyProblem!.contains("secret"))
        // Refused before any request: a session whose every request is recorded (and fails) sees none.
        let conf = URLSessionConfiguration.ephemeral
        conf.protocolClasses = [Recorder.self]
        Recorder.seen = []
        guard case .failure(.config(let why)) = await Client.fetch(marked, session: URLSession(configuration: conf)) else {
            return XCTFail("a key marked https_only was sent to a plain http url")
        }
        XCTAssertTrue(why.contains("https"))
        XCTAssertEqual(Recorder.seen, [])
        XCTAssertNil(try config(#"{"url": "https://hub.example.jp", "token": "k", "https_only": true}"#).clearKeyProblem)
        XCTAssertNil(try config(#"{"url": "http://127.0.0.1:8790", "token": "k", "https_only": true}"#).clearKeyProblem)
        XCTAssertNil(try config(#"{"port": 8790, "token": "k", "https_only": true}"#).clearKeyProblem)
        // Not marked (or not JSON true): as before.
        XCTAssertNil(try config(#"{"url": "http://192.168.11.33:8790", "token": "k"}"#).clearKeyProblem)
        XCTAssertNil(try config(#"{"url": "http://192.168.11.33:8790", "token": "k", "https_only": 1}"#).clearKeyProblem)
    }

    func testEachRefusalSaysWhatToDo() throws {
        XCTAssertEqual(Client.decode(status: 401, body: Data()), .failure(.unauthorized))
        XCTAssertEqual(Client.decode(status: 403, body: Data()), .failure(.forbidden))
        XCTAssertEqual(Client.decode(status: 404, body: Data()), .failure(.tooOld))
        XCTAssertEqual(Client.decode(status: 500, body: Data()), .failure(.http(500)))
        XCTAssertEqual(Client.decode(status: 200, body: Data("nope".utf8)), .failure(.badReply))
        XCTAssertTrue(FetchError.unauthorized.description.contains("board.py key status"))
        XCTAssertFalse(FetchError.unauthorized.description.contains("secret"))
        let body = try Data(contentsOf: XCTUnwrap(Bundle.module.url(forResource: "summary", withExtension: "json")))
        XCTAssertEqual(Client.decode(status: 200, body: body), .success(try sample()))
    }

    // MARK: menu

    func testTheMenuSaysWhatWaitsAndEveryCountOpensTheInbox() throws {
        let s = try sample()
        let lines = MenuText.lines(.ok(s), host: "jerry:8790")
        XCTAssertEqual(lines.map(\.text), [
            "Hiroba v0.23.0 at jerry:8790",
            "Update available: v0.23.1",
            "4 cards need you",
            "    1 prod go",
            "    2 decisions",
            "    1 findings card",
            "3 older cards still pending",
            "5 live sessions · 2 working · 2 blocked on you · 1 waiting in a tab",
            "An agent is listening",
        ])
        XCTAssertEqual(lines.filter(\.opensInbox).count, 5)
        // The menu bar: one total of the cards waiting, not each kind, and no session counts.
        XCTAssertEqual(MenuText.badge(.ok(s)), 4)
        XCTAssertEqual(MenuText.badgeText(.ok(s)), "Hiroba: 4 cards waiting for you")
        XCTAssertNil(MenuText.symbol(.ok(s)))  // Hiroba's logo
    }

    func testAQuietHubShowsNoBadge() throws {
        var s = try sample()
        s.inbox = .init(needYou: 0, go: 0, decisions: 0, drafts: 0, records: 0, findings: 0, reports: 0, older: 0)
        s.sessions = .init(live: 1, working: 1, idle: 0, waiting: 0, blocked: 0)
        s.listening = false
        s.hub.update = nil
        XCTAssertNil(MenuText.badge(.ok(s)))  // a quiet hub is the bare logo, whatever the sessions do
        XCTAssertEqual(MenuText.badgeText(.ok(s)), "Hiroba: nothing waits for you")
        s.sessions.working = 0
        XCTAssertNil(MenuText.symbol(.ok(s)))
        XCTAssertEqual(MenuText.lines(.ok(s), host: "h").map(\.text),
                       ["Hiroba v0.23.0 at h", "Nothing needs you", "1 live session", "No agent is listening"])
        XCTAssertEqual(MenuText.lines(.ok(s), host: "h").last?.kind, .warning)
    }

    func testAHubThatCantBeReadSaysWhy() {
        let lines = MenuText.lines(.failed(.tooOld), host: "jerry:8790")
        XCTAssertEqual(lines.map(\.text), ["Hiroba at jerry:8790", FetchError.tooOld.description])
        XCTAssertNil(MenuText.badge(.failed(.tooOld)))
        XCTAssertEqual(MenuText.symbol(.failed(.tooOld)), "exclamationmark.triangle")
    }

    func testPlurals() {
        XCTAssertEqual(MenuText.count(1, "message to send"), "1 message to send")
        XCTAssertEqual(MenuText.count(2, "message to send"), "2 messages to send")
        XCTAssertEqual(MenuText.count(2, "report with questions"), "2 reports with questions")
        XCTAssertEqual(MenuText.count(3, "record to acknowledge"), "3 records to acknowledge")
        XCTAssertEqual(MenuText.count(2, "findings card"), "2 findings cards")
    }

    // MARK: a hub on this Mac

    func testLaunchctlArgumentsNameOnlyTheHubsOwnAgent() {
        let h = LocalHub(home: URL(fileURLWithPath: "/Users/u"), uid: 501)
        XCTAssertEqual(h.arguments(.start), ["bootstrap", "gui/501", "/Users/u/Library/LaunchAgents/dev.hiroba.plist"])
        XCTAssertEqual(h.arguments(.stop), ["bootout", "gui/501/dev.hiroba"])
        XCTAssertEqual(h.arguments(.restart), ["kickstart", "-k", "gui/501/dev.hiroba"])
        XCTAssertEqual(h.log.path, "/Users/u/.local/share/hiroba/serve.log")
        XCTAssertFalse(LocalHub(home: dir).installed)
    }
}

/// Records each request a URLSession would send, and fails it: nothing leaves the machine.
final class Recorder: URLProtocol {
    nonisolated(unsafe) static var seen: [String] = []
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        Recorder.seen.append(request.url?.absoluteString ?? "")
        client?.urlProtocol(self, didFailWithError: URLError(.cannotConnectToHost))
    }
    override func stopLoading() {}
}
