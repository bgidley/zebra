import Foundation

/// Where the work Zebra keeps its state; matches `zebra-work.sh`'s macOS defaults.
public struct WorkPaths: Sendable, Equatable {
    public var home: URL

    public init(home: URL) { self.home = home }

    /// `ZEBRA_WORK_HOME` (as in zebra-work.sh), else `~/Library/Application Support/ZebraWork`.
    public static var standard: WorkPaths {
        if let override = ProcessInfo.processInfo.environment["ZEBRA_WORK_HOME"], !override.isEmpty {
            return WorkPaths(home: URL(fileURLWithPath: override, isDirectory: true))
        }
        let fm = FileManager.default
        let support = fm.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/ZebraWork", isDirectory: true)
        return WorkPaths(home: support)
    }

    public var workEnv: URL { home.appendingPathComponent("work.env") }
    public var bridge: URL { home.appendingPathComponent("bridge", isDirectory: true) }
    public var tokenFile: URL { bridge.appendingPathComponent("bedrock-token") }
    public var defaultAllowlist: URL { home.appendingPathComponent("hostproxy-allow.txt") }

    /// `~/Library/Logs/ZebraWork`, or `$ZEBRA_WORK_HOME/logs` when that is set (smoke runs).
    public static var logs: URL {
        if let override = ProcessInfo.processInfo.environment["ZEBRA_WORK_HOME"], !override.isEmpty {
            return URL(fileURLWithPath: override).appendingPathComponent("logs", isDirectory: true)
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/ZebraWork", isDirectory: true)
    }
}

/// `work.env`: `KEY=value` lines, no quotes, no shell expansion, the last value wins (the same
/// rules as `env_value` in zebra-work.sh). Values are held in memory only, never logged.
public struct WorkEnv: Sendable, Equatable {
    public private(set) var values: [String: String]

    public init(values: [String: String] = [:]) { self.values = values }

    public init(text: String) {
        var v: [String: String] = [:]
        for raw in text.split(whereSeparator: \.isNewline) {
            let line = raw.trimmingCharacters(in: .whitespaces)
            if line.isEmpty || line.hasPrefix("#") { continue }
            guard let eq = line.firstIndex(of: "=") else { continue }
            let key = String(line[..<eq]).trimmingCharacters(in: .whitespaces)
            guard !key.isEmpty, !key.contains(" ") else { continue }
            v[key] = String(line[line.index(after: eq)...])
        }
        values = v
    }

    public static func load(_ url: URL) -> WorkEnv? {
        guard let text = try? String(contentsOf: url, encoding: .utf8) else { return nil }
        return WorkEnv(text: text)
    }

    public subscript(key: String) -> String? {
        guard let v = values[key], !v.isEmpty else { return nil }
        return v
    }
}

/// The owner's preferences (UserDefaults). Empty strings mean "use the default / work.env".
public struct Preferences: Sendable, Equatable, Codable {
    public var awsProfile = ""
    public var awsRegion = ""
    /// `key` (Bedrock API key, default) or `session` (see the runbook).
    public var tokenMode = "key"
    public var port = 8100
    public var runtime = "container"
    public var allowlistPath = ""
    public var imageRef = ""
    public var proxyEnabled = true
    public var proxyPort = 3129
    /// Corporate proxy in front of the Mac (`host:port`), passed to hostproxy as `--upstream`.
    public var proxyUpstream = ""

    public init() {}

    /// Profile: preferences first, then `ZEBRA_BEDROCK_SSO_PROFILE`, then `AWS_PROFILE` in work.env.
    public func resolvedProfile(_ env: WorkEnv?) -> String? {
        if !awsProfile.isEmpty { return awsProfile }
        return env?["ZEBRA_BEDROCK_SSO_PROFILE"] ?? env?["AWS_PROFILE"]
    }

    public func resolvedRegion(_ env: WorkEnv?) -> String? {
        if !awsRegion.isEmpty { return awsRegion }
        return env?["AWS_REGION"]
    }

    public func resolvedAllowlist(_ paths: WorkPaths) -> URL {
        allowlistPath.isEmpty ? paths.defaultAllowlist : URL(fileURLWithPath: (allowlistPath as NSString).expandingTildeInPath)
    }

    public var zebraURL: URL { URL(string: "http://127.0.0.1:\(port)/")! }
    public var proxyHealthURL: URL { URL(string: "http://127.0.0.1:\(proxyPort)/__zebra_proxy_health")! }
}

public protocol PreferencesStore: Sendable {
    func load() -> Preferences
    func save(_ prefs: Preferences)
}

/// Stored as one JSON blob under `preferences` so adding a field needs no migration.
public struct UserDefaultsPreferencesStore: PreferencesStore, @unchecked Sendable {
    let defaults: UserDefaults
    static let key = "preferences"

    public init(defaults: UserDefaults = .standard) { self.defaults = defaults }

    public func load() -> Preferences {
        guard let data = defaults.data(forKey: Self.key),
              let prefs = try? JSONDecoder().decode(Preferences.self, from: data)
        else { return Preferences() }
        return prefs
    }

    public func save(_ prefs: Preferences) {
        if let data = try? JSONEncoder().encode(prefs) { defaults.set(data, forKey: Self.key) }
    }
}

extension Preferences {
    // Decode field by field so an older blob (missing keys) keeps the defaults.
    public init(from decoder: Decoder) throws {
        self.init()
        let c = try decoder.container(keyedBy: CodingKeys.self)
        awsProfile = try c.decodeIfPresent(String.self, forKey: .awsProfile) ?? awsProfile
        awsRegion = try c.decodeIfPresent(String.self, forKey: .awsRegion) ?? awsRegion
        tokenMode = try c.decodeIfPresent(String.self, forKey: .tokenMode) ?? tokenMode
        port = try c.decodeIfPresent(Int.self, forKey: .port) ?? port
        runtime = try c.decodeIfPresent(String.self, forKey: .runtime) ?? runtime
        allowlistPath = try c.decodeIfPresent(String.self, forKey: .allowlistPath) ?? allowlistPath
        imageRef = try c.decodeIfPresent(String.self, forKey: .imageRef) ?? imageRef
        proxyEnabled = try c.decodeIfPresent(Bool.self, forKey: .proxyEnabled) ?? proxyEnabled
        proxyPort = try c.decodeIfPresent(Int.self, forKey: .proxyPort) ?? proxyPort
        proxyUpstream = try c.decodeIfPresent(String.self, forKey: .proxyUpstream) ?? proxyUpstream
    }
}
