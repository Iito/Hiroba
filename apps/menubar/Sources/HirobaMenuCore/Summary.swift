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

/// One of the counts the menu bar can show. Settings turns each on or off; the menu always has them all.
public enum GlanceKind: String, CaseIterable, Identifiable {
    case working, blocked, cards

    public var id: String { rawValue }

    /// Its name in Settings → Show in the Menu Bar.
    public var title: String {
        switch self {
        case .working: return "Sessions Working"
        case .blocked: return "Sessions Blocked on You"
        case .cards: return "Cards Waiting for You"
        }
    }
}

public enum MenuText {
    /// One count in the menu bar itself: an SF Symbol and its number, with what it means for the tooltip.
    public struct Glance: Equatable {
        public var kind: GlanceKind
        public var symbol: String
        public var count: Int
        public var meaning: String
    }

    /// What the menu bar shows at a glance, left to right: sessions working, sessions blocked on you (a blocker, or
    /// waiting in a tab), and cards waiting for you, those Settings shows. A zero is left out, so a quiet hub is the
    /// bare logo.
    public static func glance(_ state: HubState, showing: Set<GlanceKind> = Set(GlanceKind.allCases)) -> [Glance] {
        guard case .ok(let s) = state else { return [] }
        let all = [
            Glance(kind: .working, symbol: "bolt.fill", count: s.sessions.working, meaning: "sessions working"),
            Glance(kind: .blocked, symbol: "hand.raised.fill", count: s.sessions.blocked + s.sessions.waiting,
                   meaning: "sessions blocked on you"),
            Glance(kind: .cards, symbol: "tray.full.fill", count: s.inbox.needYou, meaning: "cards waiting for you"),
        ]
        return all.filter { $0.count > 0 && showing.contains($0.kind) }
    }

    /// The SF Symbol in place of Hiroba's logo: a warning when the hub can't be read, else nil (the logo).
    public static func symbol(_ state: HubState) -> String? {
        if case .failed = state { return "exclamationmark.triangle" }
        return nil
    }

    /// The counts as one line, for the tooltip and for tests: "2 sessions working, 3 sessions blocked on you".
    public static func glanceText(_ state: HubState, showing: Set<GlanceKind> = Set(GlanceKind.allCases)) -> String {
        glance(state, showing: showing).map { "\($0.count) \($0.meaning)" }.joined(separator: ", ")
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
