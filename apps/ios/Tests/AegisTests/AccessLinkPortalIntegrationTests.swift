import AccessKit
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
    var logoutCount = 0

    static let pubKey1 = "tZiRpLg1fhJRvGi18Y1XUKfF2SV3nxEDIEtGWRLb4FQ"
    static let uuid1 = "550e8400-e29b-41d4-a716-446655440001"
    static let uuid2 = "550e8400-e29b-41d4-a716-446655440002"
    static let rulesText = "+gcsa-accel.example.com\n-google.com\n"
    static let rulesVersion: String = {
        let digest = SHA256.hash(data: Data(rulesText.utf8)).map { String(format: "%02x", $0) }.joined()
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
            let body = Data(Self.rulesText.utf8)
            let head = [
                "HTTP/1.1 200 OK",
                "Content-Type: text/plain; charset=utf-8",
                "X-Aegis-Rules-Version: \(Self.rulesVersion)",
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
            channel: .beta,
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
            channel: .beta,
            accountWebsiteRoutes: true,
            locationPreferences: defaults,
            websiteRoutePolicy: AccessWebsiteRoutePolicy()
        )
        coordinator.attachLinkPortalSession(portal)

        let browser = BrowserSession(dataStore: BrowserDataStore(persistenceURL: nil), hostCoordinator: coordinator)
        defer { browser.closeWindow() }
        let tab = try XCTUnwrap(browser.activeTab)

        // 1. Fresh install defaults to Manual mode.
        XCTAssertFalse(coordinator.automaticSelected)
        XCTAssertFalse(coordinator.globalSelected)
        let ordinaryURL = try XCTUnwrap(URL(string: "https://ordinary.example.com/"))
        XCTAssertFalse(coordinator.requiresProxyPreparation(tab: tab, url: ordinaryURL))

        // 2. Global mode while signed out is fail-closed (canSendMainFrame == false),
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
}
