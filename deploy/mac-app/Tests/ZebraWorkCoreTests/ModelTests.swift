import Foundation
import Testing
@testable import ZebraWorkCore

@Suite struct StatusModelTests {
    @Test func parsesStatusJSON() throws {
        let s = try StackStatus.parse(statusJSON)
        #expect(s.runtime == "container")
        #expect(s.port == 8100)
        #expect(s.containers.web == "running")
        #expect(s.images.current == "sha256:abc")
        #expect(s.images.previous == nil)
        #expect(s.volumePg)
        #expect(s.health)
        #expect(s.allRunning)
    }

    @Test func toleratesLogLinesBeforeJSON() throws {
        let s = try StackStatus.parse("Starting the container system...\n" + statusJSON + "\n")
        #expect(s.prefix == "zebra")
    }

    @Test func rejectsNonJSON() {
        #expect(throws: StatusError.noJSON) { try StackStatus.parse("runtime: container  prefix: zebra") }
    }

    func snap(_ json: String?, proxy: ProxyState = .healthy, bedrock: BedrockState = .valid(expiresAt: nil),
              error: String? = nil) -> Snapshot {
        Snapshot(stack: json.map { try! StackStatus.parse($0) }, stackError: error, proxy: proxy, bedrock: bedrock)
    }

    @Test func overallStates() {
        #expect(snap(nil).overall == .unknown)
        #expect(snap(nil, error: "container: not found").overall == .down)
        #expect(snap(statusJSON()).overall == .up)
        #expect(snap(statusJSON(), proxy: .disabled).overall == .up)
        #expect(snap(statusJSON(web: "stopped", health: false)).overall == .degraded)
        #expect(snap(statusJSON(), proxy: .unhealthy).overall == .degraded)
        #expect(snap(statusJSON(), proxy: .restarting(attempt: 2)).overall == .degraded)
        #expect(snap(statusJSON(), bedrock: .unknown).overall == .degraded)
        #expect(snap(statusJSON(), bedrock: .error("no uv")).overall == .degraded)
        #expect(snap(statusJSON(), bedrock: .expired).overall == .bedrockExpired)
        let allStopped = statusJSON.replacingOccurrences(of: "\"running\"", with: "\"stopped\"")
            .replacingOccurrences(of: "\"health\":true", with: "\"health\":false")
        #expect(snap(allStopped, bedrock: .expired).overall == .down)
    }

    @Test func tokenFileExpiry() {
        let key = Data(#"{"token": "bedrock-api-key-SECRET", "expires_at": "2026-12-08T18:00:00Z"}"#.utf8)
        #expect(BedrockTokenFile.expiry(json: key) == ISO8601DateFormatter().date(from: "2026-12-08T18:00:00Z"))
        let session = Data(#"{"Version":1,"AccessKeyId":"A","SecretAccessKey":"S","Expiration":"2026-12-08T18:00:00+00:00"}"#.utf8)
        #expect(BedrockTokenFile.expiry(json: session) != nil)
        #expect(BedrockTokenFile.expiry(json: Data("bare-api-key".utf8)) == nil)
    }

    @Test func durationText() {
        let now = Date(timeIntervalSince1970: 0)
        #expect(DurationText.until(now.addingTimeInterval(3 * 3600 + 12 * 60 + 5), now: now) == "3 h 12 min")
        #expect(DurationText.until(now.addingTimeInterval(7200), now: now) == "2 h")
        #expect(DurationText.until(now.addingTimeInterval(45 * 60), now: now) == "45 min")
        #expect(DurationText.until(now.addingTimeInterval(30), now: now) == "under a minute")
        #expect(DurationText.until(now.addingTimeInterval(-1), now: now) == "expired")
    }

    @Test func backoff() {
        #expect(Backoff.delay(attempt: 1) == .seconds(1))
        #expect(Backoff.delay(attempt: 2) == .seconds(2))
        #expect(Backoff.delay(attempt: 4) == .seconds(8))
        #expect(Backoff.delay(attempt: 20) == .seconds(60))
    }
}

@Suite struct SettingsTests {
    @Test func workEnvParsing() {
        let env = WorkEnv(text: """
        # comment
        ZEBRA_LLM_PROVIDER=bedrock
        AWS_REGION=eu-west-1
          ZEBRA_BEDROCK_SSO_PROFILE=first
        ZEBRA_BEDROCK_SSO_PROFILE=work
        # ZEBRA_EGRESS_ALLOW=commented.example
        ZEBRA_EGRESS_ALLOW=bedrock-runtime.eu-west-1.amazonaws.com, .kagi.com
        ZEBRA_SYNC_CONFIDENTIAL_PATTERNS=a=b;;c
        EMPTY=
        not a line
        """)
        #expect(env["AWS_REGION"] == "eu-west-1")
        #expect(env["ZEBRA_BEDROCK_SSO_PROFILE"] == "work")  // last wins
        #expect(env["ZEBRA_EGRESS_ALLOW"] == "bedrock-runtime.eu-west-1.amazonaws.com, .kagi.com")
        #expect(env["ZEBRA_SYNC_CONFIDENTIAL_PATTERNS"] == "a=b;;c")
        #expect(env["EMPTY"] == nil)
    }

    @Test func profileAndRegionResolution() {
        let env = WorkEnv(values: ["ZEBRA_BEDROCK_SSO_PROFILE": "work", "AWS_REGION": "eu-west-1"])
        var p = Preferences()
        #expect(p.resolvedProfile(env) == "work")
        #expect(p.resolvedRegion(env) == "eu-west-1")
        #expect(p.resolvedProfile(nil) == nil)
        p.awsProfile = "other"
        p.awsRegion = "us-east-1"
        #expect(p.resolvedProfile(env) == "other")
        #expect(p.resolvedRegion(env) == "us-east-1")
    }

    @Test func preferencesRoundTripAndDefaults() throws {
        let suite = "zebrawork-tests-\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let store = UserDefaultsPreferencesStore(defaults: defaults)
        #expect(store.load() == Preferences())
        var p = Preferences()
        p.awsProfile = "work"
        p.port = 8200
        p.runtime = "podman"
        p.imageRef = "registry.gitlab.com/gidley/zebra/zebra-app:latest"
        p.proxyEnabled = false
        store.save(p)
        #expect(store.load() == p)
        // An older blob without newer keys keeps their defaults.
        defaults.set(Data(#"{"awsProfile":"x"}"#.utf8), forKey: "preferences")
        let old = store.load()
        #expect(old.awsProfile == "x")
        #expect(old.proxyPort == 3129)
        #expect(old.tokenMode == "key")
    }

    @Test func registryHosts() {
        #expect(registryHost(of: "registry.gitlab.com/gidley/zebra/zebra-app:1.0") == "registry.gitlab.com")
        #expect(registryHost(of: "localhost:5000/zebra-app") == "localhost:5000")
        #expect(registryHost(of: "pgvector/pgvector:pg17") == nil)
        #expect(registryHost(of: "zebra-app:current") == nil)
    }
}

@Suite struct CommandTests {
    @Test func scriptCommandsCarrySettingsNotSecrets() {
        var prefs = Preferences()
        prefs.port = 8200
        prefs.runtime = "podman"
        let f = makeFactory(home: URL(fileURLWithPath: "/h"), prefs: prefs)
        let status = f.status()
        #expect(status.executable == "/bin/bash")
        #expect(status.arguments == ["/App/Contents/Resources/src/deploy/mac-container/zebra-work.sh", "status", "--json"])
        #expect(status.environment["ZEBRA_WORK_PORT"] == "8200")
        #expect(status.environment["ZEBRA_WORK_RUNTIME"] == "podman")
        #expect(status.environment["ZEBRA_WORK_SRC"] == "/App/Contents/Resources/src")
        #expect(status.environment["ZEBRA_WORK_HOME"] == "/h")
        #expect(status.logName == nil)
        #expect(f.upgrade(image: "r.example/z:1").arguments.suffix(3) == ["upgrade", "--image", "r.example/z:1"])
    }

    @Test func tokenRefreshCommand() throws {
        let f = makeFactory(home: URL(fileURLWithPath: "/h"))
        let c = try #require(f.tokenRefresh())
        #expect(c.executable == "uv")
        #expect(c.arguments == [
            "run", "--script", "/App/Contents/Resources/src/deploy/mac-container/bedrock-token/bedrock_token.py",
            "--mode", "key", "--profile", "work", "--region", "eu-west-1", "--out", "/h/bridge/bedrock-token",
        ])
        #expect(makeFactory(env: nil).tokenRefresh() == nil)
        // Key mode needs a region; session mode does not.
        var prefs = Preferences()
        prefs.tokenMode = "session"
        let session = makeFactory(prefs: prefs, env: WorkEnv(values: ["ZEBRA_BEDROCK_SSO_PROFILE": "work"]))
        #expect(session.tokenRefresh()?.arguments.contains("--region") == false)
        #expect(makeFactory(env: WorkEnv(values: ["ZEBRA_BEDROCK_SSO_PROFILE": "work"])).tokenRefresh() == nil)
    }

    @Test func hostproxyCommand() {
        var prefs = Preferences()
        prefs.proxyUpstream = "proxy.corp:8080"
        let f = makeFactory(home: URL(fileURLWithPath: "/h"), prefs: prefs,
                            env: WorkEnv(values: ["ZEBRA_EGRESS_ALLOW": "a.example,b.example"]))
        let c = f.hostproxy()
        #expect(c.executable == "uv")
        #expect(c.arguments == [
            "run", "--script", "/App/Contents/Resources/src/deploy/mac-container/hostproxy/hostproxy.py",
            "--listen", "127.0.0.1:3129", "--allow-file", "/h/hostproxy-allow.txt", "--upstream", "proxy.corp:8080",
        ])
        #expect(c.environment["ZEBRA_EGRESS_ALLOW"] == "a.example,b.example")
    }

    @Test func registryLoginKeepsTheTokenOutOfArgumentsAndDescription() {
        let f = makeFactory()
        let cred = RegistryCredential(registry: "registry.gitlab.com", username: "deploy", secret: "glpat-SECRET")
        let c = f.registryLogin(cred)
        #expect(c.arguments == ["registry", "login", "--username", "deploy", "--password-stdin", "registry.gitlab.com"])
        #expect(c.stdin == Data("glpat-SECRET".utf8))
        #expect(!c.description.contains("SECRET"))
        #expect(!c.arguments.joined().contains("SECRET"))
    }

    @Test func minimalEnvironment() {
        let env = ProcessEnvironment.make(
            extra: ["ZEBRA_WORK_PORT": "8100"],
            base: ["HOME": "/Users/x", "PATH": "/usr/bin", "AWS_SECRET_ACCESS_KEY": "s", "OPENROUTER_API_KEY": "k"])
        #expect(env["HOME"] == "/Users/x")
        #expect(env["PATH"]?.hasPrefix("/opt/homebrew/bin:/usr/local/bin") == true)
        #expect(env["AWS_SECRET_ACCESS_KEY"] == nil)
        #expect(env["OPENROUTER_API_KEY"] == nil)
        #expect(env["ZEBRA_WORK_PORT"] == "8100")
    }

    @Test func locateSearchesHomebrew() {
        #expect(ProcessEnvironment.locate("uv") { $0 == "/opt/homebrew/bin/uv" } == "/opt/homebrew/bin/uv")
        #expect(ProcessEnvironment.locate("aws") { $0 == "/usr/local/bin/aws" } == "/usr/local/bin/aws")
        #expect(ProcessEnvironment.locate("nope") { _ in false } == nil)
    }
}

@Suite struct MenuModelTests {
    let now = Date(timeIntervalSince1970: 1_800_000_000)

    func titles(_ rows: [MenuRow]) -> [String] {
        rows.compactMap {
            switch $0 {
            case .header(let t, _), .info(let t, _), .action(_, let t, _, _), .toggle(_, let t, _): t
            case .separator: nil
            }
        }
    }

    @Test func expiredPutsLoginFirstAndProminent() {
        let s = Snapshot(stack: try! StackStatus.parse(statusJSON), proxy: .healthy, bedrock: .expired)
        let rows = MenuModel.rows(s, prefs: Preferences(), launchAtLogin: true, needsSetup: false, now: now)
        #expect(rows[0] == .header("AWS login expired", symbol: "key.slash"))
        #expect(rows[1] == .action(.login, "Log in to AWS…", enabled: true, prominent: true))
        #expect(rows.filter { if case .action(.login, _, _, _) = $0 { true } else { false } }.count == 1)
    }

    @Test func healthyMenu() {
        let s = Snapshot(stack: try! StackStatus.parse(statusJSON), proxy: .healthy,
                         bedrock: .valid(expiresAt: now.addingTimeInterval(3 * 3600 + 600)))
        let rows = MenuModel.rows(s, prefs: Preferences(), launchAtLogin: false, needsSetup: false, now: now)
        let t = titles(rows)
        #expect(t.first == "Zebra is up")
        #expect(t.contains("Stack: 4/4 running"))
        #expect(t.contains("zebra-web: running"))
        #expect(t.contains("Bedrock: expires in 3 h 10 min"))
        #expect(t.contains("Proxy: running on 127.0.0.1:3129"))
        #expect(rows.contains(.action(.openZebra, "Open Zebra (127.0.0.1:8100)", enabled: true, prominent: false)))
        #expect(rows.contains(.action(.stopStack, "Stop stack", enabled: true, prominent: false)))
        #expect(rows.contains(.action(.login, "Log in to AWS…", enabled: true, prominent: false)))
        #expect(rows.contains(.toggle(.launchAtLogin, "Launch at login", on: false)))
        #expect(rows.last == .action(.quit, "Quit Zebra Work…", enabled: true, prominent: false))
    }

    @Test func downMenuOffersStartAndSetup() {
        let s = Snapshot(stack: nil, stackError: "no work.env", proxy: .notRunning("exited with status 1"))
        let rows = MenuModel.rows(s, prefs: Preferences(), launchAtLogin: false, needsSetup: true, now: now)
        #expect(rows.contains(.action(.setup, "Set up Zebra Work…", enabled: true, prominent: true)))
        #expect(rows.contains(.action(.startStack, "Start stack", enabled: true, prominent: false)))
        #expect(rows.contains(.action(.openZebra, "Open Zebra (127.0.0.1:8100)", enabled: false, prominent: false)))
        #expect(titles(rows).contains("Proxy: stopped (exited with status 1)"))
    }

    @Test func busyDisablesStackActions() {
        let s = Snapshot(stack: try! StackStatus.parse(statusJSON), proxy: .healthy, bedrock: .valid(expiresAt: nil),
                         busy: "Starting the stack…")
        let rows = MenuModel.rows(s, prefs: Preferences(), launchAtLogin: false, needsSetup: false, now: now)
        #expect(rows.contains(.info("Starting the stack…", indent: 0)))
        #expect(rows.contains(.action(.stopStack, "Stop stack", enabled: false, prominent: false)))
        #expect(rows.contains(.action(.upgrade, "Upgrade…", enabled: false, prominent: false)))
    }
}
