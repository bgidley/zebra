import Foundation

/// Posts user notifications. The app's implementation uses UserNotifications with a "Log in"
/// action; tests record calls.
public protocol Notifier: Sendable {
    func bedrockExpired(profile: String?) async
    func bedrockRestored() async
}

public struct SilentNotifier: Notifier {
    public init() {}
    public func bedrockExpired(profile: String?) async {}
    public func bedrockRestored() async {}
}

/// Launch at login (SMAppService.mainApp in the app).
public protocol LoginItemControlling: Sendable {
    var isEnabled: Bool { get }
    func setEnabled(_ enabled: Bool) throws
}

/// HTTP GET used for the proxy liveness probe.
public protocol HealthProber: Sendable {
    /// Status code and body, or `nil` when nothing answered.
    func get(_ url: URL, timeout: TimeInterval) async -> (status: Int, body: String)?
}

public struct URLSessionProber: HealthProber {
    public init() {}

    public func get(_ url: URL, timeout: TimeInterval) async -> (status: Int, body: String)? {
        var req = URLRequest(url: url, timeoutInterval: timeout)
        req.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = [:]  // probe the proxy directly, never through one
        let session = URLSession(configuration: config)
        defer { session.finishTasksAndInvalidate() }
        guard let (data, resp) = try? await session.data(for: req),
              let http = resp as? HTTPURLResponse else { return nil }
        return (http.statusCode, String(decoding: data, as: UTF8.self))
    }
}

/// Time, injectable so tests run the supervisor's loops without waiting.
public protocol SupervisorClock: Sendable {
    func now() -> Date
    func sleep(for duration: Duration) async throws
}

public struct SystemClock: SupervisorClock {
    public init() {}
    public func now() -> Date { Date() }
    public func sleep(for duration: Duration) async throws { try await Task.sleep(for: duration) }
}

/// Exponential backoff for restarting the proxy: 1, 2, 4 … 60 s.
public enum Backoff {
    public static func delay(attempt: Int, base: Double = 1, cap: Double = 60) -> Duration {
        let secs = min(cap, base * pow(2, Double(max(0, attempt - 1))))
        return .milliseconds(Int(secs * 1000))
    }

    /// A child that ran this long counts as healthy: the next failure starts again at 1 s.
    public static let stableAfter: TimeInterval = 60
}
