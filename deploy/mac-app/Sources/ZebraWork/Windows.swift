import AppKit
import SwiftUI
import ZebraWorkCore

@MainActor
final class PreferencesModel: ObservableObject {
    @Published var prefs: Preferences
    let onSave: (Preferences) -> Void
    let openWorkEnv: () -> Void

    init(prefs: Preferences, onSave: @escaping (Preferences) -> Void, openWorkEnv: @escaping () -> Void) {
        self.prefs = prefs
        self.onSave = onSave
        self.openWorkEnv = openWorkEnv
    }
}

struct PreferencesView: View {
    @ObservedObject var model: PreferencesModel
    let close: () -> Void

    var body: some View {
        Form {
            Section("AWS") {
                TextField("SSO profile", text: $model.prefs.awsProfile, prompt: Text("from work.env"))
                TextField("Region", text: $model.prefs.awsRegion, prompt: Text("from work.env"))
                Picker("Token mode", selection: $model.prefs.tokenMode) {
                    Text("Bedrock API key").tag("key")
                    Text("Session (weaker isolation)").tag("session")
                }
            }
            Section("Stack") {
                Picker("Runtime", selection: $model.prefs.runtime) {
                    Text("Apple container").tag("container")
                    Text("Podman").tag("podman")
                }
                TextField("Port", value: $model.prefs.port, format: .number.grouping(.never))
                TextField("Image", text: $model.prefs.imageRef,
                          prompt: Text("registry.gitlab.com/…/zebra-app:tag"))
            }
            Section("Host proxy") {
                Toggle("Run the host proxy", isOn: $model.prefs.proxyEnabled)
                TextField("Port", value: $model.prefs.proxyPort, format: .number.grouping(.never))
                TextField("Allowlist file", text: $model.prefs.allowlistPath,
                          prompt: Text("~/Library/Application Support/ZebraWork/hostproxy-allow.txt"))
                TextField("Upstream proxy", text: $model.prefs.proxyUpstream, prompt: Text("host:port (optional)"))
            }
            HStack {
                Button("Edit work.env…") { model.openWorkEnv() }
                Spacer()
                Button("Cancel") { close() }.keyboardShortcut(.cancelAction)
                Button("Save") { model.onSave(model.prefs); close() }.keyboardShortcut(.defaultAction)
            }
        }
        .formStyle(.grouped)
        .frame(width: 520)
        .padding(.bottom, 8)
    }
}

@MainActor
final class SetupModel: ObservableObject {
    @Published var checks: [SetupCheck] = []
    @Published var imageRef: String
    @Published var launchAtLogin = true
    @Published var running = false
    @Published var message = ""

    var recheck: () -> [SetupCheck] = { [] }
    var createWorkEnv: () -> Void = {}
    var install: (_ image: String, _ launchAtLogin: Bool) async -> String = { _, _ in "" }

    init(imageRef: String) { self.imageRef = imageRef }

    func refresh() { checks = recheck() }
}

struct SetupView: View {
    @ObservedObject var model: SetupModel
    let close: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Set up Zebra Work").font(.title2).bold()
            ForEach(model.checks, id: \.id) { check in
                HStack(alignment: .top) {
                    Image(systemName: check.ok ? "checkmark.circle.fill" : "xmark.circle.fill")
                        .foregroundStyle(check.ok ? .green : .red)
                    VStack(alignment: .leading) {
                        Text(check.title)
                        if !check.ok { Text(check.hint).font(.caption).foregroundStyle(.secondary) }
                    }
                    Spacer()
                    if check.id == .workEnv && !check.ok {
                        Button("Create from example") { model.createWorkEnv(); model.refresh() }
                    }
                }
            }
            TextField("Image", text: $model.imageRef, prompt: Text("registry.gitlab.com/…/zebra-app:tag"))
            Text("The first start pulls the Zebra image (about 1 GB) and builds the egress proxy image.")
                .font(.caption).foregroundStyle(.secondary)
            Toggle("Launch Zebra Work at login", isOn: $model.launchAtLogin)
            if !model.message.isEmpty {
                Text(model.message).font(.callout).textSelection(.enabled)
            }
            HStack {
                if model.running { ProgressView().controlSize(.small) }
                Spacer()
                Button("Re-check") { model.refresh() }.disabled(model.running)
                Button("Close") { close() }
                Button("Set up and start") {
                    model.running = true
                    model.message = "Working… (logs: Show logs in the menu)"
                    Task {
                        let text = await model.install(model.imageRef, model.launchAtLogin)
                        model.running = false
                        model.message = text
                        model.refresh()
                    }
                }
                .keyboardShortcut(.defaultAction)
                .disabled(model.running || SetupWizard.needsSetup(model.checks))
            }
        }
        .padding(20)
        .frame(width: 520)
        .onAppear { model.refresh() }
    }
}

/// A plain NSWindow around a SwiftUI view (the app has no SwiftUI App lifecycle).
@MainActor
func makeWindow<V: View>(title: String, view: V) -> NSWindow {
    let window = NSWindow(contentViewController: NSHostingController(rootView: view))
    window.title = title
    window.styleMask = [.titled, .closable]
    window.isReleasedWhenClosed = false
    window.center()
    return window
}
