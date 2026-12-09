import Foundation

public enum MenuAction: String, Sendable, Equatable {
    case openZebra, login, startStack, stopStack, restart, upgrade, showLogs, preferences
    case launchAtLogin, setup, refreshNow, quit
}

public enum MenuRow: Sendable, Equatable {
    case header(String, symbol: String)
    case info(String, indent: Int)
    case action(MenuAction, String, enabled: Bool, prominent: Bool)
    case toggle(MenuAction, String, on: Bool)
    case separator
}

/// What the menu shows for a snapshot; the AppKit side only renders it.
public enum MenuModel {
    public static func rows(
        _ s: Snapshot, prefs: Preferences, launchAtLogin: Bool, needsSetup: Bool, now: Date = Date(),
        proxyEndpoint: ProxyEndpoint? = nil
    ) -> [MenuRow] {
        var rows: [MenuRow] = []
        let overall = s.overall
        rows.append(.header(overall.title, symbol: overall.symbol))
        if let busy = s.busy { rows.append(.info(busy, indent: 0)) }
        let expired = s.bedrock.isExpired
        if expired {
            // First thing under the title: the one click that fixes it (O3).
            rows.append(.action(.login, "Log in to AWS…", enabled: s.busy == nil, prominent: true))
        }
        if needsSetup {
            rows.append(.action(.setup, "Set up Zebra Work…", enabled: true, prominent: true))
        }
        rows.append(.separator)

        rows.append(.info("Stack" + stackSummary(s), indent: 0))
        if let stack = s.stack {
            for c in stack.containers.all {
                rows.append(.info("\(stack.prefix)-\(c.name): \(c.state)", indent: 1))
            }
            rows.append(.info("health: \(stack.health ? "OK" : "not answering")", indent: 1))
        }
        rows.append(.info("Bedrock: " + bedrockText(s.bedrock, now: now), indent: 0))
        rows.append(.info("Proxy: " + proxyText(s.proxy, endpoint: proxyEndpoint ?? ProxyEndpoint(host: "127.0.0.1", port: prefs.proxyPort)), indent: 0))
        rows.append(.separator)

        let up = s.stack?.health == true
        let idle = s.busy == nil
        rows.append(.action(.openZebra, "Open Zebra (localhost:\(prefs.port))", enabled: up, prominent: false))
        if !expired {
            rows.append(.action(.login, "Log in to AWS…", enabled: idle, prominent: false))
        }
        let anyRunning = (s.stack?.runningCount ?? 0) > 0
        if anyRunning {
            rows.append(.action(.stopStack, "Stop stack", enabled: idle, prominent: false))
        } else {
            rows.append(.action(.startStack, "Start stack", enabled: idle, prominent: false))
        }
        rows.append(.action(.restart, "Restart web and daemon", enabled: idle && anyRunning, prominent: false))
        rows.append(.action(.upgrade, "Upgrade…", enabled: idle, prominent: false))
        rows.append(.action(.refreshNow, "Refresh now", enabled: true, prominent: false))
        rows.append(.separator)
        rows.append(.action(.showLogs, "Show logs", enabled: true, prominent: false))
        rows.append(.action(.preferences, "Preferences…", enabled: true, prominent: false))
        if !needsSetup { rows.append(.action(.setup, "Setup checks…", enabled: true, prominent: false)) }
        rows.append(.toggle(.launchAtLogin, "Launch at login", on: launchAtLogin))
        rows.append(.separator)
        rows.append(.action(.quit, "Quit Zebra Work…", enabled: true, prominent: false))
        return rows
    }

    static func stackSummary(_ s: Snapshot) -> String {
        if let stack = s.stack { return ": \(stack.runningCount)/4 running" }
        if let e = s.stackError { return ": \(e)" }
        return ": checking…"
    }

    public static func bedrockText(_ b: BedrockState, now: Date) -> String {
        switch b {
        case .unknown: "checking…"
        case .valid(let exp?): exp <= now ? "expired" : "expires in " + DurationText.until(exp, now: now)
        case .valid(nil): "valid"
        case .expired: "AWS login expired"
        case .error(let why): why
        }
    }

    public static func proxyText(_ p: ProxyState, endpoint: ProxyEndpoint) -> String {
        switch p {
        case .disabled: "off"
        case .starting: "starting"
        case .healthy: "running on \(endpoint.listenArgument)"
        case .unhealthy: "not answering"
        case .restarting(let n): "restarting (attempt \(n))"
        case .notRunning(let why): "stopped (\(why))"
        }
    }
}
