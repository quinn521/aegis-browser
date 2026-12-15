import Foundation
import WebKit
import XCTest
@testable import AccessKit

@MainActor
private final class FakePersistentWebKitStoreProvider: AccessPersistentWebKitStoreProviding {
    enum FakeError: Error { case removalFailed }

    var persistentStoresByID: [UUID: WKWebsiteDataStore] = [:]
    var nonPersistentAllocations = 0
    var removedIdentifiers: [UUID] = []
    var failingRemovals: Set<UUID> = []
    var clearedSiteRecords: [(host: AccessSiteHost, siblings: [AccessSiteHost], storeID: UUID)] = []
    var siteDataByStore: [UUID: Set<String>] = [:]

    func persistentStore(forIdentifier identifier: UUID) -> WKWebsiteDataStore {
        if let existing = persistentStoresByID[identifier] {
            return existing
        }
        // Use nonPersistent() as an isolated backing object in unit tests so we
        // do not create on-disk WebKit SQLite directories during XCTest runs.
        let store = WKWebsiteDataStore.nonPersistent()
        persistentStoresByID[identifier] = store
        return store
    }

    func nonPersistentStore() -> WKWebsiteDataStore {
        nonPersistentAllocations += 1
        return WKWebsiteDataStore.nonPersistent()
    }

    func removePersistentStore(forIdentifier identifier: UUID) async throws {
        if failingRemovals.contains(identifier) {
            throw FakeError.removalFailed
        }
        removedIdentifiers.append(identifier)
        persistentStoresByID.removeValue(forKey: identifier)
        siteDataByStore.removeValue(forKey: identifier)
    }

    func removeSiteWebsiteData(
        for host: AccessSiteHost,
        excludingSiblingHosts: [AccessSiteHost],
        in store: WKWebsiteDataStore
    ) async throws -> AccessSingleSiteCleanupResult {
        guard let id = persistentStoresByID.first(where: { $0.value === store })?.key else {
            return AccessSingleSiteCleanupResult(removedRecordCount: 0)
        }
        clearedSiteRecords.append((host, excludingSiblingHosts, id))
        let target = host.rawValue.lowercased()
        let siblings = excludingSiblingHosts.map { $0.rawValue.lowercased() }
        var removed = 0
        var preserved: [String] = []
        for display in Array(siteDataByStore[id] ?? []) {
            if display == target {
                if siblings.contains(where: { $0 == display || $0.hasSuffix(".\(display)") }) {
                    preserved.append(display)
                } else {
                    siteDataByStore[id]?.remove(display)
                    removed += 1
                }
            } else if target.hasSuffix(".\(display)") {
                if siblings.contains(where: { $0 == display || $0.hasSuffix(".\(display)") }) {
                    preserved.append(display)
                } else {
                    siteDataByStore[id]?.remove(display)
                    removed += 1
                }
            }
        }
        return AccessSingleSiteCleanupResult(
            removedRecordCount: removed,
            preservedSharedParentRecords: preserved.sorted()
        )
    }
}

final class AccessPersistentDomainStoreTests: XCTestCase {
    private func host(_ raw: String) throws -> AccessSiteHost {
        try AccessSiteHost(raw)
    }

    private func readyEndpoint(
        generation: UInt64,
        port: UInt16 = 18081,
        identity: String? = nil,
        contractVersion: UInt32 = AccessSiteBindingContract.currentVersion,
        coreID: String = AccessSiteBindingContract.defaultCoreID
    ) -> AccessManagedProxyEndpoint {
        AccessManagedProxyEndpoint(
            identity: identity ?? "listener-\(generation)",
            generation: generation,
            loopbackHost: "127.0.0.1",
            port: port,
            state: .ready,
            transport: .http,
            contractVersion: contractVersion,
            coreID: coreID
        )
    }

    @MainActor
    func testOrdinaryDomainPersistsStableUUIDAcrossRestartAndInstallsNonFailoverProxy() throws {
        let storage = InMemoryAccessPersistentStoreCatalogStorage()
        let webKit = FakePersistentWebKitStoreProvider()
        let registry = AccessPersistentDomainStoreRegistry(storage: storage, webKit: webKit)

        let appHost = try host("app.example.com")
        let idpHost = try host("id.example.com")
        let key = try AccessPersistentDomainKey(
            profileScopeID: "profile-default",
            accountScopeID: "acct-1",
            domainID: "oauth-group"
        )
        let domain = try AccessProtectionRoutingDomain(
            key: key,
            memberHosts: [appHost, idpHost],
            proxyPolicyTag: "managed-sg01",
            allowsCrossHostWebsiteDataSharing: true
        )
        let record = try registry.registerDomain(domain)
        XCTAssertEqual(record.contractVersion, 1)
        XCTAssertEqual(record.coreID, "xray")

        XCTAssertEqual(registry.setEndpoint(readyEndpoint(generation: 1), for: key), .appliedInPlace)
        let appStore = registry.storeForTab(
            tabID: "tab-1", host: appHost, profileScopeID: "profile-default", accountScopeID: "acct-1", isPrivate: false
        )
        let idpStore = registry.storeForTab(
            tabID: "tab-2", host: idpHost, profileScopeID: "profile-default", accountScopeID: "acct-1", isPrivate: false
        )
        XCTAssertNotNil(appStore)
        XCTAssertTrue(appStore === idpStore)
        XCTAssertEqual(appStore?.proxyConfigurations.count, 1)
        XCTAssertEqual(appStore?.proxyConfigurations.first?.allowFailover, false)

        // Cold restart reloads the exact same persistent UUID.
        let restarted = AccessPersistentDomainStoreRegistry(storage: storage, webKit: webKit)
        let reloadedRecord = restarted.record(for: key)
        XCTAssertEqual(reloadedRecord?.storeIdentifier, record.storeIdentifier)
        XCTAssertEqual(restarted.setEndpoint(readyEndpoint(generation: 2, port: 18082), for: key), .appliedInPlace)
        let resumedStore = restarted.storeForTab(
            tabID: "tab-3", host: appHost, profileScopeID: "profile-default", accountScopeID: "acct-1", isPrivate: false
        )
        XCTAssertTrue(resumedStore === appStore)
    }

    @MainActor
    func testUnrelatedSitesSharingEgressKeepSeparateDomainsUnlessSharingAuthorized() throws {
        let storage = InMemoryAccessPersistentStoreCatalogStorage()
        let webKit = FakePersistentWebKitStoreProvider()
        let registry = AccessPersistentDomainStoreRegistry(storage: storage, webKit: webKit)

        let siteA = try host("alpha.example")
        let siteB = try host("beta.example")
        let badMultiKey = try AccessPersistentDomainKey(
            profileScopeID: "profile-default", accountScopeID: "acct-1", domainID: "unshared"
        )
        XCTAssertThrowsError(try AccessProtectionRoutingDomain(
            key: badMultiKey,
            memberHosts: [siteA, siteB],
            proxyPolicyTag: "managed-sg01",
            allowsCrossHostWebsiteDataSharing: false
        )) { error in
            XCTAssertEqual(error as? AccessPersistentDomainStoreError, .crossHostSharingNotAuthorized)
        }

        let keyA = try AccessPersistentDomainKey(
            profileScopeID: "profile-default", accountScopeID: "acct-1",
            domainID: AccessPersistentDomainKey.isolatedHostDomainID(for: siteA)
        )
        let keyB = try AccessPersistentDomainKey(
            profileScopeID: "profile-default", accountScopeID: "acct-1",
            domainID: AccessPersistentDomainKey.isolatedHostDomainID(for: siteB)
        )
        let recA = try registry.registerDomain(try AccessProtectionRoutingDomain(
            key: keyA, memberHosts: [siteA], proxyPolicyTag: "managed-sg01", allowsCrossHostWebsiteDataSharing: false
        ))
        let recB = try registry.registerDomain(try AccessProtectionRoutingDomain(
            key: keyB, memberHosts: [siteB], proxyPolicyTag: "managed-sg01", allowsCrossHostWebsiteDataSharing: false
        ))
        XCTAssertNotEqual(recA.storeIdentifier, recB.storeIdentifier)
    }

    @MainActor
    func testPrivateSessionAlwaysUsesNonPersistentStoreWithoutAllocatingDomainUUID() throws {
        let storage = InMemoryAccessPersistentStoreCatalogStorage()
        let webKit = FakePersistentWebKitStoreProvider()
        let registry = AccessPersistentDomainStoreRegistry(storage: storage, webKit: webKit)
        let site = try host("private.example")

        XCTAssertTrue(registry.setPrivateEndpoint(readyEndpoint(generation: 1), scopeID: "priv-1", host: site))
        let store = registry.storeForTab(
            tabID: "p-tab", host: site, profileScopeID: "priv-1", accountScopeID: "acct-1", isPrivate: true
        )
        XCTAssertNotNil(store)
        XCTAssertEqual(webKit.nonPersistentAllocations, 1)
        XCTAssertTrue(webKit.persistentStoresByID.isEmpty)
        XCTAssertTrue(registry.allRecords.isEmpty)

        registry.endPrivateSession(scopeID: "priv-1")
        XCTAssertTrue(store?.proxyConfigurations.isEmpty ?? false)
    }

    @MainActor
    func testPortChangeRetiresActiveDocumentsBeforeReleasingOldListener() throws {
        let storage = InMemoryAccessPersistentStoreCatalogStorage()
        let webKit = FakePersistentWebKitStoreProvider()
        let registry = AccessPersistentDomainStoreRegistry(
            storage: storage, webKit: webKit, portUpdatePolicy: .retireActiveDocumentsFirst
        )
        let site = try host("stream.example")
        let key = try AccessPersistentDomainKey(
            profileScopeID: "profile-default", accountScopeID: "acct-1",
            domainID: AccessPersistentDomainKey.isolatedHostDomainID(for: site)
        )
        _ = try registry.registerDomain(try AccessProtectionRoutingDomain(
            key: key, memberHosts: [site], proxyPolicyTag: "managed-sg01", allowsCrossHostWebsiteDataSharing: false
        ))
        XCTAssertEqual(registry.setEndpoint(readyEndpoint(generation: 1, port: 18081), for: key), .appliedInPlace)
        let store = registry.storeForTab(
            tabID: "tab-1", host: site, profileScopeID: "profile-default", accountScopeID: "acct-1", isPrivate: false
        )
        XCTAssertNotNil(store)

        var oldListenerReleased = false
        let outcome = registry.setEndpoint(readyEndpoint(generation: 2, port: 18082), for: key) {
            oldListenerReleased = true
        }
        XCTAssertEqual(outcome, .awaitingDocumentRetirement(tabsToRetire: ["tab-1"]))
        XCTAssertFalse(oldListenerReleased)
        // New tabs are fenced while old documents are retiring.
        XCTAssertNil(registry.storeForTab(
            tabID: "tab-2", host: site, profileScopeID: "profile-default", accountScopeID: "acct-1", isPrivate: false
        ))

        registry.acknowledgeRetiredTab("tab-1", for: key)
        XCTAssertTrue(oldListenerReleased)
        let resumed = registry.storeForTab(
            tabID: "tab-2", host: site, profileScopeID: "profile-default", accountScopeID: "acct-1", isPrivate: false
        )
        XCTAssertTrue(resumed === store)
    }

    @MainActor
    func testDisableSingleSiteRetiresOnlyThatHostAndDistinguishesSingleSiteVsDomainCleanup() async throws {
        let storage = InMemoryAccessPersistentStoreCatalogStorage()
        let webKit = FakePersistentWebKitStoreProvider()
        let registry = AccessPersistentDomainStoreRegistry(storage: storage, webKit: webKit)

        let appHost = try host("app.example.com")
        let idpHost = try host("id.example.com")
        let key = try AccessPersistentDomainKey(
            profileScopeID: "profile-default", accountScopeID: "acct-1", domainID: "oauth-group"
        )
        let record = try registry.registerDomain(try AccessProtectionRoutingDomain(
            key: key, memberHosts: [appHost, idpHost], proxyPolicyTag: "managed-sg01", allowsCrossHostWebsiteDataSharing: true
        ))
        webKit.siteDataByStore[record.storeIdentifier] = [appHost.rawValue, idpHost.rawValue, "example.com"]
        XCTAssertEqual(registry.setEndpoint(readyEndpoint(generation: 1), for: key), .appliedInPlace)
        _ = registry.storeForTab(
            tabID: "tab-app", host: appHost, profileScopeID: "profile-default", accountScopeID: "acct-1", isPrivate: false
        )
        _ = registry.storeForTab(
            tabID: "tab-idp", host: idpHost, profileScopeID: "profile-default", accountScopeID: "acct-1", isPrivate: false
        )

        let disabled = try registry.disableSiteProtection(
            host: appHost, profileScopeID: "profile-default", accountScopeID: "acct-1"
        )
        XCTAssertEqual(disabled?.tabsRequiringDocumentRetirement, ["tab-app"])
        XCTAssertEqual(disabled?.retainsPersistentDomainData, true)
        XCTAssertEqual(disabled?.doesNotMergeDefaultStoreSessionOnReenable, true)

        // A port change while tab-app's disabled document is still retiring waits for BOTH tab-app and tab-idp.
        var released = false
        let swapOutcome = registry.setEndpoint(readyEndpoint(generation: 2, port: 18082), for: key) {
            released = true
        }
        XCTAssertEqual(swapOutcome, .awaitingDocumentRetirement(tabsToRetire: ["tab-app", "tab-idp"]))
        registry.acknowledgeRetiredTab("tab-idp", for: key)
        XCTAssertFalse(released)
        registry.acknowledgeRetiredTab("tab-app", for: key)
        XCTAssertTrue(released)

        // Disabled host no longer receives the persistent domain store; sibling host stays active.
        XCTAssertNil(registry.storeForTab(
            tabID: "tab-app-next", host: appHost, profileScopeID: "profile-default", accountScopeID: "acct-1", isPrivate: false
        ))
        XCTAssertNotNil(registry.storeForTab(
            tabID: "tab-idp-next", host: idpHost, profileScopeID: "profile-default", accountScopeID: "acct-1", isPrivate: false
        ))

        // Per-site cleanup deletes appHost while preserving idpHost AND shared parent "example.com".
        let cleanup = try await registry.clearSingleSiteData(host: appHost, in: key)
        XCTAssertEqual(cleanup.removedRecordCount, 1)
        XCTAssertEqual(cleanup.preservedSharedParentRecords, ["example.com"])
        XCTAssertEqual(webKit.siteDataByStore[record.storeIdentifier], [idpHost.rawValue, "example.com"])
        XCTAssertTrue(webKit.removedIdentifiers.isEmpty)

        // Whole-domain cleanup removes the entire persistent store.
        let domainCleared = await registry.clearEntireDomainData(for: key, reason: .domainCleared)
        XCTAssertTrue(domainCleared)
        XCTAssertEqual(webKit.removedIdentifiers, [record.storeIdentifier])
    }

    @MainActor
    func testFailedAccountSignOutCleanupPersistsPendingLedgerAndRetriesCleanly() async throws {
        let storage = InMemoryAccessPersistentStoreCatalogStorage()
        let webKit = FakePersistentWebKitStoreProvider()
        let registry = AccessPersistentDomainStoreRegistry(storage: storage, webKit: webKit)

        let site = try host("mail.example")
        let key = try AccessPersistentDomainKey(
            profileScopeID: "profile-default", accountScopeID: "acct-1",
            domainID: AccessPersistentDomainKey.isolatedHostDomainID(for: site)
        )
        let record = try registry.registerDomain(try AccessProtectionRoutingDomain(
            key: key, memberHosts: [site], proxyPolicyTag: "managed-sg01", allowsCrossHostWebsiteDataSharing: false
        ))
        webKit.failingRemovals.insert(record.storeIdentifier)

        let failed = await registry.clearAllDataForAccount(accountScopeID: "acct-1")
        XCTAssertEqual(failed, [record.storeIdentifier])
        XCTAssertEqual(registry.pendingCleanups.map(\.storeIdentifier), [record.storeIdentifier])

        // Even after restart, pending cleanup survives and retries once WebKit succeeds.
        let restarted = AccessPersistentDomainStoreRegistry(storage: storage, webKit: webKit)
        XCTAssertEqual(restarted.pendingCleanups.map(\.storeIdentifier), [record.storeIdentifier])
        webKit.failingRemovals.remove(record.storeIdentifier)
        let cleaned = await restarted.retryPendingCleanups()
        XCTAssertEqual(cleaned, 1)
        XCTAssertTrue(restarted.pendingCleanups.isEmpty)
    }

    @MainActor
    func testIncompatibleStoredContractVersionOrCoreStaysFailClosed() throws {
        let site = try host("future.example")
        let key = try AccessPersistentDomainKey(
            profileScopeID: "profile-default", accountScopeID: "acct-1",
            domainID: AccessPersistentDomainKey.isolatedHostDomainID(for: site)
        )
        let incompatibleRecord = AccessPersistentStoreRecord(
            key: key,
            storeIdentifier: UUID(),
            memberHosts: [site],
            proxyPolicyTag: "managed-sg01",
            allowsCrossHostWebsiteDataSharing: false,
            contractVersion: 1,
            coreID: "sing-box"
        )
        let storage = InMemoryAccessPersistentStoreCatalogStorage(
            snapshot: AccessPersistentStoreCatalogSnapshot(records: [incompatibleRecord])
        )
        let webKit = FakePersistentWebKitStoreProvider()
        let registry = AccessPersistentDomainStoreRegistry(storage: storage, webKit: webKit)

        XCTAssertEqual(registry.setEndpoint(readyEndpoint(generation: 1), for: key), .rejected)
        XCTAssertNil(registry.storeForTab(
            tabID: "tab-1", host: site, profileScopeID: "profile-default", accountScopeID: "acct-1", isPrivate: false
        ))
        XCTAssertThrowsError(try registry.registerDomain(try AccessProtectionRoutingDomain(
            key: key, memberHosts: [site], proxyPolicyTag: "managed-sg01", allowsCrossHostWebsiteDataSharing: false
        ))) { error in
            XCTAssertEqual(
                error as? AccessPersistentDomainStoreError,
                .incompatibleBindingRequiresRebind(.requiresRebindUnsupportedCore)
            )
        }
    }
}
