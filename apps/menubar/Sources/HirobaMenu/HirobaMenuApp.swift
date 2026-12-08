import AppKit
import HirobaMenuCore
import ServiceManagement
import SwiftUI

/// Hiroba in the menu bar: what waits on you, from the hub `~/.config/hiroba/config.json` names.
@main
struct HirobaMenuApp: App {
    @StateObject private var model = Model()

    var body: some Scene {
        MenuBarExtra {
            MenuContent(model: model)
        } label: {
            // One image, drawn here: the menu bar drops images placed inside a Text, and draws an HStack unreliably.
            Image(nsImage: BarLabel.image(warning: MenuText.symbol(model.state),
                                          count: model.showCount ? MenuText.badge(model.state) : nil,
                                          dark: model.darkBar))
                .accessibilityLabel(MenuText.badgeText(model.state))
                .help(MenuText.badgeText(model.state))
        }
        .menuBarExtraStyle(.menu)
    }
}

@MainActor
final class Model: ObservableObject {
    @Published var state: HubState = .loading
    @Published var config: HubConfig?
    @Published var launchAtLogin = SMAppService.mainApp.status == .enabled
    /// Settings → Show Cards Waiting in the Menu Bar: on until the user turns it off. The menu has the count either way.
    @Published var showCount: Bool {
        didSet { UserDefaults.standard.set(showCount, forKey: Model.showCountKey) }
    }
    private static let showCountKey = "showCardCount"
    /// Whether the menu bar is dark, for the logo's colour beside a red badge. It follows the wallpaper as well as
    /// the system appearance, so it is read from the menu bar's own window, and watched.
    @Published var darkBar = NSApp?.effectiveAppearance.isDark ?? false
    private var barWatch: NSKeyValueObservation?
    private var timer: Timer?

    init() {
        showCount = UserDefaults.standard.object(forKey: Model.showCountKey) as? Bool ?? true
        refresh()
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) { [weak self] in self?.watchBar() }
        timer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.refresh() }
        }
    }

    var host: String {
        guard let u = config?.url else { return "?" }
        return u.port.map { "\(u.host ?? "?"):\($0)" } ?? (u.host ?? "?")
    }

    /// Watches the menu bar's window, this app's status item's, for a light or dark menu bar.
    func watchBar() {
        guard barWatch == nil,
              let bar = NSApp.windows.first(where: { String(describing: type(of: $0)).contains("StatusBar") })
        else { return }
        barWatch = bar.observe(\.effectiveAppearance, options: [.initial, .new]) { w, _ in
            let dark = w.effectiveAppearance.isDark
            Task { @MainActor [weak self] in self?.darkBar = dark }
        }
    }

    func refresh() {
        watchBar()
        Task {
            // Off the main actor: loading the config may run /usr/bin/security for the key (up to 2 s).
            let loaded = await Task.detached { Result { try HubConfig.load(from: HubConfig.path()) } }.value
            let cfg: HubConfig
            switch loaded {
            case .success(let c): cfg = c
            case .failure(let error):
                config = nil
                state = .failed(.config("\(error)"))
                return
            }
            config = cfg
            switch await Client.fetch(cfg) {
            case .success(let s): state = .ok(s)
            case .failure(let e): state = .failed(e)
            }
        }
    }

    func open(_ path: String = "") {
        guard let url = config?.pages else { return }
        NSWorkspace.shared.open(path.isEmpty ? url : url.appendingPathComponent(path))
    }

    func copyURL() {
        guard let url = config?.pages else { return }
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
            // The menu above keeps the count; this only hides it from the menu bar.
            Toggle("Show Cards Waiting in the Menu Bar", isOn: $model.showCount)
            Toggle("Launch at Login", isOn: Binding(get: { model.launchAtLogin },
                                                    set: { _ in model.toggleLaunchAtLogin() }))
            Divider()
            Button("More…") { model.open("settings") }  // the hub's own Settings page
        }
        Button("Quit Hiroba Menu") { NSApplication.shared.terminate(nil) }.keyboardShortcut("q")
    }
}

extension NSAppearance {
    var isDark: Bool { bestMatch(from: [.aqua, .darkAqua]) == .darkAqua }
}
