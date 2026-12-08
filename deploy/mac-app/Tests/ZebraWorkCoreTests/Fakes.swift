import Foundation
@testable import ZebraWorkCore

final class Locked<T>: @unchecked Sendable {
    private let lock = NSLock()
    private var value: T
    init(_ v: T) { value = v }
    func with<R>(_ f: (inout T) -> R) -> R { lock.lock(); defer { lock.unlock() }; return f(&value) }
    var get: T { with { $0 } }
}

final class FakeChild: ChildProcess, @unchecked Sendable {
    let pid: Int32
    private let state = Locked<(code: Int32?, waiters: [CheckedContinuation<Int32, Never>])>((nil, []))

    init(pid: Int32) { self.pid = pid }

    func exit(_ code: Int32) {
        let waiters = state.with { s -> [CheckedContinuation<Int32, Never>] in
            guard s.code == nil else { return [] }
            s.code = code
            defer { s.waiters = [] }
            return s.waiters
        }
        for w in waiters { w.resume(returning: code) }
    }

    func terminate() { exit(15) }

    var exited: Bool { state.get.code != nil }

    func waitForExit() async -> Int32 {
        await withCheckedContinuation { cont in
            let done = state.with { s -> Int32? in
                if let c = s.code { return c }
                s.waiters.append(cont)
                return nil
            }
            if let done { cont.resume(returning: done) }
        }
    }
}

/// Records every command; answers `run` with the first matching handler.
final class FakeLauncher: ProcessLauncher, @unchecked Sendable {
    let ran = Locked<[Command]>([])
    let spawned = Locked<[FakeChild]>([])
    let handlers = Locked<[(match: (Command) -> Bool, result: (Command) -> ProcessResult)]>([])
    var spawnFails = false

    func on(_ match: @escaping (Command) -> Bool, _ result: @escaping (Command) -> ProcessResult) {
        handlers.with { $0.append((match, result)) }
    }

    func on(arg: String, exit: Int32, stdout: String = "") {
        on({ $0.arguments.contains(arg) }) { _ in ProcessResult(exitCode: exit, stdout: stdout) }
    }

    func run(_ command: Command) async -> ProcessResult {
        ran.with { $0.append(command) }
        for h in handlers.get where h.match(command) { return h.result(command) }
        return ProcessResult(exitCode: 0)
    }

    func spawn(_ command: Command) throws -> any ChildProcess {
        ran.with { $0.append(command) }
        if spawnFails { throw CocoaError(.executableNotLoadable) }
        let child = FakeChild(pid: Int32(100 + spawned.get.count))
        spawned.with { $0.append(child) }
        return child
    }

    var descriptions: [String] { ran.get.map(\.description) }
}

struct FakeProber: HealthProber {
    let reply: Locked<(status: Int, body: String)?>
    init(_ reply: (status: Int, body: String)? = (200, "ok")) { self.reply = Locked(reply) }
    func get(_ url: URL, timeout: TimeInterval) async -> (status: Int, body: String)? { reply.get }
}

final class RecordingNotifier: Notifier, @unchecked Sendable {
    let events = Locked<[String]>([])
    func bedrockExpired(profile: String?) async { events.with { $0.append("expired:\(profile ?? "-")") } }
    func bedrockRestored() async { events.with { $0.append("restored") } }
}

/// `now` is settable; sleeps for the long poll/token intervals block until cancelled, short ones
/// (the proxy backoff) return at once.
final class FakeClock: SupervisorClock, @unchecked Sendable {
    let current = Locked(Date(timeIntervalSince1970: 1_800_000_000))
    let sleeps = Locked<[Duration]>([])
    func now() -> Date { current.get }
    func advance(_ s: TimeInterval) { current.with { $0 = $0.addingTimeInterval(s) } }
    func sleep(for duration: Duration) async throws {
        sleeps.with { $0.append(duration) }
        if duration >= .seconds(15) {
            try await Task.sleep(for: .seconds(3600))
        } else {
            await Task.yield()
        }
    }
}

struct FakeCredentials: RegistryCredentialStore {
    var cred: RegistryCredential?
    func credential(for registry: String) -> RegistryCredential? { cred?.registry == registry ? cred : nil }
}

func eventually(_ timeout: Duration = .seconds(3), _ check: () async -> Bool) async -> Bool {
    let deadline = ContinuousClock.now + timeout
    while ContinuousClock.now < deadline {
        if await check() { return true }
        try? await Task.sleep(for: .milliseconds(10))
    }
    return await check()
}

func tempDir() -> URL {
    let url = FileManager.default.temporaryDirectory.appendingPathComponent("zebrawork-tests-\(UUID().uuidString)")
    try! FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
    return url
}

func makeFactory(
    home: URL = tempDir(), prefs: Preferences = Preferences(),
    env: WorkEnv? = WorkEnv(values: ["ZEBRA_BEDROCK_SSO_PROFILE": "work", "AWS_REGION": "eu-west-1"])
) -> CommandFactory {
    CommandFactory(
        resources: BundledResources(srcRoot: URL(fileURLWithPath: "/App/Contents/Resources/src")),
        paths: WorkPaths(home: home), prefs: prefs, workEnv: env)
}

let statusJSON = """
{"runtime":"container","prefix":"zebra","port":8100,"home":"/h","containers":{"pg":"running","egress":"running","web":"running","daemon":"running"},"images":{"current":"sha256:abc","previous":null},"volume_pg":true,"health":true}
"""

func statusJSON(web: String = "running", health: Bool = true, current: String? = "sha256:abc") -> String {
    let cur = current.map { "\"\($0)\"" } ?? "null"
    return """
    {"runtime":"container","prefix":"zebra","port":8100,"home":"/h","containers":{"pg":"running","egress":"running","web":"\(web)","daemon":"running"},"images":{"current":\(cur),"previous":null},"volume_pg":true,"health":\(health)}
    """
}
