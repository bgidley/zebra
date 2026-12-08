import Foundation

/// Retiring the launchd jobs the app replaces (the token job, the `up`-at-login job and the
/// hand-made host-proxy job, whose label is not known). Nothing about them is assumed: whatever
/// `com.zebra.*` job is actually there, as a plist in `~/Library/LaunchAgents` or only loaded in
/// `launchctl list`, is booted out; plists are renamed to `.retired`, never deleted; absent,
/// unloaded or oddly named jobs are fine, and a failing bootout never fails the migration.
public enum LegacyAgentMigration {
    public static let prefix = "com.zebra."
    /// Labels never touched: the app's own (SMAppService registers the bundle id).
    public static let keep: Set<String> = ["com.zebra.work.app"]

    public struct PlistFile: Sendable, Equatable {
        public var url: URL
        /// The plist's `Label`, if it could be read.
        public var label: String?

        public init(url: URL, label: String?) {
            self.url = url
            self.label = label
        }
    }

    public struct Rename: Sendable, Equatable {
        public var from: URL
        public var to: URL
    }

    public struct Plan: Sendable, Equatable {
        public var bootouts: [String] = []
        public var renames: [Rename] = []

        public var isEmpty: Bool { bootouts.isEmpty && renames.isEmpty }
    }

    /// Labels from `launchctl list` (columns: PID, Status, Label; header line skipped).
    public static func parseLaunchctlList(_ text: String) -> [String] {
        text.split(whereSeparator: \.isNewline).compactMap { line in
            let cols = line.split(whereSeparator: { $0 == " " || $0 == "\t" })
            guard cols.count >= 3, cols[0] != "PID" else { return nil }
            return String(cols[2])
        }
    }

    static func isLegacy(_ label: String) -> Bool {
        label.hasPrefix(prefix) && !keep.contains(label)
    }

    /// Whether a file in LaunchAgents is a candidate (`com.zebra.*.plist`, not already retired).
    public static func isCandidateFile(_ name: String) -> Bool {
        name.hasPrefix(prefix) && name.hasSuffix(".plist")
    }

    public static func plan(plists: [PlistFile], loaded: [String], existingNames: Set<String>) -> Plan {
        var plan = Plan()
        var taken = existingNames
        for file in plists.sorted(by: { $0.url.lastPathComponent < $1.url.lastPathComponent }) {
            let name = file.url.lastPathComponent
            guard isCandidateFile(name) else { continue }
            let stem = String(name.dropLast(".plist".count))
            let label = file.label ?? stem
            if keep.contains(label) || keep.contains(stem) { continue }
            if !plan.bootouts.contains(label) { plan.bootouts.append(label) }
            var target = name + ".retired"
            var n = 2
            while taken.contains(target) { target = name + ".retired-\(n)"; n += 1 }
            taken.insert(target)
            plan.renames.append(Rename(from: file.url, to: file.url.deletingLastPathComponent().appendingPathComponent(target)))
        }
        for label in loaded where isLegacy(label) && !plan.bootouts.contains(label) {
            plan.bootouts.append(label)
        }
        return plan
    }
}

/// Carries out the plan for the current user.
public struct LegacyAgentMigrator: Sendable {
    public var launchAgents: URL
    public var uid: uid_t
    public var launcher: any ProcessLauncher

    public init(launchAgents: URL, uid: uid_t = getuid(), launcher: any ProcessLauncher) {
        self.launchAgents = launchAgents
        self.uid = uid
        self.launcher = launcher
    }

    public static var userLaunchAgents: URL {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/LaunchAgents")
    }

    public func currentPlan() async -> LegacyAgentMigration.Plan {
        let fm = FileManager.default
        let names = (try? fm.contentsOfDirectory(atPath: launchAgents.path)) ?? []
        let plists = names.filter(LegacyAgentMigration.isCandidateFile).map { name -> LegacyAgentMigration.PlistFile in
            let url = launchAgents.appendingPathComponent(name)
            let label = (try? Data(contentsOf: url))
                .flatMap { try? PropertyListSerialization.propertyList(from: $0, format: nil) as? [String: Any] }?["Label"] as? String
            return .init(url: url, label: label)
        }
        let list = await launcher.run(Command("launchctl", ["list"], timeout: .seconds(20)))
        let loaded = list.succeeded ? LegacyAgentMigration.parseLaunchctlList(list.stdout) : []
        return LegacyAgentMigration.plan(plists: plists, loaded: loaded, existingNames: Set(names))
    }

    /// Returns one line per step, for the log. Never throws.
    @discardableResult
    public func run() async -> [String] {
        let plan = await currentPlan()
        var report: [String] = []
        for label in plan.bootouts {
            let r = await launcher.run(Command("launchctl", ["bootout", "gui/\(uid)/\(label)"], timeout: .seconds(30)))
            // Exit 3 / 113: not loaded. Anything else is reported and ignored.
            report.append("bootout \(label): \(r.succeeded ? "done" : "exit \(r.exitCode) (ignored)")")
        }
        for rename in plan.renames {
            do {
                try FileManager.default.moveItem(at: rename.from, to: rename.to)
                report.append("retired \(rename.from.lastPathComponent) -> \(rename.to.lastPathComponent)")
            } catch {
                report.append("could not retire \(rename.from.lastPathComponent): \(error.localizedDescription) (ignored)")
            }
        }
        if report.isEmpty { report.append("no old com.zebra.* launchd jobs found") }
        return report
    }
}
