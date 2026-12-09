import Foundation

/// The scripts the app drives. In the .app they live in `Contents/Resources/src/deploy/mac-container/`,
/// the repo layout, so `zebra-work.sh` finds `pg/roles.sql` next to itself and the egress
/// Containerfile under `ZEBRA_WORK_SRC` (= `Resources/src`) without a repo checkout.
public struct BundledResources: Sendable, Equatable {
    /// The `src` folder (stands in for the repo root).
    public var srcRoot: URL

    public init(srcRoot: URL) { self.srcRoot = srcRoot }

    public var macContainer: URL { srcRoot.appendingPathComponent("deploy/mac-container") }
    public var zebraWorkScript: URL { macContainer.appendingPathComponent("zebra-work.sh") }
    public var hostproxy: URL { macContainer.appendingPathComponent("hostproxy/hostproxy.py") }
    public var tokenScript: URL { macContainer.appendingPathComponent("bedrock-token/bedrock_token.py") }
    public var workEnvExample: URL { macContainer.appendingPathComponent("work.env.example") }

    /// `ZEBRA_WORK_RESOURCES` (a repo root, for `swift run` during development), else the bundle.
    public static func locate(
        bundle: Bundle = .main, env: [String: String] = ProcessInfo.processInfo.environment
    ) -> BundledResources? {
        if let override = env["ZEBRA_WORK_RESOURCES"], !override.isEmpty {
            return BundledResources(srcRoot: URL(fileURLWithPath: override))
        }
        guard let res = bundle.resourceURL?.appendingPathComponent("src") else { return nil }
        let r = BundledResources(srcRoot: res)
        return FileManager.default.fileExists(atPath: r.zebraWorkScript.path) ? r : nil
    }
}

public enum StackAction: String, Sendable, CaseIterable {
    case up, down, restart

    public var busyText: String {
        switch self {
        case .up: "Starting the stack…"
        case .down: "Stopping the stack…"
        case .restart: "Restarting web and daemon…"
        }
    }
}

/// Builds every subprocess the app runs. Pure: tested without running anything.
public struct CommandFactory: Sendable {
    public var resources: BundledResources
    public var paths: WorkPaths
    public var prefs: Preferences
    public var workEnv: WorkEnv?

    public init(resources: BundledResources, paths: WorkPaths, prefs: Preferences, workEnv: WorkEnv?) {
        self.resources = resources
        self.paths = paths
        self.prefs = prefs
        self.workEnv = workEnv
    }

    /// Settings `zebra-work.sh` reads. No secrets: work.env is read by the script itself.
    var scriptEnv: [String: String] {
        [
            "ZEBRA_WORK_RUNTIME": prefs.runtime,
            "ZEBRA_WORK_PORT": String(prefs.port),
            "ZEBRA_WORK_HOME": paths.home.path,
            "ZEBRA_WORK_SRC": resources.srcRoot.path,
        ]
    }

    func script(_ args: [String], timeout: Duration, log: String? = "zebra-work") -> Command {
        Command("/bin/bash", [resources.zebraWorkScript.path] + args, environment: scriptEnv,
                timeout: timeout, logName: log)
    }

    /// Polled every 15 s; not logged (it would flood the log).
    public func status() -> Command { script(["status", "--json"], timeout: .seconds(30), log: nil) }

    public func stack(_ action: StackAction) -> Command {
        script([action.rawValue], timeout: action == .down ? .seconds(180) : .seconds(1200))
    }

    public func upgrade(image: String) -> Command {
        script(["upgrade", "--image", image], timeout: .seconds(1800))
    }

    /// The container runtime binary (`container` or `podman`).
    public var runtimeBinary: String { prefs.runtime == "podman" ? "podman" : "container" }

    public func pull(image: String) -> Command {
        let args = prefs.runtime == "podman" ? ["pull", image] : ["image", "pull", image]
        return Command(runtimeBinary, args, timeout: .seconds(1800), logName: "zebra-work")
    }

    public func tag(_ source: String, _ target: String) -> Command {
        let args = prefs.runtime == "podman" ? ["tag", source, target] : ["image", "tag", source, target]
        return Command(runtimeBinary, args, timeout: .seconds(60), logName: "zebra-work")
    }

    /// The password travels on stdin only (never an argument, never logged).
    public func registryLogin(_ cred: RegistryCredential) -> Command {
        let args = prefs.runtime == "podman"
            ? ["login", "--username", cred.username, "--password-stdin", cred.registry]
            : ["registry", "login", "--username", cred.username, "--password-stdin", cred.registry]
        return Command(runtimeBinary, args, stdin: Data(cred.secret.utf8), timeout: .seconds(120),
                       logName: "zebra-work")
    }

    public var profile: String? { prefs.resolvedProfile(workEnv) }
    public var region: String? { prefs.resolvedRegion(workEnv) }

    /// `nil` when no profile is configured (or no region in key mode).
    public func tokenRefresh() -> Command? {
        guard let profile else { return nil }
        let mode = prefs.tokenMode == "session" ? "session" : "key"
        var args = ["run", "--script", resources.tokenScript.path, "--mode", mode, "--profile", profile]
        if let region { args += ["--region", region] } else if mode == "key" { return nil }
        args += ["--out", paths.tokenFile.path]
        // First run resolves boto3 with uv: allow time for the download.
        return Command("uv", args, timeout: .seconds(300), logName: "bedrock-token")
    }

    public func ssoLogin() -> Command? {
        guard let profile else { return nil }
        // Opens the browser; the owner has up to 10 minutes to approve.
        return Command("aws", ["sso", "login", "--profile", profile], timeout: .seconds(600), logName: "aws-sso")
    }

    /// The host proxy. It runs under `uv run --script`, not `/usr/bin/python3`: on a Mac without
    /// the Command Line Tools `/usr/bin/python3` is only a stub that pops up an install dialog,
    /// while `uv` is already required (the token refresher) and brings its own Python. The
    /// script is stdlib-only, so uv resolves nothing and starts it in well under a second.
    public var proxyEndpoint: ProxyEndpoint { prefs.proxyEndpoint(workEnv) }

    public func hostproxy() -> Command {
        var args = [
            "run", "--script", resources.hostproxy.path,
            "--listen", proxyEndpoint.listenArgument,
            "--allow-file", prefs.resolvedAllowlist(paths).path,
        ]
        if !prefs.proxyUpstream.isEmpty { args += ["--upstream", prefs.proxyUpstream] }
        var env: [String: String] = [:]
        // The same list the egress container gets, so the two cannot drift.
        if let allow = workEnv?["ZEBRA_EGRESS_ALLOW"] { env["ZEBRA_EGRESS_ALLOW"] = allow }
        return Command("uv", args, environment: env, timeout: .seconds(0), logName: "hostproxy")
    }

    /// `<prefix>-app:current`, the tag `zebra-work.sh up` runs.
    public func currentAppTag(prefix: String = "zebra") -> String { "\(prefix)-app:current" }
}
