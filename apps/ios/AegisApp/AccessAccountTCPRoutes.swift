import AccessKit
import Foundation

struct AccessTCPCatalogue: Decodable {
    let accountId: String
    let periodId: String?
    let issuedAt, expiresAt: Int64
    let nodes: [String]

    func validated(account: String, period: String?, since start: ContinuousClock.Instant, awg: Bool = false) throws -> AccessTCPGrant {
        guard account == accountId, period == periodId, issuedAt >= 0, expiresAt >= issuedAt,
              expiresAt - issuedAt <= 60_000, nodes.count <= (awg ? 1 : 128),
              nodes.isEmpty || (period != nil && expiresAt > issuedAt) else { throw AccountQueryError.invalid }
        let deadline = start.advanced(by: .milliseconds(expiresAt - issuedAt))
        guard nodes.isEmpty || deadline > .now else { throw AccountQueryError.invalid }
        let routes = try nodes.map { node -> AccessAccountWebNode in
            if awg { return try .validatedAWG(node) }
            return .realityVision(try AccessLocalV2RayConfigLoader.parseSingleShareURI(node))
        }
        return AccessTCPGrant(nodes: routes, deadline: deadline)
    }
}

struct AccessTCPGrant {
    let nodes: [AccessAccountWebNode]
    let deadline: ContinuousClock.Instant
}

@MainActor
final class AccessAccountTCPRoutes {
    private var grant: AccessTCPGrant?
    private var expiry: Task<Void, Never>?
    private var onChange: (() -> Void)?

    var current: AccessAccountWebNode? {
        guard let grant, ContinuousClock.now < grant.deadline else { return nil }
        return grant.nodes.first
    }

    func makePublisher(privateEntry: any AccessProxyEntryPublishing,
                       retire: @escaping @MainActor (String, @escaping @MainActor () -> Void) -> Void) -> any AccessProxyEntryPublishing {
        let tcp = AccessEmbeddedProxyEntryFactory.makeProductPublisher(configPath: nil, isolatedCore: true, accountNode: { [weak self] in
            guard let route = self?.current else { throw AccessSiteSessionError.nodeUnavailable }
            return route
        }, connectionAllowed: { [weak self] in self?.current != nil }, retireDocuments: retire, transport: .http)
        onChange = { [weak tcp] in (tcp as? AccessProxyEntryPublisher)?.invalidateRouteSelection() }
        return AccessAccountTCPPublisher(ordinary: tcp, privateEntry: privateEntry)
    }

    func replace(_ next: AccessTCPGrant?) {
        let previous = grant?.nodes.first
        let hadExpired = previous != nil && current == nil
        expiry?.cancel()
        grant = next
        if hadExpired || previous != current { onChange?() }
        guard let next, !next.nodes.isEmpty else { return }
        expiry = Task { [weak self] in
            do { try await Task.sleep(until: next.deadline, clock: .continuous) } catch { return }
            guard !Task.isCancelled else { return }
            self?.replace(nil)
        }
    }
}

extension AccessAccountSession {
    func webPublisher(standard: any AccessProxyEntryPublishing,
                      retire: @escaping @MainActor (String, @escaping @MainActor () -> Void) -> Void) -> any AccessProxyEntryPublishing {
        guard supportsTCPRoutes else { return standard }
        return tcpRoutes.makePublisher(privateEntry: standard, retire: retire)
    }
}

/// Ordinary account routes and private routes have separate listeners and owners.
@MainActor
final class AccessAccountTCPPublisher: AccessProxyEntryPublishing {
    private let ordinary: any AccessProxyEntryPublishing
    private let privateEntry: any AccessProxyEntryPublishing
    private var observers: [Task<Void, Never>] = []
    let stateChanges: AsyncStream<AccessManagedProxyEndpoint>

    init(ordinary: any AccessProxyEntryPublishing, privateEntry: any AccessProxyEntryPublishing) {
        self.ordinary = ordinary
        self.privateEntry = privateEntry
        let (stream, continuation) = AsyncStream<AccessManagedProxyEndpoint>.makeStream()
        stateChanges = stream
        for source in [ordinary.stateChanges, privateEntry.stateChanges] {
            observers.append(Task { for await event in source { continuation.yield(event) } })
        }
    }

    deinit { for observer in observers { observer.cancel() } }

    var currentEndpoint: AccessManagedProxyEndpoint? { ordinary.currentEndpoint }
    private func entry(isPrivate: Bool) -> any AccessProxyEntryPublishing { isPrivate ? privateEntry : ordinary }

    func currentEndpoint(for key: AccessHostStoreKey) -> AccessManagedProxyEndpoint? {
        entry(isPrivate: key.isPrivate).currentEndpoint
    }
    func prepare(_ request: AccessProxyEntryPrepareRequest) async throws -> AccessProxyEntryPrepareResult {
        try await entry(isPrivate: request.isPrivate).prepare(request)
    }
    func cancel(operationID: UUID) {
        ordinary.cancel(operationID: operationID)
        privateEntry.cancel(operationID: operationID)
    }
    func validateReady(_ result: AccessProxyEntryPrepareResult) -> Bool {
        ordinary.validateReady(result) || privateEntry.validateReady(result)
    }
    func retain(_ endpoint: AccessManagedProxyEndpoint, for key: AccessHostStoreKey, admitting: () -> Bool) -> Bool {
        entry(isPrivate: key.isPrivate).retain(endpoint, for: key, admitting: admitting)
    }
    func release(for key: AccessHostStoreKey) { entry(isPrivate: key.isPrivate).release(for: key) }
}
