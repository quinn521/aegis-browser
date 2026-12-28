import Foundation
import Network
import WebKit
import os

/// Persistent ordinary-session key for an iOS Access protection routing domain.
///
/// Private browsing never allocates or looks up a persistent domain key; it
/// always uses an isolated `WKWebsiteDataStore.nonPersistent()`.
public struct AccessPersistentDomainKey: Hashable, Codable, Sendable, Equatable {
    public let profileScopeID: String
    public let accountScopeID: String
    public let domainID: String

    public init(profileScopeID: String, accountScopeID: String, domainID: String) throws {
        let p = profileScopeID.trimmingCharacters(in: .whitespacesAndNewlines)
        let a = accountScopeID.trimmingCharacters(in: .whitespacesAndNewlines)
        let d = domainID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !p.isEmpty, p == profileScopeID,
              !a.isEmpty, a == accountScopeID,
              !d.isEmpty, d == domainID else {
            throw AccessPersistentDomainStoreError.invalidDomainKey
        }
        self.profileScopeID = p
        self.accountScopeID = a
        self.domainID = d
    }

    /// Canonical domain identifier for an isolated single-host persistent store.
    public static func isolatedHostDomainID(for host: AccessSiteHost) -> String {
        "host:\(host.rawValue)"
    }
}

/// Trusted protection routing domain definition owned by the browser control plane.
///
/// Only sites with compatible account, Profile, website-data sharing authorization,
/// and proxy policy belong to the same domain. Two unrelated sites that happen to
/// pick the same egress node keep separate isolated domains unless explicitly grouped.
public struct AccessProtectionRoutingDomain: Codable, Sendable, Equatable {
    public let key: AccessPersistentDomainKey
    public let memberHosts: [AccessSiteHost]
    public let proxyPolicyTag: String
    public let allowsCrossHostWebsiteDataSharing: Bool
    public let contractVersion: UInt32
    public let coreID: String

    public init(
        key: AccessPersistentDomainKey,
        memberHosts: [AccessSiteHost],
        proxyPolicyTag: String,
        allowsCrossHostWebsiteDataSharing: Bool,
        contractVersion: UInt32 = AccessSiteBindingContract.currentVersion,
        coreID: String = AccessSiteBindingContract.defaultCoreID
    ) throws {
        let trimmedPolicy = proxyPolicyTag.trimmingCharacters(in: .whitespacesAndNewlines)
        let trimmedCore = coreID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedPolicy.isEmpty, trimmedPolicy == proxyPolicyTag,
              contractVersion > 0, !trimmedCore.isEmpty, trimmedCore == coreID else {
            throw AccessPersistentDomainStoreError.invalidDomainConfiguration
        }
        var unique: [AccessSiteHost] = []
        var seen = Set<AccessSiteHost>()
        for host in memberHosts {
            if seen.insert(host).inserted {
                unique.append(host)
            }
        }
        guard !unique.isEmpty else {
            throw AccessPersistentDomainStoreError.emptyDomainMembers
        }
        if !allowsCrossHostWebsiteDataSharing && unique.count > 1 {
            throw AccessPersistentDomainStoreError.crossHostSharingNotAuthorized
        }
        self.key = key
        self.memberHosts = unique
        self.proxyPolicyTag = proxyPolicyTag
        self.allowsCrossHostWebsiteDataSharing = allowsCrossHostWebsiteDataSharing
        self.contractVersion = contractVersion
        self.coreID = coreID
    }

    public var bindingCompatibility: AccessSiteBindingCompatibility {
        if contractVersion != AccessSiteBindingContract.currentVersion {
            return .requiresRebindUnsupportedVersion
        }
        if coreID != AccessSiteBindingContract.defaultCoreID {
            return .requiresRebindUnsupportedCore
        }
        return .compatible
    }
}

public enum AccessPersistentStoreCleanupReason: String, Codable, Sendable, Equatable {
    case domainCleared
    case accountSignOut
    case profileDeleted
    case domainSplit
    case incompatibleRebind
}

public struct AccessPersistentStoreRecord: Codable, Sendable, Equatable {
    public let key: AccessPersistentDomainKey
    public let storeIdentifier: UUID
    public var memberHosts: [AccessSiteHost]
    public var proxyPolicyTag: String
    public var allowsCrossHostWebsiteDataSharing: Bool
    public let contractVersion: UInt32
    public let coreID: String

    public init(
        key: AccessPersistentDomainKey,
        storeIdentifier: UUID,
        memberHosts: [AccessSiteHost],
        proxyPolicyTag: String,
        allowsCrossHostWebsiteDataSharing: Bool,
        contractVersion: UInt32 = AccessSiteBindingContract.currentVersion,
        coreID: String = AccessSiteBindingContract.defaultCoreID
    ) {
        self.key = key
        self.storeIdentifier = storeIdentifier
        self.memberHosts = memberHosts
        self.proxyPolicyTag = proxyPolicyTag
        self.allowsCrossHostWebsiteDataSharing = allowsCrossHostWebsiteDataSharing
        self.contractVersion = contractVersion
        self.coreID = coreID
    }

    public var bindingCompatibility: AccessSiteBindingCompatibility {
        if contractVersion != AccessSiteBindingContract.currentVersion {
            return .requiresRebindUnsupportedVersion
        }
        if coreID != AccessSiteBindingContract.defaultCoreID {
            return .requiresRebindUnsupportedCore
        }
        return .compatible
    }
}

public struct AccessPendingPersistentStoreCleanup: Codable, Sendable, Equatable {
    public let storeIdentifier: UUID
    public let key: AccessPersistentDomainKey
    public let reason: AccessPersistentStoreCleanupReason
    public let recordedAt: Date

    public init(
        storeIdentifier: UUID,
        key: AccessPersistentDomainKey,
        reason: AccessPersistentStoreCleanupReason,
        recordedAt: Date = Date()
    ) {
        self.storeIdentifier = storeIdentifier
        self.key = key
        self.reason = reason
        self.recordedAt = recordedAt
    }
}

public struct AccessPersistentStoreCatalogSnapshot: Codable, Sendable, Equatable {
    public static let currentSchemaVersion: UInt32 = 1

    public var schemaVersion: UInt32
    public var records: [AccessPersistentStoreRecord]
    public var pendingCleanups: [AccessPendingPersistentStoreCleanup]

    public init(
        schemaVersion: UInt32 = AccessPersistentStoreCatalogSnapshot.currentSchemaVersion,
        records: [AccessPersistentStoreRecord] = [],
        pendingCleanups: [AccessPendingPersistentStoreCleanup] = []
    ) {
        self.schemaVersion = schemaVersion
        self.records = records
        self.pendingCleanups = pendingCleanups
    }
}

public enum AccessPersistentDomainStoreError: Error, Equatable, Sendable {
    case invalidDomainKey
    case invalidDomainConfiguration
    case emptyDomainMembers
    case crossHostSharingNotAuthorized
    case hostAlreadyAssignedToAnotherDomain(AccessSiteHost, AccessPersistentDomainKey)
    case incompatibleBindingRequiresRebind(AccessSiteBindingCompatibility)
    case pendingCleanupBlocksStoreReuse(UUID)
    case persistenceFailed
}

/// Controls how active WebKit tabs are handled when a persistent store's
/// loopback endpoint port or generation changes.
public enum AccessEndpointPortUpdatePolicy: Sendable, Equatable {
    /// Conservative default: fence new attachments and require active tabs/documents
    /// to retire before releasing the old listener and switching proxy configurations,
    /// avoiding stale HTTP/2, keep-alive, or WebSocket pools on the old port.
    case retireActiveDocumentsFirst
    /// Opt-in only after real-device verification confirms live WebKit pools
    /// switch immediately on in-place `proxyConfigurations` replacement.
    case updateProxyConfigurationInPlace
}

/// Result of turning off Access protection for a single host inside a domain.
public struct AccessSiteDisableResult: Sendable, Equatable {
    public let host: AccessSiteHost
    public let domainKey: AccessPersistentDomainKey
    /// Tabs currently hosting documents, WebSockets, or ServiceWorkers for `host`
    /// inside the shared persistent domain store that must be retired/replaced.
    public let tabsRequiringDocumentRetirement: Set<String>
    /// Cookies and website data remain isolated inside the domain store and are
    /// never migrated to `WKWebsiteDataStore.default()`.
    public let retainsPersistentDomainData: Bool
    /// Re-enabling protection later resumes the isolated store without merging
    /// new ordinary sessions created in `WKWebsiteDataStore.default()`.
    public let doesNotMergeDefaultStoreSessionOnReenable: Bool

    public init(
        host: AccessSiteHost,
        domainKey: AccessPersistentDomainKey,
        tabsRequiringDocumentRetirement: Set<String>,
        retainsPersistentDomainData: Bool = true,
        doesNotMergeDefaultStoreSessionOnReenable: Bool = true
    ) {
        self.host = host
        self.domainKey = domainKey
        self.tabsRequiringDocumentRetirement = tabsRequiringDocumentRetirement
        self.retainsPersistentDomainData = retainsPersistentDomainData
        self.doesNotMergeDefaultStoreSessionOnReenable = doesNotMergeDefaultStoreSessionOnReenable
    }
}

/// Result of updating the endpoint on a persistent domain store.
public enum AccessPersistentEndpointUpdateOutcome: Sendable, Equatable {
    case rejected
    case appliedInPlace
    case awaitingDocumentRetirement(tabsToRetire: Set<String>)
}

public protocol AccessPersistentStoreCatalogStoring: Sendable {
    func loadCatalog() -> AccessPersistentStoreCatalogSnapshot
    func saveCatalog(_ snapshot: AccessPersistentStoreCatalogSnapshot) throws
}

public final class InMemoryAccessPersistentStoreCatalogStorage: AccessPersistentStoreCatalogStoring, @unchecked Sendable {
    private let lock = OSAllocatedUnfairLock()
    private var snapshot: AccessPersistentStoreCatalogSnapshot

    public init(snapshot: AccessPersistentStoreCatalogSnapshot = AccessPersistentStoreCatalogSnapshot()) {
        self.snapshot = snapshot
    }

    public func loadCatalog() -> AccessPersistentStoreCatalogSnapshot {
        lock.withLock { snapshot }
    }

    public func saveCatalog(_ snapshot: AccessPersistentStoreCatalogSnapshot) throws {
        lock.withLock { self.snapshot = snapshot }
    }
}

public final class UserDefaultsAccessPersistentStoreCatalogStorage: AccessPersistentStoreCatalogStoring, @unchecked Sendable {
    private let defaults: UserDefaults
    private let storageKey: String

    public init(
        defaults: UserDefaults = .standard,
        storageKey: String = "com.gcsa.aegis.access.persistentDomainStores.v1"
    ) {
        self.defaults = defaults
        self.storageKey = storageKey
    }

    public func loadCatalog() -> AccessPersistentStoreCatalogSnapshot {
        guard let data = defaults.data(forKey: storageKey),
              let decoded = try? JSONDecoder().decode(AccessPersistentStoreCatalogSnapshot.self, from: data),
              decoded.schemaVersion == AccessPersistentStoreCatalogSnapshot.currentSchemaVersion else {
            return AccessPersistentStoreCatalogSnapshot()
        }
        return decoded
    }

    public func saveCatalog(_ snapshot: AccessPersistentStoreCatalogSnapshot) throws {
        let data = try JSONEncoder().encode(snapshot)
        defaults.set(data, forKey: storageKey)
    }
}

/// Outcome of single-site `WKWebsiteDataRecord` cleanup inside a persistent domain store.
public struct AccessSingleSiteCleanupResult: Sendable, Equatable {
    public let removedRecordCount: Int
    /// Shared parent-domain record display names (e.g. eTLD+1) intentionally
    /// preserved because another sibling host in the same domain still depends on them.
    public let preservedSharedParentRecords: [String]

    public init(removedRecordCount: Int, preservedSharedParentRecords: [String] = []) {
        self.removedRecordCount = removedRecordCount
        self.preservedSharedParentRecords = preservedSharedParentRecords
    }
}

/// Abstracts `WKWebsiteDataStore(forIdentifier:)` and deletion operations so
/// production uses iOS 18.4+ WebKit APIs while unit tests verify cleanup failures,
/// per-site vs per-domain isolation, and pending-cleanup blocking deterministically.
@MainActor
public protocol AccessPersistentWebKitStoreProviding: AnyObject {
    func persistentStore(forIdentifier identifier: UUID) -> WKWebsiteDataStore
    func nonPersistentStore() -> WKWebsiteDataStore
    func removePersistentStore(forIdentifier identifier: UUID) async throws
    func removeSiteWebsiteData(
        for host: AccessSiteHost,
        excludingSiblingHosts: [AccessSiteHost],
        in store: WKWebsiteDataStore
    ) async throws -> AccessSingleSiteCleanupResult
}

@MainActor
public final class LiveAccessPersistentWebKitStoreProvider: AccessPersistentWebKitStoreProviding {
    public init() {}

    public func persistentStore(forIdentifier identifier: UUID) -> WKWebsiteDataStore {
        WKWebsiteDataStore(forIdentifier: identifier)
    }

    public func nonPersistentStore() -> WKWebsiteDataStore {
        WKWebsiteDataStore.nonPersistent()
    }

    public func removePersistentStore(forIdentifier identifier: UUID) async throws {
        try await WKWebsiteDataStore.remove(forIdentifier: identifier)
    }

    public func removeSiteWebsiteData(
        for host: AccessSiteHost,
        excludingSiblingHosts: [AccessSiteHost],
        in store: WKWebsiteDataStore
    ) async throws -> AccessSingleSiteCleanupResult {
        let allTypes = WKWebsiteDataStore.allWebsiteDataTypes()
        let records = await store.dataRecords(ofTypes: allTypes)
        let target = host.rawValue.lowercased()
        let siblings = excludingSiblingHosts.map { $0.rawValue.lowercased() }

        var toRemove: [WKWebsiteDataRecord] = []
        var preservedShared: [String] = []
        for record in records {
            let display = record.displayName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            guard !display.isEmpty else { continue }
            if display == target {
                let matchesSibling = siblings.contains { $0 == display || $0.hasSuffix(".\(display)") }
                if matchesSibling {
                    preservedShared.append(display)
                } else {
                    toRemove.append(record)
                }
            } else if target.hasSuffix(".\(display)") {
                let sharedWithSibling = siblings.contains { $0 == display || $0.hasSuffix(".\(display)") }
                if sharedWithSibling {
                    preservedShared.append(display)
                } else {
                    toRemove.append(record)
                }
            }
        }
        if !toRemove.isEmpty {
            await store.removeData(ofTypes: allTypes, for: toRemove)
        }
        return AccessSingleSiteCleanupResult(
            removedRecordCount: toRemove.count,
            preservedSharedParentRecords: preservedShared
        )
    }
}

/// Manages ordinary-session persistent `WKWebsiteDataStore(forIdentifier:)`
/// boundaries keyed by `(profileScopeID, accountScopeID, domainID)`.
///
/// Key guarantees:
/// - Ordinary domains get stable persisted UUIDs with `allowFailover = false`
///   single-item `ProxyConfiguration` installed before any tab attaches.
/// - Private sessions always receive fresh `.nonPersistent()` stores and never
///   read or allocate persistent UUIDs.
/// - Stored records with unknown `contractVersion` or non-`xray` `coreID` stay
///   fail-closed (`requiresRebind`) and never silently fall back to Xray.
/// - Turning off protection for one host removes it from the domain, requires
///   retiring its active documents/WS/SW, and never migrates its cookies into
///   `WKWebsiteDataStore.default()`.
/// - Failed store removals persist in `pendingCleanups`, blocking future reuse
///   of the dirty UUID until retry succeeds.
@MainActor
public final class AccessPersistentDomainStoreRegistry {
    private struct ActiveDomainState {
        var store: WKWebsiteDataStore
        var appliedEndpoint: AccessManagedProxyEndpoint
        var boundTabsByHost: [AccessSiteHost: Set<String>] = [:]
        var retiringDisabledTabs: Set<String> = []
        var pendingEndpointSwap: PendingEndpointSwap?
    }

    private struct PendingEndpointSwap {
        var nextEndpoint: AccessManagedProxyEndpoint
        var pendingTabs: Set<String>
        var onOldListenerRetired: (@MainActor () -> Void)?
    }

    private struct ActivePrivateState {
        var store: WKWebsiteDataStore
        var appliedEndpoint: AccessManagedProxyEndpoint
        var boundTabs: Set<String> = []
    }

    private let storage: any AccessPersistentStoreCatalogStoring
    private let webKit: any AccessPersistentWebKitStoreProviding
    public var portUpdatePolicy: AccessEndpointPortUpdatePolicy

    private var recordsByKey: [AccessPersistentDomainKey: AccessPersistentStoreRecord] = [:]
    private var pendingCleanupsByID: [UUID: AccessPendingPersistentStoreCleanup] = [:]
    private var endpointsByKey: [AccessPersistentDomainKey: AccessManagedProxyEndpoint] = [:]
    private var activeDomains: [AccessPersistentDomainKey: ActiveDomainState] = [:]
    private var activePrivateStores: [AccessHostStoreKey: ActivePrivateState] = [:]
    private var privateEndpoints: [AccessHostStoreKey: AccessManagedProxyEndpoint] = [:]

    public init(
        storage: any AccessPersistentStoreCatalogStoring = InMemoryAccessPersistentStoreCatalogStorage(),
        webKit: any AccessPersistentWebKitStoreProviding = LiveAccessPersistentWebKitStoreProvider(),
        portUpdatePolicy: AccessEndpointPortUpdatePolicy = .retireActiveDocumentsFirst
    ) {
        self.storage = storage
        self.webKit = webKit
        self.portUpdatePolicy = portUpdatePolicy
        let loaded = storage.loadCatalog()
        for record in loaded.records {
            recordsByKey[record.key] = record
        }
        for pending in loaded.pendingCleanups {
            pendingCleanupsByID[pending.storeIdentifier] = pending
        }
    }

    public var allRecords: [AccessPersistentStoreRecord] {
        Array(recordsByKey.values)
    }

    public var pendingCleanups: [AccessPendingPersistentStoreCleanup] {
        Array(pendingCleanupsByID.values)
    }

    public func record(for key: AccessPersistentDomainKey) -> AccessPersistentStoreRecord? {
        recordsByKey[key]
    }

    /// Looks up the persistent domain record owning `host` in `(profileScopeID, accountScopeID)`.
    public func domainRecord(
        containing host: AccessSiteHost,
        profileScopeID: String,
        accountScopeID: String
    ) -> AccessPersistentStoreRecord? {
        recordsByKey.values.first {
            $0.key.profileScopeID == profileScopeID
                && $0.key.accountScopeID == accountScopeID
                && $0.memberHosts.contains(host)
        }
    }

    /// Registers or updates an ordinary protection routing domain and returns its
    /// stable persistent `WKWebsiteDataStore` identifier.
    @discardableResult
    public func registerDomain(_ domain: AccessProtectionRoutingDomain) throws -> AccessPersistentStoreRecord {
        let compatibility = domain.bindingCompatibility
        guard compatibility == .compatible else {
            throw AccessPersistentDomainStoreError.incompatibleBindingRequiresRebind(compatibility)
        }

        for host in domain.memberHosts {
            if let existing = domainRecord(
                containing: host,
                profileScopeID: domain.key.profileScopeID,
                accountScopeID: domain.key.accountScopeID
            ), existing.key != domain.key {
                throw AccessPersistentDomainStoreError.hostAlreadyAssignedToAnotherDomain(host, existing.key)
            }
        }

        if let existing = recordsByKey[domain.key] {
            let existingCompat = existing.bindingCompatibility
            guard existingCompat == .compatible else {
                throw AccessPersistentDomainStoreError.incompatibleBindingRequiresRebind(existingCompat)
            }
            if pendingCleanupsByID[existing.storeIdentifier] != nil {
                throw AccessPersistentDomainStoreError.pendingCleanupBlocksStoreReuse(existing.storeIdentifier)
            }
            var updated = existing
            updated.memberHosts = domain.memberHosts
            updated.proxyPolicyTag = domain.proxyPolicyTag
            updated.allowsCrossHostWebsiteDataSharing = domain.allowsCrossHostWebsiteDataSharing
            recordsByKey[domain.key] = updated
            try persistCatalog()
            return updated
        }

        var freshID = UUID()
        while pendingCleanupsByID[freshID] != nil {
            freshID = UUID()
        }
        let created = AccessPersistentStoreRecord(
            key: domain.key,
            storeIdentifier: freshID,
            memberHosts: domain.memberHosts,
            proxyPolicyTag: domain.proxyPolicyTag,
            allowsCrossHostWebsiteDataSharing: domain.allowsCrossHostWebsiteDataSharing,
            contractVersion: domain.contractVersion,
            coreID: domain.coreID
        )
        recordsByKey[domain.key] = created
        try persistCatalog()
        return created
    }

    /// Publishes or updates the admitted loopback endpoint for an ordinary domain.
    ///
    /// When the port or listener identity changes while tabs are active and
    /// `portUpdatePolicy == .retireActiveDocumentsFirst`, the registry fences new
    /// attachments and waits for `acknowledgeRetiredTab` on every bound tab before
    /// installing the new `ProxyConfiguration` and invoking `onOldListenerRetired`.
    @discardableResult
    public func setEndpoint(
        _ endpoint: AccessManagedProxyEndpoint,
        for key: AccessPersistentDomainKey,
        onOldListenerRetired: (@MainActor () -> Void)? = nil
    ) -> AccessPersistentEndpointUpdateOutcome {
        guard let record = recordsByKey[key],
              record.bindingCompatibility == .compatible,
              pendingCleanupsByID[record.storeIdentifier] == nil else {
            return .rejected
        }
        if let current = endpointsByKey[key], endpoint.generation < current.generation {
            return .rejected
        }
        guard endpoint.state == .ready,
              let config = makeProxyConfiguration(for: endpoint) else {
            var failed = endpoint
            failed.state = .failed
            endpointsByKey[key] = failed
            return .rejected
        }

        if var active = activeDomains[key] {
            let portOrIdentityChanged = active.appliedEndpoint.port != endpoint.port
                || active.appliedEndpoint.identity != endpoint.identity
                || active.appliedEndpoint.transport != endpoint.transport
            let allBoundTabs = active.boundTabsByHost.values.reduce(into: Set<String>()) { $0.formUnion($1) }
            let tabsToDrain = allBoundTabs.union(active.retiringDisabledTabs)

            if portOrIdentityChanged && portUpdatePolicy == .retireActiveDocumentsFirst && !tabsToDrain.isEmpty {
                active.pendingEndpointSwap = PendingEndpointSwap(
                    nextEndpoint: endpoint,
                    pendingTabs: tabsToDrain,
                    onOldListenerRetired: onOldListenerRetired
                )
                activeDomains[key] = active
                return .awaitingDocumentRetirement(tabsToRetire: tabsToDrain)
            }

            active.store.proxyConfigurations = [config]
            active.appliedEndpoint = endpoint
            active.pendingEndpointSwap = nil
            activeDomains[key] = active
            endpointsByKey[key] = endpoint
            if portOrIdentityChanged {
                onOldListenerRetired?()
            }
            return .appliedInPlace
        }

        endpointsByKey[key] = endpoint
        return .appliedInPlace
    }

    /// Acknowledges that a tab's old document/WS/SW on `key` is inert during either
    /// a port-change retirement fence or a single-site protection turn-off.
    /// Once every pending/retiring tab acknowledges, any deferred endpoint swap completes
    /// and the old listener is released.
    public func acknowledgeRetiredTab(_ tabID: String, for key: AccessPersistentDomainKey) {
        guard var active = activeDomains[key] else { return }
        active.retiringDisabledTabs.remove(tabID)
        for host in active.boundTabsByHost.keys {
            active.boundTabsByHost[host]?.remove(tabID)
        }
        guard var swap = active.pendingEndpointSwap else {
            activeDomains[key] = active
            return
        }
        swap.pendingTabs.remove(tabID)
        if swap.pendingTabs.isEmpty && active.retiringDisabledTabs.isEmpty {
            let next = swap.nextEndpoint
            let releaseOld = swap.onOldListenerRetired
            if let config = makeProxyConfiguration(for: next) {
                active.store.proxyConfigurations = [config]
                active.appliedEndpoint = next
                endpointsByKey[key] = next
            }
            active.pendingEndpointSwap = nil
            activeDomains[key] = active
            releaseOld?()
        } else {
            active.pendingEndpointSwap = swap
            activeDomains[key] = active
        }
    }

    /// Installs or updates an admitted endpoint for an ephemeral private session.
    @discardableResult
    public func setPrivateEndpoint(
        _ endpoint: AccessManagedProxyEndpoint,
        scopeID: String,
        host: AccessSiteHost
    ) -> Bool {
        let key = AccessHostStoreKey(scopeID: scopeID, host: host, isPrivate: true)
        if let current = privateEndpoints[key], endpoint.generation < current.generation {
            return false
        }
        guard endpoint.state == .ready, let config = makeProxyConfiguration(for: endpoint) else {
            var failed = endpoint
            failed.state = .failed
            privateEndpoints[key] = failed
            return false
        }
        if var active = activePrivateStores[key] {
            active.store.proxyConfigurations = [config]
            active.appliedEndpoint = endpoint
            activePrivateStores[key] = active
        }
        privateEndpoints[key] = endpoint
        return true
    }

    /// Attaches `tabID` to either the persistent ordinary domain store (installing
    /// single-item `allowFailover = false` proxy config BEFORE returning) or an
    /// isolated `.nonPersistent()` store when `isPrivate == true`.
    ///
    /// Returns `nil` (fail-closed) when:
    /// - the host is unassigned,
    /// - the persisted binding has an unknown `contractVersion` or non-`xray` `coreID`,
    /// - the UUID is quarantined in `pendingCleanups`,
    /// - a port-change retirement fence is active, or
    /// - no admitted `.ready` endpoint is installed.
    public func storeForTab(
        tabID: String,
        host: AccessSiteHost,
        profileScopeID: String,
        accountScopeID: String,
        isPrivate: Bool
    ) -> WKWebsiteDataStore? {
        if isPrivate {
            let privateKey = AccessHostStoreKey(scopeID: profileScopeID, host: host, isPrivate: true)
            guard let endpoint = privateEndpoints[privateKey],
                  endpoint.state == .ready,
                  let config = makeProxyConfiguration(for: endpoint) else {
                return nil
            }
            if var existing = activePrivateStores[privateKey] {
                existing.boundTabs.insert(tabID)
                activePrivateStores[privateKey] = existing
                return existing.store
            }
            let store = webKit.nonPersistentStore()
            store.proxyConfigurations = [config]
            activePrivateStores[privateKey] = ActivePrivateState(
                store: store,
                appliedEndpoint: endpoint,
                boundTabs: [tabID]
            )
            return store
        }

        guard let record = domainRecord(
            containing: host,
            profileScopeID: profileScopeID,
            accountScopeID: accountScopeID
        ) else {
            return nil
        }
        guard record.bindingCompatibility == .compatible,
              pendingCleanupsByID[record.storeIdentifier] == nil else {
            return nil
        }
        if activeDomains[record.key]?.pendingEndpointSwap != nil {
            return nil
        }
        guard let endpoint = endpointsByKey[record.key],
              endpoint.state == .ready,
              let config = makeProxyConfiguration(for: endpoint) else {
            return nil
        }

        if var active = activeDomains[record.key] {
            active.boundTabsByHost[host, default: []].insert(tabID)
            activeDomains[record.key] = active
            return active.store
        }

        let store = webKit.persistentStore(forIdentifier: record.storeIdentifier)
        store.proxyConfigurations = [config]
        var state = ActiveDomainState(store: store, appliedEndpoint: endpoint)
        state.boundTabsByHost[host] = [tabID]
        activeDomains[record.key] = state
        return store
    }

    /// Ends a private browsing scope, clearing proxy configurations and dropping
    /// every ephemeral private store immediately without touching ordinary records.
    public func endPrivateSession(scopeID: String) {
        let keys = activePrivateStores.keys.filter { $0.scopeID == scopeID }
        for key in keys {
            if let removed = activePrivateStores.removeValue(forKey: key) {
                removed.store.proxyConfigurations = []
            }
            privateEndpoints.removeValue(forKey: key)
        }
    }

    /// Turns off Access protection for a single host inside its ordinary domain.
    ///
    /// - Removes `host` from the domain's active host list (new navigations use
    ///   `WKWebsiteDataStore.default()`).
    /// - Returns the tabs hosting active documents/WS/SW on `host` that must be
    ///   retired/replaced immediately, while keeping sibling hosts in the same
    ///   domain unaffected.
    /// - Never migrates persistent domain cookies into `WKWebsiteDataStore.default()`.
    /// - Retains the persistent store record so re-enabling protection later resumes
    ///   the isolated session without merging default-store state.
    public func disableSiteProtection(
        host: AccessSiteHost,
        profileScopeID: String,
        accountScopeID: String
    ) throws -> AccessSiteDisableResult? {
        guard var record = domainRecord(
            containing: host,
            profileScopeID: profileScopeID,
            accountScopeID: accountScopeID
        ) else {
            return nil
        }
        record.memberHosts.removeAll { $0 == host }
        recordsByKey[record.key] = record
        try persistCatalog()

        var tabsToRetire = Set<String>()
        if var active = activeDomains[record.key] {
            tabsToRetire = active.boundTabsByHost.removeValue(forKey: host) ?? []
            active.retiringDisabledTabs.formUnion(tabsToRetire)
            activeDomains[record.key] = active
        }
        return AccessSiteDisableResult(
            host: host,
            domainKey: record.key,
            tabsRequiringDocumentRetirement: tabsToRetire,
            retainsPersistentDomainData: true,
            doesNotMergeDefaultStoreSessionOnReenable: true
        )
    }

    /// Explicitly removes `WKWebsiteDataRecord`s for a single site within a domain's
    /// persistent store, preserving sibling sites (and any shared parent-domain records
    /// still required by sibling sites) in the same protection domain.
    public func clearSingleSiteData(
        host: AccessSiteHost,
        in key: AccessPersistentDomainKey
    ) async throws -> AccessSingleSiteCleanupResult {
        guard let record = recordsByKey[key],
              pendingCleanupsByID[record.storeIdentifier] == nil else {
            return AccessSingleSiteCleanupResult(removedRecordCount: 0)
        }
        let store = activeDomains[key]?.store ?? webKit.persistentStore(forIdentifier: record.storeIdentifier)
        let siblings = record.memberHosts.filter { $0 != host }
        return try await webKit.removeSiteWebsiteData(
            for: host,
            excludingSiblingHosts: siblings,
            in: store
        )
    }

    /// Closes consumers and removes the entire persistent store for `key`.
    ///
    /// If WebKit fails to remove the store, persists a pending cleanup entry so
    /// the dirty UUID can never be reused by a subsequent account or session.
    @discardableResult
    public func clearEntireDomainData(
        for key: AccessPersistentDomainKey,
        reason: AccessPersistentStoreCleanupReason = .domainCleared,
        now: Date = Date()
    ) async -> Bool {
        guard let record = recordsByKey.removeValue(forKey: key) else {
            return true
        }
        endpointsByKey.removeValue(forKey: key)
        if let active = activeDomains.removeValue(forKey: key) {
            active.store.proxyConfigurations = []
        }
        do {
            try await webKit.removePersistentStore(forIdentifier: record.storeIdentifier)
            pendingCleanupsByID.removeValue(forKey: record.storeIdentifier)
            try? persistCatalog()
            return true
        } catch {
            pendingCleanupsByID[record.storeIdentifier] = AccessPendingPersistentStoreCleanup(
                storeIdentifier: record.storeIdentifier,
                key: key,
                reason: reason,
                recordedAt: now
            )
            try? persistCatalog()
            return false
        }
    }

    /// Removes all persistent stores owned by `accountScopeID` on sign-out.
    /// Returns UUIDs whose removal failed and were queued in `pendingCleanups`.
    @discardableResult
    public func clearAllDataForAccount(
        accountScopeID: String,
        now: Date = Date()
    ) async -> [UUID] {
        let keys = recordsByKey.keys.filter { $0.accountScopeID == accountScopeID }
        var failed: [UUID] = []
        for key in keys {
            let uuid = recordsByKey[key]?.storeIdentifier
            let ok = await clearEntireDomainData(for: key, reason: .accountSignOut, now: now)
            if !ok, let uuid {
                failed.append(uuid)
            }
        }
        return failed
    }

    /// Removes all persistent stores owned by `profileScopeID` on profile deletion.
    /// Returns UUIDs whose removal failed and were queued in `pendingCleanups`.
    @discardableResult
    public func clearAllDataForProfile(
        profileScopeID: String,
        now: Date = Date()
    ) async -> [UUID] {
        let keys = recordsByKey.keys.filter { $0.profileScopeID == profileScopeID }
        var failed: [UUID] = []
        for key in keys {
            let uuid = recordsByKey[key]?.storeIdentifier
            let ok = await clearEntireDomainData(for: key, reason: .profileDeleted, now: now)
            if !ok, let uuid {
                failed.append(uuid)
            }
        }
        return failed
    }

    /// Retries every failed store removal recorded in `pendingCleanups`.
    /// Returns the number of identifiers successfully cleaned up.
    @discardableResult
    public func retryPendingCleanups() async -> Int {
        var cleared = 0
        for pending in Array(pendingCleanupsByID.values) {
            do {
                try await webKit.removePersistentStore(forIdentifier: pending.storeIdentifier)
                pendingCleanupsByID.removeValue(forKey: pending.storeIdentifier)
                cleared += 1
            } catch {
                // Keep queued in pendingCleanups until WebKit removal succeeds.
            }
        }
        if cleared > 0 {
            try? persistCatalog()
        }
        return cleared
    }

    private func persistCatalog() throws {
        let snapshot = AccessPersistentStoreCatalogSnapshot(
            schemaVersion: AccessPersistentStoreCatalogSnapshot.currentSchemaVersion,
            records: Array(recordsByKey.values),
            pendingCleanups: Array(pendingCleanupsByID.values)
        )
        do {
            try storage.saveCatalog(snapshot)
        } catch {
            throw AccessPersistentDomainStoreError.persistenceFailed
        }
    }

    private func makeProxyConfiguration(for endpoint: AccessManagedProxyEndpoint) -> ProxyConfiguration? {
        guard endpoint.state == .ready,
              endpoint.hasAdmittedBinding,
              let port = NWEndpoint.Port(rawValue: endpoint.port) else {
            return nil
        }
        let address = NWEndpoint.hostPort(host: NWEndpoint.Host(endpoint.loopbackHost), port: port)
        var configuration: ProxyConfiguration
        switch endpoint.transport {
        case .http:
            configuration = ProxyConfiguration(httpCONNECTProxy: address)
        case .https:
            configuration = ProxyConfiguration(httpCONNECTProxy: address, tlsOptions: NWProtocolTLS.Options())
        case .socks5:
            configuration = ProxyConfiguration(socksv5Proxy: address)
        }
        configuration.allowFailover = false
        return configuration
    }
}
