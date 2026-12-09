import Foundation
import Testing
@testable import ZebraWorkCore

@Suite struct SupervisorTests {
    func make(
        _ launcher: FakeLauncher, factory: CommandFactory = makeFactory(), prober: FakeProber = FakeProber(),
        notifier: RecordingNotifier = RecordingNotifier(), clock: FakeClock = FakeClock()
    ) -> ServiceSupervisor {
        ServiceSupervisor(factory: factory, launcher: launcher, prober: prober, notifier: notifier, clock: clock)
    }

    func isStatus(_ c: Command) -> Bool { c.arguments.contains("status") }
    func isToken(_ c: Command) -> Bool { c.arguments.contains { $0.hasSuffix("bedrock_token.py") } }
    func isSSO(_ c: Command) -> Bool { c.executable == "aws" }

    @Test func pollParsesStatusAndReportsStoppedContainer() async {
        let launcher = FakeLauncher()
        let web = Locked("running")
        launcher.on(isStatus) { _ in ProcessResult(exitCode: 0, stdout: statusJSON(web: web.get, health: web.get == "running")) }
        let sup = make(launcher)
        await sup.pollStack()
        #expect(await sup.snapshot.stack?.allRunning == true)
        web.with { $0 = "stopped" }
        await sup.pollStack()
        #expect(await sup.snapshot.stack?.containers.web == "stopped")
        #expect(await sup.snapshot.overall == .degraded)
    }

    @Test func statusFailureMeansDown() async {
        let launcher = FakeLauncher()
        launcher.on(isStatus) { _ in ProcessResult(exitCode: 1, stderr: "ERROR: 'container' not found") }
        let sup = make(launcher)
        await sup.pollStack()
        #expect(await sup.snapshot.stackError == "ERROR: 'container' not found")
        #expect(await sup.snapshot.overall == .down)
    }

    @Test func refresherExitCodesMapToBedrockState() async throws {
        let home = tempDir()
        try FileManager.default.createDirectory(at: home.appendingPathComponent("bridge"), withIntermediateDirectories: true)
        try Data(#"{"token":"SECRET","expires_at":"2030-01-01T00:00:00Z"}"#.utf8)
            .write(to: home.appendingPathComponent("bridge/bedrock-token"))
        let launcher = FakeLauncher()
        let code = Locked<Int32>(0)
        launcher.on(isToken) { _ in ProcessResult(exitCode: code.get) }
        let notifier = RecordingNotifier()
        let sup = make(launcher, factory: makeFactory(home: home), notifier: notifier)

        #expect(await sup.refreshToken() == .valid(expiresAt: ISO8601DateFormatter().date(from: "2030-01-01T00:00:00Z")))
        code.with { $0 = 1 }
        #expect(await sup.refreshToken() == .expired)
        #expect(await sup.refreshToken() == .expired)
        #expect(notifier.events.get == ["expired:work"])  // once per transition
        code.with { $0 = 0 }
        _ = await sup.refreshToken()
        #expect(notifier.events.get == ["expired:work", "restored"])
        code.with { $0 = 2 }
        #expect(await sup.refreshToken() == .error("token refresher exited 2; see bedrock-token.log"))
    }

    @Test func missingProfileIsAnErrorNotExpiry() async {
        let launcher = FakeLauncher()
        let sup = make(launcher, factory: makeFactory(env: nil))
        guard case .error = await sup.refreshToken() else { Issue.record("expected error"); return }
        #expect(launcher.ran.get.isEmpty)
    }

    @Test func tokenPastItsExpiryShowsExpiredOnNextPoll() async throws {
        let home = tempDir()
        try FileManager.default.createDirectory(at: home.appendingPathComponent("bridge"), withIntermediateDirectories: true)
        let clock = FakeClock()
        let expires = clock.now().addingTimeInterval(30)
        try JSONSerialization.data(withJSONObject: ["token": "x", "expires_at": ISO8601DateFormatter().string(from: expires)])
            .write(to: home.appendingPathComponent("bridge/bedrock-token"))
        let launcher = FakeLauncher()
        launcher.on(isStatus) { _ in ProcessResult(exitCode: 0, stdout: statusJSON) }
        let notifier = RecordingNotifier()
        let sup = make(launcher, factory: makeFactory(home: home), notifier: notifier, clock: clock)
        _ = await sup.refreshToken()
        await sup.pollOnce()
        #expect(await sup.snapshot.bedrock != .expired)
        clock.advance(60)
        await sup.pollOnce()
        #expect(await sup.snapshot.bedrock == .expired)
        #expect(await sup.snapshot.overall == .bedrockExpired)
        #expect(notifier.events.get == ["expired:work"])
    }

    /// O3: Log in runs `aws sso login --profile <p>` and then the refresher at once.
    @Test func loginRunsSSOThenRefresherImmediately() async throws {
        let launcher = FakeLauncher()
        let loggedIn = Locked(false)
        launcher.on(isSSO) { _ in loggedIn.with { $0 = true }; return ProcessResult(exitCode: 0) }
        launcher.on(isToken) { _ in ProcessResult(exitCode: loggedIn.get ? 0 : 1) }
        let sup = make(launcher)
        #expect(await sup.refreshToken() == .expired)
        #expect(await sup.loginSSO())
        let names = launcher.descriptions
        let sso = try #require(names.firstIndex(of: "aws sso login --profile work"))
        #expect(names.count == sso + 2)
        #expect(names[sso + 1].hasPrefix("uv run --script"))
        #expect(await sup.snapshot.bedrock != .expired)
        #expect(await sup.snapshot.busy == nil)
    }

    @Test func failedLoginDoesNotRefresh() async {
        let launcher = FakeLauncher()
        launcher.on(isSSO) { _ in ProcessResult(exitCode: 255) }
        let sup = make(launcher)
        #expect(await sup.loginSSO() == false)
        #expect(launcher.ran.get.count == 1)
    }

    @Test func proxyIsRestartedWithBackoffAfterItExits() async {
        let launcher = FakeLauncher()
        let clock = FakeClock()
        let sup = make(launcher, clock: clock)
        await sup.start()
        #expect(await eventually { launcher.spawned.get.count == 1 })
        launcher.spawned.get[0].exit(1)
        #expect(await eventually { launcher.spawned.get.count == 2 })
        launcher.spawned.get[1].exit(1)
        #expect(await eventually { launcher.spawned.get.count == 3 })
        #expect(clock.sleeps.get.contains(.seconds(1)))
        #expect(clock.sleeps.get.contains(.seconds(2)))
        // Quit: the proxy is terminated and not restarted; containers untouched.
        let result = await sup.shutdown(stopStack: false)
        #expect(result == nil)
        #expect(launcher.spawned.get[2].exited)
        try? await Task.sleep(for: .milliseconds(50))
        #expect(launcher.spawned.get.count == 3)
        #expect(!launcher.descriptions.contains { $0.hasSuffix(" down") })
    }

    @Test func proxyHealthProbe() async {
        let launcher = FakeLauncher()
        let prober = FakeProber((200, "ok\n"))
        let clock = FakeClock()
        let sup = make(launcher, prober: prober, clock: clock)
        await sup.start()
        #expect(await eventually { launcher.spawned.get.count == 1 })
        await sup.probeProxy()
        #expect(await sup.snapshot.proxy == .healthy)
        prober.reply.with { $0 = nil }
        clock.advance(30)
        await sup.probeProxy()
        #expect(await sup.snapshot.proxy == .unhealthy)
        #expect(await sup.snapshot.overall != .up)
        await sup.stop()
    }

    @Test func proxyDisabledIsNotStarted() async {
        let launcher = FakeLauncher()
        var prefs = Preferences()
        prefs.proxyEnabled = false
        let sup = make(launcher, factory: makeFactory(prefs: prefs))
        await sup.start()
        #expect(await eventually { await sup.snapshot.proxy == .disabled })
        #expect(launcher.spawned.get.isEmpty)
        await sup.stop()
    }

    @Test func quitWithStopStackRunsDown() async {
        let launcher = FakeLauncher()
        let sup = make(launcher)
        await sup.start()
        #expect(await eventually { launcher.spawned.get.count == 1 })
        let r = await sup.shutdown(stopStack: true)
        #expect(r?.exitCode == 0)
        #expect(launcher.spawned.get[0].exited)
        #expect(launcher.descriptions.last?.hasSuffix("zebra-work.sh down") == true)
    }

    @Test func upgradeLogsInThenUpgrades() async {
        let launcher = FakeLauncher()
        launcher.on(isStatus) { _ in ProcessResult(exitCode: 0, stdout: statusJSON) }
        let sup = make(launcher)
        await sup.pollStack()
        let creds = FakeCredentials(cred: RegistryCredential(registry: "registry.gitlab.com", username: "u", secret: "S"))
        let r = await sup.upgrade(image: "registry.gitlab.com/gidley/zebra/zebra-app:1", credentials: creds)
        #expect(r.succeeded)
        let names = launcher.descriptions.filter { !$0.contains("status") }
        #expect(names == [
            "container registry login --username u --password-stdin registry.gitlab.com",
            "/bin/bash /App/Contents/Resources/src/deploy/mac-container/zebra-work.sh upgrade --image registry.gitlab.com/gidley/zebra/zebra-app:1",
        ])
    }

    @Test func firstInstallPullsAndTagsThenUp() async {
        let launcher = FakeLauncher()
        launcher.on(isStatus) { _ in ProcessResult(exitCode: 0, stdout: statusJSON(web: "stopped", health: false, current: nil)) }
        let sup = make(launcher)
        await sup.pollStack()
        _ = await sup.upgrade(image: "registry.gitlab.com/z/app:1", credentials: FakeCredentials())
        let names = launcher.descriptions.filter { !$0.contains("status") }
        #expect(names == [
            "container image pull registry.gitlab.com/z/app:1",
            "container image tag registry.gitlab.com/z/app:1 zebra-app:current",
            "/bin/bash /App/Contents/Resources/src/deploy/mac-container/zebra-work.sh up",
        ])
    }

    @Test func failedRegistryLoginStopsTheUpgrade() async {
        let launcher = FakeLauncher()
        launcher.on({ $0.arguments.contains("login") }) { _ in ProcessResult(exitCode: 1) }
        let sup = make(launcher)
        let creds = FakeCredentials(cred: RegistryCredential(registry: "registry.gitlab.com", username: "u", secret: "S"))
        let r = await sup.upgrade(image: "registry.gitlab.com/z/app:1", credentials: creds)
        #expect(!r.succeeded)
        #expect(launcher.ran.get.count == 1)
    }
}

@Suite struct ProcessLauncherTests {
    @Test func runsWithTimeoutAndStdin() async {
        let launcher = FoundationProcessLauncher(logDirectory: tempDir())
        let echo = await launcher.run(Command("cat", stdin: Data("hello".utf8), timeout: .seconds(10)))
        #expect(echo.succeeded)
        #expect(echo.stdout == "hello")
        let slow = await launcher.run(Command("sleep", ["30"], timeout: .milliseconds(300)))
        #expect(slow.timedOut)
        let missing = await launcher.run(Command("definitely-not-a-program-zw"))
        #expect(missing.exitCode == 127)
    }

    @Test func spawnAndTerminate() async throws {
        let launcher = FoundationProcessLauncher(logDirectory: tempDir())
        let child = try launcher.spawn(Command("sleep", ["30"], logName: "t"))
        #expect(child.pid > 0)
        child.terminate()
        let code = await child.waitForExit()
        #expect(code != 0)
    }

    @Test func logRecordsCommandLineButNotEnvironmentOrStdin() async throws {
        let dir = tempDir()
        let launcher = FoundationProcessLauncher(logDirectory: dir)
        _ = await launcher.run(Command("cat", ["/dev/null"], environment: ["TOKEN": "env-SECRET"],
                                       stdin: Data("stdin-SECRET".utf8), logName: "x"))
        let log = try String(contentsOf: dir.appendingPathComponent("x.log"), encoding: .utf8)
        #expect(log.contains("$ cat /dev/null"))
        #expect(!log.contains("SECRET"))
    }
}
