import AccessKit
import Combine
import Foundation
import Network
import Security

struct AccessLinkPortalCredential: Codable, Equatable, Sendable {
    let accountID: String
    let sessionToken: String
    let portalOrigin: String
    let cookieName: String

    init(
        accountID: String,
        sessionToken: String,
        portalOrigin: String,
        cookieName: String = "aegis_session"
    ) {
        self.accountID = accountID
        self.sessionToken = sessionToken
        self.portalOrigin = portalOrigin
        self.cookieName = cookieName
    }

    private enum CodingKeys: String, CodingKey {
        case accountID
        case sessionToken
        case portalOrigin
        case cookieName
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        accountID = try container.decode(String.self, forKey: .accountID)
        sessionToken = try container.decode(String.self, forKey: .sessionToken)
        portalOrigin = try container.decode(String.self, forKey: .portalOrigin)
        cookieName = try container.decodeIfPresent(String.self, forKey: .cookieName) ?? "aegis_session"
    }

    var isValid: Bool {
        let trimmedAccount = accountID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedAccount.isEmpty, trimmedAccount == accountID, accountID.utf8.count <= 256 else {
            return false
        }
        guard (1...4096).contains(sessionToken.utf8.count),
              sessionToken.utf8.allSatisfy({ (33...126).contains($0) && $0 != 59 }) else {
            return false
        }
        guard (1...128).contains(cookieName.utf8.count),
              cookieName.utf8.allSatisfy({ (33...126).contains($0) && $0 != 59 && $0 != 61 }) else {
            return false
        }
        return !portalOrigin.isEmpty
    }
}

struct AccessLinkPortalKeychain: Sendable {
    let service: String

    init(service: String = "com.gcsa.aegis.ios.link-portal-session.v1") {
        self.service = service
    }

    private var baseQuery: [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: "portal-session",
            kSecAttrSynchronizable as String: false,
        ]
    }

    func read() throws -> AccessLinkPortalCredential? {
        var query = baseQuery
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound {
            return nil
        }
        guard status == errSecSuccess, let data = result as? Data else {
            throw AccessLinkContractError.unauthorized
        }
        let decoded = try JSONDecoder().decode(AccessLinkPortalCredential.self, from: data)
        guard decoded.isValid else {
            throw AccessLinkContractError.unauthorized
        }
        return decoded
    }

    func save(_ credential: AccessLinkPortalCredential?) throws {
        guard let credential else {
            let status = SecItemDelete(baseQuery as CFDictionary)
            guard status == errSecSuccess || status == errSecItemNotFound else {
                throw AccessLinkContractError.unauthorized
            }
            return
        }
        guard credential.isValid else {
            throw AccessLinkContractError.unauthorized
        }
        let encoded = try JSONEncoder().encode(credential)
        let attributes: [String: Any] = [
            kSecValueData as String: encoded,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
        ]
        var status = SecItemUpdate(baseQuery as CFDictionary, attributes as CFDictionary)
        if status == errSecItemNotFound {
            status = SecItemAdd(baseQuery.merging(attributes) { _, new in new } as CFDictionary, nil)
        }
        guard status == errSecSuccess else {
            throw AccessLinkContractError.unauthorized
        }
    }
}

private final class PortalNoRedirectDelegate: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping @Sendable (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

struct AccessLinkPortalClient: Sendable {
    let baseURL: URL
    let portalHost: String

    init(origin: String, allowSimulatorLoopback: Bool = false) throws {
        guard let components = URLComponents(string: origin),
              let host = components.host?.lowercased(),
              !host.isEmpty,
              components.scheme == "https" || (allowSimulatorLoopback && components.scheme == "http" && host == "127.0.0.1"),
              components.user == nil,
              components.password == nil,
              components.query == nil,
              components.fragment == nil,
              components.percentEncodedPath.isEmpty || components.percentEncodedPath == "/",
              let url = components.url else {
            throw AccessLinkContractError.invalidOrigin
        }
        var root = components
        root.percentEncodedPath = ""
        guard let canonicalBase = root.url else {
            throw AccessLinkContractError.invalidOrigin
        }
        self.baseURL = canonicalBase
        self.portalHost = host
    }

    var canonicalOrigin: String { baseURL.absoluteString }

    var defaultCookieName: String {
        baseURL.scheme?.lowercased() == "https" ? "__Host-aegis_user" : "aegis_dev_user"
    }

    var loginEntryURL: URL {
        URL(string: "/login/browser#aegis-native", relativeTo: baseURL)!.absoluteURL
    }

    func fetchSession(cookieName: String, cookieValue: String) async throws -> AccessLinkPortalSessionSnapshot {
        let (data, _) = try await performRaw(
            cookieName: cookieName,
            cookieValue: cookieValue,
            accountID: nil,
            path: "/api/v1/auth/session",
            method: "GET",
            accept: "application/json",
            csrfToken: nil
        )
        return try AccessLinkPortalSessionSnapshot.parse(data: data)
    }

    func fetchSession(_ credential: AccessLinkPortalCredential) async throws -> AccessLinkPortalSessionSnapshot {
        let (data, _) = try await perform(credential, path: "/api/v1/auth/session", method: "GET", accept: "application/json")
        return try AccessLinkPortalSessionSnapshot.parse(data: data)
    }

    func logout(_ credential: AccessLinkPortalCredential, csrfToken: String? = nil) async throws {
        _ = try await perform(
            credential,
            path: "/api/v1/auth/logout",
            method: "POST",
            accept: "application/json",
            csrfToken: csrfToken,
            body: Data("{}".utf8)
        )
    }

    func fetchSubscription(_ credential: AccessLinkPortalCredential) async throws -> AccessLinkSubscriptionSummary {
        let (data, _) = try await perform(credential, path: "/api/v1/me/subscription", method: "GET", accept: "application/json")
        return try AccessLinkSubscriptionSummary.parse(data: data)
    }

    func fetchBrowserProxiesWithHeaders(
        _ credential: AccessLinkPortalCredential
    ) async throws -> (nodes: [AccessLinkManagedProxyNode], rulesVersionHeader: String?) {
        let (data, response) = try await perform(
            credential,
            path: "/api/v1/me/browser-proxies",
            method: "GET",
            accept: "application/json",
            maximumBytes: 512 * 1024
        )
        let nodes = try AccessLinkProxyCatalogParser.parse(data: data)
        let versionHeader = response.value(forHTTPHeaderField: "X-Aegis-Rules-Version")
        return (nodes, versionHeader)
    }

    func fetchBrowserProxies(_ credential: AccessLinkPortalCredential) async throws -> [AccessLinkManagedProxyNode] {
        let (nodes, _) = try await fetchBrowserProxiesWithHeaders(credential)
        return nodes
    }

    func fetchBrowserRules(_ credential: AccessLinkPortalCredential) async throws -> AccessGcsaPortalRuleSet {
        let (data, response) = try await perform(
            credential,
            path: "/api/v1/me/browser-rules",
            method: "GET",
            accept: "text/plain",
            maximumBytes: AccessGcsaPortalRuleSet.maximumBytes
        )
        let versionHeader = response.value(forHTTPHeaderField: "X-Aegis-Rules-Version")
        return try AccessGcsaPortalRuleSet.parse(data: data, versionHeader: versionHeader)
    }

    private func perform(
        _ credential: AccessLinkPortalCredential,
        path: String,
        method: String,
        accept: String,
        maximumBytes: Int = 65_536,
        csrfToken: String? = nil,
        body: Data? = nil
    ) async throws -> (Data, HTTPURLResponse) {
        guard credential.isValid, credential.portalOrigin == canonicalOrigin else {
            throw AccessLinkContractError.unauthorized
        }
        return try await performRaw(
            cookieName: credential.cookieName,
            cookieValue: credential.sessionToken,
            accountID: credential.accountID,
            path: path,
            method: method,
            accept: accept,
            maximumBytes: maximumBytes,
            csrfToken: csrfToken,
            body: body
        )
    }

    private func performRaw(
        cookieName: String,
        cookieValue: String,
        accountID: String?,
        path: String,
        method: String,
        accept: String,
        maximumBytes: Int = 65_536,
        csrfToken: String?,
        body: Data? = nil
    ) async throws -> (Data, HTTPURLResponse) {
        guard (1...128).contains(cookieName.utf8.count),
              cookieName.utf8.allSatisfy({ (33...126).contains($0) && $0 != 59 && $0 != 61 }),
              (1...4096).contains(cookieValue.utf8.count),
              cookieValue.utf8.allSatisfy({ (33...126).contains($0) && $0 != 59 }) else {
            throw AccessLinkContractError.unauthorized
        }
        guard let url = URL(string: path, relativeTo: baseURL)?.absoluteURL else {
            throw AccessLinkContractError.invalidOrigin
        }
        let configuration = URLSessionConfiguration.ephemeral
        configuration.urlCache = nil
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.urlCredentialStorage = nil
        configuration.timeoutIntervalForRequest = 10
        configuration.timeoutIntervalForResource = 15
        let delegate = PortalNoRedirectDelegate()
        let session = URLSession(configuration: configuration, delegate: delegate, delegateQueue: nil)
        defer { session.invalidateAndCancel() }

        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalAndRemoteCacheData)
        request.httpMethod = method
        request.setValue(accept, forHTTPHeaderField: "Accept")
        request.setValue("\(cookieName)=\(cookieValue)", forHTTPHeaderField: "Cookie")
        if cookieName == "aegis_session" {
            request.setValue("Bearer \(cookieValue)", forHTTPHeaderField: "Authorization")
        }
        if let accountID, !accountID.isEmpty, path != "/api/v1/auth/session" {
            request.setValue(accountID, forHTTPHeaderField: "X-Aegis-Browser-Account")
        }
        if method != "GET" {
            request.setValue(canonicalOrigin, forHTTPHeaderField: "Origin")
            if let csrf = csrfToken?.trimmingCharacters(in: .whitespacesAndNewlines), !csrf.isEmpty {
                request.setValue(csrf, forHTTPHeaderField: "X-CSRF-Token")
            }
            if let body {
                request.setValue("application/json", forHTTPHeaderField: "Content-Type")
                request.httpBody = body
            }
        }

        let (bytes, rawResponse) = try await session.bytes(for: request)
        guard let response = rawResponse as? HTTPURLResponse, response.url == url else {
            throw AccessLinkContractError.invalidJSON
        }
        if response.statusCode == 401 || response.statusCode == 403 {
            throw AccessLinkContractError.unauthorized
        }
        guard (200...299).contains(response.statusCode) else {
            throw AccessLinkContractError.invalidJSON
        }
        var data = Data()
        for try await byte in bytes {
            guard data.count < maximumBytes else {
                throw AccessLinkContractError.invalidJSON
            }
            data.append(byte)
        }
        return (data, response)
    }
}

/// Manages Aegis Link portal session, permanent quota summary, GCSA portal rules,
/// hidden server-ordered node failover scheduler, and `#514` DataStore eviction on iOS.
@MainActor
final class AccessLinkPortalSession: ObservableObject {
    enum State: Equatable {
        case disabledByChannel
        case signedOut
        case loading
        case unavailable
        case ready(accountID: String, displayName: String?)
    }

    private static let gcsaCachePrefix = "com.gcsa.aegis.ios.link-gcsa-rules.v1."

    let channel: AccessReleaseChannel
    let client: AccessLinkPortalClient?
    private let keychain: AccessLinkPortalKeychain
    private let defaults: UserDefaults?
    private let persistentDomainStores: AccessPersistentDomainStoreRegistry?
    var onPurgeAccountSiteState: ((String) -> Void)?

    @Published private(set) var state: State
    @Published private(set) var subscriptionSummary: AccessLinkSubscriptionSummary?
    @Published private(set) var gcsaRules: AccessGcsaPortalRuleSet?
    @Published private(set) var isRefreshing = false
    @Published private(set) var scheduler = AccessAccountNodeScheduler()

    private var requestEpoch = UUID()
    private var catalogGeneration: UInt64 = 0
    private var inFlightTask: Task<Void, Never>?
    private var activeCredential: AccessLinkPortalCredential?
    private var cachedCsrfToken: String?
    private var cookieCancellable: AnyCancellable?
    private let networkMonitor: NWPathMonitor?
    private var lastNetworkPath: NWPath?
    private var onRouteInvalidated: (() -> Void)?

    var isChannelAdmitted: Bool {
        AccessLinkChannelAdmission.canUseAccountAcceleration(in: channel)
    }

    var isPortalConfigured: Bool {
        client != nil
    }

    var isAdmitted: Bool {
        isChannelAdmitted && isPortalConfigured
    }

    var loginEntryURL: URL? {
        client?.loginEntryURL
    }

    var portalCookieNames: [String] {
        var names = ["__Host-aegis_user", "aegis_dev_user"]
        if let preferred = client?.defaultCookieName, !names.contains(preferred) {
            names.insert(preferred, at: 0)
        }
        return names
    }

    var supportsCategoriesAndCustomRuleImport: Bool {
        isAdmitted && AccessLinkChannelAdmission.canUseCategoriesAndCustomRuleImport(in: channel)
    }

    var isSignedIn: Bool {
        if case .ready = state { return true }
        return false
    }

    var currentAccountID: String? {
        if case .ready(let accountID, _) = state { return accountID }
        return activeCredential?.accountID
    }

    var portalHost: String? {
        client?.portalHost
    }

    var permitsManagedConnection: Bool {
        isAdmitted && isSignedIn && scheduler.state == .ready && scheduler.activeNode != nil
    }

    init(
        channel: AccessReleaseChannel,
        client: AccessLinkPortalClient?,
        keychain: AccessLinkPortalKeychain = .init(),
        defaults: UserDefaults? = nil,
        persistentDomainStores: AccessPersistentDomainStoreRegistry? = nil,
        cookieStorage: HTTPCookieStorage? = nil,
        sessionCookieName: String = "aegis_session",
        monitorNetwork: Bool = false
    ) {
        self.channel = channel
        let admitted = AccessLinkChannelAdmission.canUseAccountAcceleration(in: channel)
        self.client = admitted ? client : nil
        self.keychain = keychain
        self.defaults = defaults
        self.persistentDomainStores = persistentDomainStores
        self.state = (admitted && client != nil) ? .signedOut : .disabledByChannel
        self.networkMonitor = (admitted && monitorNetwork) ? NWPathMonitor() : nil

        if let networkMonitor = self.networkMonitor {
            networkMonitor.pathUpdateHandler = { [weak self] path in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    if let previous = self.lastNetworkPath, previous != path {
                        self.lastNetworkPath = path
                        self.handleNetworkChanged()
                    } else if self.lastNetworkPath == nil {
                        self.lastNetworkPath = path
                    }
                }
            }
            networkMonitor.start(queue: DispatchQueue(label: "aegis.link-portal.network-path"))
        }

        if let cookieStorage, let host = self.client?.portalHost {
            let watchedNames = Set(["__Host-aegis_user", "aegis_dev_user", sessionCookieName])
            cookieCancellable = NotificationCenter.default
                .publisher(for: .NSHTTPCookieManagerCookiesChanged, object: cookieStorage)
                .receive(on: RunLoop.main)
                .sink { [weak self, weak cookieStorage] _ in
                    guard let self, let cookieStorage, let active = self.activeCredential else { return }
                    let expectedNames = watchedNames.union([active.cookieName])
                    let hasPortalCookie = (cookieStorage.cookies ?? []).contains { cookie in
                        let domain = cookie.domain.trimmingCharacters(in: CharacterSet(charactersIn: ".")).lowercased()
                        return expectedNames.contains(cookie.name) && (host == domain || host.hasSuffix(".\(domain)"))
                    }
                    if !hasPortalCookie {
                        Task { @MainActor in
                            await self.signOut(remoteLogout: false)
                        }
                    }
                }
        }
    }

    deinit {
        networkMonitor?.cancel()
    }

    static func product(
        channel: AccessReleaseChannel = AccessProductChannel.resolve(),
        bundle: Bundle = .main,
        environment: [String: String] = ProcessInfo.processInfo.environment,
        keychain: AccessLinkPortalKeychain = .init(),
        defaults: UserDefaults = .standard,
        persistentDomainStores: AccessPersistentDomainStoreRegistry? = nil
    ) -> AccessLinkPortalSession {
        guard AccessLinkChannelAdmission.canUseAccountAcceleration(in: channel) else {
            return AccessLinkPortalSession(channel: channel, client: nil, keychain: keychain, defaults: defaults)
        }
        #if DEBUG && targetEnvironment(simulator)
        if let simOrigin = environment["AEGIS_LINK_PORTAL_SIM_ORIGIN"],
           let simClient = try? AccessLinkPortalClient(origin: simOrigin, allowSimulatorLoopback: true),
           simClient.portalHost == "127.0.0.1" {
            let session = AccessLinkPortalSession(
                channel: channel,
                client: simClient,
                keychain: keychain,
                defaults: defaults,
                persistentDomainStores: persistentDomainStores
            )
            if environment["AEGIS_LINK_PORTAL_SIM_ACTION"] == "clear" {
                Task { await session.signOut(remoteLogout: false) }
            } else if environment["AEGIS_LINK_PORTAL_SIM_ACTION"] == "bind",
                      let id = environment["AEGIS_LINK_PORTAL_SIM_ID"],
                      let token = environment["AEGIS_LINK_PORTAL_SIM_TOKEN"] {
                _ = session.bindSession(accountID: id, sessionToken: token)
            }
            return session
        }
        #endif
        let infoOrigin = (bundle.object(forInfoDictionaryKey: "AegisLinkPortalOrigin") as? String) ?? ""
        #if DEBUG
        let rawOrigin = (environment["AEGIS_LINK_PORTAL_ORIGIN"]?.isEmpty == false)
            ? environment["AEGIS_LINK_PORTAL_ORIGIN"]!
            : infoOrigin
        let portalClient = try? AccessLinkPortalClient(origin: rawOrigin, allowSimulatorLoopback: true)
        #else
        let rawOrigin = infoOrigin
        let portalClient = try? AccessLinkPortalClient(origin: rawOrigin)
        #endif
        let session = AccessLinkPortalSession(
            channel: channel,
            client: portalClient,
            keychain: keychain,
            defaults: defaults,
            persistentDomainStores: persistentDomainStores,
            monitorNetwork: true
        )
        session.restoreStoredSessionIfPresent()
        return session
    }

    func restoreStoredSessionIfPresent() {
        guard isAdmitted, activeCredential == nil, (try? keychain.read()) != nil else { return }
        _ = refresh()
    }

    func completeInteractiveSignIn(cookieName: String, cookieValue: String) async -> Bool {
        guard isAdmitted, let client else {
            state = .disabledByChannel
            return false
        }
        let trimmedName = cookieName.trimmingCharacters(in: .whitespacesAndNewlines)
        let trimmedValue = cookieValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedName.isEmpty, !trimmedValue.isEmpty else {
            return false
        }
        do {
            let sessionSnap = try await client.fetchSession(cookieName: trimmedName, cookieValue: trimmedValue)
            guard sessionSnap.authenticated, let accountID = sessionSnap.accountID else {
                return false
            }
            cachedCsrfToken = sessionSnap.csrfToken
            if let task = bindSession(accountID: accountID, sessionToken: trimmedValue, cookieName: trimmedName) {
                await task.value
            }
            return isSignedIn
        } catch {
            return false
        }
    }

    @discardableResult
    func bindSession(
        accountID: String,
        sessionToken: String,
        cookieName: String? = nil
    ) -> Task<Void, Never>? {
        guard isAdmitted, let client else {
            state = .disabledByChannel
            return nil
        }
        let next = AccessLinkPortalCredential(
            accountID: accountID,
            sessionToken: sessionToken,
            portalOrigin: client.canonicalOrigin,
            cookieName: cookieName ?? "aegis_session"
        )
        guard next.isValid else {
            Task { await signOut(remoteLogout: false) }
            return nil
        }
        if let previous = activeCredential, previous.accountID != next.accountID {
            purgeAndRetire(previousAccountID: previous.accountID)
        }
        do {
            try keychain.save(next)
            return refresh()
        } catch {
            Task { await signOut(remoteLogout: false) }
            state = .unavailable
            return nil
        }
    }

    func signOut(remoteLogout: Bool = true) async {
        let previousCredential = activeCredential ?? (try? keychain.read())
        let previousCsrf = cachedCsrfToken
        requestEpoch = UUID()
        inFlightTask?.cancel()
        inFlightTask = nil
        isRefreshing = false
        activeCredential = nil
        cachedCsrfToken = nil
        subscriptionSummary = nil
        gcsaRules = nil
        try? keychain.save(nil)

        catalogGeneration &+= 1
        let transition = scheduler.applyCatalog(
            accountID: "",
            generation: catalogGeneration,
            loading: false,
            failed: false,
            nodes: []
        )
        if transition.fenceBeforeStop || transition.retireActiveCore {
            onRouteInvalidated?()
        }
        if let oldAccount = transition.previousAccountID ?? previousCredential?.accountID {
            onPurgeAccountSiteState?(oldAccount)
            if let persistentDomainStores {
                _ = await persistentDomainStores.clearAllDataForAccount(accountScopeID: oldAccount)
            }
        }
        if isAdmitted {
            state = .signedOut
        } else {
            state = .disabledByChannel
        }

        if remoteLogout, let client, let previousCredential {
            var csrf = previousCsrf
            if csrf == nil {
                csrf = (try? await client.fetchSession(previousCredential))?.csrfToken
            }
            try? await client.logout(previousCredential, csrfToken: csrf)
        }
    }

    @discardableResult
    func refresh() -> Task<Void, Never>? {
        guard isAdmitted, let client else {
            state = .disabledByChannel
            return nil
        }
        let stored: AccessLinkPortalCredential?
        do {
            stored = try keychain.read()
        } catch {
            Task { await signOut(remoteLogout: false) }
            state = .unavailable
            return nil
        }
        guard let credential = stored else {
            if activeCredential != nil {
                Task { await signOut(remoteLogout: false) }
            } else {
                state = .signedOut
            }
            return nil
        }
        guard credential.isValid, credential.portalOrigin == client.canonicalOrigin else {
            Task { await signOut(remoteLogout: false) }
            return nil
        }

        if let previous = activeCredential, previous != credential {
            requestEpoch = UUID()
            inFlightTask?.cancel()
            inFlightTask = nil
            if previous.accountID != credential.accountID {
                purgeAndRetire(previousAccountID: previous.accountID)
            }
        }
        activeCredential = credential
        if gcsaRules == nil {
            gcsaRules = loadCachedGcsaRules(for: credential)
        }
        if let inFlightTask {
            return inFlightTask
        }

        let epoch = UUID()
        requestEpoch = epoch
        isRefreshing = true
        if subscriptionSummary == nil {
            state = .loading
        }

        let task = Task { @MainActor in
            defer {
                if self.requestEpoch == epoch {
                    self.inFlightTask = nil
                    self.isRefreshing = false
                }
            }
            do {
                let sessionSnap = try await client.fetchSession(credential)
                guard self.requestEpoch == epoch, self.matchesStoredCredential(credential) else { return }
                guard sessionSnap.authenticated, sessionSnap.accountID == credential.accountID else {
                    await self.signOut(remoteLogout: false)
                    return
                }
                self.cachedCsrfToken = sessionSnap.csrfToken

                var fetchedNodes: [AccessLinkManagedProxyNode] = []
                var advertisedRulesVersion: String?
                var catalogFailed = false
                do {
                    let catalogResult = try await client.fetchBrowserProxiesWithHeaders(credential)
                    fetchedNodes = catalogResult.nodes
                    advertisedRulesVersion = catalogResult.rulesVersionHeader
                } catch AccessLinkContractError.unauthorized {
                    throw AccessLinkContractError.unauthorized
                } catch {
                    catalogFailed = true
                }
                guard self.requestEpoch == epoch, self.matchesStoredCredential(credential) else { return }

                // Subscription quota summary is informational ("—" fallback on missing or non-auth errors)
                // and must not block managed catalog authorization.
                var subSnap: AccessLinkSubscriptionSummary? = nil
                do {
                    subSnap = try await client.fetchSubscription(credential)
                } catch AccessLinkContractError.unauthorized {
                    throw AccessLinkContractError.unauthorized
                } catch {
                    subSnap = nil
                }
                guard self.requestEpoch == epoch, self.matchesStoredCredential(credential) else { return }

                let shouldFetchRules: Bool = {
                    if let version = advertisedRulesVersion?.trimmingCharacters(in: .whitespacesAndNewlines),
                       !version.isEmpty {
                        return self.gcsaRules?.version != version
                    }
                    return self.gcsaRules == nil
                }()
                if shouldFetchRules {
                    do {
                        let fetchedRules = try await client.fetchBrowserRules(credential)
                        if self.requestEpoch == epoch, self.matchesStoredCredential(credential) {
                            self.gcsaRules = fetchedRules
                            self.saveCachedGcsaRules(fetchedRules, for: credential)
                        }
                    } catch AccessLinkContractError.unauthorized {
                        throw AccessLinkContractError.unauthorized
                    } catch {
                        // Non-auth rule fetch error preserves cached/existing rules.
                    }
                }
                guard self.requestEpoch == epoch, self.matchesStoredCredential(credential) else { return }

                self.subscriptionSummary = subSnap
                self.state = .ready(accountID: credential.accountID, displayName: sessionSnap.displayName)
                self.catalogGeneration &+= 1
                let transition = self.scheduler.applyCatalog(
                    accountID: credential.accountID,
                    generation: self.catalogGeneration,
                    loading: false,
                    failed: catalogFailed,
                    nodes: fetchedNodes
                )
                await self.applySchedulerTransition(transition)
            } catch AccessLinkContractError.unauthorized {
                guard self.requestEpoch == epoch else { return }
                await self.signOut(remoteLogout: false)
            } catch {
                guard self.requestEpoch == epoch, self.matchesStoredCredential(credential) else { return }
                self.catalogGeneration &+= 1
                let transition = self.scheduler.applyCatalog(
                    accountID: credential.accountID,
                    generation: self.catalogGeneration,
                    loading: false,
                    failed: true,
                    nodes: []
                )
                await self.applySchedulerTransition(transition)
                self.state = .unavailable
            }
        }
        inFlightTask = task
        return task
    }

    @discardableResult
    func refreshGcsaRules() async -> Bool {
        guard isAdmitted, isSignedIn, let client, let credential = activeCredential else {
            return false
        }
        do {
            let rules = try await client.fetchBrowserRules(credential)
            guard matchesStoredCredential(credential) else { return false }
            gcsaRules = rules
            saveCachedGcsaRules(rules, for: credential)
            return true
        } catch AccessLinkContractError.unauthorized {
            await signOut(remoteLogout: false)
            return false
        } catch {
            return false
        }
    }

    /// Records the outcome of a background HTTPS `204` health probe (with optional RTT ms).
    /// Supports congestion-triggered Hysteria2 trial, local UDP throttling fallback,
    /// two-failure direct failover, and Tier 3 CDN fallback/recovery.
    func recordHealthProbeResult(statusCode: Int?, latencyMs: UInt32? = nil) {
        if statusCode == 204 {
            let transition = scheduler.recordProbeSuccess(latencyMs: latencyMs)
            if transition.fenceBeforeStop || transition.retireActiveCore {
                onRouteInvalidated?()
            }
            return
        }
        let transition = scheduler.recordProbeFailure()
        if transition.fenceBeforeStop || transition.retireActiveCore {
            onRouteInvalidated?()
        }
    }

    /// Signals that an accelerated navigation matched high-bandwidth video traffic,
    /// lowering the Tier 1 -> Tier 2 Hysteria2 congestion threshold when UDP is unthrottled.
    func recordHighBandwidthVideoDemand() {
        scheduler.recordHighBandwidthVideoDemand()
    }

    /// Resets per-network UDP throttling cooldown on OS network changes and triggers
    /// fenced Tier 1 recovery when currently running on Tier 3 CDN fallback.
    func handleNetworkChanged() {
        let transition = scheduler.handleNetworkChanged()
        if transition.fenceBeforeStop || transition.retireActiveCore {
            onRouteInvalidated?()
        }
    }

    /// Records an unexpected embedded core exit/fault and immediately advances in tier order.
    func recordCoreRuntimeFault() {
        let transition = scheduler.recordCoreUnexpectedExit()
        if transition.fenceBeforeStop || transition.retireActiveCore {
            onRouteInvalidated?()
        }
    }

    func selectActiveOutboundNodeForDemand() throws -> AccessOutboundNode {
        guard isAdmitted, isSignedIn else {
            throw AccessSiteSessionError.nodeUnavailable
        }
        if scheduler.state == .allNodesUnavailable {
            _ = scheduler.beginDemandCycle()
        }
        guard scheduler.state == .ready, let selected = scheduler.activeNode else {
            throw AccessSiteSessionError.nodeUnavailable
        }
        return selected.outboundNode
    }

    func selectActiveNodeParametersForDemand() throws -> AccessRealityVisionParameters {
        guard case .realityVision(let params) = try selectActiveOutboundNodeForDemand() else {
            throw AccessSiteSessionError.nodeUnavailable
        }
        return params
    }

    func makeWebPublisher(
        fallback: any AccessProxyEntryPublishing,
        lockData: Data? = nil,
        verifiedCore: (any AccessEmbeddedCoreControlling)? = nil,
        retire: @escaping @MainActor (String, @escaping @MainActor () -> Void) -> Void
    ) -> any AccessProxyEntryPublishing {
        guard isAdmitted else { return fallback }
        let ordinary = AccessEmbeddedProxyEntryFactory.makeProductPublisher(
            lockData: lockData,
            configPath: nil,
            verifiedCore: verifiedCore,
            isolatedCore: true,
            outboundNode: { [weak self] in
                guard let self else { throw AccessSiteSessionError.nodeUnavailable }
                return try self.selectActiveOutboundNodeForDemand()
            },
            connectionAllowed: { [weak self] in
                self?.permitsManagedConnection == true
            },
            retireDocuments: retire,
            transport: .http
        )
        onRouteInvalidated = { [weak ordinary] in
            (ordinary as? AccessProxyEntryPublisher)?.invalidateRouteSelection()
        }
        return AccessAccountTCPPublisher(ordinary: ordinary, privateEntry: fallback)
    }

    private func matchesStoredCredential(_ expected: AccessLinkPortalCredential) -> Bool {
        (try? keychain.read()) == expected
    }

    private func purgeAndRetire(previousAccountID: String) {
        subscriptionSummary = nil
        gcsaRules = nil
        catalogGeneration &+= 1
        let transition = scheduler.applyCatalog(
            accountID: "",
            generation: catalogGeneration,
            loading: false,
            failed: false,
            nodes: []
        )
        if transition.fenceBeforeStop || transition.retireActiveCore {
            onRouteInvalidated?()
        }
        onPurgeAccountSiteState?(previousAccountID)
        if let persistentDomainStores {
            Task { _ = await persistentDomainStores.clearAllDataForAccount(accountScopeID: previousAccountID) }
        }
    }

    private func applySchedulerTransition(_ transition: AccessAccountNodeScheduleTransition) async {
        if transition.fenceBeforeStop || transition.retireActiveCore {
            onRouteInvalidated?()
        }
        if transition.purgeAccountState, let oldAccount = transition.previousAccountID {
            onPurgeAccountSiteState?(oldAccount)
            if let persistentDomainStores {
                _ = await persistentDomainStores.clearAllDataForAccount(accountScopeID: oldAccount)
            }
        }
    }

    private func cacheKey(for credential: AccessLinkPortalCredential) -> String {
        "\(Self.gcsaCachePrefix)\(credential.portalOrigin)|\(credential.accountID)"
    }

    private func saveCachedGcsaRules(_ rules: AccessGcsaPortalRuleSet, for credential: AccessLinkPortalCredential) {
        guard let defaults, let encoded = try? JSONEncoder().encode(rules) else { return }
        defaults.set(encoded, forKey: cacheKey(for: credential))
    }

    private func loadCachedGcsaRules(for credential: AccessLinkPortalCredential) -> AccessGcsaPortalRuleSet? {
        guard let defaults, let data = defaults.data(forKey: cacheKey(for: credential)) else { return nil }
        return try? JSONDecoder().decode(AccessGcsaPortalRuleSet.self, from: data)
    }
}
