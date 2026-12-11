import AegisPolicyKit
import CryptoKit
import Darwin
import Foundation

/// Channel gate for Aegis Link Account & Website Acceleration.
public enum AccessLinkChannelAdmission {
    public static func canUseAccountAcceleration(in channel: AccessReleaseChannel) -> Bool {
        switch channel {
        case .dev, .alpha, .beta:
            return true
        case .release, .unknown:
            return false
        }
    }

    /// Per-category Community scope and local custom `.txt` rule import are
    /// restricted strictly to `DEV / Alpha`; `Beta / Release` fail closed.
    public static func canUseCategoriesAndCustomRuleImport(in channel: AccessReleaseChannel) -> Bool {
        switch channel {
        case .dev, .alpha:
            return true
        case .beta, .release, .unknown:
            return false
        }
    }

    /// Global ("全部使用代理") acceleration mode is restricted strictly to `DEV / Alpha`;
    /// `Beta / Release` hide the entry and unconditionally fall back to Manual mode.
    public static func canUseGlobalAccelerationMode(in channel: AccessReleaseChannel) -> Bool {
        switch channel {
        case .dev, .alpha:
            return true
        case .beta, .release, .unknown:
            return false
        }
    }
}

public enum AccessLinkContractError: Error, Equatable, Sendable {
    case invalidOrigin
    case invalidJSON
    case unauthorized
    case invalidCatalog
    case invalidRulesVersion
    case rulesDigestMismatch
    case invalidRuleEntry
}

/// Parsed snapshot of `/api/v1/auth/session`.
public struct AccessLinkPortalSessionSnapshot: Equatable, Sendable {
    public let authenticated: Bool
    public let accountID: String?
    public let displayName: String?
    public let csrfToken: String?

    public init(
        authenticated: Bool,
        accountID: String?,
        displayName: String? = nil,
        csrfToken: String? = nil
    ) {
        self.authenticated = authenticated
        self.accountID = accountID
        self.displayName = displayName
        self.csrfToken = csrfToken
    }

    public static func parse(data: Data) throws -> AccessLinkPortalSessionSnapshot {
        guard data.count <= 65_536,
              let root = try? JSONSerialization.jsonObject(with: data, options: []) as? [String: Any] else {
            throw AccessLinkContractError.invalidJSON
        }
        if root["data"] is NSNull {
            return AccessLinkPortalSessionSnapshot(authenticated: false, accountID: nil)
        }
        guard let payload = root["data"] as? [String: Any] else {
            throw AccessLinkContractError.invalidJSON
        }

        // Canonical live Windows/macOS portal schema:
        // { "data": { "principal": { "kind": "user", "id": "...", "email": "...", "display_name": "..." }, "csrf_token": "..." } }
        if payload["authenticated"] == nil {
            guard let principalAny = payload["principal"] else {
                return AccessLinkPortalSessionSnapshot(authenticated: false, accountID: nil)
            }
            if principalAny is NSNull {
                return AccessLinkPortalSessionSnapshot(authenticated: false, accountID: nil)
            }
            guard let principal = principalAny as? [String: Any],
                  (principal["kind"] as? String) == "user",
                  let id = principal["id"] as? String else {
                throw AccessLinkContractError.invalidJSON
            }
            let trimmedID = id.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmedID.isEmpty, trimmedID == id, trimmedID.utf8.count <= 256 else {
                throw AccessLinkContractError.invalidJSON
            }
            let email = (principal["email"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            guard let email, !email.isEmpty else {
                throw AccessLinkContractError.invalidJSON
            }
            let displayName = (principal["display_name"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let display = (displayName?.isEmpty == false ? displayName : nil) ?? email
            let rawCsrf = (payload["csrf_token"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let csrf = (rawCsrf?.isEmpty == false) ? rawCsrf : nil
            return AccessLinkPortalSessionSnapshot(
                authenticated: true,
                accountID: trimmedID,
                displayName: display,
                csrfToken: csrf
            )
        }

        // Loopback fixture compatibility schema:
        // { "data": { "authenticated": true, "user": { "id": "...", "email": "...", "name": "..." } } }
        guard let authenticated = payload["authenticated"] as? Bool else {
            throw AccessLinkContractError.invalidJSON
        }
        if !authenticated {
            return AccessLinkPortalSessionSnapshot(authenticated: false, accountID: nil)
        }
        guard let user = payload["user"] as? [String: Any],
              let id = user["id"] as? String else {
            throw AccessLinkContractError.invalidJSON
        }
        let trimmedID = id.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedID.isEmpty, trimmedID == id, trimmedID.utf8.count <= 256 else {
            throw AccessLinkContractError.invalidJSON
        }
        let email = (user["email"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let name = (user["name"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let display = (email?.isEmpty == false ? email : nil) ?? (name?.isEmpty == false ? name : nil)
        let rawCsrf = (payload["csrf_token"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let csrf = (rawCsrf?.isEmpty == false) ? rawCsrf : nil
        return AccessLinkPortalSessionSnapshot(
            authenticated: true,
            accountID: trimmedID,
            displayName: display,
            csrfToken: csrf
        )
    }
}

/// Parsed snapshot of `/api/v1/me/subscription`.
///
/// Permanent `已用流量` and `剩余流量` rows validate canonical 128-bit unsigned
/// decimal strings (`remaining == max(0, quota - used)`). Omitted or inconsistent
/// fields fall back cleanly to `"—"` without breaking account state or routing.
public struct AccessLinkSubscriptionSummary: Equatable, Sendable {
    public enum SubscriptionState: String, Equatable, Sendable {
        case active
        case exhausted
        case expired
        case notSubscribed = "not_subscribed"
        case unknown
    }

    public static let placeholderDisplay = "—"

    public let state: SubscriptionState
    public let planName: String?
    public let endAt: String?
    public let quotaBytes: String?
    public let usedBytes: String?
    public let remainingBytes: String?
    public let usageMeasuredAt: String?
    public let hasValidTrafficFields: Bool

    public init(
        state: SubscriptionState,
        planName: String?,
        endAt: String?,
        quotaBytes: String?,
        usedBytes: String?,
        remainingBytes: String?,
        usageMeasuredAt: String?,
        hasValidTrafficFields: Bool
    ) {
        self.state = state
        self.planName = planName
        self.endAt = endAt
        self.quotaBytes = quotaBytes
        self.usedBytes = usedBytes
        self.remainingBytes = remainingBytes
        self.usageMeasuredAt = usageMeasuredAt
        self.hasValidTrafficFields = hasValidTrafficFields
    }

    public var usedBytesDisplay: String {
        guard hasValidTrafficFields, let usedBytes else { return Self.placeholderDisplay }
        return Self.formatBinaryBytes(usedBytes)
    }

    public var remainingBytesDisplay: String {
        guard hasValidTrafficFields, let remainingBytes else { return Self.placeholderDisplay }
        return Self.formatBinaryBytes(remainingBytes)
    }

    public var quotaBytesDisplay: String {
        guard hasValidTrafficFields, let quotaBytes else { return Self.placeholderDisplay }
        return Self.formatBinaryBytes(quotaBytes)
    }

    public static func parseCanonicalUInt128(_ raw: Any?) -> UInt128? {
        guard let text = raw as? String, !text.isEmpty, text.utf8.count <= 39 else { return nil }
        guard text.utf8.allSatisfy({ (48...57).contains($0) }) else { return nil }
        if text.utf8.count > 1 && text.hasPrefix("0") { return nil }
        guard let value = UInt128(text), String(value) == text else { return nil }
        return value
    }

    public static func parseCanonicalUInt128Counter(_ raw: Any?) -> UInt128? {
        if let fromString = parseCanonicalUInt128(raw) {
            return fromString
        }
        guard let num = raw as? NSNumber,
              CFGetTypeID(num) != CFBooleanGetTypeID(),
              let exact = UInt64(exactly: num) else {
            return nil
        }
        return UInt128(exact)
    }

    public static func formatBinaryBytes(_ canonicalDecimal: String) -> String {
        guard let value = parseCanonicalUInt128(canonicalDecimal) else { return placeholderDisplay }
        if value < 1_024 {
            return "\(value) B"
        }
        let units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB", "ZiB", "YiB"]
        var unitIndex = 0
        var divisor: UInt128 = 1
        while unitIndex < units.count - 1 && value / divisor >= 1_024 {
            divisor *= 1_024
            unitIndex += 1
        }
        let whole = value / divisor
        let remainder = value % divisor
        let fraction = (remainder * 100) / divisor
        let decimals = fraction < 10 ? "0\(fraction)" : "\(fraction)"
        return "\(whole).\(decimals) \(units[unitIndex])"
    }

    public static func parse(data: Data) throws -> AccessLinkSubscriptionSummary {
        guard data.count <= 65_536,
              let root = try? JSONSerialization.jsonObject(with: data, options: []) as? [String: Any],
              let payload = root["data"] as? [String: Any],
              let rawState = payload["state"] as? String else {
            throw AccessLinkContractError.invalidJSON
        }
        let normalizedState = rawState.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let state: SubscriptionState
        switch normalizedState {
        case "active", "ready":
            state = .active
        case "exhausted":
            state = .exhausted
        case "expired":
            state = .expired
        case "not_subscribed", "no_period":
            state = .notSubscribed
        default:
            state = .unknown
        }
        let period = payload["current_period"] as? [String: Any]
        let planName = (period?["plan_name"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let endAt = (period?["end_at"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let measuredAt = (period?["usage_measured_at"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)

        let hasExplicitUsageKeys = period?["quota_bytes"] != nil
            || period?["used_bytes"] != nil
            || period?["remaining_bytes"] != nil

        if hasExplicitUsageKeys, let period,
           let quota = parseCanonicalUInt128(period["quota_bytes"]),
           let used = parseCanonicalUInt128(period["used_bytes"]),
           let remaining = parseCanonicalUInt128(period["remaining_bytes"]) {
            let expectedRemaining: UInt128 = quota > used ? (quota - used) : 0
            if remaining == expectedRemaining {
                return AccessLinkSubscriptionSummary(
                    state: state,
                    planName: planName?.isEmpty == false ? planName : nil,
                    endAt: endAt?.isEmpty == false ? endAt : nil,
                    quotaBytes: String(quota),
                    usedBytes: String(used),
                    remainingBytes: String(remaining),
                    usageMeasuredAt: measuredAt?.isEmpty == false ? measuredAt : nil,
                    hasValidTrafficFields: true
                )
            }
        } else if !hasExplicitUsageKeys, let period,
                  let total = parseCanonicalUInt128Counter(period["total_bytes"]),
                  let up = parseCanonicalUInt128Counter(period["up_bytes"]),
                  let down = parseCanonicalUInt128Counter(period["down_bytes"]) {
            let (used, overflow) = up.addingReportingOverflow(down)
            if !overflow {
                let remaining: UInt128 = total > used ? (total - used) : 0
                return AccessLinkSubscriptionSummary(
                    state: state,
                    planName: planName?.isEmpty == false ? planName : nil,
                    endAt: endAt?.isEmpty == false ? endAt : nil,
                    quotaBytes: String(total),
                    usedBytes: String(used),
                    remainingBytes: String(remaining),
                    usageMeasuredAt: measuredAt?.isEmpty == false ? measuredAt : nil,
                    hasValidTrafficFields: true
                )
            }
        }

        return AccessLinkSubscriptionSummary(
            state: state,
            planName: planName?.isEmpty == false ? planName : nil,
            endAt: endAt?.isEmpty == false ? endAt : nil,
            quotaBytes: nil,
            usedBytes: nil,
            remainingBytes: nil,
            usageMeasuredAt: nil,
            hasValidTrafficFields: false
        )
    }
}

/// Admitted outbound protocols compiled into locked Xray v26.11.9 (676eaf66).
public enum AccessLinkProxyProtocol: String, Equatable, Sendable {
    case vlessRealityVision
    case hysteria2
    case vlessXhttpTls
}

/// Hidden scheduling tier assigned to each admitted managed node.
public enum AccessLinkNodeTier: String, Equatable, Sendable {
    case primaryDirect
    case udpBoost
    case cdnFallback
}

/// Strictly allowlisted managed proxy node from `/api/v1/me/browser-proxies`.
/// Never exposed to UI or persisted to disk.
public struct AccessLinkManagedProxyNode: Equatable, Sendable {
    public let id: String
    public let protocolKind: AccessLinkProxyProtocol
    public let tier: AccessLinkNodeTier
    public let outboundNode: AccessOutboundNode

    public var realityParameters: AccessRealityVisionParameters? {
        if case .realityVision(let params) = outboundNode { return params }
        return nil
    }

    public init(
        id: String,
        parameters: AccessRealityVisionParameters,
        tier: AccessLinkNodeTier = .primaryDirect
    ) {
        self.id = id
        self.protocolKind = .vlessRealityVision
        self.tier = tier
        self.outboundNode = .realityVision(parameters)
    }

    public init(
        id: String,
        protocolKind: AccessLinkProxyProtocol,
        tier: AccessLinkNodeTier,
        outboundNode: AccessOutboundNode
    ) {
        self.id = id
        self.protocolKind = protocolKind
        self.tier = tier
        self.outboundNode = outboundNode
    }

    public static func hysteria2(
        id: String,
        address: String,
        port: UInt16,
        serverName: String,
        auth: String,
        upMbps: Int = 0,
        downMbps: Int = 0,
        tier: AccessLinkNodeTier = .udpBoost
    ) throws -> Self {
        let params = try AccessAdditionalTLSParameters(
            endpoint: .init(address: address, port: port),
            security: .tls(serverName: serverName, fingerprint: "", alpn: "h3"),
            transport: .hysteria(upMbps: upMbps, downMbps: downMbps),
            credentials: .hysteria2(password: auth)
        )
        return Self(id: id, protocolKind: .hysteria2, tier: tier, outboundNode: .additionalTLS(params))
    }

    public static func vlessXhttpTls(
        id: String,
        address: String,
        port: UInt16,
        userID: String,
        serverName: String,
        requestHost: String? = nil,
        path: String,
        mode: String = "auto",
        fingerprint: String = "chrome",
        tier: AccessLinkNodeTier = .cdnFallback
    ) throws -> Self {
        let params = try AccessVLESSXHTTPTLSParameters(
            address: address,
            port: port,
            userID: userID,
            serverName: serverName,
            requestHost: requestHost ?? serverName,
            path: path,
            mode: mode,
            fingerprint: fingerprint
        )
        return Self(id: id, protocolKind: .vlessXhttpTls, tier: tier, outboundNode: .vlessXHTTPTLS(params))
    }
}

public enum AccessLinkProxyCatalogParser {
    private static let allowedKeys: Set<String> = [
        "id",
        "name",
        "host",
        "port",
        "protocol",
        "transport",
        "security",
        "flow",
        "role",
        "uuid",
        "server_name",
        "public_key",
        "short_id",
        "fingerprint",
        "auth",
        "password",
        "path",
        "xhttp_path",
        "xhttp_host",
        "http_host",
        "xhttp_mode",
        "mode",
        "up_mbps",
        "down_mbps",
        "allow_insecure",
        "allowInsecure",
    ]

    private static let publicKeyChars = CharacterSet(
        charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
    )

    private static func isValidProtocolToken(_ value: String) -> Bool {
        guard !value.isEmpty, value.utf8.count <= 32 else { return false }
        return value.utf8.allSatisfy { b in
            (97...122).contains(b) || (48...57).contains(b) || b == 95 || b == 45
        }
    }

    private static func parseRole(_ raw: Any?, defaultTier: AccessLinkNodeTier) throws -> AccessLinkNodeTier {
        guard let raw else { return defaultTier }
        guard let str = raw as? String else { throw AccessLinkContractError.invalidCatalog }
        if str.isEmpty { return defaultTier }
        switch str.lowercased() {
        case "primary", "direct": return .primaryDirect
        case "udp_boost", "udp": return .udpBoost
        case "cdn_fallback", "cdn": return .cdnFallback
        default: throw AccessLinkContractError.invalidCatalog
        }
    }

    private static func parseOptionalNonNegativeInt(_ raw: Any?, max: Int) throws -> Int {
        guard let raw else { return 0 }
        guard let num = raw as? NSNumber,
              CFGetTypeID(num) != CFBooleanGetTypeID(),
              let val = Int(exactly: num),
              (0...max).contains(val) else {
            throw AccessLinkContractError.invalidCatalog
        }
        return val
    }

    /// Validates the entire catalog batch. Clean rows advertising protocols not
    /// compiled into locked Xray v26.11.9 (e.g. `anytls`, `tuic`) are skipped
    /// per row. Any unexpected key, malformed row, `allow_insecure: true`, or
    /// duplicate `id` rejects the whole batch.
    public static func parse(data: Data) throws -> [AccessLinkManagedProxyNode] {
        guard data.count <= 512 * 1024,
              let root = try? JSONSerialization.jsonObject(with: data, options: []) as? [String: Any] else {
            throw AccessLinkContractError.invalidCatalog
        }
        let items: [Any]
        if let directItems = root["data"] as? [Any] {
            items = directItems
        } else if let payload = root["data"] as? [String: Any],
                  let nestedItems = payload["items"] as? [Any] {
            items = nestedItems
        } else {
            throw AccessLinkContractError.invalidCatalog
        }
        guard items.count <= 128 else {
            throw AccessLinkContractError.invalidCatalog
        }
        var seenIDs = Set<String>()
        var nodes: [AccessLinkManagedProxyNode] = []
        nodes.reserveCapacity(items.count)

        for rawItem in items {
            guard let row = rawItem as? [String: Any],
                  Set(row.keys).isSubset(of: allowedKeys),
                  let id = row["id"] as? String,
                  !id.isEmpty,
                  id.utf8.count <= 128,
                  id == id.trimmingCharacters(in: .whitespacesAndNewlines),
                  seenIDs.insert(id).inserted else {
                throw AccessLinkContractError.invalidCatalog
            }
            if let rawInsecure = row["allow_insecure"] ?? row["allowInsecure"] {
                guard let boolVal = rawInsecure as? Bool, !boolVal else {
                    throw AccessLinkContractError.invalidCatalog
                }
            }
            if let rawName = row["name"] {
                guard let name = rawName as? String,
                      !name.isEmpty,
                      name.utf8.count <= 512,
                      name.unicodeScalars.allSatisfy({ $0.value >= 0x20 && $0.value != 0x7F }) else {
                    throw AccessLinkContractError.invalidCatalog
                }
            }

            let proto: String
            if let rawProto = row["protocol"] {
                guard let protoStr = rawProto as? String else {
                    throw AccessLinkContractError.invalidCatalog
                }
                proto = protoStr.lowercased()
            } else {
                proto = ""
            }

            // Skip clean rows for non-Xray protocols (e.g. anytls, tuic).
            if !proto.isEmpty && proto != "vless" && proto != "hysteria2" && proto != "hysteria" {
                guard isValidProtocolToken(proto) else {
                    throw AccessLinkContractError.invalidCatalog
                }
                continue
            }

            let transport: String
            if let rawTransport = row["transport"] {
                guard let transportStr = rawTransport as? String else {
                    throw AccessLinkContractError.invalidCatalog
                }
                transport = transportStr.lowercased()
            } else {
                transport = ""
            }

            let security: String
            if let rawSecurity = row["security"] {
                guard let securityStr = rawSecurity as? String else {
                    throw AccessLinkContractError.invalidCatalog
                }
                security = securityStr.lowercased()
            } else {
                security = ""
            }

            let flow: String
            if let rawFlow = row["flow"] {
                guard let flowStr = rawFlow as? String else {
                    throw AccessLinkContractError.invalidCatalog
                }
                flow = flowStr.lowercased()
            } else {
                flow = ""
            }

            guard let host = row["host"] as? String,
                  let portNumber = row["port"] as? NSNumber,
                  CFGetTypeID(portNumber) != CFBooleanGetTypeID(),
                  let portInt = Int(exactly: portNumber),
                  (1...65_535).contains(portInt),
                  let serverName = row["server_name"] as? String else {
                throw AccessLinkContractError.invalidCatalog
            }

            // Case 1: Hysteria2 (Tier 2 default UDP boost).
            if proto == "hysteria2" || proto == "hysteria" {
                guard (transport.isEmpty || transport == "hysteria" || transport == "udp"),
                      (security.isEmpty || security == "tls"),
                      flow.isEmpty,
                      let auth = (row["auth"] as? String) ?? (row["password"] as? String),
                      !auth.isEmpty, auth.utf8.count <= 256 else {
                    throw AccessLinkContractError.invalidCatalog
                }
                let upMbps = try parseOptionalNonNegativeInt(row["up_mbps"], max: 10_000)
                let downMbps = try parseOptionalNonNegativeInt(row["down_mbps"], max: 10_000)
                guard (upMbps == 0) == (downMbps == 0) else {
                    throw AccessLinkContractError.invalidCatalog
                }
                let tier = try parseRole(row["role"], defaultTier: .udpBoost)
                guard let node = try? AccessLinkManagedProxyNode.hysteria2(
                    id: id,
                    address: host,
                    port: UInt16(portInt),
                    serverName: serverName,
                    auth: auth,
                    upMbps: upMbps,
                    downMbps: downMbps,
                    tier: tier
                ) else {
                    throw AccessLinkContractError.invalidCatalog
                }
                nodes.append(node)
                continue
            }

            // Case 2: VLESS + XHTTP + TLS (Tier 3 default CDN fallback).
            if transport == "xhttp" || transport == "splithttp" {
                guard (security.isEmpty || security == "tls"),
                      flow.isEmpty,
                      let uuid = row["uuid"] as? String,
                      let path = (row["xhttp_path"] as? String) ?? (row["path"] as? String) else {
                    throw AccessLinkContractError.invalidCatalog
                }
                let xhttpHost = (row["xhttp_host"] as? String) ?? (row["http_host"] as? String) ?? serverName
                let xhttpMode = (row["xhttp_mode"] as? String) ?? (row["mode"] as? String) ?? "auto"
                let fingerprint: String
                if let explicitFP = row["fingerprint"] {
                    guard let fpStr = explicitFP as? String, !fpStr.isEmpty else {
                        throw AccessLinkContractError.invalidCatalog
                    }
                    fingerprint = fpStr
                } else {
                    fingerprint = AccessRealityVisionParameters.defaultFingerprint
                }
                let tier = try parseRole(row["role"], defaultTier: .cdnFallback)
                guard let node = try? AccessLinkManagedProxyNode.vlessXhttpTls(
                    id: id,
                    address: host,
                    port: UInt16(portInt),
                    userID: uuid,
                    serverName: serverName,
                    requestHost: xhttpHost,
                    path: path,
                    mode: xhttpMode,
                    fingerprint: fingerprint,
                    tier: tier
                ) else {
                    throw AccessLinkContractError.invalidCatalog
                }
                nodes.append(node)
                continue
            }

            // Unsupported clean VLESS transport -> skip row.
            if !transport.isEmpty && transport != AccessRealityVisionParameters.admittedNetwork {
                guard isValidProtocolToken(transport) else {
                    throw AccessLinkContractError.invalidCatalog
                }
                continue
            }

            // Case 3: VLESS + TCP + REALITY + Vision (Tier 1 default primary direct).
            guard (security.isEmpty || security == AccessRealityVisionParameters.admittedSecurity),
                  (flow.isEmpty || flow == AccessRealityVisionParameters.admittedFlow),
                  let uuid = row["uuid"] as? String,
                  let publicKey = row["public_key"] as? String,
                  publicKey.utf8.count == 43,
                  publicKey.unicodeScalars.allSatisfy({ publicKeyChars.contains($0) }),
                  let shortID = row["short_id"] as? String,
                  shortID.utf8.count <= 16,
                  shortID.utf8.count % 2 == 0,
                  shortID.utf8.allSatisfy({ (48...57).contains($0) || (65...70).contains($0) || (97...102).contains($0) }) else {
                throw AccessLinkContractError.invalidCatalog
            }
            let fingerprint: String
            if let explicitFP = row["fingerprint"] {
                guard let fpStr = explicitFP as? String, !fpStr.isEmpty else {
                    throw AccessLinkContractError.invalidCatalog
                }
                fingerprint = fpStr
            } else {
                fingerprint = AccessRealityVisionParameters.defaultFingerprint
            }
            let tier = try parseRole(row["role"], defaultTier: .primaryDirect)
            guard let params = try? AccessRealityVisionParameters(
                address: host,
                port: UInt16(portInt),
                userID: uuid,
                serverName: serverName,
                publicKey: publicKey,
                shortID: shortID,
                fingerprint: fingerprint
            ) else {
                throw AccessLinkContractError.invalidCatalog
            }
            nodes.append(AccessLinkManagedProxyNode(id: id, parameters: params, tier: tier))
        }
        return nodes
    }
}

/// Verified GCSA portal rule set from `/api/v1/me/browser-rules` with
/// `X-Aegis-Rules-Version: v1-<64 lowercase hex sha256>`.
public struct AccessGcsaPortalRuleSet: Equatable, Sendable, Codable {
    public static let maximumBytes = 512 * 1024
    public static let maximumEntries = 20_000

    public let version: String
    public let updatedAtISO8601: String
    public let proxySuffixDomains: Set<String>
    public let proxyExactHosts: Set<String>
    public let directSuffixDomains: Set<String>
    public let directExactHosts: Set<String>

    public var totalEntryCount: Int {
        proxySuffixDomains.count + proxyExactHosts.count + directSuffixDomains.count + directExactHosts.count
    }

    public static func parse(
        data: Data,
        versionHeader: String?,
        updatedAtISO8601: String = ISO8601DateFormatter().string(from: Date())
    ) throws -> AccessGcsaPortalRuleSet {
        guard data.count <= maximumBytes else {
            throw AccessLinkContractError.invalidRuleEntry
        }
        guard let header = versionHeader?.trimmingCharacters(in: .whitespacesAndNewlines),
              header.hasPrefix("v1-"),
              header.utf8.count == 67 else {
            throw AccessLinkContractError.invalidRulesVersion
        }
        let expectedDigest = String(header.dropFirst(3))
        guard expectedDigest.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else {
            throw AccessLinkContractError.invalidRulesVersion
        }
        let actualDigest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        guard actualDigest == expectedDigest else {
            throw AccessLinkContractError.rulesDigestMismatch
        }
        guard let text = String(data: data, encoding: .utf8) else {
            throw AccessLinkContractError.invalidRuleEntry
        }

        var proxySuffix = Set<String>()
        var proxyExact = Set<String>()
        var directSuffix = Set<String>()
        var directExact = Set<String>()
        var count = 0

        for rawLine in text.split(whereSeparator: \.isNewline) {
            let trimmed = rawLine.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            if trimmed.isEmpty || trimmed.hasPrefix("#") { continue }
            guard let prefix = trimmed.first else { continue }
            let rawHost = String(trimmed.dropFirst()).trimmingCharacters(in: .whitespacesAndNewlines)
            guard let siteHost = AccessWebsiteRoutePolicy.websiteHost(URL(string: "https://\(rawHost)/") ?? URL(fileURLWithPath: "/")) else {
                throw AccessLinkContractError.invalidRuleEntry
            }
            count += 1
            guard count <= maximumEntries else {
                throw AccessLinkContractError.invalidRuleEntry
            }
            switch prefix {
            case "+":
                proxySuffix.insert(siteHost.rawValue)
            case "=":
                proxyExact.insert(siteHost.rawValue)
            case "-":
                directSuffix.insert(siteHost.rawValue)
            case "!":
                directExact.insert(siteHost.rawValue)
            default:
                throw AccessLinkContractError.invalidRuleEntry
            }
        }

        return AccessGcsaPortalRuleSet(
            version: header,
            updatedAtISO8601: updatedAtISO8601,
            proxySuffixDomains: proxySuffix,
            proxyExactHosts: proxyExact,
            directSuffixDomains: directSuffix,
            directExactHosts: directExact
        )
    }

    public func matchesDirect(_ host: String) -> Bool {
        let normalized = host.lowercased()
        if directExactHosts.contains(normalized) { return true }
        return Self.matchesSuffix(normalized, in: directSuffixDomains)
    }

    public func matchesProxy(_ host: String) -> Bool {
        let normalized = host.lowercased()
        if proxyExactHosts.contains(normalized) { return true }
        return Self.matchesSuffix(normalized, in: proxySuffixDomains)
    }

    fileprivate static func matchesSuffix(_ host: String, in suffixes: Set<String>) -> Bool {
        if suffixes.contains(host) { return true }
        var remainder = host[...]
        while let dot = remainder.firstIndex(of: ".") {
            remainder = remainder[remainder.index(after: dot)...]
            if suffixes.contains(String(remainder)) {
                return true
            }
        }
        return false
    }
}

/// Whole-batch verified local `.txt` custom rule snapshot (`DEV / Alpha` only).
/// Stored locally on device and never uploaded to Aegis Link portal.
public struct AccessCustomLocalRuleSet: Equatable, Sendable {
    public static let maximumEntries = 2_048
    public static let maximumBytes = 256 * 1024

    public enum ParseError: Error, Equatable, Sendable {
        case empty
        case tooLarge
        case tooManyEntries(line: Int)
        case invalidCharacters(line: Int)
        case invalidSyntaxOrDomain(line: Int)
        case duplicateEntry(line: Int)
    }

    public let version: String
    public let fileName: String
    public let updatedAtISO8601: String?
    public let proxySuffixDomains: Set<String>
    public let proxyExactHosts: Set<String>
    public let directSuffixDomains: Set<String>
    public let directExactHosts: Set<String>

    public var totalEntryCount: Int {
        proxySuffixDomains.count + proxyExactHosts.count + directSuffixDomains.count + directExactHosts.count
    }

    public static func parse(
        text rawText: String,
        fileName rawFileName: String = "",
        updatedAtISO8601: String? = nil
    ) throws -> AccessCustomLocalRuleSet {
        guard rawText.utf8.count <= maximumBytes else {
            throw ParseError.tooLarge
        }
        var text = rawText
        if text.hasPrefix("\u{FEFF}") {
            text.removeFirst()
        }
        if text.isEmpty {
            throw ParseError.empty
        }

        var proxySuffix = Set<String>()
        var proxyExact = Set<String>()
        var directSuffix = Set<String>()
        var directExact = Set<String>()
        var seenEntries = Set<String>()
        var entryCount = 0

        let normalizedText = text
            .replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
        let lines = normalizedText.split(separator: "\n", omittingEmptySubsequences: false)
        for (idx, rawSlice) in lines.enumerated() {
            let lineNumber = idx + 1
            let line = String(rawSlice)
            for byte in line.utf8 {
                if byte == 0 || (byte < 0x20 && byte != 0x09) || byte == 0x7F {
                    throw ParseError.invalidCharacters(line: lineNumber)
                }
            }
            let trimmed = line.trimmingCharacters(in: CharacterSet(charactersIn: " \t"))
            if trimmed.isEmpty || trimmed.hasPrefix("#") {
                continue
            }
            if trimmed.contains("|") {
                throw ParseError.invalidCharacters(line: lineNumber)
            }
            guard trimmed.count >= 2, let prefix = trimmed.first,
                  prefix == "+" || prefix == "=" || prefix == "-" || prefix == "!" else {
                throw ParseError.invalidSyntaxOrDomain(line: lineNumber)
            }
            let hostCandidate = String(trimmed.dropFirst()).lowercased()
            guard hostCandidate.utf8.allSatisfy({
                ($0 >= 97 && $0 <= 122) || ($0 >= 48 && $0 <= 57) || $0 == 46 || $0 == 45
            }),
                  let url = URL(string: "https://\(hostCandidate)/"),
                  let siteHost = AccessWebsiteRoutePolicy.websiteHost(url),
                  siteHost.rawValue == hostCandidate,
                  RegisteredDomain.allowsGeoSiteHost(
                      siteHost.rawValue,
                      includingDescendants: prefix == "+" || prefix == "-"
                  ) else {
                throw ParseError.invalidSyntaxOrDomain(line: lineNumber)
            }

            entryCount += 1
            guard entryCount <= maximumEntries else {
                throw ParseError.tooManyEntries(line: lineNumber)
            }
            let normalizedEntry = "\(prefix)\(siteHost.rawValue)"
            guard seenEntries.insert(normalizedEntry).inserted else {
                throw ParseError.duplicateEntry(line: lineNumber)
            }

            switch prefix {
            case "+":
                proxySuffix.insert(siteHost.rawValue)
            case "=":
                proxyExact.insert(siteHost.rawValue)
            case "-":
                directSuffix.insert(siteHost.rawValue)
            case "!":
                directExact.insert(siteHost.rawValue)
            default:
                throw ParseError.invalidSyntaxOrDomain(line: lineNumber)
            }
        }

        guard entryCount > 0 else {
            throw ParseError.empty
        }

        let digestPrefix = SHA256.hash(data: Data(text.utf8))
            .prefix(4)
            .map { String(format: "%02x", $0) }
            .joined()
        return AccessCustomLocalRuleSet(
            version: "local-\(digestPrefix)",
            fileName: sanitizeFileName(rawFileName),
            updatedAtISO8601: updatedAtISO8601,
            proxySuffixDomains: proxySuffix,
            proxyExactHosts: proxyExact,
            directSuffixDomains: directSuffix,
            directExactHosts: directExact
        )
    }

    public func matchesDirect(_ host: String) -> Bool {
        let normalized = host.lowercased()
        if directExactHosts.contains(normalized) { return true }
        return AccessGcsaPortalRuleSet.matchesSuffix(normalized, in: directSuffixDomains)
    }

    public func matchesProxy(_ host: String) -> Bool {
        let normalized = host.lowercased()
        if proxyExactHosts.contains(normalized) { return true }
        return AccessGcsaPortalRuleSet.matchesSuffix(normalized, in: proxySuffixDomains)
    }

    private static func sanitizeFileName(_ raw: String) -> String {
        let base = (raw as NSString).lastPathComponent
        let filtered = base.unicodeScalars.filter { $0.value >= 0x20 && $0.value != 0x7F }
        return String(String.UnicodeScalarView(filtered).prefix(128))
    }
}

/// Evaluates three-mode (`manual` / `smart` / `global`) routing with unified
/// 10-layer priority across Community, GCSA, and (`DEV / Alpha`-only) Custom
/// Local Imported rules.
public enum AccessAccountDualSourceDecision: Equatable, Sendable {
    case direct
    case proxy
    case block
    case failClosedNeedsManualSwitch
}

public enum AccessAccountDualSourceRuleEvaluator {
    public static let mandatoryRegionProbeHosts: Set<String> = [
        "ip.gcsa.com",
        "ip.erjinyi.com",
    ]

    public static func evaluate(
        mode: AccessWebsiteAccelerationMode,
        isPrivateScope: Bool,
        host: String,
        portalHost: String?,
        isEnterpriseDirect: Bool = false,
        isExplicitlyBlocked: Bool = false,
        perSiteChoice: AccessWebsiteRouteChoice?,
        hasReadyAccountNode: Bool,
        isAccountSignedIn: Bool,
        communityRulesEnabled: Bool,
        communityDirectMatch: Bool,
        communityCrossRegionProxyMatch: Bool,
        gcsaRulesEnabled: Bool,
        gcsaRules: AccessGcsaPortalRuleSet?,
        channel: AccessReleaseChannel = .beta,
        customRulesEnabled: Bool = false,
        customRules: AccessCustomLocalRuleSet? = nil
    ) -> AccessAccountDualSourceDecision {
        let normalized = host.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if normalized.isEmpty { return .direct }
        if isEnterpriseDirect { return .direct }
        if isExplicitlyBlocked { return .block }

        if perSiteChoice == .original {
            return .direct
        }

        // Layer 4: Portal domain, region-probe endpoints, and loopback/LAN always bypass
        // (even if perSiteChoice == .service).
        if let portal = portalHost?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
           !portal.isEmpty,
           (normalized == portal || normalized.hasSuffix("." + portal)) {
            return .direct
        }
        if mandatoryRegionProbeHosts.contains(normalized) || isLoopbackOrLocalNetworkHost(normalized) {
            return .direct
        }

        // Layer 5: Per-site "使用连接服务" / one-shot retry.
        if perSiteChoice == .service {
            return hasReadyAccountNode ? .proxy : .failClosedNeedsManualSwitch
        }

        // Private sessions remain independent and default to manual (never inherit regular Global/Automatic).
        let effectiveMode: AccessWebsiteAccelerationMode = isPrivateScope ? .manual : mode
        switch effectiveMode {
        case .manual:
            return .direct
        case .global:
            guard AccessLinkChannelAdmission.canUseGlobalAccelerationMode(in: channel) else {
                return .direct
            }
            return hasReadyAccountNode ? .proxy : .failClosedNeedsManualSwitch
        case .smart:
            // Layer 7 (DEV/Alpha only): Custom local .txt rules outrank Community & GCSA.
            // Within Layer 7, DIRECT beats PROXY, and Layer 7 PROXY overrides Layer 8 DIRECT.
            if AccessLinkChannelAdmission.canUseCategoriesAndCustomRuleImport(in: channel),
               customRulesEnabled,
               let activeCustom = customRules {
                if activeCustom.matchesDirect(normalized) {
                    return .direct
                }
                if activeCustom.matchesProxy(normalized) {
                    return hasReadyAccountNode ? .proxy : .failClosedNeedsManualSwitch
                }
            }

            let activeGcsa = (gcsaRulesEnabled && isAccountSignedIn) ? gcsaRules : nil
            // Layer 8: Community / GCSA DIRECT entries outrank Layer 9 Community / GCSA PROXY entries.
            if (communityRulesEnabled && communityDirectMatch)
                || (activeGcsa?.matchesDirect(normalized) == true) {
                return .direct
            }
            // Layer 9: Community / GCSA PROXY entries.
            let proxyHit = (communityRulesEnabled && communityCrossRegionProxyMatch)
                || (activeGcsa?.matchesProxy(normalized) == true)
            if proxyHit {
                return hasReadyAccountNode ? .proxy : .failClosedNeedsManualSwitch
            }
            // Layer 10: Unmatched -> native direct.
            return .direct
        }
    }

    public static func isLoopbackOrLocalNetworkHost(_ rawHost: String) -> Bool {
        let host = rawHost.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "[]."))
        if host.isEmpty || host == "localhost" || host.hasSuffix(".localhost") { return true }
        if host.hasSuffix(".local") || host == "home.arpa" || host.hasSuffix(".home.arpa") { return true }
        var v4 = in_addr()
        if inet_aton(host, &v4) == 1 {
            return isLoopbackOrPrivateIPv4(UInt32(bigEndian: v4.s_addr))
        }
        var v6 = in6_addr()
        guard inet_pton(AF_INET6, host, &v6) == 1 else {
            return !host.contains(".")
        }
        return withUnsafeBytes(of: v6) { bytes in
            if bytes.prefix(15).allSatisfy({ $0 == 0 }), bytes[15] == 1 { return true }
            if bytes.prefix(10).allSatisfy({ $0 == 0 }), bytes[10] == 255, bytes[11] == 255 {
                let embeddedV4 = bytes.suffix(4).reduce(UInt32(0)) { ($0 << 8) | UInt32($1) }
                return isLoopbackOrPrivateIPv4(embeddedV4)
            }
            return bytes[0] & 0xfe == 0xfc || (bytes[0] == 0xfe && bytes[1] & 0xc0 == 0x80)
        }
    }

    private static func isLoopbackOrPrivateIPv4(_ address: UInt32) -> Bool {
        address >> 24 == 127
            || address >> 24 == 10
            || address >> 20 == 0xac1
            || address >> 16 == 0xc0a8
            || address >> 16 == 0xa9fe
    }
}
