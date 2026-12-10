@testable import AccessKit
import CryptoKit
import Foundation
import Network
import WebKit
import XCTest
@testable import BrowserKit
@testable import Aegis

private final class LoopbackPortalServer: @unchecked Sendable {
    private let lock = NSLock()
    private let listener: NWListener
    private let queue = DispatchQueue(label: "test.aegis.ios.loopback-portal")
    private(set) var port: UInt16 = 0

    var authenticated = true
    var accountID = "acct_alpha"
    var includeQuotaFields = true
    var includeTieredMultiProtocolNodes = false
    var logoutCount = 0
    var rulesText = "+gcsa-accel.example.com\n-google.com\n"

    static let pubKey1 = "tZiRpLg1fhJRvGi18Y1XUKfF2SV3nxEDIEtGWRLb4FQ"
    static let uuid1 = "550e8400-e29b-41d4-a716-446655440001"
    static let uuid2 = "550e8400-e29b-41d4-a716-446655440002"
    private static let defaultRulesText = "+gcsa-accel.example.com\n-google.com\n"
    static let rulesVersion: String = {
        let digest = SHA256.hash(data: Data(defaultRulesText.utf8)).map { String(format: "%02x", $0) }.joined()
        return "v1-\(digest)"
    }()

    init() throws {
        let params = NWParameters.tcp
        params.requiredLocalEndpoint = .hostPort(host: "127.0.0.1", port: .any)
        let listener = try NWListener(using: params)
        self.listener = listener
        let ready = DispatchSemaphore(value: 0)
        listener.stateUpdateHandler = { state in
            if case .ready = state {
                ready.signal()
            }
        }
        listener.newConnectionHandler = { [weak self] conn in
            self?.handleConnection(conn)
        }
        listener.start(queue: queue)
        guard ready.wait(timeout: .now() + 5) == .success,
              let boundPort = listener.port?.rawValue,
              boundPort != 0 else {
            throw NSError(domain: "LoopbackPortalServer", code: 1)
        }
        self.port = boundPort
    }

    func stop() {
        listener.cancel()
    }

    private func handleConnection(_ conn: NWConnection) {
        conn.start(queue: queue)
        conn.receive(minimumIncompleteLength: 1, maximumLength: 16_384) { [weak self] data, _, _, _ in
            guard let self, let data, let req = String(data: data, encoding: .utf8) else {
                conn.cancel()
                return
            }
            let firstLine = req.split(whereSeparator: \.isNewline).first.map(String.init) ?? ""
            let parts = firstLine.split(separator: " ")
            let method = parts.count > 0 ? String(parts[0]) : "GET"
            let path = parts.count > 1 ? String(parts[1]) : "/"
            let response = self.buildResponse(method: method, path: path)
            conn.send(content: response, completion: .contentProcessed { _ in
                conn.cancel()
            })
        }
    }

    private func buildResponse(method: String, path: String) -> Data {
        lock.lock()
        let isAuth = authenticated
        let currentAccount = accountID
        let withQuota = includeQuotaFields
        let useTieredNodes = includeTieredMultiProtocolNodes
        let activeRulesText = rulesText
        if method == "POST" && path == "/api/v1/auth/logout" {
            authenticated = false
            logoutCount += 1
            lock.unlock()
            return jsonResponse(status: 200, body: #"{"data":{"logged_out":true}}"#)
        }
        lock.unlock()

        if !isAuth {
            return jsonResponse(status: 401, body: #"{"error":"unauthorized"}"#)
        }
        switch path {
        case "/api/v1/auth/session":
            return jsonResponse(
                status: 200,
                body: #"{"data":{"authenticated":true,"user":{"id":"\#(currentAccount)","email":"\#(currentAccount)@gcsa.test"}}}"#
            )
        case "/api/v1/me/subscription":
            if withQuota {
                return jsonResponse(
                    status: 200,
                    body: """
                    {"data":{"state":"active","current_period":{
                      "plan_name":"Aegis Beta Pro",
                      "end_at":"2027-06-01T00:00:00Z",
                      "quota_bytes":"109951162777600",
                      "used_bytes":"1073741824",
                      "remaining_bytes":"109950089035776",
                      "usage_measured_at":"2026-12-08T00:00:00Z"
                    }}}
                    """
                )
            }
            return jsonResponse(
                status: 200,
                body: #"{"data":{"state":"active","current_period":{"plan_name":"Aegis Beta Pro"}}}"#
            )
        case "/api/v1/me/browser-proxies":
            if useTieredNodes {
                return jsonResponse(
                    status: 200,
                    body: """
                    {"data":{"items":[
                      {"id":"direct-1","host":"198.51.100.11","port":443,"protocol":"vless","transport":"tcp","security":"reality","flow":"xtls-rprx-vision","uuid":"\(Self.uuid1)","server_name":"reality.example.com","public_key":"\(Self.pubKey1)","short_id":"01020304","fingerprint":"chrome"},
                      {"id":"skip-anytls","host":"198.51.100.15","port":443,"protocol":"anytls","password":"ignored-password"},
                      {"id":"boost-hy2","host":"hy2.example.com","port":8443,"protocol":"hysteria2","transport":"hysteria","security":"tls","password":"hy2-password","server_name":"hy2.example.com","up_mbps":50,"down_mbps":200},
                      {"id":"us-xhttp-cf","host":"cf.example.com","port":443,"protocol":"vless","transport":"xhttp","security":"tls","uuid":"\(Self.uuid2)","server_name":"cf.example.com","xhttp_path":"/xhttp","xhttp_host":"cf.example.com","xhttp_mode":"auto","fingerprint":"chrome"}
                    ]}}
                    """
                )
            }
            return jsonResponse(
                status: 200,
                body: """
                {"data":{"items":[
                  {"id":"node-1","host":"198.51.100.11","port":443,"protocol":"vless","transport":"tcp","security":"reality","flow":"xtls-rprx-vision","uuid":"\(Self.uuid1)","server_name":"reality.example.com","public_key":"\(Self.pubKey1)","short_id":"01020304","fingerprint":"chrome"},
                  {"id":"node-2","host":"198.51.100.12","port":8443,"protocol":"vless","transport":"tcp","security":"reality","flow":"xtls-rprx-vision","uuid":"\(Self.uuid2)","server_name":"reality.example.com","public_key":"\(Self.pubKey1)","short_id":"05060708","fingerprint":"chrome"}
                ]}}
                """
            )
        case "/api/v1/me/browser-rules":
            let body = Data(activeRulesText.utf8)
            let digest = SHA256.hash(data: body).map { String(format: "%02x", $0) }.joined()
            let head = [
                "HTTP/1.1 200 OK",
                "Content-Type: text/plain; charset=utf-8",
                "X-Aegis-Rules-Version: v1-\(digest)",
                "Content-Length: \(body.count)",
                "Connection: close",
                "",
                "",
            ].joined(separator: "\r\n")
            return Data(head.utf8) + body
        default:
            return jsonResponse(status: 404, body: #"{"error":"not_found"}"#)
        }
    }

    private func jsonResponse(status: Int, body: String) -> Data {
        let payload = Data(body.utf8)
        let reason = status == 200 ? "OK" : (status == 401 ? "Unauthorized" : "Not Found")
        let head = [
            "HTTP/1.1 \(status) \(reason)",
            "Content-Type: application/json",
            "Content-Length: \(payload.count)",
            "Connection: close",
            "",
            "",
        ].joined(separator: "\r\n")
        return Data(head.utf8) + payload
    }
}

@MainActor
private final class MockPersistentWebKitProvider: AccessPersistentWebKitStoreProviding {
    var removedStoreIDs: [UUID] = []

    func persistentStore(forIdentifier identifier: UUID) -> WKWebsiteDataStore {
        WKWebsiteDataStore.nonPersistent()
    }

    func nonPersistentStore() -> WKWebsiteDataStore {
        WKWebsiteDataStore.nonPersistent()
    }

    func removePersistentStore(forIdentifier identifier: UUID) async throws {
        removedStoreIDs.append(identifier)
    }

    func removeSiteWebsiteData(
        for host: AccessSiteHost,
        excludingSiblingHosts: [AccessSiteHost],
        in store: WKWebsiteDataStore
    ) async throws -> AccessSingleSiteCleanupResult {
        AccessSingleSiteCleanupResult(removedRecordCount: 1)
    }
}

@MainActor
final class AccessLinkPortalIntegrationTests: XCTestCase {
    func testReleaseChannelFailsClosedForPortalAcceleration() throws {
        let client = try AccessLinkPortalClient(origin: "https://link.gcsa.com")
        let keychain = AccessLinkPortalKeychain(service: "test.link.release." + UUID().uuidString)
        addTeardownBlock { try? keychain.save(nil) }

        let session = AccessLinkPortalSession(channel: .release, client: client, keychain: keychain)
        XCTAssertFalse(session.isAdmitted)
        XCTAssertEqual(session.state, .disabledByChannel)
        XCTAssertNil(session.bindSession(accountID: "acct_alpha", sessionToken: "tok_1"))
        XCTAssertFalse(session.permitsManagedConnection)
    }

    func testLoopbackPortalSessionQuotaHiddenFailoverAndStoreEvictionOnSwitchAndLogout() async throws {
        let server = try LoopbackPortalServer()
        addTeardownBlock { server.stop() }

        let client = try AccessLinkPortalClient(
            origin: "http://127.0.0.1:\(server.port)",
            allowSimulatorLoopback: true
        )
        let keychain = AccessLinkPortalKeychain(service: "test.link.beta." + UUID().uuidString)
        addTeardownBlock { try? keychain.save(nil) }

        let suiteName = "test.link.defaults." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        addTeardownBlock { defaults.removePersistentDomain(forName: suiteName) }

        let webKitProvider = MockPersistentWebKitProvider()
        let domainStores = AccessPersistentDomainStoreRegistry(
            storage: InMemoryAccessPersistentStoreCatalogStorage(),
            webKit: webKitProvider
        )
        let host = try AccessSiteHost("protected.example.com")
        let alphaRecord = try domainStores.registerDomain(
            AccessProtectionRoutingDomain(
                key: AccessPersistentDomainKey(
                    profileScopeID: "ordinary",
                    accountScopeID: "acct_alpha",
                    domainID: AccessPersistentDomainKey.isolatedHostDomainID(for: host)
                ),
                memberHosts: [host],
                proxyPolicyTag: "account-managed",
                allowsCrossHostWebsiteDataSharing: false
            )
        )

        var purgedAccounts: [String] = []
        let session = AccessLinkPortalSession(
            channel: .beta,
            client: client,
            keychain: keychain,
            defaults: defaults,
            persistentDomainStores: domainStores
        )
        session.onPurgeAccountSiteState = { purgedAccounts.append($0) }

        // 1. Bind & fetch session + 128-bit quota + managed proxy catalog + v1-<sha256> GCSA rules.
        let bindTask = try XCTUnwrap(session.bindSession(accountID: "acct_alpha", sessionToken: "tok_alpha"))
        await bindTask.value

        XCTAssertTrue(session.isSignedIn)
        XCTAssertTrue(session.permitsManagedConnection)
        XCTAssertEqual(session.subscriptionSummary?.planName, "Aegis Beta Pro")
        XCTAssertEqual(session.subscriptionSummary?.usedBytesDisplay, "1.00 GiB")
        XCTAssertEqual(session.subscriptionSummary?.remainingBytes, "109950089035776")
        XCTAssertEqual(session.gcsaRules?.totalEntryCount, 2)
        XCTAssertEqual(try session.selectActiveNodeParametersForDemand().address, "198.51.100.11")

        // Verify Keychain stores only portal session identity (no node IDs or node keys).
        let storedCred = try XCTUnwrap(try keychain.read())
        XCTAssertEqual(storedCred.accountID, "acct_alpha")

        // 2. Omitted quota fields fall back to "—" without breaking active routing.
        server.includeQuotaFields = false
        let omitTask = try XCTUnwrap(session.refresh())
        await omitTask.value
        XCTAssertEqual(session.subscriptionSummary?.usedBytesDisplay, "—")
        XCTAssertEqual(session.subscriptionSummary?.remainingBytesDisplay, "—")
        XCTAssertTrue(session.permitsManagedConnection)

        // 3. Hidden failover after 2 consecutive non-204 probes advances from node-1 to node-2.
        session.recordHealthProbeResult(statusCode: 502)
        XCTAssertEqual(try session.selectActiveNodeParametersForDemand().address, "198.51.100.11")
        session.recordHealthProbeResult(statusCode: 502)
        XCTAssertEqual(try session.selectActiveNodeParametersForDemand().address, "198.51.100.12")

        // 4. Account switch evicts #514 persistent domain stores and purges account site choices.
        server.accountID = "acct_beta"
        let switchTask = try XCTUnwrap(session.bindSession(accountID: "acct_beta", sessionToken: "tok_beta"))
        await switchTask.value
        // Allow async store cleanup task to settle if queued.
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertTrue(purgedAccounts.contains("acct_alpha"))
        XCTAssertTrue(webKitProvider.removedStoreIDs.contains(alphaRecord.storeIdentifier))
        XCTAssertEqual(session.currentAccountID, "acct_beta")

        // 5. Explicit sign-out hits /api/v1/auth/logout, clears Keychain & GCSA rules, and revokes connection.
        await session.signOut(remoteLogout: true)
        XCTAssertEqual(session.state, .signedOut)
        XCTAssertFalse(session.permitsManagedConnection)
        XCTAssertNil(session.gcsaRules)
        XCTAssertNil(try keychain.read())
        XCTAssertEqual(server.logoutCount, 1)

        // 6. Deleting portal session cookie from HTTPCookieStorage immediately revokes active session.
        server.authenticated = true
        server.accountID = "acct_cookie"
        let cookieStore = HTTPCookieStorage.sharedCookieStorage(forGroupContainerIdentifier: "test.cookie." + UUID().uuidString)
        let cookieProps: [HTTPCookiePropertyKey: Any] = [
            .domain: "127.0.0.1",
            .path: "/",
            .name: "aegis_session",
            .value: "tok_cookie",
        ]
        let portalCookie = try XCTUnwrap(HTTPCookie(properties: cookieProps))
        cookieStore.setCookie(portalCookie)

        let cookieSession = AccessLinkPortalSession(
            channel: .beta,
            client: client,
            keychain: keychain,
            defaults: defaults,
            cookieStorage: cookieStore
        )
        let cookieBind = try XCTUnwrap(cookieSession.bindSession(accountID: "acct_cookie", sessionToken: "tok_cookie"))
        await cookieBind.value
        XCTAssertTrue(cookieSession.isSignedIn)

        cookieStore.deleteCookie(portalCookie)
        NotificationCenter.default.post(name: .NSHTTPCookieManagerCookiesChanged, object: cookieStore)
        try await Task.sleep(for: .milliseconds(80))
        XCTAssertEqual(cookieSession.state, .signedOut)
        XCTAssertFalse(cookieSession.permitsManagedConnection)
    }

    func testLoopbackPortalMultiProtocolTieredSchedulingAndNetworkRecovery() async throws {
        let server = try LoopbackPortalServer()
        server.includeTieredMultiProtocolNodes = true
        addTeardownBlock { server.stop() }

        let client = try AccessLinkPortalClient(
            origin: "http://127.0.0.1:\(server.port)",
            allowSimulatorLoopback: true
        )
        let keychain = AccessLinkPortalKeychain(service: "test.link.tiered." + UUID().uuidString)
        addTeardownBlock { try? keychain.save(nil) }

        let suiteName = "test.link.tiered.defaults." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        addTeardownBlock { defaults.removePersistentDomain(forName: suiteName) }

        let session = AccessLinkPortalSession(
            channel: .beta,
            client: client,
            keychain: keychain,
            defaults: defaults
        )
        let bindTask = try XCTUnwrap(session.bindSession(accountID: "acct_alpha", sessionToken: "tok_tiered"))
        await bindTask.value

        // 1. Daily default stays on Tier 1 VLESS REALITY Vision; unsupported anytls row skipped cleanly.
        guard case .realityVision(let initial) = try session.selectActiveOutboundNodeForDemand() else {
            return XCTFail("Expected Tier 1 VLESS REALITY Vision daily default")
        }
        XCTAssertEqual(initial.address, "198.51.100.11")

        // 2. HD video demand + >=250ms probe promotes to Tier 2 Hysteria2.
        session.recordHighBandwidthVideoDemand()
        session.recordHealthProbeResult(statusCode: 204, latencyMs: 320)
        guard case .additionalTLS(let boosted) = try session.selectActiveOutboundNodeForDemand() else {
            return XCTFail("Expected Tier 2 Hysteria2 boost")
        }
        XCTAssertEqual(boosted.profileKey, .hysteria2)
        XCTAssertEqual(boosted.endpoint.address, "hy2.example.com")

        // 3. Local UDP throttling (slower than Tier 1 baseline) falls back cleanly to Tier 1 without flapping.
        session.recordHealthProbeResult(statusCode: 204, latencyMs: 410)
        guard case .realityVision(let backToPrimary) = try session.selectActiveOutboundNodeForDemand() else {
            return XCTFail("Expected fallback to Tier 1 after UDP throttle detection")
        }
        XCTAssertEqual(backToPrimary.address, "198.51.100.11")

        // 4. Direct outages (2 consecutive failures) fall back straight to Tier 3 US-XHTTP-CF (skipping throttled UDP).
        session.recordHealthProbeResult(statusCode: 502)
        session.recordHealthProbeResult(statusCode: 502)
        guard case .vlessXHTTPTLS(let cdnNode) = try session.selectActiveOutboundNodeForDemand() else {
            return XCTFail("Expected Tier 3 VLESS XHTTP TLS fallback")
        }
        XCTAssertEqual(cdnNode.address, "cf.example.com")
        XCTAssertEqual(cdnNode.path, "/xhttp")

        // 5. Network change clears UDP throttle and recovers back to Tier 1.
        session.handleNetworkChanged()
        guard case .realityVision(let recovered) = try session.selectActiveOutboundNodeForDemand() else {
            return XCTFail("Expected recovery to Tier 1 after network change")
        }
        XCTAssertEqual(recovered.address, "198.51.100.11")
    }

    func testCoordinatorGlobalAndDualSourceAutomaticRoutingWithPortalSession() async throws {
        let server = try LoopbackPortalServer()
        addTeardownBlock { server.stop() }

        let client = try AccessLinkPortalClient(
            origin: "http://127.0.0.1:\(server.port)",
            allowSimulatorLoopback: true
        )
        let keychain = AccessLinkPortalKeychain(service: "test.link.coord." + UUID().uuidString)
        addTeardownBlock { try? keychain.save(nil) }

        let suite = "test.link.coord.defaults." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        addTeardownBlock { defaults.removePersistentDomain(forName: suite) }

        let portal = AccessLinkPortalSession(
            channel: .alpha,
            client: client,
            keychain: keychain,
            defaults: defaults
        )
        let publisher = AccessProxyEntryPublisher { generation, _ in
            .init(
                endpoint: .init(
                    identity: "portal-managed-entry",
                    generation: generation,
                    loopbackHost: "127.0.0.1",
                    port: 18_888,
                    state: .ready
                ),
                listenerReady: true,
                runtimeHealthy: true,
                bridgeInstalled: true
            )
        }
        let coordinator = AccessHostStoreCoordinator(
            publisher: publisher,
            channel: .alpha,
            accountWebsiteRoutes: true,
            locationPreferences: defaults,
            websiteRoutePolicy: AccessWebsiteRoutePolicy()
        )
        coordinator.attachLinkPortalSession(portal)

        let browser = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), hostCoordinator: coordinator)
        defer { browser.closeWindow() }
        let tab = try XCTUnwrap(browser.activeTab)

        // 1. Fresh install defaults to Manual mode.
        XCTAssertTrue(coordinator.supportsGlobalAccelerationMode)
        XCTAssertFalse(coordinator.automaticSelected)
        XCTAssertFalse(coordinator.globalSelected)
        let ordinaryURL = try XCTUnwrap(URL(string: "https://ordinary.example.com/"))
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: ordinaryURL))

        // 2. Global mode (DEV/Alpha only) while signed out is fail-closed (canSendMainFrame == false),
        //    while region-probe & loopback hosts bypass direct, and "切回手动" restores Manual.
        try coordinator.selectGlobal(for: tab)
        XCTAssertTrue(coordinator.globalSelected)
        XCTAssertTrue(coordinator.isGlobalFailClosed)
        XCTAssertFalse(coordinator.canSendMainFrame(tab: tab, url: ordinaryURL))
        XCTAssertTrue(coordinator.canSendMainFrame(tab: tab, url: try XCTUnwrap(URL(string: "https://ip.gcsa.com/"))))
        XCTAssertTrue(coordinator.canSendMainFrame(tab: tab, url: try XCTUnwrap(URL(string: "https://ip.erjinyi.com/"))))
        XCTAssertTrue(coordinator.canSendMainFrame(tab: tab, url: try XCTUnwrap(URL(string: "http://127.0.0.1:\(server.port)/"))))

        coordinator.switchGlobalBackToManual(for: tab)
        XCTAssertFalse(coordinator.globalSelected)
        XCTAssertFalse(coordinator.isGlobalFailClosed)

        // 3. Sign in -> Automatic mode evaluates Community + GCSA dual-source rules:
        //    GCSA "-google.com" overrides Community proxy -> direct;
        //    GCSA "+gcsa-accel.example.com" -> requires proxy preparation.
        let bind = try XCTUnwrap(portal.bindSession(accountID: "acct_alpha", sessionToken: "tok_alpha"))
        await bind.value
        coordinator.setWebsiteAccelerationMode(.smart, for: tab)
        XCTAssertTrue(coordinator.automaticSelected)

        let gcsaDirectOverrideURL = try XCTUnwrap(URL(string: "https://www.google.com/"))
        let gcsaProxyURL = try XCTUnwrap(URL(string: "https://api.gcsa-accel.example.com/"))
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: gcsaDirectOverrideURL))
        XCTAssertTrue(coordinator.requiresProxyPreparation(tab: tab, url: gcsaProxyURL))

        // 4. Sign-out immediately disables GCSA rules in Automatic mode.
        await portal.signOut(remoteLogout: true)
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: gcsaProxyURL))
    }

    func testBetaDisablesGlobalModeAndEnablesFreshInstallBidirectionalReturnToMainland() async throws {
        let server = try LoopbackPortalServer()
        addTeardownBlock { server.stop() }

        let client = try AccessLinkPortalClient(
            origin: "http://127.0.0.1:\(server.port)",
            allowSimulatorLoopback: true
        )
        let keychain = AccessLinkPortalKeychain(service: "test.link.beta.return." + UUID().uuidString)
        addTeardownBlock { try? keychain.save(nil) }

        let suite = "test.link.beta.return.defaults." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        addTeardownBlock { defaults.removePersistentDomain(forName: suite) }
        // Simulate pre-existing stored Global mode from an older DEV/Alpha install.
        defaults.set(AccessWebsiteAccelerationMode.global.rawValue, forKey: "browser.websiteAcceleration.mode.v1")

        let storageDir = FileManager.default.temporaryDirectory.appendingPathComponent("beta-return-geosite-" + UUID().uuidString)
        let geoService = "aegis.beta.return.geosite." + UUID().uuidString
        let storage = AccessGeoSiteStorage(directory: storageDir, service: geoService)
        defer {
            SecItemDelete([
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: geoService,
            ] as CFDictionary)
            try? FileManager.default.removeItem(at: storageDir)
        }
        final class MutableClock: @unchecked Sendable {
            var now: Date
            init(_ now: Date) { self.now = now }
        }
        let clock = MutableClock(AccessGeoSiteTestVector.now)
        let cache = AccessGeoSiteCache(
            storage: storage,
            time: .init(wall: { clock.now }, uptime: { 1_000_000 })
        )
        await cache.restore(migrating: .init(categories: [], automaticScope: .all, mainlandEnabled: false, regionSource: .automatic))
        XCTAssertEqual(cache.status, .ready)

        let portal = AccessLinkPortalSession(
            channel: .beta,
            client: client,
            keychain: keychain,
            defaults: defaults
        )
        let resolver = AccessNetworkRegionResolver(
            lookup: { AccessNetworkRegionLookup.Detection(region: .outsideMainland, countryCode: "US") },
            monitorNetwork: false
        )
        let coordinator = AccessHostStoreCoordinator(
            channel: .beta,
            accountWebsiteRoutes: true,
            locationPreferences: defaults,
            geoSiteCache: cache,
            networkRegion: resolver
        )
        coordinator.attachLinkPortalSession(portal)

        let browser = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), hostCoordinator: coordinator)
        defer { browser.closeWindow() }
        browser.setWindowForeground(true)
        coordinator.setGeoSiteForeground(window: browser.standardProfileID, eligible: true)
        let tab = try XCTUnwrap(browser.activeTab)

        // 1. Beta hides and rejects Global mode, even if previously persisted in defaults.
        XCTAssertFalse(coordinator.supportsGlobalAccelerationMode)
        XCTAssertFalse(coordinator.globalSelected)
        XCTAssertFalse(coordinator.isGlobalFailClosed)
        XCTAssertThrowsError(try coordinator.selectGlobal(for: tab))
        coordinator.setWebsiteAccelerationMode(.global, for: tab)
        XCTAssertFalse(coordinator.globalSelected)
        let ordinaryURL = try XCTUnwrap(URL(string: "https://ordinary.example.com/"))
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: ordinaryURL))
        XCTAssertTrue(coordinator.canSendMainFrame(tab: tab, url: ordinaryURL))

        // 2. Beta Automatic mode supports full bidirectional cross-region routing on fresh install
        //    (including "国外回流" outsideMainland -> Mainland China sites even with default mainlandEnabled == false).
        let bind = try XCTUnwrap(portal.bindSession(accountID: "acct_alpha", sessionToken: "tok_alpha"))
        await bind.value
        coordinator.setWebsiteAccelerationMode(.smart, for: tab)

        // With unknown automatic region (no manual override and resolver not yet populated),
        // unrelated ordinary sites must stay navigable instead of being held as .indeterminate.
        XCTAssertFalse(coordinator.isMainFrameRouteIndeterminate(tab: tab, url: ordinaryURL))
        XCTAssertTrue(coordinator.canSendMainFrame(tab: tab, url: ordinaryURL))

        coordinator.setPortalManualRegionOverride(.outsideMainland)

        let doubanURL = try XCTUnwrap(URL(string: "https://www.douban.com/"))
        let chatgptURL = try XCTUnwrap(URL(string: "https://chatgpt.com/"))
        let debianURL = try XCTUnwrap(URL(string: "https://debian.org/"))
        XCTAssertTrue(coordinator.requiresProxyPreparation(tab: tab, url: doubanURL))
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: chatgptURL))

        // Switching to Mainland region accelerates overseas sites while keeping Mainland sites original.
        coordinator.setPortalManualRegionOverride(.mainland)
        XCTAssertTrue(coordinator.requiresProxyPreparation(tab: tab, url: chatgptURL))
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: doubanURL))

        // Independently selected legacy Debian category stays active in both Mainland and outside-Mainland
        // regions even while mainlandEnabled == false.
        var withDebian = try XCTUnwrap(cache.selection)
        withDebian.mode = .smart
        withDebian.categories = [.debian]
        withDebian.mainlandEnabled = false
        try cache.setSelection(withDebian)
        XCTAssertTrue(coordinator.requiresProxyPreparation(tab: tab, url: debianURL))
        coordinator.setPortalManualRegionOverride(.outsideMainland)
        XCTAssertTrue(coordinator.requiresProxyPreparation(tab: tab, url: debianURL))

        // Clock rollback on cache must hold projected overseas default routes instead of proxying blindly,
        // while leaving unrelated ordinary sites navigable.
        coordinator.setPortalManualRegionOverride(.mainland)
        var withoutDebian = try XCTUnwrap(cache.selection)
        withoutDebian.categories = []
        try cache.setSelection(withoutDebian)
        clock.now = AccessGeoSiteTestVector.now.addingTimeInterval(-3600)
        XCTAssertEqual(cache.runtimeStatus, .clockRollback)
        XCTAssertTrue(coordinator.isMainFrameRouteIndeterminate(tab: tab, url: chatgptURL))
        XCTAssertFalse(coordinator.canSendMainFrame(tab: tab, url: chatgptURL))
        XCTAssertFalse(coordinator.isMainFrameRouteIndeterminate(tab: tab, url: ordinaryURL))
        XCTAssertTrue(coordinator.canSendMainFrame(tab: tab, url: ordinaryURL))
    }

    func testDevAlphaCategoriesAndCustomImportPrecedenceWhileBetaIgnoresBoth() async throws {
        let server = try LoopbackPortalServer()
        addTeardownBlock { server.stop() }

        let client = try AccessLinkPortalClient(
            origin: "http://127.0.0.1:\(server.port)",
            allowSimulatorLoopback: true
        )
        let keychain = AccessLinkPortalKeychain(service: "test.link.devalpha." + UUID().uuidString)
        addTeardownBlock { try? keychain.save(nil) }

        let suite = "test.link.devalpha.defaults." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        addTeardownBlock { defaults.removePersistentDomain(forName: suite) }

        let publisher = AccessProxyEntryPublisher { generation, _ in
            .init(
                endpoint: .init(
                    identity: "portal-managed-entry",
                    generation: generation,
                    loopbackHost: "127.0.0.1",
                    port: 18_889,
                    state: .ready
                ),
                listenerReady: true,
                runtimeHealthy: true,
                bridgeInstalled: true
            )
        }

        // 1. Alpha channel admits categories + custom local .txt import.
        let alphaPortal = AccessLinkPortalSession(
            channel: .alpha,
            client: client,
            keychain: keychain,
            defaults: defaults
        )
        XCTAssertTrue(alphaPortal.supportsCategoriesAndCustomRuleImport)

        let alphaCoordinator = AccessHostStoreCoordinator(
            publisher: publisher,
            channel: .alpha,
            accountWebsiteRoutes: true,
            locationPreferences: defaults,
            websiteRoutePolicy: AccessWebsiteRoutePolicy()
        )
        alphaCoordinator.attachLinkPortalSession(alphaPortal)

        let alphaBrowser = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), hostCoordinator: alphaCoordinator)
        defer { alphaBrowser.closeWindow() }
        let alphaTab = try XCTUnwrap(alphaBrowser.activeTab)

        let bindAlpha = try XCTUnwrap(alphaPortal.bindSession(accountID: "acct_alpha", sessionToken: "tok_alpha"))
        await bindAlpha.value
        alphaCoordinator.setWebsiteAccelerationMode(.smart, for: alphaTab)

        // Narrow Community scope to AI + DEV only on Alpha:
        alphaCoordinator.setCommunityRuleScope(.categories, for: alphaTab)
        for cat in AccessOverseasCategory.allCases {
            alphaCoordinator.setOverseasCategory(cat, enabled: cat == .ai || cat == .development, for: alphaTab)
        }

        let chatgptURL = try XCTUnwrap(URL(string: "https://chatgpt.com/"))
        let nytimesURL = try XCTUnwrap(URL(string: "https://www.nytimes.com/"))
        let githubURL = try XCTUnwrap(URL(string: "https://github.com/"))
        let googleURL = try XCTUnwrap(URL(string: "https://www.google.com/"))

        XCTAssertTrue(alphaCoordinator.requiresProxyPreparation(tab: alphaTab, url: chatgptURL))
        XCTAssertFalse(alphaCoordinator.requiresProxyPreparation(tab: alphaTab, url: nytimesURL))
        XCTAssertTrue(alphaCoordinator.requiresProxyPreparation(tab: alphaTab, url: githubURL))

        // Import local .txt custom rules:
        // +google.com (Layer 7 PROXY overrides Layer 8 GCSA -google.com!)
        // -github.com (Layer 7 DIRECT overrides Community DEV category!)
        XCTAssertTrue(
            alphaCoordinator.importCustomRules(
                text: "# Alpha custom rules\n+google.com\n-github.com\n",
                fileName: "/tmp/local-rules.txt",
                for: alphaTab
            )
        )
        XCTAssertEqual(alphaCoordinator.customRules?.fileName, "local-rules.txt")
        XCTAssertTrue(alphaCoordinator.requiresProxyPreparation(tab: alphaTab, url: googleURL))
        XCTAssertFalse(alphaCoordinator.requiresProxyPreparation(tab: alphaTab, url: githubURL))

        // Invalid subsequent batch is rejected whole-batch without corrupting existing customRules.
        XCTAssertFalse(
            alphaCoordinator.importCustomRules(
                text: "+valid.example.com\nmalformed-line\n",
                fileName: "bad.txt",
                for: alphaTab
            )
        )
        XCTAssertNotNil(alphaCoordinator.customRulesImportError)
        XCTAssertEqual(alphaCoordinator.customRules?.fileName, "local-rules.txt")
        XCTAssertTrue(alphaCoordinator.requiresProxyPreparation(tab: alphaTab, url: googleURL))

        // Layer 3 Per-site "使用原有连接" overrides Layer 7 Custom PROXY (+google.com).
        // Per-site choices are only editable for a displayed page, so seed the persisted
        // site choice and load a fresh Alpha coordinator over the same local preferences.
        let siteChoicesKey = "browser.websiteAcceleration.siteChoices.v1"
        let savedSiteChoices = defaults.dictionary(forKey: siteChoicesKey)
        var seededSiteChoices = savedSiteChoices ?? [:]
        seededSiteChoices["www.google.com"] = AccessWebsiteRouteChoice.original.rawValue
        seededSiteChoices["ip.gcsa.com"] = AccessWebsiteRouteChoice.service.rawValue
        defaults.set(seededSiteChoices, forKey: siteChoicesKey)
        do {
            let layer3Portal = AccessLinkPortalSession(
                channel: .alpha,
                client: client,
                keychain: keychain,
                defaults: defaults
            )
            let layer3Coordinator = AccessHostStoreCoordinator(
                publisher: publisher,
                channel: .alpha,
                accountWebsiteRoutes: true,
                locationPreferences: defaults,
                websiteRoutePolicy: AccessWebsiteRoutePolicy()
            )
            layer3Coordinator.attachLinkPortalSession(layer3Portal)
            let layer3Browser = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), hostCoordinator: layer3Coordinator)
            defer { layer3Browser.closeWindow() }
            let layer3Tab = try XCTUnwrap(layer3Browser.activeTab)
            let bindLayer3 = try XCTUnwrap(layer3Portal.bindSession(accountID: "acct_alpha", sessionToken: "tok_alpha"))
            await bindLayer3.value
            layer3Coordinator.setWebsiteAccelerationMode(.smart, for: layer3Tab)
            XCTAssertEqual(layer3Coordinator.customRules?.fileName, "local-rules.txt")
            XCTAssertFalse(layer3Coordinator.requiresProxyPreparation(tab: layer3Tab, url: googleURL))
            XCTAssertTrue(layer3Coordinator.requiresProxyPreparation(tab: layer3Tab, url: chatgptURL))
            // Layer 4 mandatory bypass overrides a persisted Layer 5 per-site .service choice.
            XCTAssertFalse(layer3Coordinator.requiresProxyPreparation(
                tab: layer3Tab,
                url: try XCTUnwrap(URL(string: "https://ip.gcsa.com/"))
            ))
        }
        if let savedSiteChoices {
            defaults.set(savedSiteChoices, forKey: siteChoicesKey)
        } else {
            defaults.removeObject(forKey: siteChoicesKey)
        }
        XCTAssertTrue(alphaCoordinator.requiresProxyPreparation(tab: alphaTab, url: googleURL))

        // Layer 4 mandatory bypass (portal / ip.gcsa.com) overrides Layer 5 Per-site .service.
        alphaCoordinator.setWebsiteRouteChoice(.service, for: alphaTab, displayedHost: try AccessSiteHost("ip.gcsa.com"))
        XCTAssertFalse(alphaCoordinator.requiresProxyPreparation(tab: alphaTab, url: try XCTUnwrap(URL(string: "https://ip.gcsa.com/"))))

        // Outside Mainland China with Mainland category = DOUBAN only:
        alphaCoordinator.setPortalManualRegionOverride(.outsideMainland)
        alphaCoordinator.setMainlandCategory(.meituan, enabled: false, for: alphaTab)
        XCTAssertTrue(alphaCoordinator.requiresProxyPreparation(tab: alphaTab, url: try XCTUnwrap(URL(string: "https://www.douban.com/"))))
        XCTAssertFalse(alphaCoordinator.requiresProxyPreparation(tab: alphaTab, url: try XCTUnwrap(URL(string: "https://meituan.com/"))))
        alphaCoordinator.setPortalManualRegionOverride(nil)

        // 2. Beta channel sharing the EXACT SAME persisted UserDefaults (with saved categories + customRules):
        //    Beta must deny supportsCategoriesAndCustomRuleImport, reject category/import mutations,
        //    force whole-set Community (so nytimes.com & github.com accelerate), and ignore custom +google.com
        //    (so GCSA -google.com wins as direct)!
        let betaPortal = AccessLinkPortalSession(
            channel: .beta,
            client: client,
            keychain: keychain,
            defaults: defaults
        )
        XCTAssertFalse(betaPortal.supportsCategoriesAndCustomRuleImport)

        let betaCoordinator = AccessHostStoreCoordinator(
            publisher: publisher,
            channel: .beta,
            accountWebsiteRoutes: true,
            locationPreferences: defaults,
            websiteRoutePolicy: AccessWebsiteRoutePolicy()
        )
        betaCoordinator.attachLinkPortalSession(betaPortal)

        let betaBrowser = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), hostCoordinator: betaCoordinator)
        defer { betaBrowser.closeWindow() }
        let betaTab = try XCTUnwrap(betaBrowser.activeTab)

        let bindBeta = try XCTUnwrap(betaPortal.bindSession(accountID: "acct_alpha", sessionToken: "tok_alpha"))
        await bindBeta.value
        betaCoordinator.setWebsiteAccelerationMode(.smart, for: betaTab)

        XCTAssertFalse(betaCoordinator.importCustomRules(text: "+beta-denied.example.com\n", fileName: "b.txt", for: betaTab))
        XCTAssertTrue(betaCoordinator.requiresProxyPreparation(tab: betaTab, url: nytimesURL))
        XCTAssertTrue(betaCoordinator.requiresProxyPreparation(tab: betaTab, url: githubURL))
        XCTAssertFalse(betaCoordinator.requiresProxyPreparation(tab: betaTab, url: googleURL))
    }

    func testCacheBackedCategoryRoutingHonorsManualRegionExclusionsPauseAndWithdrawnGroups() async throws {
        let storageDir = FileManager.default.temporaryDirectory.appendingPathComponent("portal-geosite-" + UUID().uuidString)
        let serviceName = "aegis.portal.geosite." + UUID().uuidString
        let storage = AccessGeoSiteStorage(directory: storageDir, service: serviceName)
        defer {
            SecItemDelete([
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: serviceName,
            ] as CFDictionary)
            try? FileManager.default.removeItem(at: storageDir)
        }

        let now = AccessGeoSiteTestVector.now
        let cache = AccessGeoSiteCache(
            storage: storage,
            time: .init(wall: { now }, uptime: { 1_000_000 })
        )
        await cache.restore(migrating: .init(mode: .smart, categories: [.debian, .douban, .meituan], automaticScope: .all, regionSource: .automatic))
        XCTAssertEqual(cache.status, .ready)

        // Admit an overseas release where www.nytimes.com (NEWS) is excluded by GFWLIST-CN-EXCLUDE
        // while chatgpt.com (OPENAI -> AI) and github.com (GITHUB -> DEV) remain admitted.
        // Withdraw MEITUAN (empty group in new release) while retaining DOUBAN.
        let database = AccessGeoSiteTestVector.group("DEBIAN", rules: [AccessGeoSiteTestVector.rule(2, "debian.org")])
            + AccessGeoSiteTestVector.group("DOUBAN", rules: [AccessGeoSiteTestVector.rule(2, "douban.com")])
            + AccessGeoSiteTestVector.group("MEITUAN", rules: [])
            + AccessGeoSiteTestVector.group("GFWLIST-CN", rules: [
                AccessGeoSiteTestVector.rule(2, "chatgpt.com"),
                AccessGeoSiteTestVector.rule(2, "github.com"),
                AccessGeoSiteTestVector.rule(2, "nytimes.com"),
            ])
            + AccessGeoSiteTestVector.group("GFWLIST-CN-EXCLUDE", rules: [
                AccessGeoSiteTestVector.rule(3, "www.nytimes.com"),
            ])
            + AccessGeoSiteTestVector.group("OPENAI", rules: [AccessGeoSiteTestVector.rule(2, "chatgpt.com")])
            + AccessGeoSiteTestVector.group("GITHUB", rules: [AccessGeoSiteTestVector.rule(2, "github.com")])
            + AccessGeoSiteTestVector.group("NYTIMES", rules: [AccessGeoSiteTestVector.rule(2, "www.nytimes.com")])
        let release = try AccessGeoSiteTestVector.release(database, newer: true)
        let candidate = try AccessGeoSiteAdmission.admit(
            metadata: release.metadata,
            database: database,
            checksum: release.checksum,
            now: now,
            includeOverseas: true
        )

        let server = try LoopbackPortalServer()
        defer { server.stop() }
        server.rulesText = "+nytimes.com\n"

        let suite = "test.link.cache." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }

        let portalKeychain = AccessLinkPortalKeychain(service: "test.link.cache.portal." + UUID().uuidString)
        addTeardownBlock { try? portalKeychain.save(nil) }
        let portal = AccessLinkPortalSession(
            channel: .alpha,
            client: try AccessLinkPortalClient(
                origin: "http://127.0.0.1:\(server.port)",
                allowSimulatorLoopback: true
            ),
            keychain: portalKeychain,
            defaults: defaults
        )
        let resolver = AccessNetworkRegionResolver(
            lookup: { AccessNetworkRegionLookup.Detection(region: .mainland, countryCode: "CN") },
            monitorNetwork: false
        )
        let coordinator = AccessHostStoreCoordinator(
            channel: .alpha,
            accountWebsiteRoutes: true,
            locationPreferences: defaults,
            geoSiteCache: cache,
            networkRegion: resolver
        )
        coordinator.attachLinkPortalSession(portal)

        let browser = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), hostCoordinator: coordinator)
        defer { browser.closeWindow() }
        browser.setWindowForeground(true)
        coordinator.setGeoSiteForeground(window: browser.standardProfileID, eligible: true)
        let tab = try XCTUnwrap(browser.activeTab)
        coordinator.setWebsiteAccelerationMode(.smart, for: tab)

        try cache.requestOverseasPreview()
        let context = try XCTUnwrap(cache.updateContext())
        try await cache.apply(candidate, using: context)
        let approval = try await cache.overseasConfirmation(for: AccessOverseasSelection(enabled: true, mode: .all))
        try await cache.confirmOverseas(approval) { true }

        // Select manual Mainland China first, enable category mode with AI + NEWS + DOUBAN + MEITUAN.
        let editToMainland = try coordinator.beginRegionEdit(for: browser)
        try coordinator.commitRegionEdit(editToMainland, source: .manual, region: .mainland, for: browser)
        coordinator.setCommunityRuleScope(.categories, for: tab)
        for cat in AccessOverseasCategory.allCases {
            coordinator.setOverseasCategory(cat, enabled: cat == .ai || cat == .news, for: tab)
        }
        coordinator.setMainlandCategory(.douban, enabled: true, for: tab)
        coordinator.setMainlandCategory(.meituan, enabled: true, for: tab)

        let chatgptURL = try XCTUnwrap(URL(string: "https://chatgpt.com/"))
        let nytimesURL = try XCTUnwrap(URL(string: "https://www.nytimes.com/"))
        let doubanURL = try XCTUnwrap(URL(string: "https://www.douban.com/"))
        let meituanURL = try XCTUnwrap(URL(string: "https://www.meituan.com/"))

        // 1. Excluded host (www.nytimes.com in GFWLIST-CN-EXCLUDE) MUST stay original even when NEWS is selected,
        //    AND even if GCSA supplies a Layer 9 proxy rule (+nytimes.com) unless Layer 7 Custom rule overrides it.
        XCTAssertTrue(coordinator.requiresProxyPreparation(tab: tab, url: chatgptURL))
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: nytimesURL))
        let bind = try XCTUnwrap(portal.bindSession(accountID: "acct_alpha", sessionToken: "tok_alpha"))
        await bind.value
        XCTAssertEqual(portal.gcsaRules?.totalEntryCount, 1)
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: nytimesURL))
        XCTAssertTrue(
            coordinator.importCustomRules(
                text: "=www.nytimes.com\n",
                fileName: "override.txt",
                for: tab
            )
        )
        XCTAssertTrue(coordinator.requiresProxyPreparation(tab: tab, url: nytimesURL))
        coordinator.clearCustomRules(for: tab)
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: nytimesURL))

        // 2. Remote overseas pause disables overseas category routing immediately.
        let signingKey = Curve25519.Signing.PrivateKey()
        let pausePayload = try JSONSerialization.data(withJSONObject: [
            "schema": 1,
            "version": 1,
            "issuedAt": now.timeIntervalSince1970,
            "expiresAt": now.addingTimeInterval(3600).timeIntervalSince1970,
            "overseasPaused": true,
            "blockedTags": [],
        ])
        let pauseEnvelope = try JSONSerialization.data(withJSONObject: [
            "payload": pausePayload.base64EncodedString(),
            "signature": signingKey.signature(for: pausePayload).base64EncodedString(),
        ])
        try cache.acceptRemotePolicy(AccessGeoSiteRemotePolicy.verify(pauseEnvelope, key: signingKey.publicKey, now: now))
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: chatgptURL))

        // 3. Persisted manual region = .outsideMainland routes active Mainland DOUBAN group,
        //    while withdrawn MEITUAN group stays original (not projected from bundled catalogue).
        let editToOutside = try coordinator.beginRegionEdit(for: browser)
        try coordinator.commitRegionEdit(editToOutside, source: .manual, region: .outsideMainland, for: browser)
        XCTAssertTrue(coordinator.requiresProxyPreparation(tab: tab, url: doubanURL))
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: meituanURL))
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: chatgptURL))

        // 4. Saved mainlandEnabled == false in cache selection must prevent category mode from
        //    re-enabling Mainland categories, and an independent recovery route must survive holds.
        var disabledMainland = try XCTUnwrap(cache.selection)
        disabledMainland.mainlandEnabled = false
        try cache.setSelection(disabledMainland)
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: doubanURL))

        // Re-enable Mainland with unknown automatic region (hold -> .indeterminate) and verify
        // an independent recovery intent still allows main-frame navigation.
        var autoMainland = try XCTUnwrap(cache.selection)
        autoMainland.mainlandEnabled = true
        autoMainland.regionSource = .automatic
        try cache.setSelection(autoMainland)
        let recoveryHost = try AccessSiteHost("recovery.example.com")
        coordinator.setProxyEnabled(true, host: recoveryHost, scopeID: tab.browsingScopeID, isPrivate: false)
        XCTAssertTrue(coordinator.canSendMainFrame(tab: tab, url: try XCTUnwrap(URL(string: "https://recovery.example.com/"))))
    }

    func testLivePortalWireContractInteractiveCookieSignInSoftSubscriptionAndCsrfLogout() async throws {
        let server = try LiveProtocolPortalServer()
        defer { server.stop() }

        let client = try AccessLinkPortalClient(
            origin: "http://127.0.0.1:\(server.port)",
            allowSimulatorLoopback: true
        )
        let keychain = AccessLinkPortalKeychain(service: "test.live.portal." + UUID().uuidString)
        addTeardownBlock { try? keychain.save(nil) }

        let suite = "test.live.portal.defaults." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }

        let session = AccessLinkPortalSession(
            channel: .beta,
            client: client,
            keychain: keychain,
            defaults: defaults
        )

        let signedIn = await session.completeInteractiveSignIn(
            cookieName: "aegis_dev_user",
            cookieValue: "live_cookie_tok"
        )
        XCTAssertTrue(signedIn)
        XCTAssertTrue(session.isSignedIn)
        // Subscription returned 500, yet node catalog succeeded and permits routing per Section 5.1.
        XCTAssertNil(session.subscriptionSummary)
        XCTAssertTrue(session.permitsManagedConnection)
        XCTAssertEqual(try session.selectActiveNodeParametersForDemand().address, "198.51.100.31")
        XCTAssertEqual(session.gcsaRules?.totalEntryCount, 1)
        XCTAssertTrue(server.sawProxyAccountHeader)
        XCTAssertFalse(server.sawBearerOnLiveCookie)

        await session.signOut(remoteLogout: true)
        XCTAssertEqual(session.state, .signedOut)
        XCTAssertTrue(server.verifiedCsrfLogout)
    }
}

private final class LiveProtocolPortalServer: @unchecked Sendable {
    private let lock = NSLock()
    private let listener: NWListener
    private let queue = DispatchQueue(label: "test.aegis.ios.live-portal-wire")
    private(set) var port: UInt16 = 0
    private(set) var sawProxyAccountHeader = false
    private(set) var sawBearerOnLiveCookie = false
    private(set) var verifiedCsrfLogout = false

    private static let rulesBody = "+live-portal-rule.example.com\n"
    private static let rulesVersion: String = {
        let digest = SHA256.hash(data: Data(rulesBody.utf8)).map { String(format: "%02x", $0) }.joined()
        return "v1-\(digest)"
    }()

    init() throws {
        let params = NWParameters.tcp
        params.requiredLocalEndpoint = .hostPort(host: "127.0.0.1", port: .any)
        let listener = try NWListener(using: params)
        self.listener = listener
        let ready = DispatchSemaphore(value: 0)
        listener.stateUpdateHandler = { state in
            if case .ready = state { ready.signal() }
        }
        listener.newConnectionHandler = { [weak self] conn in
            self?.handle(conn)
        }
        listener.start(queue: queue)
        guard ready.wait(timeout: .now() + 5) == .success, let bound = listener.port?.rawValue, bound != 0 else {
            throw NSError(domain: "LiveProtocolPortalServer", code: 1)
        }
        self.port = bound
    }

    func stop() {
        listener.cancel()
    }

    private func handle(_ conn: NWConnection) {
        conn.start(queue: queue)
        receiveHTTPRequest(on: conn, buffer: Data())
    }

    private func receiveHTTPRequest(on conn: NWConnection, buffer: Data) {
        conn.receive(minimumIncompleteLength: 1, maximumLength: 16_384) { [weak self] data, _, isComplete, _ in
            guard let self else {
                conn.cancel()
                return
            }
            var accumulated = buffer
            if let data {
                accumulated.append(data)
            }
            let separator = Data("\r\n\r\n".utf8)
            if let range = accumulated.range(of: separator) {
                let headerData = accumulated[..<range.lowerBound]
                let bodyData = accumulated[range.upperBound...]
                let headerString = String(data: headerData, encoding: .utf8) ?? ""
                let headerLines = headerString.components(separatedBy: "\r\n")
                let reqLine = (headerLines.first ?? "").split(separator: " ")
                let method = reqLine.count > 0 ? String(reqLine[0]) : "GET"
                let path = reqLine.count > 1 ? String(reqLine[1]) : "/"
                var headers: [String: String] = [:]
                for line in headerLines.dropFirst() {
                    if let colon = line.firstIndex(of: ":") {
                        let k = line[..<colon].trimmingCharacters(in: .whitespaces).lowercased()
                        let v = line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces)
                        headers[k] = v
                    }
                }
                let expectedLength = headers["content-length"].flatMap(Int.init) ?? 0
                if bodyData.count >= expectedLength || isComplete {
                    let bodySlice = bodyData.prefix(expectedLength)
                    let body = String(data: Data(bodySlice), encoding: .utf8) ?? ""
                    let resp = self.respond(method: method, path: path, headers: headers, body: body)
                    conn.send(content: resp, completion: .contentProcessed { _ in conn.cancel() })
                    return
                }
            }
            if isComplete {
                conn.cancel()
                return
            }
            self.receiveHTTPRequest(on: conn, buffer: accumulated)
        }
    }

    private func respond(method: String, path: String, headers: [String: String], body: String) -> Data {
        lock.lock()
        defer { lock.unlock() }
        if headers["authorization"] != nil {
            sawBearerOnLiveCookie = true
        }
        guard headers["cookie"] == "aegis_dev_user=live_cookie_tok" else {
            return makeHTTP(status: 401, contentType: "application/json", extraHeaders: [], body: #"{"error":"unauthorized"}"#)
        }
        if method == "GET" && path == "/api/v1/auth/session" {
            return makeHTTP(
                status: 200,
                contentType: "application/json",
                extraHeaders: [],
                body: #"{"data":{"principal":{"kind":"user","id":"acct_live","email":"live@gcsa.test","display_name":"Live User"},"csrf_token":"csrf_live_999"}}"#
            )
        }
        if method == "GET" && path == "/api/v1/me/browser-proxies" {
            if headers["x-aegis-browser-account"] == "acct_live" {
                sawProxyAccountHeader = true
            }
            let bodyJSON = """
            {"data":[{"id":"live1","name":"US01 · VLESS + REALITY + Vision","host":"198.51.100.31","port":443,"server_name":"reality.example.com","public_key":"\(LoopbackPortalServer.pubKey1)","short_id":"","uuid":"\(LoopbackPortalServer.uuid1)"}]}
            """
            return makeHTTP(
                status: 200,
                contentType: "application/json",
                extraHeaders: ["X-Aegis-Rules-Version: \(Self.rulesVersion)"],
                body: bodyJSON
            )
        }
        if method == "GET" && path == "/api/v1/me/subscription" {
            return makeHTTP(status: 500, contentType: "application/json", extraHeaders: [], body: #"{"error":"unavailable"}"#)
        }
        if method == "GET" && path == "/api/v1/me/browser-rules" {
            return makeHTTP(
                status: 200,
                contentType: "text/plain; charset=utf-8",
                extraHeaders: ["X-Aegis-Rules-Version: \(Self.rulesVersion)"],
                body: Self.rulesBody
            )
        }
        if method == "POST" && path == "/api/v1/auth/logout" {
            if headers["x-csrf-token"] == "csrf_live_999",
               headers["x-aegis-browser-account"] == "acct_live",
               headers["origin"] == "http://127.0.0.1:\(port)",
               body == "{}" {
                verifiedCsrfLogout = true
            }
            return makeHTTP(status: 200, contentType: "application/json", extraHeaders: [], body: #"{"data":{"logged_out":true}}"#)
        }
        return makeHTTP(status: 404, contentType: "application/json", extraHeaders: [], body: #"{"error":"not_found"}"#)
    }

    private func makeHTTP(status: Int, contentType: String, extraHeaders: [String], body: String) -> Data {
        let payload = Data(body.utf8)
        let headerBlock = ([
            "HTTP/1.1 \(status) OK",
            "Content-Type: \(contentType)",
            "Content-Length: \(payload.count)",
            "Connection: close",
        ] + extraHeaders).joined(separator: "\r\n") + "\r\n\r\n"
        return Data(headerBlock.utf8) + payload
    }
}
