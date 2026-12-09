import AppKit
import ZebraWorkCore

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let menu = NSMenu()
    private let prefsStore = UserDefaultsPreferencesStore()
    private let paths = WorkPaths.standard
    private let loginItem = MainAppLoginItem()
    private let credentials = KeychainRegistryCredentialStore()
    private let launcher = FoundationProcessLauncher(logDirectory: WorkPaths.logs)
    private let appLog = LogSink(directory: WorkPaths.logs, name: "app")

    private var resources: BundledResources!
    private var prefs = Preferences()
    private var workEnv: WorkEnv?
    private var supervisor: ServiceSupervisor!
    private var snapshot = Snapshot()
    private var windows: [String: NSWindow] = [:]
    private var quitting = false

    private var factory: CommandFactory {
        CommandFactory(resources: resources, paths: paths, prefs: prefs, workEnv: workEnv)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        guard let res = BundledResources.locate() else {
            let alert = NSAlert()
            alert.messageText = "Zebra Work is incomplete"
            alert.informativeText = "The bundled scripts are missing. Reinstall the app "
                + "(or set ZEBRA_WORK_RESOURCES to a repo checkout when running from source)."
            alert.runModal()
            NSApp.terminate(nil)
            return
        }
        resources = res
        prefs = prefsStore.load()
        workEnv = WorkEnv.load(paths.workEnv)
        appLog.line("started; resources \(res.srcRoot.path)")

        statusItem.button?.image = Self.icon(for: .unknown)
        statusItem.button?.toolTip = "Zebra Work"
        menu.delegate = self
        menu.autoenablesItems = false
        statusItem.menu = menu

        // ZEBRA_WORK_NO_NOTIFICATIONS=1: no permission prompt (smoke runs of the built app).
        let quiet = ProcessInfo.processInfo.environment["ZEBRA_WORK_NO_NOTIFICATIONS"] == "1"
        let notifier: any Notifier = UserNotifier.available && !quiet
            ? UserNotifier(onLogin: { [weak self] in self?.logIn() }) : SilentNotifier()
        supervisor = ServiceSupervisor(
            factory: factory, launcher: launcher, prober: URLSessionProber(), notifier: notifier,
            onChange: { [weak self] snap in Task { @MainActor in self?.apply(snap) } })
        render()
        let sup = supervisor!
        Task { await sup.start() }
        handleSIGTERM()

        migrateLegacyAgentsOnce()
        if SetupWizard.needsSetup(SetupWizard(factory: factory).checks()) { showSetup() }
    }

    /// The old launchd jobs (token refresher, host proxy, `up` at login) are replaced by the
    /// app. The .pkg postinstall does this too; this covers a drag-installed .app.
    private func migrateLegacyAgentsOnce() {
        let key = "legacyAgentsMigrated"
        guard !UserDefaults.standard.bool(forKey: key),
              ProcessInfo.processInfo.environment["ZEBRA_WORK_NO_MIGRATION"] != "1" else { return }
        let migrator = LegacyAgentMigrator(launchAgents: LegacyAgentMigrator.userLaunchAgents, launcher: launcher)
        let log = appLog
        Task.detached {
            for line in await migrator.run() { log.line("migration: \(line)") }
            await MainActor.run { UserDefaults.standard.set(true, forKey: key) }
        }
    }

    // MARK: state → menu

    private func apply(_ snap: Snapshot) {
        let old = snapshot.overall
        snapshot = snap
        if snap.overall != old { appLog.line("state: \(old.rawValue) -> \(snap.overall.rawValue)") }
        render()
    }

    static func icon(for state: OverallState) -> NSImage? {
        let image = NSImage(systemSymbolName: state.symbol, accessibilityDescription: state.title)
        image?.isTemplate = true
        return image
    }

    private func render() {
        statusItem.button?.image = Self.icon(for: snapshot.overall)
        statusItem.button?.toolTip = "Zebra Work: \(snapshot.overall.title)"
        menu.removeAllItems()
        let needsSetup = resources.map { _ in SetupWizard.needsSetup(SetupWizard(factory: factory).checks()) } ?? true
        let rows = MenuModel.rows(snapshot, prefs: prefs, launchAtLogin: loginItem.isEnabled, needsSetup: needsSetup,
                                proxyEndpoint: factory.proxyEndpoint)
        for row in rows { menu.addItem(item(for: row)) }
    }

    private func item(for row: MenuRow) -> NSMenuItem {
        switch row {
        case .separator:
            return .separator()
        case .header(let title, let symbol):
            let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            item.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)
            item.attributedTitle = NSAttributedString(string: title, attributes: [.font: NSFont.boldSystemFont(ofSize: 13)])
            item.isEnabled = false
            return item
        case .info(let title, let indent):
            let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            item.indentationLevel = indent
            item.isEnabled = false
            return item
        case .action(let action, let title, let enabled, let prominent):
            let item = NSMenuItem(title: title, action: #selector(menuAction(_:)), keyEquivalent: action == .quit ? "q" : "")
            item.target = self
            item.representedObject = action.rawValue
            item.isEnabled = enabled
            if prominent {
                item.attributedTitle = NSAttributedString(string: title, attributes: [
                    .font: NSFont.boldSystemFont(ofSize: 13), .foregroundColor: NSColor.systemRed,
                ])
                item.image = NSImage(systemSymbolName: "exclamationmark.circle.fill", accessibilityDescription: nil)
            }
            return item
        case .toggle(let action, let title, let on):
            let item = NSMenuItem(title: title, action: #selector(menuAction(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = action.rawValue
            item.state = on ? .on : .off
            return item
        }
    }

    func menuWillOpen(_ menu: NSMenu) { reloadWorkEnv() }

    private func reloadWorkEnv() {
        let env = WorkEnv.load(paths.workEnv)
        guard env != workEnv else { return }
        workEnv = env
        let f = factory, sup = supervisor!
        Task { await sup.reconfigure(f) }
    }

    @objc private func menuAction(_ sender: NSMenuItem) {
        guard let raw = sender.representedObject as? String, let action = MenuAction(rawValue: raw) else { return }
        let sup = supervisor!
        switch action {
        case .openZebra: NSWorkspace.shared.open(prefs.zebraURL)
        case .login: logIn()
        case .startStack: runStack(.up)
        case .stopStack: runStack(.down)
        case .restart: runStack(.restart)
        case .upgrade: askUpgrade()
        case .showLogs:
            try? FileManager.default.createDirectory(at: WorkPaths.logs, withIntermediateDirectories: true)
            NSWorkspace.shared.open(WorkPaths.logs)
        case .preferences: showPreferences()
        case .setup: showSetup()
        case .refreshNow:
            reloadWorkEnv()
            Task { await sup.pollOnce(); await sup.refreshToken() }
        case .launchAtLogin: toggleLoginItem()
        case .quit: NSApp.terminate(nil)
        }
    }

    // MARK: actions

    func logIn() {
        let sup = supervisor!
        Task {
            let ok = await sup.loginSSO()
            if !ok { self.report("AWS login did not complete", detail: "See aws-sso.log and bedrock-token.log (Show logs).") }
        }
    }

    private func runStack(_ action: StackAction) {
        let sup = supervisor!
        Task {
            let r = await sup.runStack(action)
            if !r.succeeded { self.report("zebra-work.sh \(action.rawValue) failed", result: r) }
        }
    }

    private func askUpgrade() {
        let alert = NSAlert()
        alert.messageText = "Upgrade Zebra Work"
        alert.informativeText = "Image to run. zebra-work.sh backs up first and rolls back if the new image is unhealthy."
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 380, height: 24))
        field.stringValue = prefs.imageRef
        field.placeholderString = "registry.gitlab.com/…/zebra-app:tag"
        alert.accessoryView = field
        alert.addButton(withTitle: "Upgrade")
        alert.addButton(withTitle: "Cancel")
        NSApp.activate()
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let image = field.stringValue.trimmingCharacters(in: .whitespaces)
        guard !image.isEmpty else { return }
        prefs.imageRef = image
        prefsStore.save(prefs)
        let sup = supervisor!, creds = credentials
        Task {
            let r = await sup.upgrade(image: image, credentials: creds)
            if !r.succeeded { self.report("Upgrade failed", result: r) }
        }
    }

    private func toggleLoginItem() {
        do { try loginItem.setEnabled(!loginItem.isEnabled) } catch {
            report("Could not change the login item", detail: error.localizedDescription)
        }
        render()
    }

    private func report(_ title: String, result: ProcessResult) {
        let tail = (result.stderr.isEmpty ? result.stdout : result.stderr)
            .split(separator: "\n").suffix(6).joined(separator: "\n")
        report(title, detail: (result.timedOut ? "Timed out.\n" : "") + tail + "\n\nFull output: Show logs.")
    }

    private func report(_ title: String, detail: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = detail
        NSApp.activate()
        alert.runModal()
    }

    // MARK: windows

    private func show(_ key: String, _ make: () -> NSWindow) {
        let window = windows[key] ?? make()
        windows[key] = window
        NSApp.activate()
        window.makeKeyAndOrderFront(nil)
    }

    private func showPreferences() {
        windows["prefs"]?.close()
        windows["prefs"] = nil
        let model = PreferencesModel(
            prefs: prefs,
            onSave: { [weak self] new in self?.savePreferences(new) },
            openWorkEnv: { [weak self] in self?.openWorkEnv() })
        show("prefs") {
            makeWindow(title: "Zebra Work Preferences", view: PreferencesView(model: model) { [weak self] in
                self?.windows["prefs"]?.close()
            })
        }
    }

    private func savePreferences(_ new: Preferences) {
        prefs = new
        prefsStore.save(new)
        let f = factory, sup = supervisor!
        Task { await sup.reconfigure(f); await sup.pollOnce(); await sup.refreshToken() }
        render()
    }

    private func openWorkEnv() {
        let wizard = SetupWizard(factory: factory)
        if !FileManager.default.fileExists(atPath: paths.workEnv.path) { try? wizard.createWorkEnv() }
        NSWorkspace.shared.open([paths.workEnv], withApplicationAt: URL(fileURLWithPath: "/System/Applications/TextEdit.app"),
                                configuration: NSWorkspace.OpenConfiguration())
    }

    private func showSetup() {
        let model = SetupModel(imageRef: prefs.imageRef)
        model.recheck = { [weak self] in
            guard let self else { return [] }
            self.workEnv = WorkEnv.load(self.paths.workEnv)
            var p = self.prefs
            p.imageRef = model.imageRef
            return SetupWizard(factory: CommandFactory(resources: self.resources, paths: self.paths, prefs: p,
                                                       workEnv: self.workEnv)).checks()
        }
        model.createWorkEnv = { [weak self] in self?.openWorkEnv() }
        model.install = { [weak self] image, atLogin in
            guard let self else { return "" }
            self.prefs.imageRef = image
            self.prefsStore.save(self.prefs)
            if atLogin { try? self.loginItem.setEnabled(true) }
            self.workEnv = WorkEnv.load(self.paths.workEnv)
            let f = self.factory, sup = self.supervisor!, creds = self.credentials
            await sup.reconfigure(f)
            let r = await SetupWizard(factory: f).install(supervisor: sup, credentials: creds)
            await sup.refreshToken()
            self.render()
            if r.succeeded { return "Zebra is up: \(self.prefs.zebraURL.absoluteString) (create the owner account in the browser)." }
            let tail = (r.stderr.isEmpty ? r.stdout : r.stderr).split(separator: "\n").suffix(4).joined(separator: "\n")
            return "Setup failed. \(tail)\nFull output: Show logs (zebra-work.log)."
        }
        windows["setup"]?.close()
        windows["setup"] = nil
        show("setup") {
            makeWindow(title: "Zebra Work Setup", view: SetupView(model: model) { [weak self] in
                self?.windows["setup"]?.close()
            })
        }
    }

    // MARK: quit

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if quitting { return .terminateNow }
        guard let sup = supervisor else { return .terminateNow }
        var stopStack = false
        // Logout / restart / shutdown: no prompt (O4: the containers come back with the app).
        if !Self.isSystemQuit() {
            let alert = NSAlert()
            alert.messageText = "Quit Zebra Work?"
            alert.informativeText = "Quitting stops the host proxy and the Bedrock token refresher. "
                + "Also stop the Zebra Work containers?"
            alert.addButton(withTitle: "Quit, leave containers running")
            alert.addButton(withTitle: "Stop containers and quit")
            alert.addButton(withTitle: "Cancel")
            NSApp.activate()
            switch alert.runModal() {
            case .alertFirstButtonReturn: stopStack = false
            case .alertSecondButtonReturn: stopStack = true
            default: return .terminateCancel
            }
        }
        quitting = true
        appLog.line("quit (stop stack: \(stopStack))")
        Task {
            _ = await sup.shutdown(stopStack: stopStack)
            NSApp.reply(toApplicationShouldTerminate: true)
        }
        return .terminateLater
    }

    private var sigterm: DispatchSourceSignal?

    /// SIGTERM (the .pkg postinstall replacing a running copy, `kill`): stop the children so no
    /// orphaned proxy keeps the port, leave the containers, exit.
    private func handleSIGTERM() {
        signal(SIGTERM, SIG_IGN)
        let source = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        source.setEventHandler { [weak self] in
            guard let self, let sup = self.supervisor else { exit(0) }
            self.quitting = true
            self.appLog.line("SIGTERM: stopping the proxy and refresher")
            Task {
                await sup.stop()
                exit(0)
            }
        }
        source.resume()
        sigterm = source
    }

    private static func isSystemQuit() -> Bool {
        guard let event = NSAppleEventManager.shared().currentAppleEvent,
              event.eventID == kAEQuitApplication,
              let reason = event.attributeDescriptor(forKeyword: kAEQuitReason)?.typeCodeValue
        else { return false }
        return [kAELogOut, kAEReallyLogOut, kAEShowRestartDialog, kAERestart, kAEShowShutdownDialog, kAEShutDown]
            .map { OSType($0) }.contains(reason)
    }
}
