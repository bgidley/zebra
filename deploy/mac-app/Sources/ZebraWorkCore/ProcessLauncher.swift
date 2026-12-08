import Foundation

/// A subprocess to run. `description` is what may be logged: executable and arguments only.
/// The environment and `stdin` are never logged (they can carry secrets: a registry token is
/// passed on stdin, never as an argument).
public struct Command: Sendable, Equatable, CustomStringConvertible {
    /// Program name (resolved on `ProcessEnvironment.searchPath`) or an absolute path.
    public var executable: String
    public var arguments: [String]
    /// Extra variables merged over the minimal base environment.
    public var environment: [String: String]
    public var stdin: Data?
    public var timeout: Duration
    /// When set, stdout and stderr are appended to `<logs>/<logName>.log`.
    public var logName: String?

    public init(
        _ executable: String, _ arguments: [String] = [], environment: [String: String] = [:],
        stdin: Data? = nil, timeout: Duration = .seconds(60), logName: String? = nil
    ) {
        self.executable = executable
        self.arguments = arguments
        self.environment = environment
        self.stdin = stdin
        self.timeout = timeout
        self.logName = logName
    }

    public var description: String { ([executable] + arguments).joined(separator: " ") }
}

public struct ProcessResult: Sendable, Equatable {
    public var exitCode: Int32
    public var stdout: String
    public var stderr: String
    public var timedOut: Bool

    public init(exitCode: Int32, stdout: String = "", stderr: String = "", timedOut: Bool = false) {
        self.exitCode = exitCode
        self.stdout = stdout
        self.stderr = stderr
        self.timedOut = timedOut
    }

    public var succeeded: Bool { exitCode == 0 && !timedOut }
    /// Exit code used when the program could not be started at all.
    public static let launchFailure: Int32 = 127
}

/// A long-running child (the host proxy).
public protocol ChildProcess: AnyObject, Sendable {
    var pid: Int32 { get }
    func terminate()
    /// Waits until the child exits; returns its exit status.
    func waitForExit() async -> Int32
}

/// Injectable process launching: the real one wraps `Foundation.Process`; tests use a fake.
public protocol ProcessLauncher: Sendable {
    /// Runs to completion (or until `command.timeout`, then SIGTERM, then SIGKILL).
    func run(_ command: Command) async -> ProcessResult
    /// Starts a long-running child whose output goes to its log.
    func spawn(_ command: Command) throws -> any ChildProcess
}

/// The environment every subprocess gets: a minimal allowlist of the app's own variables plus a
/// PATH that finds Homebrew tools (a login-item app starts with launchd's bare PATH).
public enum ProcessEnvironment {
    public static let searchPath = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    static let passThrough = [
        "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "AWS_CONFIG_FILE",
        "AWS_SHARED_CREDENTIALS_FILE", "SSL_CERT_FILE", "UV_CACHE_DIR",
    ]

    public static func make(
        extra: [String: String], base: [String: String] = ProcessInfo.processInfo.environment
    ) -> [String: String] {
        var env: [String: String] = [:]
        for key in passThrough { if let v = base[key] { env[key] = v } }
        env["PATH"] = searchPath
        for (k, v) in extra { env[k] = v }
        return env
    }

    /// The first executable called `name` on `searchPath`, or `name` itself if it is a path.
    public static func locate(
        _ name: String, isExecutable: (String) -> Bool = FileManager.default.isExecutableFile
    ) -> String? {
        if name.contains("/") { return isExecutable(name) ? name : nil }
        for dir in searchPath.split(separator: ":") {
            let candidate = "\(dir)/\(name)"
            if isExecutable(candidate) { return candidate }
        }
        return nil
    }
}

/// Thread-safe byte accumulator for pipe readers.
final class OutputBuffer: @unchecked Sendable {
    private let lock = NSLock()
    private var data = Data()
    func append(_ chunk: Data) { lock.lock(); data.append(chunk); lock.unlock() }
    var string: String { lock.lock(); defer { lock.unlock() }; return String(decoding: data, as: UTF8.self) }
}

/// Appends to a log file under `~/Library/Logs/ZebraWork/`.
public final class LogSink: @unchecked Sendable {
    private let handle: FileHandle?
    private let lock = NSLock()

    public init(directory: URL, name: String) {
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let url = directory.appendingPathComponent("\(name).log")
        if !FileManager.default.fileExists(atPath: url.path) {
            FileManager.default.createFile(atPath: url.path, contents: nil, attributes: [.posixPermissions: 0o600])
        }
        handle = try? FileHandle(forWritingTo: url)
        _ = try? handle?.seekToEnd()
    }

    public func write(_ data: Data) {
        lock.lock(); defer { lock.unlock() }
        try? handle?.write(contentsOf: data)
    }

    public func line(_ text: String) {
        let stamp = ISO8601DateFormatter().string(from: Date())
        write(Data("[\(stamp)] \(text)\n".utf8))
    }

    public var fileHandle: FileHandle? { handle }
}

final class FoundationChild: ChildProcess, @unchecked Sendable {
    private let process: Process
    private let lock = NSLock()
    private var status: Int32?
    private var waiters: [CheckedContinuation<Int32, Never>] = []

    init(process: Process) { self.process = process }

    var pid: Int32 { process.processIdentifier }

    func exited(_ code: Int32) {
        lock.lock()
        status = code
        let pending = waiters
        waiters = []
        lock.unlock()
        for w in pending { w.resume(returning: code) }
    }

    func terminate() {
        guard process.isRunning else { return }
        process.terminate()
        let pid = process.processIdentifier
        DispatchQueue.global().asyncAfter(deadline: .now() + 5) { [weak self] in
            if self?.process.isRunning == true { kill(pid, SIGKILL) }
        }
    }

    func waitForExit() async -> Int32 {
        await withCheckedContinuation { cont in
            lock.lock()
            if let s = status { lock.unlock(); cont.resume(returning: s); return }
            waiters.append(cont)
            lock.unlock()
        }
    }
}

/// The real launcher. Programs are started through `/usr/bin/env` so a bare name resolves on the
/// augmented PATH; `env` execs the program, so the pid is the program's own.
public struct FoundationProcessLauncher: ProcessLauncher {
    public let logDirectory: URL

    public init(logDirectory: URL) { self.logDirectory = logDirectory }

    private func makeProcess(_ command: Command) -> Process {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        p.arguments = [command.executable] + command.arguments
        p.environment = ProcessEnvironment.make(extra: command.environment)
        p.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
        return p
    }

    public func run(_ command: Command) async -> ProcessResult {
        let process = makeProcess(command)
        let out = Pipe(), err = Pipe()
        process.standardOutput = out
        process.standardError = err
        let inPipe = Pipe()
        process.standardInput = command.stdin == nil ? FileHandle.nullDevice : inPipe
        let outBuf = OutputBuffer(), errBuf = OutputBuffer()
        let sink = command.logName.map { LogSink(directory: logDirectory, name: $0) }
        sink?.line("$ \(command.description)")
        out.fileHandleForReading.readabilityHandler = { h in
            let d = h.availableData
            outBuf.append(d); sink?.write(d)
        }
        err.fileHandleForReading.readabilityHandler = { h in
            let d = h.availableData
            errBuf.append(d); sink?.write(d)
        }
        let child = FoundationChild(process: process)
        process.terminationHandler = { p in child.exited(p.terminationStatus) }
        do {
            try process.run()
        } catch {
            sink?.line("could not start \(command.executable): \(error.localizedDescription)")
            return ProcessResult(exitCode: ProcessResult.launchFailure, stderr: error.localizedDescription)
        }
        if let input = command.stdin {
            try? inPipe.fileHandleForWriting.write(contentsOf: input)
            try? inPipe.fileHandleForWriting.close()
        }
        let timedOut = TimeoutFlag()
        let timer = Task {
            try? await Task.sleep(for: command.timeout)
            if !Task.isCancelled { timedOut.set(); child.terminate() }
        }
        let code = await child.waitForExit()
        timer.cancel()
        // Drain what is left in the pipes.
        out.fileHandleForReading.readabilityHandler = nil
        err.fileHandleForReading.readabilityHandler = nil
        if let rest = try? out.fileHandleForReading.readToEnd() { outBuf.append(rest); sink?.write(rest) }
        if let rest = try? err.fileHandleForReading.readToEnd() { errBuf.append(rest); sink?.write(rest) }
        sink?.line("exit \(code)\(timedOut.value ? " (timed out)" : "")")
        return ProcessResult(exitCode: code, stdout: outBuf.string, stderr: errBuf.string, timedOut: timedOut.value)
    }

    public func spawn(_ command: Command) throws -> any ChildProcess {
        let process = makeProcess(command)
        let sink = LogSink(directory: logDirectory, name: command.logName ?? "child")
        sink.line("$ \(command.description)")
        if let h = sink.fileHandle {
            process.standardOutput = h
            process.standardError = h
        }
        process.standardInput = FileHandle.nullDevice
        let child = FoundationChild(process: process)
        process.terminationHandler = { p in
            sink.line("exit \(p.terminationStatus)")
            child.exited(p.terminationStatus)
        }
        try process.run()
        return child
    }
}

final class TimeoutFlag: @unchecked Sendable {
    private let lock = NSLock()
    private var flag = false
    func set() { lock.lock(); flag = true; lock.unlock() }
    var value: Bool { lock.lock(); defer { lock.unlock() }; return flag }
}
