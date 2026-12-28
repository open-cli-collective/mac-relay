import AppKit
import ServiceManagement
import UserNotifications

@MainActor
final class RelayMenu: NSObject, NSApplicationDelegate, NSMenuDelegate, UNUserNotificationCenterDelegate {
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    private let status = NSMenuItem(title: "Paused", action: nil, keyEquivalent: "")
    private let toggle = NSMenuItem(title: "Enable runner", action: #selector(change), keyEquivalent: "")
    private let login = NSMenuItem(title: "Open at login", action: #selector(changeLogin), keyEquivalent: "")
    private let folder = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/Mac Relay")
    private var log: URL { folder.appendingPathComponent("relay.log") }
    private let logsKept = 5
    private var worker: Process?
    private var pausing = false
    private var quitting = false
    private var activity: NSObjectProtocol?

    func applicationDidFinishLaunching(_ notification: Notification) {
        UNUserNotificationCenter.current().delegate = self
        let menu = NSMenu()
        menu.addItem(withTitle: "Mac Relay  ·  Open CLI Collective", action: nil, keyEquivalent: "")
        menu.addItem(status)
        menu.addItem(.separator())
        menu.addItem(toggle)
        menu.addItem(login)
        menu.addItem(withTitle: "View runners", action: #selector(actions), keyEquivalent: "")
        menu.addItem(withTitle: "Open log", action: #selector(openLog), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit Mac Relay", action: #selector(quit), keyEquivalent: "q")
        menu.autoenablesItems = false
        for entry in menu.items {
            entry.target = self
            entry.isEnabled = entry.action != nil
        }
        menu.delegate = self
        item.menu = menu
        show("Paused")
        NSWorkspace.shared.notificationCenter.addObserver(
            self, selector: #selector(willSleep), name: NSWorkspace.willSleepNotification, object: nil)
        // Resume after a restart or crash. Only an explicit pause clears this.
        if CommandLine.arguments.contains("--enable") || UserDefaults.standard.bool(forKey: "enabled") {
            change()
        }
        Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { _ in
            Task { @MainActor in self.refresh() }
        }
    }

    private func show(_ text: String) {
        status.title = text
        item.button?.toolTip = "Mac Relay · " + text
        let building = text.hasPrefix("Building") || text.hasPrefix("Finishing")
        let symbol = building ? "hammer.fill" : (worker == nil ? "pause.circle" : "desktopcomputer")
        item.button?.image = NSImage(systemSymbolName: symbol, accessibilityDescription: "Mac Relay")
        if building && activity == nil {
            activity = ProcessInfo.processInfo.beginActivity(options: [.idleSystemSleepDisabled],
                                                            reason: "Running macOS CI")
        } else if !building, let token = activity {
            ProcessInfo.processInfo.endActivity(token)
            activity = nil
        }
    }

    private func refresh() {
        guard let process = worker else { return }
        if !process.isRunning {
            worker = nil
            pausing = false
            toggle.title = "Enable runner"
            toggle.isEnabled = true
            let failed = process.terminationStatus != 0
            show(failed ? "Runner stopped · open log" : "Paused")
            if failed && !quitting { notifyStopped() }
            if quitting { NSApp.terminate(nil) }
        } else if let text = try? String(contentsOf: folder.appendingPathComponent("status"), encoding: .utf8) {
            show(text)
        }
    }

    // Runs before the lid or the Apple menu puts the Mac to sleep, which waits for this to
    // return (up to 30 seconds). An idle runner uses that time to leave GitHub.
    @objc private func willSleep() {
        let file = folder.appendingPathComponent("status")
        func ready() -> Bool { (try? String(contentsOf: file, encoding: .utf8))?.hasPrefix("Ready") ?? false }
        guard let process = worker, process.isRunning, ready() else { return }
        kill(process.processIdentifier, SIGUSR1)
        let late = Date().addingTimeInterval(15)
        while ready() && process.isRunning && Date() < late { usleep(100_000) }
    }

    private func notifyStopped() {
        let content = UNMutableNotificationContent()
        content.title = "Mac Relay stopped"
        let lines = (try? String(contentsOf: log, encoding: .utf8))?.split(whereSeparator: \.isNewline)
        let reason = lines?.last.map(String.init)?
            .replacingOccurrences(of: "^[0-9-]{10}T[0-9:]{8} - ", with: "", options: .regularExpression)
        content.body = reason.map { String($0.prefix(200)) } ?? "Open the log for details."
        content.sound = .default
        let body = content.body
        let request = UNNotificationRequest(identifier: "stopped", content: content, trigger: nil)
        UNUserNotificationCenter.current().add(request) { @Sendable error in
            guard let error else { return }
            NSLog("Could not notify: %@", error.localizedDescription)
            UNUserNotificationCenter.current().getNotificationSettings { @Sendable settings in
                NSLog("Notification authorization: %ld", settings.authorizationStatus.rawValue)
                // Respect an explicit opt-out.
                if settings.authorizationStatus != .denied { Self.notifyWithScript(body) }
            }
        }
    }

    // macOS can refuse notifications from apps without an Apple-issued signature.
    nonisolated private static func notifyWithScript(_ body: String) {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        process.arguments = ["-e", "on run argv",
                             "-e", "display notification (item 1 of argv) with title \"Mac Relay stopped\"",
                             "-e", "end run", body]
        do { try process.run() } catch { NSLog("Could not notify: %@", error.localizedDescription) }
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
                                            willPresent notification: UNNotification) async
        -> UNNotificationPresentationOptions { [.banner, .list, .sound] }

    @objc private func change() {
        if let process = worker {
            guard !pausing else { return }
            pausing = true
            if !quitting { UserDefaults.standard.set(false, forKey: "enabled") }
            toggle.title = "Pausing…"
            toggle.isEnabled = false
            // terminate() would also stop the VM and the job in it.
            if process.isRunning { kill(process.processIdentifier, SIGTERM) }
            return
        }
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { @Sendable _, error in
            if let error { NSLog("Notifications unavailable: %@", error.localizedDescription) }
        }
        do {
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            try "Starting…".write(to: folder.appendingPathComponent("status"), atomically: true, encoding: .utf8)
            try rotateLogs()
            let output = try FileHandle(forWritingTo: log)
            defer { try? output.close() }
            let process = Process()
            process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            process.arguments = [Bundle.main.resourceURL!.appendingPathComponent("relay.py").path]
            var environment = ProcessInfo.processInfo.environment
            environment["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
            process.environment = environment
            process.standardOutput = output
            process.standardError = output
            try process.run()
            worker = process
            UserDefaults.standard.set(true, forKey: "enabled")
            toggle.title = "Finish job and pause"
            refresh()
        } catch {
            show("Could not start runner")
            NSAlert(error: error).runModal()
        }
    }

    // Keep earlier runs as relay.1.log (newest) onwards.
    private func rotateLogs() throws {
        let files = FileManager.default
        func old(_ number: Int) -> URL { folder.appendingPathComponent("relay.\(number).log") }
        let size = (try? files.attributesOfItem(atPath: log.path)[.size] as? Int) ?? 0
        if size > 0 {
            try? files.removeItem(at: old(logsKept))
            for number in stride(from: logsKept - 1, to: 0, by: -1)
            where files.fileExists(atPath: old(number).path) {
                try files.moveItem(at: old(number), to: old(number + 1))
            }
            try files.moveItem(at: log, to: old(1))
        }
        try Data().write(to: log)
    }

    // The setting can also be changed in System Settings.
    func menuWillOpen(_ menu: NSMenu) {
        login.state = SMAppService.mainApp.status == .enabled ? .on : .off
    }

    @objc private func changeLogin() {
        do {
            if SMAppService.mainApp.status == .enabled {
                try SMAppService.mainApp.unregister()
            } else {
                try SMAppService.mainApp.register()
                if SMAppService.mainApp.status == .requiresApproval {
                    SMAppService.openSystemSettingsLoginItems()
                }
            }
        } catch {
            NSAlert(error: error).runModal()
        }
    }

    @objc private func actions() {
        NSWorkspace.shared.open(URL(string: "https://github.com/organizations/open-cli-collective/settings/actions/runners")!)
    }

    @objc private func openLog() {
        NSWorkspace.shared.open(log)
    }

    @objc private func quit() {
        guard worker != nil else { NSApp.terminate(nil); return }
        quitting = true
        change()
    }
}

let app = NSApplication.shared
let delegate = RelayMenu()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
