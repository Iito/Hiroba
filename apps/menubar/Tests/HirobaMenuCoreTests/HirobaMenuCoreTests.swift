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

    func config(_ text: String?) throws -> HubConfig {
        let f = dir.appendingPathComponent("config.json")
        if let text { try text.write(to: f, atomically: true, encoding: .utf8) }
        return try HubConfig.load(from: f)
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

    func testEachRefusalSaysWhatToDo() throws {
        XCTAssertEqual(Client.decode(status: 401, body: Data()), .failure(.unauthorized))
        XCTAssertEqual(Client.decode(status: 403, body: Data()), .failure(.forbidden))
        XCTAssertEqual(Client.decode(status: 404, body: Data()), .failure(.tooOld))
        XCTAssertEqual(Client.decode(status: 500, body: Data()), .failure(.http(500)))
        XCTAssertEqual(Client.decode(status: 200, body: Data("nope".utf8)), .failure(.badReply))
        XCTAssertTrue(FetchError.unauthorized.description.contains("token"))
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
        // The menu bar at a glance: 2 working, 2 blocked + 1 waiting in a tab, 4 cards.
        XCTAssertEqual(MenuText.glance(.ok(s)).map(\.symbol), ["bolt.fill", "hand.raised.fill", "tray.full.fill"])
        XCTAssertEqual(MenuText.glance(.ok(s)).map(\.count), [2, 3, 4])
        XCTAssertEqual(MenuText.glanceText(.ok(s)), "2 sessions working, 3 sessions blocked on you, 4 cards waiting for you")
        XCTAssertNil(MenuText.symbol(.ok(s)))  // Hiroba's logo
    }

    func testSettingsHideACountFromTheMenuBarNotFromTheMenu() throws {
        let s = try sample()
        XCTAssertEqual(MenuText.glance(.ok(s), showing: [.working, .cards]).map(\.count), [2, 4])
        XCTAssertEqual(MenuText.glanceText(.ok(s), showing: [.blocked]), "3 sessions blocked on you")
        XCTAssertEqual(MenuText.glance(.ok(s), showing: []), [])
        // The menu keeps every count whatever the menu bar shows.
        let menu = MenuText.lines(.ok(s), host: "h").map(\.text)
        XCTAssertTrue(menu.contains("4 cards need you"))
        XCTAssertTrue(menu.contains { $0.contains("2 working") && $0.contains("2 blocked on you") })
        XCTAssertEqual(Set(GlanceKind.allCases.map(\.rawValue)), ["working", "blocked", "cards"])  // saved by these names
    }

    func testAQuietHubShowsNoBadge() throws {
        var s = try sample()
        s.inbox = .init(needYou: 0, go: 0, decisions: 0, drafts: 0, records: 0, findings: 0, reports: 0, older: 0)
        s.sessions = .init(live: 1, working: 1, idle: 0, waiting: 0, blocked: 0)
        s.listening = false
        s.hub.update = nil
        XCTAssertEqual(MenuText.glance(.ok(s)).map(\.symbol), ["bolt.fill"])  // zeros left out: one session working
        s.sessions.working = 0
        XCTAssertEqual(MenuText.glance(.ok(s)), [])  // a quiet hub is the bare logo
        XCTAssertNil(MenuText.symbol(.ok(s)))
        XCTAssertEqual(MenuText.lines(.ok(s), host: "h").map(\.text),
                       ["Hiroba v0.23.0 at h", "Nothing needs you", "1 live session", "No agent is listening"])
        XCTAssertEqual(MenuText.lines(.ok(s), host: "h").last?.kind, .warning)
    }

    func testAHubThatCantBeReadSaysWhy() {
        let lines = MenuText.lines(.failed(.tooOld), host: "jerry:8790")
        XCTAssertEqual(lines.map(\.text), ["Hiroba at jerry:8790", FetchError.tooOld.description])
        XCTAssertEqual(MenuText.glance(.failed(.tooOld)), [])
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
