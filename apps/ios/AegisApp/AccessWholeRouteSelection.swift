import AccessKit
import Foundation
import Observation

struct AccessWholeRouteCatalogue: Decodable {
    let accountId: String
    let periodId: String?
    let issuedAt, expiresAt: Int64
    private(set) var deadline = ContinuousClock.now
    enum CodingKeys: String, CodingKey { case accountId, periodId, issuedAt, expiresAt, nodes }
    let nodes: [AccessWholeRouteProfile]

    func validated(account: String, period: String?, requestStart: ContinuousClock.Instant = .now) throws -> Self {
        guard accountId == account, periodId == period, nodes.count <= 1,
              issuedAt >= 0, expiresAt >= issuedAt, expiresAt - issuedAt <= 60_000,
              nodes.isEmpty || (period != nil && expiresAt > issuedAt)
        else { throw AccountQueryError.invalid }
        for node in nodes { try node.validate() }
        var result = self
        result.deadline = requestStart.advanced(by: .milliseconds(expiresAt - issuedAt))
        guard nodes.isEmpty || ContinuousClock.now < result.deadline else { throw AccountQueryError.invalid }
        return result
    }
}

@MainActor @Observable
final class AccessWholeRouteSelection {
    private(set) var account: String?
    private var catalogue: AccessWholeRouteCatalogue?
    private var expires: Task<Void, Never>?
    private(set) var revision = UUID()
    var didChange: (() -> Void)?
    var current: AccessWholeRouteProfile? {
        guard let catalogue, ContinuousClock.now < catalogue.deadline else { return nil }
        return catalogue.nodes.first
    }

    func bind(_ id: String?) {
        guard id != account else { return }
        expires?.cancel()
        catalogue = nil
        account = id
        changed()
    }

    func receive(_ value: AccessWholeRouteCatalogue?) {
        if let value, value.accountId != account { return }
        // Compare credential bytes as well as the node revision, including a
        // server changing its selected node without bumping a catalogue number.
        let previous = catalogue?.nodes.first
        expires?.cancel()
        catalogue = value
        if previous != current { changed() }
        guard let value, !value.nodes.isEmpty else { return }
        let deadline = value.deadline
        expires = Task { [weak self] in
            do { try await Task.sleep(until: deadline, clock: .continuous) } catch { return }
            self?.receive(nil)
        }
    }

    private func changed() {
        revision = UUID()
        didChange?()
    }
}

/// Server-side node changes replace the published generation. Existing
/// WebKit stores retain their old port until retirement.
@MainActor
final class AccessWholeRoutePublisher: AccessProxyEntryPublishing {
    typealias Retire = @MainActor (String, @escaping @MainActor () -> Void) -> Void
    let standard: any AccessProxyEntryPublishing
    let selection: AccessWholeRouteSelection
    private let retire: Retire
    private var live: (identity: String, revision: UUID, route: AccessWholeRoute)?
    private var routes: [String: AccessWholeRoute] = [:]
    private var observers: [Task<Void, Never>] = []
    let stateChanges: AsyncStream<AccessManagedProxyEndpoint>

    private lazy var whole = AccessProxyEntryPublisher(provision: { [weak self] generation, _ in
        guard let self else { throw CancellationError() }
        let revision = selection.revision
        guard let profile = selection.current else { throw AccessSiteSessionError.nodeUnavailable }
        let lock = try AccessEmbeddedProxyEntryFactory.loadBundledLockData()
        guard try AccessEmbeddedCoreManifest.load(from: lock).mayLink else { throw AccessSiteSessionError.runtimeNotReady }
        let route = try await Task.detached(priority: .userInitiated) { try AccessWholeRoute(profile: profile) }.value
        guard !Task.isCancelled, selection.revision == revision, selection.current == profile, route.isRunning else {
            route.revoke()
            Task.detached { route.close() }
            throw CancellationError()
        }
        let id = UUID().uuidString
        routes[id] = route
        live = (id, revision, route)
        let endpoint = AccessManagedProxyEndpoint(identity: id, generation: generation, loopbackHost: "127.0.0.1",
            port: route.port, state: .ready, transport: .masque, relay: route.binding)
        return .init(endpoint: endpoint, listenerReady: true, runtimeHealthy: true, bridgeInstalled: true)
    }, shutdown: { [weak self] id in
        self?.stop(id)
    }, healthCheck: { [weak self] in
        guard let self, let live else { return false }
        return live.revision == selection.revision && live.route.isRunning && selection.current != nil
    })

    init(standard: any AccessProxyEntryPublishing, selection: AccessWholeRouteSelection,
         retire: @escaping Retire) {
        self.standard = standard
        self.selection = selection
        self.retire = retire
        let (stream, continuation) = AsyncStream<AccessManagedProxyEndpoint>.makeStream()
        stateChanges = stream
        for source in [standard.stateChanges, whole.stateChanges] {
            observers.append(Task { @MainActor in
                for await endpoint in source { continuation.yield(endpoint) }
            })
        }
        selection.didChange = { [weak self] in self?.invalidate() }
    }

    deinit { for observer in observers { observer.cancel() } }

    var currentEndpoint: AccessManagedProxyEndpoint? { whole.currentEndpoint }

    private func stop(_ id: String) {
        guard let route = routes.removeValue(forKey: id) else { return }
        if live?.identity == id { live = nil }
        route.revoke()
        retire(id) { Task.detached { route.close() } }
    }

    private func invalidate() {
        whole.invalidateRouteSelection()
        // A completed provision can still be awaiting its first store consumer.
        for id in Array(routes.keys) { stop(id) }
    }

    func prepare(_ request: AccessProxyEntryPrepareRequest) async throws -> AccessProxyEntryPrepareResult {
        let revision = selection.revision
        let owner: any AccessProxyEntryPublishing = request.isPrivate ? standard : whole
        let result = try await owner.prepare(request)
        guard request.isPrivate || revision == selection.revision else {
            owner.cancel(operationID: request.operationID)
            throw CancellationError()
        }
        return result
    }

    func cancel(operationID: UUID) {
        whole.cancel(operationID: operationID)
        standard.cancel(operationID: operationID)
    }
    func currentEndpoint(for key: AccessHostStoreKey) -> AccessManagedProxyEndpoint? {
        key.isPrivate ? standard.currentEndpoint : whole.currentEndpoint
    }
    func validateReady(_ result: AccessProxyEntryPrepareResult) -> Bool {
        result.endpoint.transport == .masque ? whole.validateReady(result) : standard.validateReady(result)
    }
    func retain(_ endpoint: AccessManagedProxyEndpoint, for key: AccessHostStoreKey, admitting: () -> Bool) -> Bool {
        (key.isPrivate ? standard : whole).retain(endpoint, for: key, admitting: admitting)
    }
    func release(for key: AccessHostStoreKey) { whole.release(for: key); standard.release(for: key) }
}
