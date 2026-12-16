import AccessKit
import CryptoKit
import XCTest

final class AccessAccountNodeSchedulerTests: XCTestCase {
    private static let samplePublicKey = "tZiRpLg1fhJRvGi18Y1XUKfF2SV3nxEDIEtGWRLb4FQ"
    private static let sampleUUID1 = "550e8400-e29b-41d4-a716-446655440001"
    private static let sampleUUID2 = "550e8400-e29b-41d4-a716-446655440002"

    private func makeNode(id: String, port: UInt16, uuid: String = sampleUUID1) throws -> AccessLinkManagedProxyNode {
        let params = try AccessRealityVisionParameters(
            address: "198.51.100.10",
            port: port,
            userID: uuid,
            serverName: "reality.example.com",
            publicKey: Self.samplePublicKey,
            shortID: "01020304",
            fingerprint: "chrome"
        )
        return AccessLinkManagedProxyNode(id: id, parameters: params)
    }

    func testChannelAdmissionAllowsDevAlphaBetaAndBlocksReleaseAndUnknown() {
        XCTAssertTrue(AccessLinkChannelAdmission.canUseAccountAcceleration(in: .dev))
        XCTAssertTrue(AccessLinkChannelAdmission.canUseAccountAcceleration(in: .alpha))
        XCTAssertTrue(AccessLinkChannelAdmission.canUseAccountAcceleration(in: .beta))
        XCTAssertFalse(AccessLinkChannelAdmission.canUseAccountAcceleration(in: .release))
        XCTAssertFalse(AccessLinkChannelAdmission.canUseAccountAcceleration(in: .unknown))

        // Per-category scope, local custom `.txt` rule import, and Global mode: DEV/Alpha ONLY!
        XCTAssertTrue(AccessLinkChannelAdmission.canUseCategoriesAndCustomRuleImport(in: .dev))
        XCTAssertTrue(AccessLinkChannelAdmission.canUseCategoriesAndCustomRuleImport(in: .alpha))
        XCTAssertFalse(AccessLinkChannelAdmission.canUseCategoriesAndCustomRuleImport(in: .beta))
        XCTAssertFalse(AccessLinkChannelAdmission.canUseCategoriesAndCustomRuleImport(in: .release))
        XCTAssertFalse(AccessLinkChannelAdmission.canUseCategoriesAndCustomRuleImport(in: .unknown))

        XCTAssertTrue(AccessLinkChannelAdmission.canUseGlobalAccelerationMode(in: .dev))
        XCTAssertTrue(AccessLinkChannelAdmission.canUseGlobalAccelerationMode(in: .alpha))
        XCTAssertFalse(AccessLinkChannelAdmission.canUseGlobalAccelerationMode(in: .beta))
        XCTAssertFalse(AccessLinkChannelAdmission.canUseGlobalAccelerationMode(in: .release))
        XCTAssertFalse(AccessLinkChannelAdmission.canUseGlobalAccelerationMode(in: .unknown))
    }

    func testCustomLocalRuleImportWholeBatchValidationAndTenLayerPrecedence() throws {
        // Malformed row rejects whole batch with exact 1-based line number.
        XCTAssertThrowsError(
            try AccessCustomLocalRuleSet.parse(text: "# comment\n+github.com\nmissing-prefix.org\n")
        ) { error in
            XCTAssertEqual(error as? AccessCustomLocalRuleSet.ParseError, .invalidSyntaxOrDomain(line: 3))
        }

        // Duplicate row rejects whole batch.
        XCTAssertThrowsError(
            try AccessCustomLocalRuleSet.parse(text: "+dup.example.com\n+DUP.example.com\n")
        ) { error in
            XCTAssertEqual(error as? AccessCustomLocalRuleSet.ParseError, .duplicateEntry(line: 2))
        }

        // CRLF line endings must split properly, preserve comments/blank lines, and report 1-based line numbers.
        let crlfParsed = try AccessCustomLocalRuleSet.parse(
            text: "# comment\r\n+github.com\r\n\r\n-google.com\r\n",
            fileName: "crlf-rules.txt",
            updatedAtISO8601: "2026-12-08T03:00:00Z"
        )
        XCTAssertEqual(crlfParsed.totalEntryCount, 2)
        XCTAssertTrue(crlfParsed.matchesProxy("gist.github.com"))
        XCTAssertTrue(crlfParsed.matchesDirect("www.google.com"))
        XCTAssertThrowsError(
            try AccessCustomLocalRuleSet.parse(text: "# comment\r\n+github.com\r\nmissing-prefix.org\r\n")
        ) { error in
            XCTAssertEqual(error as? AccessCustomLocalRuleSet.ParseError, .invalidSyntaxOrDomain(line: 3))
        }
        XCTAssertThrowsError(
            try AccessCustomLocalRuleSet.parse(text: "+github.com\r\n+bad\u{0007}host.org\r\n")
        ) { error in
            XCTAssertEqual(error as? AccessCustomLocalRuleSet.ParseError, .invalidCharacters(line: 2))
        }

        // >2048 rows rejects whole batch.
        let overflow = (0..<2_049).map { "+host\($0).example.com" }.joined(separator: "\n")
        XCTAssertThrowsError(try AccessCustomLocalRuleSet.parse(text: overflow)) { error in
            XCTAssertEqual(error as? AccessCustomLocalRuleSet.ParseError, .tooManyEntries(line: 2_049))
        }

        let custom = try AccessCustomLocalRuleSet.parse(
            text: """
            # Local DEV/Alpha rules
            +google.com
            =dl.google.com
            -github.com
            !internal.google.com
            """,
            fileName: "/private/var/mobile/Documents/my-rules.txt",
            updatedAtISO8601: "2026-12-08T03:00:00Z"
        )
        XCTAssertEqual(custom.fileName, "my-rules.txt")
        XCTAssertEqual(custom.totalEntryCount, 4)

        let gcsaBody = Data("+gcsa-proxy.example.com\n-google.com\n".utf8)
        let gcsaDigest = SHA256.hash(data: gcsaBody).map { String(format: "%02x", $0) }.joined()
        let gcsa = try AccessGcsaPortalRuleSet.parse(data: gcsaBody, versionHeader: "v1-\(gcsaDigest)")

        // On DEV/Alpha:
        // - Layer 7 Custom PROXY (+google.com) overrides Layer 8 GCSA DIRECT (-google.com)!
        XCTAssertEqual(
            AccessAccountDualSourceRuleEvaluator.evaluate(
                mode: .smart,
                isPrivateScope: false,
                host: "www.google.com",
                portalHost: "link.gcsa.com",
                perSiteChoice: nil,
                hasReadyAccountNode: true,
                isAccountSignedIn: true,
                communityRulesEnabled: true,
                communityDirectMatch: true,
                communityCrossRegionProxyMatch: false,
                gcsaRulesEnabled: true,
                gcsaRules: gcsa,
                channel: .alpha,
                customRulesEnabled: true,
                customRules: custom
            ),
            .proxy
        )
        // - Within Layer 7, Custom DIRECT (!internal.google.com) beats Custom PROXY (+google.com)!
        XCTAssertEqual(
            AccessAccountDualSourceRuleEvaluator.evaluate(
                mode: .smart,
                isPrivateScope: false,
                host: "internal.google.com",
                portalHost: "link.gcsa.com",
                perSiteChoice: nil,
                hasReadyAccountNode: true,
                isAccountSignedIn: true,
                communityRulesEnabled: true,
                communityDirectMatch: false,
                communityCrossRegionProxyMatch: true,
                gcsaRulesEnabled: true,
                gcsaRules: gcsa,
                channel: .dev,
                customRulesEnabled: true,
                customRules: custom
            ),
            .direct
        )
        // - Layer 3 Per-site .original and Layer 4 mandatory bypass beat Layer 7 Custom PROXY!
        XCTAssertEqual(
            AccessAccountDualSourceRuleEvaluator.evaluate(
                mode: .smart,
                isPrivateScope: false,
                host: "www.google.com",
                portalHost: "link.gcsa.com",
                perSiteChoice: .original,
                hasReadyAccountNode: true,
                isAccountSignedIn: true,
                communityRulesEnabled: true,
                communityDirectMatch: false,
                communityCrossRegionProxyMatch: false,
                gcsaRulesEnabled: true,
                gcsaRules: gcsa,
                channel: .alpha,
                customRulesEnabled: true,
                customRules: custom
            ),
            .direct
        )
        // - On Beta: Layer 7 custom rules are unconditionally ignored, so GCSA -google.com wins!
        XCTAssertEqual(
            AccessAccountDualSourceRuleEvaluator.evaluate(
                mode: .smart,
                isPrivateScope: false,
                host: "www.google.com",
                portalHost: "link.gcsa.com",
                perSiteChoice: nil,
                hasReadyAccountNode: true,
                isAccountSignedIn: true,
                communityRulesEnabled: true,
                communityDirectMatch: false,
                communityCrossRegionProxyMatch: true,
                gcsaRulesEnabled: true,
                gcsaRules: gcsa,
                channel: .beta,
                customRulesEnabled: true,
                customRules: custom
            ),
            .direct
        )
    }

    func testSubscriptionSummaryValidates128BitQuotaAndFallsBackToDash() throws {
        // Larger than UInt64.max (18_446_744_073_709_551_615), within UInt128.
        let largeQuota = "36893488147419103232"
        let largeUsed = "18446744073709551616"
        let largeRemaining = "18446744073709551616"
        let validJSON = """
        {
          "data": {
            "state": "active",
            "current_period": {
              "plan_name": "Aegis Beta Pro",
              "end_at": "2027-06-01T00:00:00Z",
              "quota_bytes": "\(largeQuota)",
              "used_bytes": "\(largeUsed)",
              "remaining_bytes": "\(largeRemaining)",
              "usage_measured_at": "2026-12-08T00:00:00Z"
            }
          }
        }
        """
        let valid = try AccessLinkSubscriptionSummary.parse(data: Data(validJSON.utf8))
        XCTAssertEqual(valid.state, .active)
        XCTAssertEqual(valid.planName, "Aegis Beta Pro")
        XCTAssertTrue(valid.hasValidTrafficFields)
        XCTAssertEqual(valid.usedBytes, largeUsed)
        XCTAssertEqual(valid.remainingBytes, largeRemaining)
        XCTAssertNotEqual(valid.usedBytesDisplay, "—")
        XCTAssertNotEqual(valid.remainingBytesDisplay, "—")

        // Omitted traffic fields -> permanent rows fall back to "—".
        let omittedJSON = """
        {"data": {"state": "active", "current_period": {"plan_name": "Aegis Beta"}}}
        """
        let omitted = try AccessLinkSubscriptionSummary.parse(data: Data(omittedJSON.utf8))
        XCTAssertEqual(omitted.state, .active)
        XCTAssertFalse(omitted.hasValidTrafficFields)
        XCTAssertEqual(omitted.usedBytesDisplay, "—")
        XCTAssertEqual(omitted.remainingBytesDisplay, "—")

        // Inconsistent remaining != max(0, quota - used) -> discard whole traffic group, show "—".
        let mismatchJSON = """
        {
          "data": {
            "state": "active",
            "current_period": {
              "quota_bytes": "1000",
              "used_bytes": "300",
              "remaining_bytes": "699"
            }
          }
        }
        """
        let mismatch = try AccessLinkSubscriptionSummary.parse(data: Data(mismatchJSON.utf8))
        XCTAssertFalse(mismatch.hasValidTrafficFields)
        XCTAssertEqual(mismatch.usedBytesDisplay, "—")
        XCTAssertEqual(mismatch.remainingBytesDisplay, "—")
    }

    func testBrowserProxiesCatalogAllowlistAndWholeBatchRejection() throws {
        let validRow1: [String: Any] = [
            "id": "node-1",
            "host": "198.51.100.1",
            "port": 443,
            "protocol": "vless",
            "transport": "tcp",
            "security": "reality",
            "flow": "xtls-rprx-vision",
            "uuid": Self.sampleUUID1,
            "server_name": "reality.example.com",
            "public_key": Self.samplePublicKey,
            "short_id": "01020304",
            "fingerprint": "chrome",
        ]
        var validRow2 = validRow1
        validRow2["id"] = "node-2"
        validRow2["port"] = 8443
        validRow2["uuid"] = Self.sampleUUID2

        let goodData = try JSONSerialization.data(withJSONObject: ["data": ["items": [validRow1, validRow2]]])
        let parsed = try AccessLinkProxyCatalogParser.parse(data: goodData)
        XCTAssertEqual(parsed.map(\.id), ["node-1", "node-2"])
        XCTAssertEqual(parsed[0].outboundNode.endpoint.port, 443)
        XCTAssertEqual(parsed[1].outboundNode.endpoint.port, 8443)

        // Multi-protocol v2 catalog: VLESS REALITY Vision + Hysteria2 + VLESS XHTTP TLS,
        // skipping clean non-Xray rows (anytls / tuic) without rejecting the catalog!
        let hy2Row: [String: Any] = [
            "id": "hy2-1",
            "name": "US HY2 · Hysteria2",
            "host": "hy2.example.com",
            "port": 8443,
            "protocol": "hysteria2",
            "server_name": "hy2.example.com",
            "auth": "hy2-secret-pass",
            "up_mbps": 50,
            "down_mbps": 200,
        ]
        let xhttpRow: [String: Any] = [
            "id": "us-xhttp-cf",
            "name": "US-XHTTP-CF · VLESS + XHTTP",
            "host": "cf.example.com",
            "port": 443,
            "protocol": "vless",
            "transport": "xhttp",
            "security": "tls",
            "uuid": Self.sampleUUID1,
            "server_name": "cf.example.com",
            "path": "/xhttp-cf",
            "xhttp_mode": "auto",
        ]
        let anytlsRow: [String: Any] = [
            "id": "anytls-1",
            "name": "US AnyTLS",
            "protocol": "anytls",
        ]
        let tuicRow: [String: Any] = [
            "id": "tuic-1",
            "name": "US TUIC",
            "protocol": "tuic",
        ]
        let mixedData = try JSONSerialization.data(
            withJSONObject: ["data": [validRow1, anytlsRow, hy2Row, tuicRow, xhttpRow]]
        )
        let mixedParsed = try AccessLinkProxyCatalogParser.parse(data: mixedData)
        XCTAssertEqual(mixedParsed.map(\.id), ["node-1", "hy2-1", "us-xhttp-cf"])
        XCTAssertEqual(mixedParsed.map(\.tier), [.primaryDirect, .udpBoost, .cdnFallback])
        XCTAssertEqual(mixedParsed.map(\.protocolKind), [.vlessRealityVision, .hysteria2, .vlessXhttpTls])

        // Duplicate ID rejects entire batch.
        let dupData = try JSONSerialization.data(withJSONObject: ["data": ["items": [validRow1, validRow1]]])
        XCTAssertThrowsError(try AccessLinkProxyCatalogParser.parse(data: dupData))

        // Unexpected field rejects entire batch.
        var injectedRow = validRow2
        injectedRow["binaryPath"] = "/tmp/evil"
        let injectedData = try JSONSerialization.data(withJSONObject: ["data": ["items": [validRow1, injectedRow]]])
        XCTAssertThrowsError(try AccessLinkProxyCatalogParser.parse(data: injectedData))

        // allow_insecure: true rejects entire batch.
        var insecureHy2 = hy2Row
        insecureHy2["allow_insecure"] = true
        let insecureData = try JSONSerialization.data(withJSONObject: ["data": [validRow1, insecureHy2]])
        XCTAssertThrowsError(try AccessLinkProxyCatalogParser.parse(data: insecureData))

        // Path traversal on XHTTP rejects entire batch.
        var badPathXhttp = xhttpRow
        badPathXhttp["path"] = "/ok/../escape"
        let badPathData = try JSONSerialization.data(withJSONObject: ["data": [validRow1, badPathXhttp]])
        XCTAssertThrowsError(try AccessLinkProxyCatalogParser.parse(data: badPathData))

        // Malformed protocol token rejects entire batch.
        var badProtoRow = validRow2
        badProtoRow["protocol"] = "bad!proto"
        let badProtoData = try JSONSerialization.data(withJSONObject: ["data": ["items": [validRow1, badProtoRow]]])
        XCTAssertThrowsError(try AccessLinkProxyCatalogParser.parse(data: badProtoData))
    }

    func testTieredSchedulerCongestionUdpThrottleAndCdnFallback() throws {
        let v1 = try makeNode(id: "vless-1", port: 443, uuid: Self.sampleUUID1)
        let v2 = try makeNode(id: "vless-2", port: 8443, uuid: Self.sampleUUID2)
        let hy = try AccessLinkManagedProxyNode.hysteria2(
            id: "hy-1",
            address: "hy2.example.com",
            port: 8443,
            serverName: "hy2.example.com",
            auth: "hy2-pass"
        )
        let cf = try AccessLinkManagedProxyNode.vlessXhttpTls(
            id: "us-xhttp-cf",
            address: "cf.example.com",
            port: 443,
            userID: Self.sampleUUID1,
            serverName: "cf.example.com",
            path: "/xhttp"
        )

        var scheduler = AccessAccountNodeScheduler()
        // Even if HY2/CF appear earlier in server order, Tier 1 VLESS REALITY is selected first.
        let initT = scheduler.applyCatalog(accountID: "acct-tiered", generation: 1, loading: false, failed: false, nodes: [hy, cf, v1, v2])
        XCTAssertEqual(initT.action, .selectNode)
        XCTAssertEqual(initT.selectedNode?.id, "vless-1")

        // Peak congestion (2 consecutive >= 500ms probes) promotes to Hysteria2.
        XCTAssertEqual(scheduler.recordProbeSuccess(latencyMs: 600).action, .keepActive)
        let promo = scheduler.recordProbeSuccess(latencyMs: 650)
        XCTAssertEqual(promo.action, .promoteToUdpBoost)
        XCTAssertEqual(promo.selectedNode?.id, "hy-1")
        XCTAssertTrue(promo.fenceBeforeStop && promo.retireActiveCore)

        // Slower probe on Hysteria2 detects local UDP throttling and returns to Tier 1.
        let throttled = scheduler.recordProbeSuccess(latencyMs: 800)
        XCTAssertEqual(throttled.action, .fallbackFromUdpThrottle)
        XCTAssertTrue(scheduler.udpThrottledInCurrentNetwork)
        XCTAssertEqual(throttled.selectedNode?.id, "vless-1")

        // Video demand in the same UDP-throttled network must not flap back to Hysteria2.
        scheduler.recordHighBandwidthVideoDemand()
        XCTAssertEqual(scheduler.recordProbeSuccess(latencyMs: 700).action, .keepActive)

        // Network change resets UDP throttling -> video demand + 300ms probe promotes to Hysteria2,
        // and faster 110ms probe keeps Hysteria2 sticky!
        XCTAssertEqual(scheduler.handleNetworkChanged().action, .keepActive)
        XCTAssertFalse(scheduler.udpThrottledInCurrentNetwork)
        scheduler.recordHighBandwidthVideoDemand()
        let videoPromo = scheduler.recordProbeSuccess(latencyMs: 300)
        XCTAssertEqual(videoPromo.action, .promoteToUdpBoost)
        XCTAssertEqual(scheduler.recordProbeSuccess(latencyMs: 110).action, .keepActive)
        XCTAssertEqual(scheduler.activeNode?.id, "hy-1")

        // Exhaust all direct nodes (hy-1 -> vless-1 -> vless-2) -> fall back to Tier 3 US-XHTTP-CF!
        XCTAssertEqual(scheduler.recordCoreUnexpectedExit().selectedNode?.id, "vless-1")
        XCTAssertEqual(scheduler.recordCoreUnexpectedExit().selectedNode?.id, "vless-2")
        let cdn = scheduler.recordCoreUnexpectedExit()
        XCTAssertEqual(cdn.action, .fallbackToCdn)
        XCTAssertEqual(cdn.selectedNode?.id, "us-xhttp-cf")

        // 5 steady healthy CDN probes trigger periodic recovery back to Tier 1.
        for _ in 0..<(AccessAccountNodeScheduler.cdnRecoveryProbeThreshold - 1) {
            XCTAssertEqual(scheduler.recordProbeSuccess(latencyMs: 180).action, .keepActive)
        }
        let recover = scheduler.recordProbeSuccess(latencyMs: 180)
        XCTAssertEqual(recover.action, .recoverToPrimaryDirect)
        XCTAssertEqual(recover.selectedNode?.id, "vless-1")

        // Failed direct recovery returns directly to US-XHTTP-CF.
        _ = scheduler.recordCoreUnexpectedExit() // vless-2
        let backToCdn = scheduler.recordCoreUnexpectedExit()
        XCTAssertEqual(backToCdn.action, .fallbackToCdn)
        XCTAssertEqual(backToCdn.selectedNode?.id, "us-xhttp-cf")

        // Network change on CDN triggers immediate recovery to Tier 1.
        let netRecover = scheduler.handleNetworkChanged()
        XCTAssertEqual(netRecover.action, .recoverToPrimaryDirect)
        XCTAssertEqual(netRecover.selectedNode?.id, "vless-1")

        // Video host classification helper.
        XCTAssertTrue(AccessAccountNodeScheduler.isHighBandwidthVideoHost("www.youtube.com"))
        XCTAssertTrue(AccessAccountNodeScheduler.isHighBandwidthVideoHost("bilibili.com"))
        XCTAssertFalse(AccessAccountNodeScheduler.isHighBandwidthVideoHost("notyoutube.com"))
    }

    func testHiddenNodeSchedulerServerOrderStickyReorderAndFailover() throws {
        let n1 = try makeNode(id: "node-1", port: 443, uuid: Self.sampleUUID1)
        let n2 = try makeNode(id: "node-2", port: 8443, uuid: Self.sampleUUID2)
        var scheduler = AccessAccountNodeScheduler()

        // 1. Initial catalog picks first node in server order.
        let t1 = scheduler.applyCatalog(accountID: "acct-1", generation: 1, loading: false, failed: false, nodes: [n1, n2])
        XCTAssertEqual(t1.action, .selectNode)
        XCTAssertEqual(t1.selectedNode?.id, "node-1")
        XCTAssertFalse(t1.fenceBeforeStop)

        // 2. Reordering catalog keeps sticky active node while id & parameters match.
        let t2 = scheduler.applyCatalog(accountID: "acct-1", generation: 2, loading: false, failed: false, nodes: [n2, n1])
        XCTAssertEqual(t2.action, .keepActive)
        XCTAssertEqual(scheduler.activeNode?.id, "node-1")

        // 3. Single probe failure keeps active; second consecutive failure fences & fails over to node-2.
        let f1 = scheduler.recordProbeFailure()
        XCTAssertEqual(f1.action, .keepActive)
        XCTAssertEqual(scheduler.activeNode?.id, "node-1")

        let f2 = scheduler.recordProbeFailure()
        XCTAssertEqual(f2.action, .selectNode)
        XCTAssertTrue(f2.fenceBeforeStop)
        XCTAssertTrue(f2.retireActiveCore)
        XCTAssertEqual(f2.selectedNode?.id, "node-2")

        // 4. Unexpected core exit on node-2 when node-1 already faulted -> allNodesUnavailable (fail-closed).
        let crash = scheduler.recordCoreUnexpectedExit()
        XCTAssertEqual(crash.action, .retireToUnavailable)
        XCTAssertEqual(crash.state, .allNodesUnavailable)
        XCTAssertTrue(crash.fenceBeforeStop)

        // 5. Fresh user demand cycle resets fault markers and re-selects server-first node (n2 in latest catalog).
        let retry = scheduler.beginDemandCycle()
        XCTAssertEqual(retry.action, .selectNode)
        XCTAssertEqual(retry.selectedNode?.id, "node-2")

        // 6. Rotating active node's wire parameters immediately fences & retires old core.
        let n2Rotated = try makeNode(id: "node-2", port: 9443, uuid: Self.sampleUUID2)
        let rotated = scheduler.applyCatalog(accountID: "acct-1", generation: 3, loading: false, failed: false, nodes: [n2Rotated, n1])
        XCTAssertEqual(rotated.action, .selectNode)
        XCTAssertTrue(rotated.fenceBeforeStop)
        XCTAssertTrue(rotated.retireActiveCore)
    }

    func testSignOutAndAccountSwitchPurgeAccountState() throws {
        let n1 = try makeNode(id: "node-1", port: 443)
        var scheduler = AccessAccountNodeScheduler()
        _ = scheduler.applyCatalog(accountID: "acct-alpha", generation: 1, loading: false, failed: false, nodes: [n1])

        let switched = scheduler.applyCatalog(accountID: "acct-beta", generation: 1, loading: false, failed: false, nodes: [n1])
        XCTAssertTrue(switched.purgeAccountState)
        XCTAssertEqual(switched.previousAccountID, "acct-alpha")
        XCTAssertTrue(switched.fenceBeforeStop)

        let signedOut = scheduler.applyCatalog(accountID: "", generation: 2, loading: false, failed: false, nodes: [])
        XCTAssertEqual(signedOut.action, .revokeSession)
        XCTAssertTrue(signedOut.purgeAccountState)
        XCTAssertEqual(signedOut.previousAccountID, "acct-beta")
        XCTAssertNil(scheduler.activeNode)
    }

    func testGcsaRulesSha256VerificationAndDualSourceEvaluatorPrecedence() throws {
        let body = Data("+gcsa-proxy.example.com\n-google.com\n!exact-direct.example.com\n=exact-proxy.example.com\n".utf8)
        let digest = SHA256.hash(data: body).map { String(format: "%02x", $0) }.joined()

        XCTAssertThrowsError(try AccessGcsaPortalRuleSet.parse(data: body, versionHeader: "v1-" + String(repeating: "0", count: 64)))
        let rules = try AccessGcsaPortalRuleSet.parse(data: body, versionHeader: "v1-\(digest)")
        XCTAssertEqual(rules.totalEntryCount, 4)

        // GCSA DIRECT (-google.com) overrides Community PROXY (google.com).
        XCTAssertEqual(
            AccessAccountDualSourceRuleEvaluator.evaluate(
                mode: .smart,
                isPrivateScope: false,
                host: "www.google.com",
                portalHost: "link.gcsa.com",
                perSiteChoice: nil,
                hasReadyAccountNode: true,
                isAccountSignedIn: true,
                communityRulesEnabled: true,
                communityDirectMatch: false,
                communityCrossRegionProxyMatch: true,
                gcsaRulesEnabled: true,
                gcsaRules: rules
            ),
            .direct
        )

        // Signed-out user immediately loses GCSA rules.
        XCTAssertEqual(
            AccessAccountDualSourceRuleEvaluator.evaluate(
                mode: .smart,
                isPrivateScope: false,
                host: "api.gcsa-proxy.example.com",
                portalHost: "link.gcsa.com",
                perSiteChoice: nil,
                hasReadyAccountNode: false,
                isAccountSignedIn: false,
                communityRulesEnabled: true,
                communityDirectMatch: false,
                communityCrossRegionProxyMatch: false,
                gcsaRulesEnabled: true,
                gcsaRules: rules
            ),
            .direct
        )

        // Global mode is DEV/Alpha only: fails closed when unauthenticated on Alpha,
        // while Beta/Release unconditionally ignore Global and fall back to Manual direct.
        XCTAssertEqual(
            AccessAccountDualSourceRuleEvaluator.evaluate(
                mode: .global,
                isPrivateScope: false,
                host: "news.example.com",
                portalHost: "link.gcsa.com",
                perSiteChoice: nil,
                hasReadyAccountNode: false,
                isAccountSignedIn: false,
                communityRulesEnabled: true,
                communityDirectMatch: false,
                communityCrossRegionProxyMatch: false,
                gcsaRulesEnabled: false,
                gcsaRules: nil,
                channel: .alpha
            ),
            .failClosedNeedsManualSwitch
        )
        XCTAssertEqual(
            AccessAccountDualSourceRuleEvaluator.evaluate(
                mode: .global,
                isPrivateScope: false,
                host: "news.example.com",
                portalHost: "link.gcsa.com",
                perSiteChoice: nil,
                hasReadyAccountNode: true,
                isAccountSignedIn: true,
                communityRulesEnabled: true,
                communityDirectMatch: false,
                communityCrossRegionProxyMatch: false,
                gcsaRulesEnabled: false,
                gcsaRules: nil,
                channel: .beta
            ),
            .direct
        )
        for bypass in ["link.gcsa.com", "ip.gcsa.com", "ip.erjinyi.com", "127.0.0.1", "192.168.1.1"] {
            XCTAssertEqual(
                AccessAccountDualSourceRuleEvaluator.evaluate(
                    mode: .global,
                    isPrivateScope: false,
                    host: bypass,
                    portalHost: "link.gcsa.com",
                    perSiteChoice: nil,
                    hasReadyAccountNode: false,
                    isAccountSignedIn: false,
                    communityRulesEnabled: true,
                    communityDirectMatch: false,
                    communityCrossRegionProxyMatch: false,
                    gcsaRulesEnabled: false,
                    gcsaRules: nil,
                    channel: .alpha
                ),
                .direct,
                bypass
            )
        }
        XCTAssertEqual(
            AccessAccountDualSourceRuleEvaluator.evaluate(
                mode: .global,
                isPrivateScope: true,
                host: "news.example.com",
                portalHost: "link.gcsa.com",
                perSiteChoice: nil,
                hasReadyAccountNode: true,
                isAccountSignedIn: true,
                communityRulesEnabled: true,
                communityDirectMatch: false,
                communityCrossRegionProxyMatch: false,
                gcsaRulesEnabled: false,
                gcsaRules: nil,
                channel: .alpha
            ),
            .direct
        )
    }

    func testLivePortalPrincipalSessionAndDirectArrayCatalogContract() throws {
        // 1. Live Windows/macOS /api/v1/auth/session schema: { data: { principal, csrf_token } }
        let liveSessionJSON = """
        {
          "data": {
            "principal": {
              "kind": "user",
              "id": "usr_live_1",
              "email": "live@gcsa.test",
              "display_name": "Live Tester"
            },
            "csrf_token": "csrf_abc_123"
          }
        }
        """
        let snap = try AccessLinkPortalSessionSnapshot.parse(data: Data(liveSessionJSON.utf8))
        XCTAssertTrue(snap.authenticated)
        XCTAssertEqual(snap.accountID, "usr_live_1")
        XCTAssertEqual(snap.displayName, "Live Tester")
        XCTAssertEqual(snap.csrfToken, "csrf_abc_123")

        let nullPrincipal = try AccessLinkPortalSessionSnapshot.parse(data: Data(#"{"data":{"principal":null}}"#.utf8))
        XCTAssertFalse(nullPrincipal.authenticated)

        // 1b. Live /api/v1/me/subscription schema: state="ready", total_bytes / up_bytes / down_bytes integers.
        let liveSubJSON = """
        {
          "data": {
            "state": "ready",
            "current_period": {
              "plan_name": "DEMO",
              "end_at": "2027-01-09T03:18:11.282716Z",
              "total_bytes": 1073741824000,
              "up_bytes": 104857600,
              "down_bytes": 209715200
            }
          }
        }
        """
        let liveSub = try AccessLinkSubscriptionSummary.parse(data: Data(liveSubJSON.utf8))
        XCTAssertEqual(liveSub.state, .active)
        XCTAssertEqual(liveSub.planName, "DEMO")
        XCTAssertTrue(liveSub.hasValidTrafficFields)
        XCTAssertEqual(liveSub.quotaBytes, "1073741824000")
        XCTAssertEqual(liveSub.usedBytes, "314572800")
        XCTAssertEqual(liveSub.remainingBytes, "1073427251200")
        XCTAssertEqual(liveSub.usedBytesDisplay, "300.00 MiB")
        XCTAssertEqual(liveSub.remainingBytesDisplay, "999.70 GiB")

        let noPeriodJSON = #"{"data":{"state":"no_period"}}"#
        let noPeriod = try AccessLinkSubscriptionSummary.parse(data: Data(noPeriodJSON.utf8))
        XCTAssertEqual(noPeriod.state, .notSubscribed)
        XCTAssertEqual(noPeriod.usedBytesDisplay, "—")

        let invalidDirJSON = #"{"data":{"state":"ready","current_period":{"plan_name":"DEMO","total_bytes":1000,"up_bytes":-1,"down_bytes":0}}}"#
        let invalidDir = try AccessLinkSubscriptionSummary.parse(data: Data(invalidDirJSON.utf8))
        XCTAssertFalse(invalidDir.hasValidTrafficFields)
        XCTAssertEqual(invalidDir.usedBytesDisplay, "—")
        XCTAssertNil(nullPrincipal.accountID)

        // 2. Live /api/v1/me/browser-proxies schema: top-level array under "data",
        //    includes "name" (stripped/unexposed), allows omitted protocol/transport/security/flow,
        //    and empty short_id "".
        let liveRow: [String: Any] = [
            "id": "sg01",
            "name": "SG01 · VLESS + REALITY + Vision",
            "host": "198.51.100.77",
            "port": 443,
            "server_name": "reality.example.com",
            "public_key": Self.samplePublicKey,
            "short_id": "",
            "uuid": Self.sampleUUID1,
        ]
        let catalogData = try JSONSerialization.data(withJSONObject: ["data": [liveRow]])
        let catalog = try AccessLinkProxyCatalogParser.parse(data: catalogData)
        XCTAssertEqual(catalog.count, 1)
        XCTAssertEqual(catalog[0].id, "sg01")
        XCTAssertEqual(catalog[0].realityParameters?.shortID, "")

        // Reject odd-length short_id or control chars in name.
        var badShortID = liveRow
        badShortID["short_id"] = "abc"
        XCTAssertThrowsError(try AccessLinkProxyCatalogParser.parse(
            data: try JSONSerialization.data(withJSONObject: ["data": [badShortID]])
        ))

        var badName = liveRow
        badName["name"] = "bad\u{07}name"
        XCTAssertThrowsError(try AccessLinkProxyCatalogParser.parse(
            data: try JSONSerialization.data(withJSONObject: ["data": [badName]])
        ))
    }
}
