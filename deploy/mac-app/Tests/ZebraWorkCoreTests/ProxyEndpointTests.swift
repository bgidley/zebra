import Foundation
import Testing
@testable import ZebraWorkCore

/// #357: the egress container reaches the Mac through the container gateway, so the host proxy
/// must listen where `ZEBRA_EGRESS_PARENT_PROXY` says, not on loopback.
@Suite struct ProxyEndpointTests {
    func env(_ parent: String?) -> WorkEnv {
        WorkEnv(values: parent.map { ["ZEBRA_EGRESS_PARENT_PROXY": $0] } ?? [:])
    }

    @Test func bindsTheGatewayAddressWorkEnvGivesTheContainer() {
        let ep = Preferences().proxyEndpoint(env("192.168.64.1:3128"), localAddresses: [])
        #expect(ep == ProxyEndpoint(host: "192.168.64.1", port: 3128))
        #expect(ep.listenArgument == "192.168.64.1:3128")
        #expect(ep.healthURL.absoluteString == "http://192.168.64.1:3128/__zebra_proxy_health")
    }

    @Test func aLocalAddressIsBound() {
        let ep = Preferences().proxyEndpoint(env("10.1.2.3:8080"), localAddresses: ["10.1.2.3"])
        #expect(ep == ProxyEndpoint(host: "10.1.2.3", port: 8080))
    }

    @Test func aCorporateProxyIsNotBound() {
        // Not an address of this Mac: that is the corporate proxy, reached via --upstream.
        #expect(Preferences().proxyEndpoint(env("10.9.9.9:8080"), localAddresses: ["10.1.2.3"])
                == ProxyEndpoint(host: "127.0.0.1", port: 3129))
        #expect(Preferences().proxyEndpoint(env("proxy.corp.example:8080"), localAddresses: [])
                == ProxyEndpoint(host: "127.0.0.1", port: 3129))
    }

    @Test func fallsBackToLoopbackWithoutAParentProxy() {
        var prefs = Preferences()
        prefs.proxyPort = 4000
        #expect(prefs.proxyEndpoint(nil, localAddresses: []) == ProxyEndpoint(host: "127.0.0.1", port: 4000))
        #expect(prefs.proxyEndpoint(env(nil), localAddresses: []) == ProxyEndpoint(host: "127.0.0.1", port: 4000))
    }

    @Test func malformedParentProxyIsIgnored() {
        for bad in ["192.168.64.1", "192.168.64.1:0", "192.168.64.1:99999", "192.168.64.999:3128", "a:b:c"] {
            #expect(ProxyEndpoint(hostPort: bad) == nil, "\(bad)")
        }
    }

    @Test func hostproxyIsStartedOnTheEndpointAndSeesTheSameAllowList() {
        let factory = CommandFactory(
            resources: BundledResources(srcRoot: URL(fileURLWithPath: "/App/Contents/Resources/src")),
            paths: WorkPaths(home: URL(fileURLWithPath: "/h")), prefs: Preferences(),
            workEnv: WorkEnv(values: ["ZEBRA_EGRESS_PARENT_PROXY": "192.168.64.1:3128",
                                      "ZEBRA_EGRESS_ALLOW": "kagi.com"]))
        let args = factory.hostproxy().arguments
        #expect(args.contains("192.168.64.1:3128"))
        #expect(!args.contains { $0.hasPrefix("127.0.0.1:") })
    }

    @Test func realInterfacesIncludeLoopback() {
        #expect(LocalAddresses.current().contains("127.0.0.1"))
    }
}
