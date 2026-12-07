import Foundation

public enum AccessAccountNodeSchedulerState: String, Equatable, Sendable {
    case signedOut
    case waitingForCatalog
    case catalogFailed
    case ready
    case allNodesUnavailable
}

public enum AccessAccountNodeScheduleAction: String, Equatable, Sendable {
    case ignoreStale
    case keepActive
    case selectNode
    case retireToUnavailable
    case revokeSession
}

public struct AccessAccountNodeScheduleTransition: Equatable, Sendable {
    public let action: AccessAccountNodeScheduleAction
    public let state: AccessAccountNodeSchedulerState
    public let accountID: String
    public let previousAccountID: String?
    public let selectedNode: AccessLinkManagedProxyNode?
    public let fenceBeforeStop: Bool
    public let retireActiveCore: Bool
    public let purgeAccountState: Bool
}

/// Hidden server-ordered node scheduler for Aegis Link managed proxies.
///
/// Mirrors C++ `aegis_access::AccountNodeScheduler`:
/// - Whole-catalog replacement keyed by `(accountID, generation)`.
/// - Defaults to first node in server order; sticky across catalog reorders
///   while `id` and `AccessRealityVisionParameters` remain identical.
/// - Fails over to next node in server order after 2 consecutive HTTPS `204`
///   probe failures or an unexpected core exit, fencing affected documents first.
/// - Immediately fences & retires active core if active node disappears or
///   rotates wire parameters.
/// - Immediately revokes routes, stops core, and flags `purgeAccountState` on
///   sign-out, 401/403, cookie revocation, or account switch.
/// - Never exposes node names, node IDs, latencies, or egress addresses to UI,
///   and never persists node credentials or selected node ID.
public struct AccessAccountNodeScheduler: Sendable {
    public static let probeFailureThreshold = 2

    public private(set) var state: AccessAccountNodeSchedulerState = .signedOut
    public private(set) var accountID: String = ""
    public private(set) var catalogGeneration: UInt64 = 0
    public private(set) var consecutiveProbeFailures: Int = 0
    private var catalog: [AccessLinkManagedProxyNode] = []
    private var faultedNodeIDs: Set<String> = []
    public private(set) var activeNode: AccessLinkManagedProxyNode?

    public init() {}

    public mutating func applyCatalog(
        accountID nextAccountRaw: String,
        generation: UInt64,
        loading: Bool,
        failed: Bool,
        nodes: [AccessLinkManagedProxyNode]
    ) -> AccessAccountNodeScheduleTransition {
        let nextAccount = nextAccountRaw.trimmingCharacters(in: .whitespacesAndNewlines)

        // Sign-out / 401 / 403 / cookie revocation.
        if nextAccount.isEmpty {
            let hadAccount = !accountID.isEmpty
            let oldAccount = hadAccount ? accountID : nil
            let hadActive = activeNode != nil
            state = .signedOut
            accountID = ""
            catalogGeneration = generation
            consecutiveProbeFailures = 0
            catalog.removeAll()
            faultedNodeIDs.removeAll()
            activeNode = nil
            return AccessAccountNodeScheduleTransition(
                action: .revokeSession,
                state: .signedOut,
                accountID: "",
                previousAccountID: oldAccount,
                selectedNode: nil,
                fenceBeforeStop: hadActive,
                retireActiveCore: hadActive,
                purgeAccountState: hadAccount
            )
        }

        let switchedAccount = !accountID.isEmpty && accountID != nextAccount
        let previousAccount = switchedAccount ? accountID : nil
        if !switchedAccount && generation < catalogGeneration {
            return AccessAccountNodeScheduleTransition(
                action: .ignoreStale,
                state: state,
                accountID: accountID,
                previousAccountID: nil,
                selectedNode: activeNode,
                fenceBeforeStop: false,
                retireActiveCore: false,
                purgeAccountState: false
            )
        }

        let previousActive = activeNode
        accountID = nextAccount
        catalogGeneration = generation

        if switchedAccount {
            consecutiveProbeFailures = 0
            faultedNodeIDs.removeAll()
            activeNode = nil
        }

        if failed {
            catalog.removeAll()
            activeNode = nil
            consecutiveProbeFailures = 0
            state = .catalogFailed
            return AccessAccountNodeScheduleTransition(
                action: .retireToUnavailable,
                state: .catalogFailed,
                accountID: accountID,
                previousAccountID: previousAccount,
                selectedNode: nil,
                fenceBeforeStop: previousActive != nil,
                retireActiveCore: previousActive != nil,
                purgeAccountState: switchedAccount
            )
        }

        if loading && nodes.isEmpty {
            if switchedAccount {
                catalog.removeAll()
                state = .waitingForCatalog
                return AccessAccountNodeScheduleTransition(
                    action: .retireToUnavailable,
                    state: .waitingForCatalog,
                    accountID: accountID,
                    previousAccountID: previousAccount,
                    selectedNode: nil,
                    fenceBeforeStop: previousActive != nil,
                    retireActiveCore: previousActive != nil,
                    purgeAccountState: true
                )
            }
            if let current = previousActive {
                return AccessAccountNodeScheduleTransition(
                    action: .keepActive,
                    state: state,
                    accountID: accountID,
                    previousAccountID: nil,
                    selectedNode: current,
                    fenceBeforeStop: false,
                    retireActiveCore: false,
                    purgeAccountState: false
                )
            }
            state = .waitingForCatalog
            return AccessAccountNodeScheduleTransition(
                action: .retireToUnavailable,
                state: .waitingForCatalog,
                accountID: accountID,
                previousAccountID: nil,
                selectedNode: nil,
                fenceBeforeStop: false,
                retireActiveCore: false,
                purgeAccountState: false
            )
        }

        catalog = nodes
        let validIDs = Set(nodes.map(\.id))
        faultedNodeIDs.formIntersection(validIDs)

        if nodes.isEmpty {
            activeNode = nil
            consecutiveProbeFailures = 0
            state = .allNodesUnavailable
            return AccessAccountNodeScheduleTransition(
                action: .retireToUnavailable,
                state: .allNodesUnavailable,
                accountID: accountID,
                previousAccountID: previousAccount,
                selectedNode: nil,
                fenceBeforeStop: previousActive != nil,
                retireActiveCore: previousActive != nil,
                purgeAccountState: switchedAccount
            )
        }

        // Sticky session: keep current node if it still exists in catalog with identical wire parameters.
        if !switchedAccount,
           let current = previousActive,
           !faultedNodeIDs.contains(current.id),
           let matching = nodes.first(where: { $0.id == current.id && $0.parameters == current.parameters }) {
            activeNode = matching
            state = .ready
            return AccessAccountNodeScheduleTransition(
                action: .keepActive,
                state: .ready,
                accountID: accountID,
                previousAccountID: nil,
                selectedNode: matching,
                fenceBeforeStop: false,
                retireActiveCore: false,
                purgeAccountState: false
            )
        }

        // Either initial selection, account switch, active node vanished, or active node rotated parameters.
        consecutiveProbeFailures = 0
        if let next = firstHealthyCandidate(startingAfterID: previousActive?.id) {
            activeNode = next
            state = .ready
            return AccessAccountNodeScheduleTransition(
                action: .selectNode,
                state: .ready,
                accountID: accountID,
                previousAccountID: previousAccount,
                selectedNode: next,
                fenceBeforeStop: previousActive != nil,
                retireActiveCore: previousActive != nil,
                purgeAccountState: switchedAccount
            )
        }

        activeNode = nil
        state = .allNodesUnavailable
        return AccessAccountNodeScheduleTransition(
            action: .retireToUnavailable,
            state: .allNodesUnavailable,
            accountID: accountID,
            previousAccountID: previousAccount,
            selectedNode: nil,
            fenceBeforeStop: previousActive != nil,
            retireActiveCore: previousActive != nil,
            purgeAccountState: switchedAccount
        )
    }

    public mutating func recordProbeSuccess() {
        guard state == .ready, activeNode != nil else { return }
        consecutiveProbeFailures = 0
    }

    public mutating func recordProbeFailure() -> AccessAccountNodeScheduleTransition {
        guard state == .ready, let current = activeNode else {
            return AccessAccountNodeScheduleTransition(
                action: .ignoreStale,
                state: state,
                accountID: accountID,
                previousAccountID: nil,
                selectedNode: activeNode,
                fenceBeforeStop: false,
                retireActiveCore: false,
                purgeAccountState: false
            )
        }
        consecutiveProbeFailures += 1
        if consecutiveProbeFailures < Self.probeFailureThreshold {
            return AccessAccountNodeScheduleTransition(
                action: .keepActive,
                state: .ready,
                accountID: accountID,
                previousAccountID: nil,
                selectedNode: current,
                fenceBeforeStop: false,
                retireActiveCore: false,
                purgeAccountState: false
            )
        }
        return advanceFromFaultedActiveNode(current)
    }

    public mutating func recordCoreUnexpectedExit() -> AccessAccountNodeScheduleTransition {
        guard let current = activeNode else {
            return AccessAccountNodeScheduleTransition(
                action: .ignoreStale,
                state: state,
                accountID: accountID,
                previousAccountID: nil,
                selectedNode: nil,
                fenceBeforeStop: false,
                retireActiveCore: false,
                purgeAccountState: false
            )
        }
        return advanceFromFaultedActiveNode(current)
    }

    /// Resets per-cycle fault markers when explicit user demand starts a fresh retry cycle.
    @discardableResult
    public mutating func beginDemandCycle() -> AccessAccountNodeScheduleTransition {
        guard !accountID.isEmpty, !catalog.isEmpty else {
            return AccessAccountNodeScheduleTransition(
                action: .ignoreStale,
                state: state,
                accountID: accountID,
                previousAccountID: nil,
                selectedNode: activeNode,
                fenceBeforeStop: false,
                retireActiveCore: false,
                purgeAccountState: false
            )
        }
        if activeNode != nil && state == .ready {
            return AccessAccountNodeScheduleTransition(
                action: .keepActive,
                state: .ready,
                accountID: accountID,
                previousAccountID: nil,
                selectedNode: activeNode,
                fenceBeforeStop: false,
                retireActiveCore: false,
                purgeAccountState: false
            )
        }
        faultedNodeIDs.removeAll()
        consecutiveProbeFailures = 0
        let first = catalog[0]
        activeNode = first
        state = .ready
        return AccessAccountNodeScheduleTransition(
            action: .selectNode,
            state: .ready,
            accountID: accountID,
            previousAccountID: nil,
            selectedNode: first,
            fenceBeforeStop: false,
            retireActiveCore: false,
            purgeAccountState: false
        )
    }

    private mutating func advanceFromFaultedActiveNode(
        _ faulted: AccessLinkManagedProxyNode
    ) -> AccessAccountNodeScheduleTransition {
        faultedNodeIDs.insert(faulted.id)
        consecutiveProbeFailures = 0
        if let next = firstHealthyCandidate(startingAfterID: faulted.id) {
            activeNode = next
            state = .ready
            return AccessAccountNodeScheduleTransition(
                action: .selectNode,
                state: .ready,
                accountID: accountID,
                previousAccountID: nil,
                selectedNode: next,
                fenceBeforeStop: true,
                retireActiveCore: true,
                purgeAccountState: false
            )
        }
        activeNode = nil
        state = .allNodesUnavailable
        return AccessAccountNodeScheduleTransition(
            action: .retireToUnavailable,
            state: .allNodesUnavailable,
            accountID: accountID,
            previousAccountID: nil,
            selectedNode: nil,
            fenceBeforeStop: true,
            retireActiveCore: true,
            purgeAccountState: false
        )
    }

    private func firstHealthyCandidate(startingAfterID afterID: String?) -> AccessLinkManagedProxyNode? {
        guard !catalog.isEmpty else { return nil }
        if let afterID, let idx = catalog.firstIndex(where: { $0.id == afterID }) {
            let count = catalog.count
            for offset in 1...count {
                let candidate = catalog[(idx + offset) % count]
                if !faultedNodeIDs.contains(candidate.id) {
                    return candidate
                }
            }
            return nil
        }
        return catalog.first { !faultedNodeIDs.contains($0.id) }
    }
}
