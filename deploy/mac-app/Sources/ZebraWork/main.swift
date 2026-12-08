import AppKit
import ZebraWorkCore

// `ZebraWork --migrate-legacy-agents`: retire the old com.zebra.* launchd jobs of the current
// user and exit 0 whatever happens (the .pkg postinstall runs this as the console user).
if CommandLine.arguments.contains("--migrate-legacy-agents") {
    let done = DispatchSemaphore(value: 0)
    Task.detached {
        let launcher = FoundationProcessLauncher(logDirectory: WorkPaths.logs)
        let migrator = LegacyAgentMigrator(launchAgents: LegacyAgentMigrator.userLaunchAgents, launcher: launcher)
        for line in await migrator.run() { print("zebra-work migration: \(line)") }
        done.signal()
    }
    done.wait()
    exit(0)
}

// `ZebraWork --check-bundle`: the bundle's scripts are where the app looks for them (used by
// build-app.sh as a launch check; starts nothing).
if CommandLine.arguments.contains("--check-bundle") {
    guard let res = BundledResources.locate() else {
        print("bundled scripts not found")
        exit(1)
    }
    let fm = FileManager.default
    var ok = true
    for url in [res.zebraWorkScript, res.hostproxy, res.tokenScript, res.workEnvExample,
                res.macContainer.appendingPathComponent("pg/roles.sql"),
                res.macContainer.appendingPathComponent("egress/Containerfile")] {
        let present = fm.fileExists(atPath: url.path)
        ok = ok && present
        print("\(present ? "ok     " : "MISSING") \(url.path)")
    }
    print("bundle id: \(Bundle.main.bundleIdentifier ?? "none")")
    exit(ok ? 0 : 1)
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)  // menu bar only (LSUIElement in the bundle)
app.run()
