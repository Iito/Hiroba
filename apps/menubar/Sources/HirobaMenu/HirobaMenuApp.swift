import AppKit
import HirobaMenuCore
import ServiceManagement
import SwiftUI

/// Hiroba in the menu bar: what waits on you, at a glance, from the hub `~/.config/hiroba/config.json` names.
@main
struct HirobaMenuApp: App {
    @StateObject private var model = Model()

    var body: some Scene {
        MenuBarExtra {
            MenuContent(model: model)
        } label: {
            // One Text with the symbols inline: a menu bar label draws a single text run reliably, a stack of views
            // not always.
            let icon = MenuText.symbol(model.state).map { Image(systemName: $0) } ?? Image(nsImage: Logo.image)
            MenuText.glance(model.state, showing: model.shown).reduce(Text(icon)) { line, g in
                line + Text("  ") + Text(Image(systemName: g.symbol)) + Text(" \(g.count)")
            }
            .help(MenuText.glanceText(model.state, showing: model.shown))
        }
        .menuBarExtraStyle(.menu)
    }
}

@MainActor
final class Model: ObservableObject {
    @Published var state: HubState = .loading
    @Published var config: HubConfig?
    @Published var launchAtLogin = SMAppService.mainApp.status == .enabled
    /// The counts the menu bar shows (Settings → Show in the Menu Bar). All of them until the user hides one.
    @Published var shown: Set<GlanceKind> {
        didSet { UserDefaults.standard.set(shown.map(\.rawValue).sorted(), forKey: Model.shownKey) }
    }
    private static let shownKey = "menuBarCounts"
    private var timer: Timer?

    init() {
        let saved = UserDefaults.standard.stringArray(forKey: Model.shownKey)
        shown = saved.map { Set($0.compactMap(GlanceKind.init(rawValue:))) } ?? Set(GlanceKind.allCases)
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.refresh() }
        }
    }

    var host: String {
        guard let u = config?.url else { return "?" }
        return u.port.map { "\(u.host ?? "?"):\($0)" } ?? (u.host ?? "?")
    }

    func refresh() {
        let cfg: HubConfig
        do {
            cfg = try HubConfig.load(from: HubConfig.path())
        } catch {
            config = nil
            state = .failed(.config("\(error)"))
            return
        }
        config = cfg
        Task {
            switch await Client.fetch(cfg) {
            case .success(let s): state = .ok(s)
            case .failure(let e): state = .failed(e)
            }
        }
    }

    func open(_ path: String = "") {
        guard let url = config?.url else { return }
        NSWorkspace.shared.open(path.isEmpty ? url : url.appendingPathComponent(path))
    }

    func copyURL() {
        guard let url = config?.url else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(url.absoluteString, forType: .string)
    }

    /// Off unless the user turns it on: the app never adds itself to the login items.
    func toggleLaunchAtLogin() {
        do {
            if SMAppService.mainApp.status == .enabled {
                try SMAppService.mainApp.unregister()
            } else {
                try SMAppService.mainApp.register()
            }
        } catch {
            NSSound.beep()
        }
        launchAtLogin = SMAppService.mainApp.status == .enabled
    }

    func showing(_ kind: GlanceKind) -> Binding<Bool> {
        Binding(get: { self.shown.contains(kind) },
                set: { on in if on { self.shown.insert(kind) } else { self.shown.remove(kind) } })
    }

    func local(_ action: LocalHub.Action) {
        LocalHub().run(action)
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in self?.refresh() }
    }
}

struct MenuContent: View {
    @ObservedObject var model: Model

    var body: some View {
        ForEach(Array(MenuText.lines(model.state, host: model.host).enumerated()), id: \.offset) { _, line in
            if line.opensInbox {
                Button(line.text) { model.open() }  // every count opens the Inbox
            } else if line.kind == .warning {
                Text("⚠︎ " + line.text)
            } else {
                Text(line.text)
            }
        }
        Divider()
        Button("Open Inbox") { model.open() }.keyboardShortcut("i")
        Button("Open Sessions") { model.open("board") }
        Button("Copy Hub URL") { model.copyURL() }
        if model.config?.local == true && LocalHub().installed {
            Divider()
            Button("Start Hub") { model.local(.start) }
            Button("Stop Hub") { model.local(.stop) }
            Button("Restart Hub") { model.local(.restart) }
            Button("Open Hub Log") { NSWorkspace.shared.open(LocalHub().log) }
        }
        Divider()
        Button("Refresh") { model.refresh() }.keyboardShortcut("r")
        Menu("Settings") {
            // The menu above keeps every count; these only choose what the menu bar shows.
            Text("Show in the Menu Bar")
            ForEach(GlanceKind.allCases) { kind in
                Toggle(kind.title, isOn: model.showing(kind))
            }
            Divider()
            Toggle("Launch at Login", isOn: Binding(get: { model.launchAtLogin },
                                                    set: { _ in model.toggleLaunchAtLogin() }))
        }
        Button("Quit Hiroba Menu") { NSApplication.shared.terminate(nil) }.keyboardShortcut("q")
    }
}
