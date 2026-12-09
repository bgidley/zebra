import Foundation
import Security

/// A read-only registry deploy token (GitLab Container Registry) used before `upgrade --image`.
public struct RegistryCredential: Sendable, Equatable {
    public var registry: String
    public var username: String
    public var secret: String

    public init(registry: String, username: String, secret: String) {
        self.registry = registry
        self.username = username
        self.secret = secret
    }
}

public protocol RegistryCredentialStore: Sendable {
    func credential(for registry: String) -> RegistryCredential?
}

/// The registry host of an image reference, or `nil` for a Docker Hub short name.
/// `registry.gitlab.com/gidley/zebra/zebra-app:1.2` → `registry.gitlab.com`.
public func registryHost(of imageRef: String) -> String? {
    guard let slash = imageRef.firstIndex(of: "/") else { return nil }
    let first = String(imageRef[..<slash])
    return first.contains(".") || first.contains(":") || first == "localhost" ? first : nil
}

/// A generic password in the login Keychain with service `zebra-work-registry:<host>`; the
/// account is the deploy-token username. Add it with
/// `security add-generic-password -s zebra-work-registry:registry.gitlab.com -a <user> -U -T /Applications/ZebraWork.app -w`
/// (`-w` last: `security` prompts for the token, so it stays out of shell history)
/// (see README.md).
public struct KeychainRegistryCredentialStore: RegistryCredentialStore {
    public static let servicePrefix = "zebra-work-registry:"

    public init() {}

    public func credential(for registry: String) -> RegistryCredential? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: Self.servicePrefix + registry,
            kSecMatchLimit as String: kSecMatchLimitOne,
            kSecReturnAttributes as String: true,
            kSecReturnData as String: true,
        ]
        var item: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess,
              let dict = item as? [String: Any],
              let account = dict[kSecAttrAccount as String] as? String,
              let data = dict[kSecValueData as String] as? Data,
              let secret = String(data: data, encoding: .utf8), !secret.isEmpty
        else { return nil }
        return RegistryCredential(registry: registry, username: account, secret: secret)
    }
}
