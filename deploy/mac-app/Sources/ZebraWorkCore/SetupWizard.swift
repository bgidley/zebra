import Foundation

public struct SetupCheck: Sendable, Equatable {
    public enum ID: String, Sendable { case runtime, aws, uv, workEnv, profile, image }

    public var id: ID
    public var title: String
    public var ok: Bool
    /// What to do when it fails.
    public var hint: String
}

/// First-run wizard: the checks it shows and the steps behind "Set up". The UI is SwiftUI in
/// the app; everything decidable is here.
public struct SetupWizard: Sendable {
    public var factory: CommandFactory
    let isExecutable: @Sendable (String) -> Bool
    let fileExists: @Sendable (String) -> Bool

    public init(
        factory: CommandFactory,
        isExecutable: @escaping @Sendable (String) -> Bool = { FileManager.default.isExecutableFile(atPath: $0) },
        fileExists: @escaping @Sendable (String) -> Bool = { FileManager.default.fileExists(atPath: $0) }
    ) {
        self.factory = factory
        self.isExecutable = isExecutable
        self.fileExists = fileExists
    }

    func has(_ tool: String) -> Bool { ProcessEnvironment.locate(tool, isExecutable: isExecutable) != nil }

    public func checks() -> [SetupCheck] {
        let rt = factory.runtimeBinary
        let rtHint = rt == "podman" ? "brew install podman"
            : "install Apple container from github.com/apple/container/releases"
        let envPath = factory.paths.workEnv.path
        return [
            SetupCheck(id: .runtime, title: "Container runtime (\(rt))", ok: has(rt), hint: rtHint),
            SetupCheck(id: .aws, title: "AWS CLI", ok: has("aws"), hint: "brew install awscli"),
            SetupCheck(id: .uv, title: "uv", ok: has("uv"), hint: "brew install uv"),
            SetupCheck(id: .workEnv, title: "work.env", ok: fileExists(envPath),
                       hint: "Create it from the example, then edit it (\(envPath))"),
            SetupCheck(id: .profile, title: "AWS SSO profile", ok: factory.profile != nil,
                       hint: "Set it in Preferences or ZEBRA_BEDROCK_SSO_PROFILE in work.env"),
            SetupCheck(id: .image, title: "Zebra image reference", ok: !factory.prefs.imageRef.isEmpty,
                       hint: "Set the registry image in Preferences (the first install pulls it, about 1 GB)"),
        ]
    }

    /// Setup is needed until the tools and work.env are in place. A missing image reference is
    /// not blocking (an existing `:current` image is enough).
    public static func needsSetup(_ checks: [SetupCheck]) -> Bool {
        checks.contains { !$0.ok && $0.id != .image }
    }

    /// `bridge/` (0700) and an empty host-proxy allowlist file if there is none.
    public func prepareFolders() throws {
        let fm = FileManager.default
        let paths = factory.paths
        try fm.createDirectory(at: paths.home, withIntermediateDirectories: true,
                               attributes: [.posixPermissions: 0o700])
        try fm.createDirectory(at: paths.bridge, withIntermediateDirectories: true,
                               attributes: [.posixPermissions: 0o700])
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: paths.bridge.path)
        let allow = factory.prefs.resolvedAllowlist(paths)
        if !fm.fileExists(atPath: allow.path) {
            try fm.createDirectory(at: allow.deletingLastPathComponent(), withIntermediateDirectories: true)
            // Start from the list that works (bundled allowlist.txt: Kagi, Bedrock eu-west-1).
            let bundled = factory.resources.hostproxy.deletingLastPathComponent()
                .appendingPathComponent("allowlist.txt")
            let fallback = "# Host proxy allowlist: one host per line; .example.com matches subdomains.\n"
                + "# Merged with ZEBRA_EGRESS_ALLOW from work.env.\n"
            let data = (try? Data(contentsOf: bundled)) ?? Data(fallback.utf8)
            fm.createFile(atPath: allow.path, contents: data, attributes: [.posixPermissions: 0o600])
        }
    }

    /// Copies the bundled `work.env.example` to `work.env` (0600) when there is none.
    public func createWorkEnv() throws {
        let fm = FileManager.default
        let dest = factory.paths.workEnv
        guard !fm.fileExists(atPath: dest.path) else { return }
        try prepareFolders()
        try fm.copyItem(at: factory.resources.workEnvExample, to: dest)
        try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: dest.path)
    }

    /// The "Set up" button: folders, then the image (pulled on first install) and `up`.
    public func install(
        supervisor: ServiceSupervisor, credentials: any RegistryCredentialStore
    ) async -> ProcessResult {
        do { try prepareFolders() } catch {
            return ProcessResult(exitCode: 1, stderr: "could not create \(factory.paths.bridge.path): \(error)")
        }
        let image = factory.prefs.imageRef
        if image.isEmpty { return await supervisor.runStack(.up) }
        await supervisor.pollStack()
        if await supervisor.snapshot.stack?.images.current != nil {
            return await supervisor.runStack(.up)
        }
        return await supervisor.upgrade(image: image, credentials: credentials)
    }
}
