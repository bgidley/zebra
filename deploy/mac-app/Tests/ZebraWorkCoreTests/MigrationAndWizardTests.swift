import Foundation
import Testing
@testable import ZebraWorkCore

@Suite struct LegacyAgentMigrationTests {
    let dir = URL(fileURLWithPath: "/Users/x/Library/LaunchAgents")
    func file(_ name: String, label: String? = nil) -> LegacyAgentMigration.PlistFile {
        .init(url: dir.appendingPathComponent(name), label: label)
    }

    /// A real `launchctl list` from a Mac running the stack: the Apple container jobs mention
    /// zebra but are not ours.
    let launchctlOutput = """
    PID\tStatus\tLabel
    87527\t0\tcom.apple.container.container-runtime-linux.zebra-web
    35427\t0\tcom.apple.container.container-network-vmnet.zebra-int
    -\t0\tcom.apple.Safari.History
    """

    @Test func nonePresent() {
        let loaded = LegacyAgentMigration.parseLaunchctlList(launchctlOutput)
        #expect(loaded.count == 3)
        let plan = LegacyAgentMigration.plan(plists: [], loaded: loaded, existingNames: [])
        #expect(plan.isEmpty)
    }

    @Test func onlySomePresent() {
        // The token job is installed and loaded; com.zebra.work was never installed.
        let plan = LegacyAgentMigration.plan(
            plists: [file("com.zebra.bedrock-token.plist", label: "com.zebra.bedrock-token")],
            loaded: LegacyAgentMigration.parseLaunchctlList(launchctlOutput + "\n-\t1\tcom.zebra.bedrock-token"),
            existingNames: ["com.zebra.bedrock-token.plist", "com.other.thing.plist"])
        #expect(plan.bootouts == ["com.zebra.bedrock-token"])
        #expect(plan.renames == [.init(from: dir.appendingPathComponent("com.zebra.bedrock-token.plist"),
                                       to: dir.appendingPathComponent("com.zebra.bedrock-token.plist.retired"))])
    }

    @Test func unknownProxyLabelAndLoadedOnlyJobs() {
        // The hand-made proxy plist has a label that does not match its file name; another job
        // is loaded with no plist left; one plist is unreadable (no label).
        let plan = LegacyAgentMigration.plan(
            plists: [
                file("com.zebra.hostproxy.plist", label: "com.zebra.egress-forwarder"),
                file("com.zebra.work.plist", label: nil),
                file("com.zebra.work.app.plist", label: "com.zebra.work.app"),
                file("com.zebra.old.plist.retired"),
            ],
            loaded: ["com.zebra.egress-forwarder", "com.zebra.proxy", "com.zebra.work.app", "com.zebrafish.x"],
            existingNames: ["com.zebra.hostproxy.plist", "com.zebra.work.plist", "com.zebra.work.plist.retired"])
        #expect(plan.bootouts == ["com.zebra.egress-forwarder", "com.zebra.work", "com.zebra.proxy"])
        #expect(plan.renames.map(\.to.lastPathComponent) == [
            "com.zebra.hostproxy.plist.retired",
            "com.zebra.work.plist.retired-2",  // an earlier .retired is kept
        ])
    }

    @Test func migratorToleratesBootoutFailuresAndRenames() async throws {
        let agents = tempDir()
        let plist: [String: Any] = ["Label": "com.zebra.bedrock-token", "ProgramArguments": ["/bin/true"]]
        try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
            .write(to: agents.appendingPathComponent("com.zebra.bedrock-token.plist"))
        try Data("not a plist".utf8).write(to: agents.appendingPathComponent("com.zebra.hostproxy.plist"))
        let launcher = FakeLauncher()
        launcher.on({ $0.arguments == ["list"] }) { _ in
            ProcessResult(exitCode: 0, stdout: "PID\tStatus\tLabel\n-\t0\tcom.zebra.bedrock-token\n")
        }
        launcher.on({ $0.arguments.first == "bootout" }) { _ in ProcessResult(exitCode: 3) }  // not loaded
        let report = await LegacyAgentMigrator(launchAgents: agents, uid: 501, launcher: launcher).run()
        #expect(launcher.descriptions.contains("launchctl bootout gui/501/com.zebra.bedrock-token"))
        #expect(launcher.descriptions.contains("launchctl bootout gui/501/com.zebra.hostproxy"))
        let names = Set(try FileManager.default.contentsOfDirectory(atPath: agents.path))
        #expect(names == ["com.zebra.bedrock-token.plist.retired", "com.zebra.hostproxy.plist.retired"])
        #expect(report.contains { $0.contains("(ignored)") })
        // Idempotent: a second run finds nothing to do.
        launcher.handlers.with { $0.removeAll() }
        #expect(await LegacyAgentMigrator(launchAgents: agents, uid: 501, launcher: launcher).run()
            == ["no old com.zebra.* launchd jobs found"])
    }

    @Test func missingLaunchAgentsFolderIsFine() async {
        let launcher = FakeLauncher()
        let missing = tempDir().appendingPathComponent("nope")
        #expect(await LegacyAgentMigrator(launchAgents: missing, uid: 501, launcher: launcher).run()
            == ["no old com.zebra.* launchd jobs found"])
    }
}

@Suite struct SetupWizardTests {
    @Test func checksReportMissingTools() {
        let home = tempDir()
        let present: Set<String> = ["/opt/homebrew/bin/container", "/opt/homebrew/bin/uv"]
        let wizard = SetupWizard(factory: makeFactory(home: home), isExecutable: { present.contains($0) },
                                 fileExists: { _ in false })
        let checks = Dictionary(uniqueKeysWithValues: wizard.checks().map { ($0.id, $0.ok) })
        #expect(checks[.runtime] == true)
        #expect(checks[.uv] == true)
        #expect(checks[.aws] == false)
        #expect(checks[.workEnv] == false)
        #expect(checks[.profile] == true)
        #expect(checks[.image] == false)
        #expect(SetupWizard.needsSetup(wizard.checks()))
    }

    @Test func imageRefAloneDoesNotBlock() {
        let wizard = SetupWizard(factory: makeFactory(), isExecutable: { _ in true }, fileExists: { _ in true })
        #expect(!SetupWizard.needsSetup(wizard.checks()))
    }

    @Test func prepareFoldersCreatesPrivateBridgeAndAllowlist() throws {
        let home = tempDir().appendingPathComponent("ZebraWork")
        let wizard = SetupWizard(factory: makeFactory(home: home))
        try wizard.prepareFolders()
        try wizard.prepareFolders()  // idempotent
        let attrs = try FileManager.default.attributesOfItem(atPath: home.appendingPathComponent("bridge").path)
        #expect((attrs[.posixPermissions] as? Int) == 0o700)
        #expect(FileManager.default.fileExists(atPath: home.appendingPathComponent("hostproxy-allow.txt").path))
    }

    @Test func allowlistStartsFromTheBundledList() throws {
        let src = tempDir()
        let proxyDir = src.appendingPathComponent("deploy/mac-container/hostproxy")
        try FileManager.default.createDirectory(at: proxyDir, withIntermediateDirectories: true)
        try "kagi.com\n.kagi.com\n".write(to: proxyDir.appendingPathComponent("allowlist.txt"),
                                          atomically: true, encoding: .utf8)
        let home = tempDir().appendingPathComponent("ZebraWork")
        let factory = CommandFactory(resources: BundledResources(srcRoot: src),
                                     paths: WorkPaths(home: home), prefs: Preferences(), workEnv: nil)
        try SetupWizard(factory: factory).prepareFolders()
        let text = try String(contentsOf: home.appendingPathComponent("hostproxy-allow.txt"), encoding: .utf8)
        #expect(text == "kagi.com\n.kagi.com\n")
    }

    @Test func createWorkEnvCopiesExampleOnce() throws {
        let src = tempDir()
        let mc = src.appendingPathComponent("deploy/mac-container")
        try FileManager.default.createDirectory(at: mc, withIntermediateDirectories: true)
        try Data("AWS_REGION=eu-west-1\n".utf8).write(to: mc.appendingPathComponent("work.env.example"))
        let home = tempDir()
        var f = makeFactory(home: home)
        f.resources = BundledResources(srcRoot: src)
        let wizard = SetupWizard(factory: f)
        try wizard.createWorkEnv()
        let env = home.appendingPathComponent("work.env")
        #expect(WorkEnv.load(env)?["AWS_REGION"] == "eu-west-1")
        #expect((try FileManager.default.attributesOfItem(atPath: env.path)[.posixPermissions] as? Int) == 0o600)
        try Data("AWS_REGION=edited\n".utf8).write(to: env)
        try wizard.createWorkEnv()  // never overwrites
        #expect(WorkEnv.load(env)?["AWS_REGION"] == "edited")
    }

    @Test func installWithoutImageRunsUp() async {
        let launcher = FakeLauncher()
        let f = makeFactory()
        let sup = ServiceSupervisor(factory: f, launcher: launcher, prober: FakeProber(), notifier: SilentNotifier(),
                                    clock: FakeClock())
        _ = await SetupWizard(factory: f).install(supervisor: sup, credentials: FakeCredentials())
        #expect(launcher.descriptions.first?.hasSuffix("zebra-work.sh up") == true)
    }
}
