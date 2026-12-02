import Foundation
import Network
#if canImport(AegisEmbeddedCore)
import AegisEmbeddedCore
#endif

public enum AccessWholeRouteMode: String, Decodable, Sendable {
    case reality
}

/// The alias has a system-trusted certificate on the remote MASQUE service.
/// Its DNS A record points only to the browser's IPv4 loopback listener.
public struct AccessWholeRouteProfile: Decodable, Equatable, Sendable {
    public let id: String
    public let revision: UInt64
    public let version: Int
    public let mode: AccessWholeRouteMode
    public let node: String
    public let relayHost: String
    public let gateway: String
    public let bearerToken: String

    public func validate() throws { _ = try coreConfiguration() }

    fileprivate func coreConfiguration() throws -> String {
        let labels = relayHost.split(separator: ".", omittingEmptySubsequences: false)
        let validHost = labels.count >= 2 && relayHost.utf8.count <= 253 && labels.allSatisfy { label in
            (1...63).contains(label.utf8.count) && label.first != "-" && label.last != "-"
                && label.utf8.allSatisfy { (97...122).contains($0) || (48...57).contains($0) || $0 == 45 }
        }
        guard version == 1, revision > 0, (1...128).contains(id.utf8.count), validHost, IPv4Address(relayHost) == nil,
              (16...512).contains(bearerToken.utf8.count),
              bearerToken.utf8.allSatisfy({ (65...90).contains($0) || (97...122).contains($0)
                  || (48...57).contains($0) || [45, 46, 95, 126].contains($0) }),
              let split = gateway.lastIndex(of: ":"), let port = UInt16(gateway[gateway.index(after: split)...]),
              port != 0 else { throw AccessSiteSessionError.runtimeNotReady }
        let ip = String(gateway[..<split])
        guard IPv4Address(ip) != nil || (ip.hasPrefix("[") && ip.hasSuffix("]") && IPv6Address(String(ip.dropFirst().dropLast())) != nil)
        else { throw AccessSiteSessionError.runtimeNotReady }
        guard case .realityVision(let parameters) = try AccessInternalTestNode.parseSingleShareURI(node) else {
            throw AccessSiteSessionError.runtimeNotReady
        }
        let outbound = try AccessRealityVisionOutboundConfigBuilder.build(parameters: parameters)
        return String(decoding: try outbound.embeddedInstanceJSONData(), as: UTF8.self)
    }
}

public struct AccessWholeRouteBinding: Sendable, Equatable, CustomDebugStringConvertible {
    fileprivate let host: String
    fileprivate let token: String
    public var debugDescription: String { "AccessWholeRouteBinding" }

    func configuration(port: NWEndpoint.Port) -> ProxyConfiguration {
        let hop = ProxyConfiguration.RelayHop(
            http3RelayEndpoint: .hostPort(host: NWEndpoint.Host(host), port: port),
            additionalHTTPHeaderFields: ["Proxy-Authorization": "Bearer " + token]
        )
        var result = ProxyConfiguration(relayHops: [hop])
        result.allowFailover = false
        return result
    }
}

public final class AccessWholeRoute: @unchecked Sendable {
    #if canImport(AegisEmbeddedCore)
    private let relay: EmbeddedcoreWholeRoute
    #endif
    public let port: UInt16
    public let binding: AccessWholeRouteBinding

    public init(profile: AccessWholeRouteProfile) throws {
        #if canImport(AegisEmbeddedCore)
        let config = try profile.coreConfiguration()
        guard EmbeddedcoreCheckWholeRelayHost(profile.relayHost) else { throw AccessSiteSessionError.nodeUnavailable }
        var error: NSError?
        guard let forwarder = EmbeddedcoreNewWholeRoute(config, profile.gateway, &error) else {
            throw AccessSiteSessionError.runtimeNotReady
        }
        guard let port = UInt16(exactly: forwarder.port()), port != 0, forwarder.checkGateway(profile.relayHost) else {
            forwarder.close()
            throw AccessSiteSessionError.runtimeNotReady
        }
        self.relay = forwarder
        self.port = port
        binding = AccessWholeRouteBinding(host: profile.relayHost, token: profile.bearerToken)
        #else
        throw AccessSiteSessionError.runtimeNotReady
        #endif
    }

    public var isRunning: Bool {
        #if canImport(AegisEmbeddedCore)
        relay.isRunning()
        #else
        false
        #endif
    }

    public func revoke() {
        #if canImport(AegisEmbeddedCore)
        relay.revoke()
        #endif
    }

    public func close() {
        #if canImport(AegisEmbeddedCore)
        relay.close()
        #endif
    }
}
