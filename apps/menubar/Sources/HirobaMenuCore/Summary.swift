import Foundation

/// The hub's `GET /api/summary`: counts only, never a card's text or title.
public struct Summary: Codable, Equatable {
    public struct Hub: Codable, Equatable {
        public struct Update: Codable, Equatable {
            public var channel: String
            public var available: Bool
            public var to: String
        }
        public var version: String
        public var dev: Bool
        public var update: Update?
    }
    public struct Inbox: Codable, Equatable {
        public var needYou: Int
        public var go: Int
        public var decisions: Int
        public var drafts: Int
        public var records: Int
        public var findings: Int
        public var reports: Int
        public var older: Int

        enum CodingKeys: String, CodingKey {
            case needYou = "need_you", go, decisions, drafts, records, findings, reports, older
        }
    }
    public struct Sessions: Codable, Equatable {
        public var live: Int
        public var working: Int
        public var idle: Int
        public var waiting: Int
        public var blocked: Int
    }
    public var hub: Hub
    public var inbox: Inbox
    public var sessions: Sessions
    public var listening: Bool
}

/// What the menu shows for one state of the hub: the counts in the menu bar and the lines under it. Kept apart from the
/// SwiftUI menu so it can be tested.
public enum HubState: Equatable {
    case loading
    case ok(Summary)
    case failed(FetchError)
}

public struct MenuLine: Equatable {
    public enum Kind: Equatable { case header, item, warning }
    public var text: String
    public var kind: Kind
    /// A line that opens the Inbox when clicked.
    public var opensInbox: Bool

    public init(_ text: String, _ kind: Kind = .item, opensInbox: Bool = false) {
        self.text = text
        self.kind = kind
        self.opensInbox = opensInbox
    }
}

public enum MenuText {
    /// The number beside the logo in the menu bar: every card waiting for you, one total. Nil when nothing waits or
    /// the hub can't be read, so a quiet hub is the bare logo. The menu has it by kind, and the sessions.
    public static func badge(_ state: HubState) -> Int? {
        guard case .ok(let s) = state, s.inbox.needYou > 0 else { return nil }
        return s.inbox.needYou
    }

    /// The SF Symbol in place of Hiroba's logo: a warning when the hub can't be read, else nil (the logo).
    public static func symbol(_ state: HubState) -> String? {
        if case .failed = state { return "exclamationmark.triangle" }
        return nil
    }

    /// The menu bar item's tooltip and accessibility text.
    public static func badgeText(_ state: HubState) -> String {
        switch state {
        case .loading: return "Hiroba"
        case .failed(let e): return "Hiroba: \(e.description)"
        case .ok: return badge(state).map { "Hiroba: \(count($0, "card")) waiting for you" } ?? "Hiroba: nothing waits for you"
        }
    }

    public static func lines(_ state: HubState, host: String) -> [MenuLine] {
        switch state {
        case .loading:
            return [MenuLine("Hiroba at \(host): checking…", .header)]
        case .failed(let e):
            return [MenuLine("Hiroba at \(host)", .header), MenuLine(e.description, .warning)]
        case .ok(let s):
            var out = [MenuLine("Hiroba v\(s.hub.version)\(s.hub.dev ? " · DEV" : "") at \(host)", .header)]
            if let u = s.hub.update, u.available {
                out.append(MenuLine("Update available: \(u.to)", .warning))
            }
            let i = s.inbox
            if i.needYou == 0 {
                out.append(MenuLine("Nothing needs you", opensInbox: true))
            } else {
                out.append(MenuLine("\(count(i.needYou, "card")) need you", .header, opensInbox: true))
                for (n, label) in [(i.go, "prod go"), (i.decisions, "decision"), (i.drafts, "message to send"),
                                   (i.findings, "findings card"), (i.reports, "report with questions"),
                                   (i.records, "record to acknowledge")] where n > 0 {
                    out.append(MenuLine("    " + count(n, label), opensInbox: true))
                }
            }
            if i.older > 0 {
                out.append(MenuLine("\(count(i.older, "older card")) still pending", opensInbox: true))
            }
            let ss = s.sessions
            var sess = "\(count(ss.live, "live session"))"
            if ss.working > 0 { sess += " · \(ss.working) working" }
            if ss.blocked > 0 { sess += " · \(ss.blocked) blocked on you" }
            if ss.waiting > 0 { sess += " · \(ss.waiting) waiting in a tab" }
            out.append(MenuLine(sess))
            out.append(s.listening ? MenuLine("An agent is listening") : MenuLine("No agent is listening", .warning))
            return out
        }
    }

    static func count(_ n: Int, _ noun: String) -> String {
        if n == 1 { return "1 \(noun)" }
        let plural: String
        if noun.hasPrefix("message ") { plural = "messages" + noun.dropFirst("message".count) }
        else if noun.hasPrefix("report ") { plural = "reports" + noun.dropFirst("report".count) }
        else if noun.hasPrefix("record ") { plural = "records" + noun.dropFirst("record".count) }
        else if noun.hasPrefix("findings ") { plural = noun + "s" }
        else { plural = noun + "s" }
        return "\(n) \(plural)"
    }
}
