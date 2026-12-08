import Foundation

/// `zebra-work.sh status --json`.
public struct StackStatus: Sendable, Equatable, Decodable {
    public struct Containers: Sendable, Equatable, Decodable {
        public var pg: String
        public var egress: String
        public var web: String
        public var daemon: String

        public init(pg: String, egress: String, web: String, daemon: String) {
            self.pg = pg; self.egress = egress; self.web = web; self.daemon = daemon
        }

        /// In display order.
        public var all: [(name: String, state: String)] {
            [("pg", pg), ("egress", egress), ("web", web), ("daemon", daemon)]
        }
    }

    public struct Images: Sendable, Equatable, Decodable {
        public var current: String?
        public var previous: String?
    }

    public var runtime: String
    public var prefix: String
    public var port: Int
    public var home: String
    public var containers: Containers
    public var images: Images
    public var volumePg: Bool
    public var health: Bool

    enum CodingKeys: String, CodingKey {
        case runtime, prefix, port, home, containers, images, health
        case volumePg = "volume_pg"
    }

    public static func parse(_ text: String) throws -> StackStatus {
        // Tolerate log lines before the JSON object (e.g. the runtime starting up).
        guard let start = text.firstIndex(of: "{"), let end = text.lastIndex(of: "}") else {
            throw StatusError.noJSON
        }
        return try JSONDecoder().decode(StackStatus.self, from: Data(text[start...end].utf8))
    }

    public var runningCount: Int { containers.all.filter { $0.state == "running" }.count }
    public var allRunning: Bool { runningCount == 4 }
}

public enum StatusError: Error, Equatable { case noJSON }

public enum ProxyState: Sendable, Equatable {
    case disabled
    case starting
    case healthy
    /// Running but not answering its health probe.
    case unhealthy
    /// Exited; restarting after a backoff.
    case restarting(attempt: Int)
    case notRunning(String)
}

public enum BedrockState: Sendable, Equatable {
    case unknown
    case valid(expiresAt: Date?)
    /// The refresher exited 1 or the token file is past its expiry: the owner must log in.
    case expired
    /// The refresher could not run (no uv, no profile, ...): not an SSO problem.
    case error(String)

    public var isExpired: Bool { self == .expired }
}

public enum OverallState: String, Sendable, Equatable {
    case up, degraded, down, bedrockExpired, unknown

    public var title: String {
        switch self {
        case .up: "Zebra is up"
        case .degraded: "Zebra is degraded"
        case .down: "Zebra is down"
        case .bedrockExpired: "AWS login expired"
        case .unknown: "Checking…"
        }
    }

    /// SF Symbol for the status item.
    public var symbol: String {
        switch self {
        case .up: "checkmark.circle.fill"
        case .degraded: "exclamationmark.triangle.fill"
        case .down: "xmark.octagon.fill"
        case .bedrockExpired: "key.slash"
        case .unknown: "questionmark.circle"
        }
    }
}

/// Everything the menu shows; recomputed by the supervisor after every probe.
public struct Snapshot: Sendable, Equatable {
    public var stack: StackStatus?
    /// Why the last `status --json` failed, if it did.
    public var stackError: String?
    public var proxy: ProxyState
    public var bedrock: BedrockState
    /// A long-running stack action in progress ("Starting the stack…").
    public var busy: String?

    public init(
        stack: StackStatus? = nil, stackError: String? = nil, proxy: ProxyState = .starting,
        bedrock: BedrockState = .unknown, busy: String? = nil
    ) {
        self.stack = stack
        self.stackError = stackError
        self.proxy = proxy
        self.bedrock = bedrock
        self.busy = busy
    }

    public var overall: OverallState { OverallState.compute(self) }
}

extension OverallState {
    /// - unknown: no answer from the stack yet;
    /// - down: no container running and web not healthy;
    /// - bedrockExpired: the stack runs but cannot call the LLM until the owner logs in;
    /// - up: four containers running, healthy, proxy healthy (or disabled), Bedrock valid;
    /// - degraded: anything in between.
    public static func compute(_ s: Snapshot) -> OverallState {
        guard let stack = s.stack else {
            return s.stackError == nil ? .unknown : .down
        }
        if stack.runningCount == 0 && !stack.health { return .down }
        if s.bedrock.isExpired { return .bedrockExpired }
        let proxyOK = s.proxy == .healthy || s.proxy == .disabled
        let bedrockOK: Bool = if case .valid = s.bedrock { true } else { false }
        if stack.allRunning && stack.health && proxyOK && bedrockOK { return .up }
        return .degraded
    }
}

/// Reads the bridge token file for its expiry only; the credential itself is dropped at once.
public enum BedrockTokenFile {
    public static func expiry(of url: URL) -> Date? {
        guard let data = try? Data(contentsOf: url) else { return nil }
        return expiry(json: data)
    }

    /// `{"token", "expires_at"}` (key mode) or process-credential JSON with `Expiration`.
    public static func expiry(json data: Data) -> Date? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        guard let raw = (obj["expires_at"] ?? obj["Expiration"]) as? String else { return nil }
        return parseISO(raw)
    }

    static func parseISO(_ s: String) -> Date? {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        if let d = f.date(from: s) { return d }
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f.date(from: s)
    }
}

public enum DurationText {
    /// "3 h 12 min", "45 min", "under a minute", "expired".
    public static func until(_ date: Date, now: Date) -> String {
        let secs = Int(date.timeIntervalSince(now))
        if secs <= 0 { return "expired" }
        if secs < 60 { return "under a minute" }
        let h = secs / 3600, m = (secs % 3600) / 60
        if h == 0 { return "\(m) min" }
        return m == 0 ? "\(h) h" : "\(h) h \(m) min"
    }
}
