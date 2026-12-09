import Foundation

/// Runs the app's children and watches the stack:
/// - the host proxy, restarted with exponential backoff when it exits;
/// - the Bedrock token refresher at start, every 30 minutes and straight after an SSO login;
/// - `zebra-work.sh status --json` and the proxy health probe every 15 s, so a stopped
///   container, a dead proxy or an expired token shows in the menu within 60 s (O2).
/// Every subprocess is async with a timeout; nothing here runs on the main thread.
public actor ServiceSupervisor {
    public struct Intervals: Sendable {
        public var poll: Duration
        public var tokenRefresh: Duration

        public init(poll: Duration = .seconds(15), tokenRefresh: Duration = .seconds(1800)) {
            self.poll = poll
            self.tokenRefresh = tokenRefresh
        }
    }

    private var factory: CommandFactory
    private let launcher: any ProcessLauncher
    private let prober: any HealthProber
    private let notifier: any Notifier
    private let clock: any SupervisorClock
    private let intervals: Intervals
    private let onChange: @Sendable (Snapshot) -> Void

    public private(set) var snapshot = Snapshot()
    private var running = false
    private var proxyChild: (any ChildProcess)?
    private var proxyStartedAt: Date?
    private var proxyTask: Task<Void, Never>?
    private var pollTask: Task<Void, Never>?
    private var tokenTask: Task<Void, Never>?
    private var refreshing = false
    /// How many times the proxy has been (re)started, for tests and the log.
    public private(set) var proxyLaunches = 0

    public init(
        factory: CommandFactory, launcher: any ProcessLauncher, prober: any HealthProber,
        notifier: any Notifier, clock: any SupervisorClock = SystemClock(),
        intervals: Intervals = Intervals(), onChange: @escaping @Sendable (Snapshot) -> Void = { _ in }
    ) {
        self.factory = factory
        self.launcher = launcher
        self.prober = prober
        self.notifier = notifier
        self.clock = clock
        self.intervals = intervals
        self.onChange = onChange
    }

    // MARK: lifecycle

    public func start() {
        guard !running else { return }
        running = true
        startProxyTask()
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                await self?.pollOnce()
                guard let self, (try? await self.clock.sleep(for: self.intervals.poll)) != nil else { return }
            }
        }
        tokenTask = Task { [weak self] in
            while !Task.isCancelled {
                _ = await self?.refreshToken()
                guard let self, (try? await self.clock.sleep(for: self.intervals.tokenRefresh)) != nil else { return }
            }
        }
    }

    /// Stops the proxy and the timers. The containers are left alone (see `shutdown`).
    public func stop() async {
        running = false
        pollTask?.cancel()
        tokenTask?.cancel()
        proxyTask?.cancel()
        pollTask = nil
        tokenTask = nil
        if let child = proxyChild {
            child.terminate()
            _ = await child.waitForExit()
        }
        proxyChild = nil
        proxyTask = nil
    }

    /// Quit: stop the children, and with `stopStack` also `zebra-work.sh down`.
    public func shutdown(stopStack: Bool) async -> ProcessResult? {
        await stop()
        guard stopStack else { return nil }
        return await launcher.run(factory.stack(.down))
    }

    /// New preferences or work.env. The proxy is restarted only if its command line changed.
    public func reconfigure(_ newFactory: CommandFactory) async {
        let proxyChanged = newFactory.hostproxy() != factory.hostproxy()
            || newFactory.prefs.proxyEnabled != factory.prefs.proxyEnabled
        factory = newFactory
        guard running, proxyChanged else { return }
        proxyTask?.cancel()
        if let child = proxyChild {
            child.terminate()
            _ = await child.waitForExit()
        }
        proxyChild = nil
        startProxyTask()
    }

    // MARK: proxy

    private func startProxyTask() {
        proxyTask = Task { [weak self] in await self?.superviseProxy() }
    }

    private func superviseProxy() async {
        var attempt = 0
        while running && !Task.isCancelled {
            guard factory.prefs.proxyEnabled else {
                mutate { $0.proxy = .disabled }
                return
            }
            let started = clock.now()
            do {
                let child = try launcher.spawn(factory.hostproxy())
                proxyLaunches += 1
                proxyChild = child
                proxyStartedAt = started
                mutate { $0.proxy = .starting }
                let code = await child.waitForExit()
                if proxyChild === child { proxyChild = nil }
                guard running, !Task.isCancelled else { return }
                mutate { $0.proxy = .notRunning("exited with status \(code)") }
            } catch {
                mutate { $0.proxy = .notRunning("could not start: \(error.localizedDescription)") }
            }
            if clock.now().timeIntervalSince(started) >= Backoff.stableAfter { attempt = 0 }
            attempt += 1
            mutate { $0.proxy = .restarting(attempt: attempt) }
            guard (try? await clock.sleep(for: Backoff.delay(attempt: attempt))) != nil else { return }
        }
    }

    public func probeProxy() async {
        guard factory.prefs.proxyEnabled else { mutate { $0.proxy = .disabled }; return }
        guard proxyChild != nil else { return }  // restarting / notRunning already shown
        let reply = await prober.get(factory.proxyEndpoint.healthURL, timeout: 3)
        let ok = reply?.status == 200
            && reply?.body.trimmingCharacters(in: .whitespacesAndNewlines) == "ok"
        if ok {
            mutate { $0.proxy = .healthy }
        } else if let since = proxyStartedAt, clock.now().timeIntervalSince(since) < 10 {
            mutate { $0.proxy = .starting }
        } else {
            mutate { $0.proxy = .unhealthy }
        }
    }

    // MARK: stack

    public func pollOnce() async {
        await pollStack()
        await probeProxy()
        await checkTokenExpiry()
    }

    public func pollStack() async {
        let r = await launcher.run(factory.status())
        if let status = try? StackStatus.parse(r.stdout) {
            mutate { $0.stack = status; $0.stackError = nil }
        } else {
            let why = r.timedOut ? "status timed out"
                : r.stderr.split(separator: "\n").last.map(String.init) ?? "status exited \(r.exitCode)"
            mutate { $0.stack = nil; $0.stackError = why }
        }
    }

    /// `up`, `down` or `restart`; polls straight after so the menu catches up.
    public func runStack(_ action: StackAction) async -> ProcessResult {
        mutate { $0.busy = action.busyText }
        let r = await launcher.run(factory.stack(action))
        mutate { $0.busy = nil }
        await pollStack()
        return r
    }

    /// Upgrade to a prebuilt image. Logs in to its registry first when the Keychain holds a
    /// deploy token. On a fresh install (no `:current` image yet) `upgrade` would try to build
    /// one from source, so the image is pulled and tagged `:current` here and `up` run instead.
    public func upgrade(image: String, credentials: any RegistryCredentialStore) async -> ProcessResult {
        mutate { $0.busy = "Upgrading to \(image)…" }
        defer { mutate { $0.busy = nil } }
        if let host = registryHost(of: image), let cred = credentials.credential(for: host) {
            let login = await launcher.run(factory.registryLogin(cred))
            if !login.succeeded { return login }
        }
        let r: ProcessResult
        if snapshot.stack?.images.current == nil {
            r = await installImage(image)
        } else {
            r = await launcher.run(factory.upgrade(image: image))
        }
        await pollStack()
        return r
    }

    private func installImage(_ image: String) async -> ProcessResult {
        let pull = await launcher.run(factory.pull(image: image))
        guard pull.succeeded else { return pull }
        let tag = await launcher.run(factory.tag(image, factory.currentAppTag()))
        guard tag.succeeded else { return tag }
        return await launcher.run(factory.stack(.up))
    }

    // MARK: Bedrock

    /// One refresher run: exit 0 → valid (expiry from the token file), 1 → SSO expired.
    @discardableResult
    public func refreshToken() async -> BedrockState {
        guard let cmd = factory.tokenRefresh() else {
            await setBedrock(.error(factory.profile == nil
                ? "No AWS profile: set it in Preferences or ZEBRA_BEDROCK_SSO_PROFILE in work.env"
                : "No AWS region: set it in Preferences or AWS_REGION in work.env"))
            return snapshot.bedrock
        }
        guard !refreshing else { return snapshot.bedrock }
        refreshing = true
        defer { refreshing = false }
        let r = await launcher.run(cmd)
        switch (r.exitCode, r.timedOut) {
        case (0, false):
            await setBedrock(.valid(expiresAt: BedrockTokenFile.expiry(of: factory.paths.tokenFile)))
        case (1, false):
            await setBedrock(.expired)
        case (_, true):
            await setBedrock(.error("token refresher timed out; see bedrock-token.log"))
        case (ProcessResult.launchFailure, _):
            await setBedrock(.error("could not run uv; install it (brew install uv)"))
        default:
            await setBedrock(.error("token refresher exited \(r.exitCode); see bedrock-token.log"))
        }
        return snapshot.bedrock
    }

    /// `aws sso login --profile <p>`, then the refresher at once, so goals resume without
    /// waiting for the 30-minute timer (O3). Returns whether Bedrock is valid afterwards.
    @discardableResult
    public func loginSSO() async -> Bool {
        guard let cmd = factory.ssoLogin() else {
            await setBedrock(.error("No AWS profile: set it in Preferences"))
            return false
        }
        mutate { $0.busy = "Waiting for the AWS login in your browser…" }
        let r = await launcher.run(cmd)
        mutate { $0.busy = nil }
        guard r.succeeded else { return false }
        if case .valid = await refreshToken() { return true }
        return false
    }

    private func checkTokenExpiry() async {
        if case .valid(let exp?) = snapshot.bedrock, exp <= clock.now() { await setBedrock(.expired) }
    }

    private func setBedrock(_ new: BedrockState) async {
        let old = snapshot.bedrock
        mutate { $0.bedrock = new }
        let profile = factory.profile
        if !old.isExpired && new.isExpired {
            await notifier.bedrockExpired(profile: profile)
        } else if old.isExpired, case .valid = new {
            await notifier.bedrockRestored()
        }
    }

    // MARK: publishing

    private func mutate(_ change: (inout Snapshot) -> Void) {
        var next = snapshot
        change(&next)
        guard next != snapshot else { return }
        snapshot = next
        onChange(next)
    }
}
