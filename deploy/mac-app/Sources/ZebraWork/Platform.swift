import AppKit
import Foundation
import ServiceManagement
import UserNotifications
import ZebraWorkCore

/// Launch at login: the app itself as the single login item (no launchd plists).
struct MainAppLoginItem: LoginItemControlling {
    var isEnabled: Bool { SMAppService.mainApp.status == .enabled }

    func setEnabled(_ enabled: Bool) throws {
        if enabled {
            if SMAppService.mainApp.status != .enabled { try SMAppService.mainApp.register() }
        } else if SMAppService.mainApp.status == .enabled {
            try SMAppService.mainApp.unregister()
        }
    }
}

/// UserNotifications with a "Log in" action. Only usable from a bundle (UNUserNotificationCenter
/// aborts in a bare `swift run` binary), so the app falls back to `SilentNotifier` there.
final class UserNotifier: NSObject, Notifier, UNUserNotificationCenterDelegate, @unchecked Sendable {
    static let category = "BEDROCK_EXPIRED"
    static let loginAction = "LOGIN"
    static let requestID = "bedrock-expired"

    private let onLogin: @MainActor @Sendable () -> Void

    init(onLogin: @escaping @MainActor @Sendable () -> Void) {
        self.onLogin = onLogin
        super.init()
        let center = UNUserNotificationCenter.current()
        let login = UNNotificationAction(identifier: Self.loginAction, title: "Log in", options: [.foreground])
        center.setNotificationCategories([
            UNNotificationCategory(identifier: Self.category, actions: [login], intentIdentifiers: []),
        ])
        center.delegate = self
        center.requestAuthorization(options: [.alert, .sound]) { _, _ in }
    }

    static var available: Bool { Bundle.main.bundleIdentifier != nil }

    func bedrockExpired(profile: String?) async {
        let content = UNMutableNotificationContent()
        content.title = "Zebra Work: AWS login expired"
        content.body = "Goals cannot call Bedrock until you log in"
            + (profile.map { " (profile \($0))." } ?? ".")
        content.categoryIdentifier = Self.category
        content.sound = .default
        let req = UNNotificationRequest(identifier: Self.requestID, content: content, trigger: nil)
        try? await UNUserNotificationCenter.current().add(req)
    }

    func bedrockRestored() async {
        UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: [Self.requestID])
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse
    ) async {
        guard response.notification.request.content.categoryIdentifier == Self.category else { return }
        // The action button or a click on the notification both mean "log in".
        let login = onLogin
        await MainActor.run { login() }
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter, willPresent notification: UNNotification
    ) async -> UNNotificationPresentationOptions {
        [.banner, .sound]
    }
}
