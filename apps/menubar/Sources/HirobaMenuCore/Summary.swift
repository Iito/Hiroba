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

/// What the menu shows for one state of the hub: the icon's badge and the lines under it. Kept apart from the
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
    /// The number beside the icon: what needs you, sessions blocked on you included. Nil hides it.
    public static func badge(_ state: HubState) -> String? {
        guard case .ok(let s) = state else { return nil }
        let n = s.inbox.needYou + s.sessions.blocked + s.sessions.waiting
        return n > 0 ? (n > 99 ? "99+" : String(n)) : nil
    }

    /// The icon's SF Symbol: a full tray when something waits, an empty one when nothing does, a warning when the
    /// hub can't be read.
    public static func symbol(_ state: HubState) -> String {
        switch state {
        case .loading: return "tray"
        case .failed: return "exclamationmark.triangle"
        case .ok: return badge(state) == nil ? "tray" : "tray.full"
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
