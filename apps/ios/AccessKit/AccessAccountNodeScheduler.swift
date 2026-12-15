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
    case promoteToUdpBoost
    case fallbackFromUdpThrottle
    case fallbackToCdn
    case recoverToPrimaryDirect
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

/// Hidden tiered node scheduler for Aegis Link managed proxies (locked Xray v26.11.9).
///
/// Mirrors C++ `aegis_access::AccountNodeScheduler`:
/// - Tier 1 (`primaryDirect`): VLESS + REALITY + Vision — daily default, sticky.
/// - Tier 2 (`udpBoost`): Hysteria2 — speculative upgrade on HD video or peak
///   congestion, with local UDP throttling/QoS detection & cooldown fallback to
///   Tier 1 (reset on OS network changes).
/// - Tier 3 (`cdnFallback`): VLESS + XHTTP + TLS (e.g. US-XHTTP-CF) — entered
///   only when all direct nodes fail, with periodic and network-change recovery
///   back to Tier 1.
/// - Never exposes node names, node IDs, latencies, or egress addresses to UI,
///   and never persists node credentials or selected node ID.
public struct AccessAccountNodeScheduler: Sendable {
    public static let probeFailureThreshold = 2
    public static let congestionLatencyThresholdMs: UInt32 = 500
    public static let videoCongestionLatencyThresholdMs: UInt32 = 250
    public static let congestionSampleThreshold = 2
    public static let cdnRecoveryProbeThreshold = 5

    public private(set) var state: AccessAccountNodeSchedulerState = .signedOut
    public private(set) var accountID: String = ""
    public private(set) var catalogGeneration: UInt64 = 0
    public private(set) var consecutiveProbeFailures: Int = 0
    public private(set) var udpThrottledInCurrentNetwork: Bool = false
    private var catalog: [AccessLinkManagedProxyNode] = []
    private var faultedNodeIDs: Set<String> = []
    public private(set) var activeNode: AccessLinkManagedProxyNode?

    // Tiered hidden scheduling state (never persisted or exposed to UI/logs).
    private var highBandwidthVideoDemand: Bool = false
    private var consecutiveHighLatencyProbes: Int = 0
    private var udpBoostTrialPending: Bool = false
    private var udpTrialBaselineLatencyMs: UInt32?
    private var udpTrialFallbackPrimaryID: String?
    private var consecutiveCdnHealthyProbes: Int = 0

    public init() {}

    public static func isHighBandwidthVideoHost(_ rawHost: String) -> Bool {
        var lower = rawHost.lowercased()
        while lower.hasSuffix(".") { lower.removeLast() }
        guard !lower.isEmpty else { return false }
        let videoDomains = [
            "youtube.com", "youtu.be", "googlevideo.com", "netflix.com",
            "vimeo.com", "twitch.tv", "disneyplus.com", "hulu.com",
            "bilibili.com", "iqiyi.com", "youku.com", "v.qq.com",
        ]
        return videoDomains.contains { domain in
            lower == domain || lower.hasSuffix("." + domain)
        }
    }

    private mutating func resetPerAccountPolicyState() {
        faultedNodeIDs.removeAll()
        consecutiveProbeFailures = 0
        udpThrottledInCurrentNetwork = false
        highBandwidthVideoDemand = false
        consecutiveHighLatencyProbes = 0
        udpBoostTrialPending = false
        udpTrialBaselineLatencyMs = nil
        udpTrialFallbackPrimaryID = nil
        consecutiveCdnHealthyProbes = 0
    }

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
            catalog.removeAll()
            activeNode = nil
            resetPerAccountPolicyState()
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
            activeNode = nil
            resetPerAccountPolicyState()
        }

        if failed {
            catalog.removeAll()
            activeNode = nil
            consecutiveProbeFailures = 0
            consecutiveHighLatencyProbes = 0
            udpBoostTrialPending = false
            udpTrialBaselineLatencyMs = nil
            udpTrialFallbackPrimaryID = nil
            consecutiveCdnHealthyProbes = 0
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
            consecutiveHighLatencyProbes = 0
            udpBoostTrialPending = false
            udpTrialBaselineLatencyMs = nil
            udpTrialFallbackPrimaryID = nil
            consecutiveCdnHealthyProbes = 0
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
           let matching = nodes.first(where: {
               $0.id == current.id
                   && $0.protocolKind == current.protocolKind
                   && $0.tier == current.tier
                   && $0.outboundNode == current.outboundNode
           }) {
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
        consecutiveHighLatencyProbes = 0
        udpBoostTrialPending = false
        udpTrialBaselineLatencyMs = nil
        udpTrialFallbackPrimaryID = nil
        consecutiveCdnHealthyProbes = 0
        if let next = initialTieredCandidate() {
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
        _ = recordProbeSuccess(latencyMs: nil)
    }

    @discardableResult
    public mutating func recordProbeSuccess(latencyMs: UInt32?) -> AccessAccountNodeScheduleTransition {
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
        consecutiveProbeFailures = 0

        // Case A: Evaluate speculative Tier 2 Hysteria2 trial for local UDP throttling.
        if current.tier == .udpBoost, udpBoostTrialPending, let rtt = latencyMs {
            udpBoostTrialPending = false
            let udpNotBetter = udpTrialBaselineLatencyMs.map { rtt >= $0 } ?? false
            let fallbackID = udpTrialFallbackPrimaryID
            udpTrialBaselineLatencyMs = nil
            udpTrialFallbackPrimaryID = nil
            highBandwidthVideoDemand = false
            if udpNotBetter {
                udpThrottledInCurrentNetwork = true
                if let fallback = fallbackID.flatMap({ id in catalog.first(where: { $0.id == id }) })
                    ?? firstHealthyInTier(.primaryDirect, startingAfterID: nil) {
                    faultedNodeIDs.remove(fallback.id)
                    return transition(to: fallback, action: .fallbackFromUdpThrottle, fenceAndRetire: true)
                }
            }
            return keepActiveTransition(current)
        }

        // Case B: Running on Tier 1 (VLESS REALITY Vision) — congestion / HD video promotion.
        if current.tier == .primaryDirect, let rtt = latencyMs {
            let videoCongested = highBandwidthVideoDemand && rtt >= Self.videoCongestionLatencyThresholdMs
            if rtt >= Self.congestionLatencyThresholdMs {
                consecutiveHighLatencyProbes += 1
            } else {
                consecutiveHighLatencyProbes = 0
            }
            if !udpThrottledInCurrentNetwork,
               (videoCongested || consecutiveHighLatencyProbes >= Self.congestionSampleThreshold),
               let udpNode = firstHealthyInTier(.udpBoost, startingAfterID: nil) {
                udpBoostTrialPending = true
                udpTrialBaselineLatencyMs = rtt
                udpTrialFallbackPrimaryID = current.id
                highBandwidthVideoDemand = false
                return transition(to: udpNode, action: .promoteToUdpBoost, fenceAndRetire: true)
            }
            return keepActiveTransition(current)
        }

        // Case C: Running on Tier 3 CDN fallback — periodic recovery back to Tier 1.
        if current.tier == .cdnFallback, latencyMs != nil {
            consecutiveCdnHealthyProbes += 1
            if consecutiveCdnHealthyProbes >= Self.cdnRecoveryProbeThreshold {
                consecutiveCdnHealthyProbes = 0
                faultedNodeIDs.removeAll()
                if let primary = firstHealthyInTier(.primaryDirect, startingAfterID: nil) {
                    return transition(to: primary, action: .recoverToPrimaryDirect, fenceAndRetire: true)
                }
            }
        }

        return keepActiveTransition(current)
    }

    public mutating func recordHighBandwidthVideoDemand() {
        guard let current = activeNode, current.tier == .primaryDirect, !udpThrottledInCurrentNetwork else { return }
        highBandwidthVideoDemand = true
    }

    @discardableResult
    public mutating func handleNetworkChanged() -> AccessAccountNodeScheduleTransition {
        udpThrottledInCurrentNetwork = false
        highBandwidthVideoDemand = false
        consecutiveHighLatencyProbes = 0
        udpBoostTrialPending = false
        udpTrialBaselineLatencyMs = nil
        udpTrialFallbackPrimaryID = nil
        consecutiveCdnHealthyProbes = 0

        if let current = activeNode, current.tier == .cdnFallback {
            faultedNodeIDs.removeAll()
            if let primary = firstHealthyInTier(.primaryDirect, startingAfterID: nil) {
                return transition(to: primary, action: .recoverToPrimaryDirect, fenceAndRetire: true)
            }
        }

        return AccessAccountNodeScheduleTransition(
            action: .keepActive,
            state: state,
            accountID: accountID,
            previousAccountID: nil,
            selectedNode: activeNode,
            fenceBeforeStop: false,
            retireActiveCore: false,
            purgeAccountState: false
        )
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
            return keepActiveTransition(current)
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
        if let current = activeNode, state == .ready {
            return keepActiveTransition(current)
        }
        faultedNodeIDs.removeAll()
        consecutiveProbeFailures = 0
        consecutiveHighLatencyProbes = 0
        udpBoostTrialPending = false
        udpTrialBaselineLatencyMs = nil
        udpTrialFallbackPrimaryID = nil
        consecutiveCdnHealthyProbes = 0
        guard let first = initialTieredCandidate() else {
            return AccessAccountNodeScheduleTransition(
                action: .retireToUnavailable,
                state: .allNodesUnavailable,
                accountID: accountID,
                previousAccountID: nil,
                selectedNode: nil,
                fenceBeforeStop: false,
                retireActiveCore: false,
                purgeAccountState: false
            )
        }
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

    private mutating func transition(
        to next: AccessLinkManagedProxyNode,
        action: AccessAccountNodeScheduleAction,
        fenceAndRetire: Bool
    ) -> AccessAccountNodeScheduleTransition {
        activeNode = next
        consecutiveProbeFailures = 0
        consecutiveHighLatencyProbes = 0
        if next.tier != .cdnFallback {
            consecutiveCdnHealthyProbes = 0
        }
        state = .ready
        return AccessAccountNodeScheduleTransition(
            action: action,
            state: .ready,
            accountID: accountID,
            previousAccountID: nil,
            selectedNode: next,
            fenceBeforeStop: fenceAndRetire,
            retireActiveCore: fenceAndRetire,
            purgeAccountState: false
        )
    }

    private func keepActiveTransition(_ node: AccessLinkManagedProxyNode) -> AccessAccountNodeScheduleTransition {
        AccessAccountNodeScheduleTransition(
            action: .keepActive,
            state: .ready,
            accountID: accountID,
            previousAccountID: nil,
            selectedNode: node,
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
        consecutiveHighLatencyProbes = 0

        // Speculative Tier 2 trial failed -> try another Tier 2, else mark local UDP throttled & return to Tier 1.
        if faulted.tier == .udpBoost, udpBoostTrialPending {
            if let nextUdp = firstHealthyInTier(.udpBoost, startingAfterID: faulted.id) {
                return transition(to: nextUdp, action: .selectNode, fenceAndRetire: true)
            }
            udpThrottledInCurrentNetwork = true
            udpBoostTrialPending = false
            udpTrialBaselineLatencyMs = nil
            let fallbackID = udpTrialFallbackPrimaryID
            udpTrialFallbackPrimaryID = nil
            if let fallback = fallbackID.flatMap({ id in catalog.first(where: { $0.id == id }) })
                ?? firstHealthyInTier(.primaryDirect, startingAfterID: nil) {
                faultedNodeIDs.remove(fallback.id)
                return transition(to: fallback, action: .fallbackFromUdpThrottle, fenceAndRetire: true)
            }
        }

        switch faulted.tier {
        case .primaryDirect:
            if let nextPrimary = firstHealthyInTier(.primaryDirect, startingAfterID: faulted.id) {
                return transition(to: nextPrimary, action: .selectNode, fenceAndRetire: true)
            }
            if !udpThrottledInCurrentNetwork,
               let nextUdp = firstHealthyInTier(.udpBoost, startingAfterID: nil) {
                return transition(to: nextUdp, action: .selectNode, fenceAndRetire: true)
            }
            if let nextCdn = firstHealthyInTier(.cdnFallback, startingAfterID: nil) {
                consecutiveCdnHealthyProbes = 0
                return transition(to: nextCdn, action: .fallbackToCdn, fenceAndRetire: true)
            }
        case .udpBoost:
            if let nextUdp = firstHealthyInTier(.udpBoost, startingAfterID: faulted.id) {
                return transition(to: nextUdp, action: .selectNode, fenceAndRetire: true)
            }
            udpThrottledInCurrentNetwork = true
            if let nextPrimary = firstHealthyInTier(.primaryDirect, startingAfterID: nil) {
                return transition(to: nextPrimary, action: .fallbackFromUdpThrottle, fenceAndRetire: true)
            }
            if let nextCdn = firstHealthyInTier(.cdnFallback, startingAfterID: nil) {
                consecutiveCdnHealthyProbes = 0
                return transition(to: nextCdn, action: .fallbackToCdn, fenceAndRetire: true)
            }
        case .cdnFallback:
            if let nextCdn = firstHealthyInTier(.cdnFallback, startingAfterID: faulted.id) {
                consecutiveCdnHealthyProbes = 0
                return transition(to: nextCdn, action: .selectNode, fenceAndRetire: true)
            }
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

    private func initialTieredCandidate() -> AccessLinkManagedProxyNode? {
        if let primary = firstHealthyInTier(.primaryDirect, startingAfterID: nil) {
            return primary
        }
        if !udpThrottledInCurrentNetwork,
           let udp = firstHealthyInTier(.udpBoost, startingAfterID: nil) {
            return udp
        }
        if let cdn = firstHealthyInTier(.cdnFallback, startingAfterID: nil) {
            return cdn
        }
        return firstHealthyInTier(.udpBoost, startingAfterID: nil)
    }

    private func firstHealthyInTier(
        _ tier: AccessLinkNodeTier,
        startingAfterID afterID: String?
    ) -> AccessLinkManagedProxyNode? {
        guard !catalog.isEmpty else { return nil }
        if let afterID, let idx = catalog.firstIndex(where: { $0.id == afterID }) {
            let count = catalog.count
            for offset in 1...count {
                let candidate = catalog[(idx + offset) % count]
                if candidate.tier == tier && !faultedNodeIDs.contains(candidate.id) {
                    return candidate
                }
            }
            return nil
        }
        return catalog.first { $0.tier == tier && !faultedNodeIDs.contains($0.id) }
    }
}
