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
        XCTAssertEqual(parsed[0].parameters.port, 443)
        XCTAssertEqual(parsed[1].parameters.port, 8443)

        // Duplicate ID rejects entire batch.
        let dupData = try JSONSerialization.data(withJSONObject: ["data": ["items": [validRow1, validRow1]]])
        XCTAssertThrowsError(try AccessLinkProxyCatalogParser.parse(data: dupData))

        // Unexpected field rejects entire batch.
        var injectedRow = validRow2
        injectedRow["binaryPath"] = "/tmp/evil"
        let injectedData = try JSONSerialization.data(withJSONObject: ["data": ["items": [validRow1, injectedRow]]])
        XCTAssertThrowsError(try AccessLinkProxyCatalogParser.parse(data: injectedData))

        // Non-admitted protocol rejects entire batch.
        var badProtoRow = validRow2
        badProtoRow["protocol"] = "trojan"
        let badProtoData = try JSONSerialization.data(withJSONObject: ["data": ["items": [validRow1, badProtoRow]]])
        XCTAssertThrowsError(try AccessLinkProxyCatalogParser.parse(data: badProtoData))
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
        XCTAssertEqual(catalog[0].parameters.shortID, "")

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
