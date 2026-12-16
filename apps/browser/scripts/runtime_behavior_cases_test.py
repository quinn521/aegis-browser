#!/usr/bin/env python3
"""Contract checks for shared 3-platform Access runtime behavior cases and binding schema."""
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "fixtures/access/runtime-behavior-cases.json"
CPP_HEADER = ROOT / "apps/browser/overlay/components/aegis_access/access_route_types.h"
SWIFT_GROUP = ROOT / "apps/ios/AccessKit/AccessSiteRuleGroup.swift"


class RuntimeBehaviorCasesTests(unittest.TestCase):
    def test_fixture_covers_all_canonical_scenarios(self):
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(data["schemaVersion"], 1)
        self.assertEqual(
            data["bindingContract"],
            {"contractVersion": 1, "admittedCoreIds": ["xray"]},
        )
        self.assertEqual(data["platforms"], ["macos", "ios", "android"])

        cases = data["cases"]
        ids = [case["id"] for case in cases]
        self.assertEqual(len(ids), len(set(ids)))

        required_categories = {
            "normal_protection",
            "explicit_direct",
            "missing_subscription",
            "account_switch",
            "quota_exhausted",
            "cold_start_restore",
            "private_isolation",
            "late_callback",
            "no_write_replay",
            "unknown_binding_schema",
            "fixed_https_channel_lockdown",
            "fixed_port_serial_switch",
            "loopback_caller_auth",
            "hidden_node_failover",
            "catalog_node_revocation_or_rotation",
            "automatic_dual_source_direct_precedence",
            "automatic_gcsa_signout_cutoff",
            "global_unauthenticated_fail_closed",
            "dev_alpha_categories_and_custom_import_precedence",
            "beta_channel_categories_and_custom_import_lockdown",
        }
        self.assertEqual({case["category"] for case in cases}, required_categories)

        required_fields = {
            "id",
            "category",
            "channel",
            "profileScope",
            "site",
            "binding",
            "authorization",
            "expectedSelection",
            "dispatchGate",
            "revocationAction",
            "expectedOriginReceipt",
        }
        for case in cases:
            self.assertTrue(required_fields.issubset(case.keys()), case["id"])
            self.assertIn(case["channel"], {"dev", "alpha", "beta", "release"})
            self.assertIn(case["profileScope"], {"ordinary", "private"})
            binding = case["binding"]
            self.assertIsInstance(binding["contractVersion"], int)
            self.assertGreater(binding["contractVersion"], 0)
            self.assertTrue(binding["coreId"])
            self.assertIn(binding["intent"], {"proxy", "direct"})

        by_category = {case["category"]: case for case in cases}
        for fail_closed in (
            "missing_subscription",
            "quota_exhausted",
            "unknown_binding_schema",
            "fixed_https_channel_lockdown",
            "global_unauthenticated_fail_closed",
        ):
            self.assertIn(
                "zero_direct",
                by_category[fail_closed]["expectedOriginReceipt"],
                fail_closed,
            )

    def test_binding_contract_constants_align_across_cpp_and_swift(self):
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        version = data["bindingContract"]["contractVersion"]
        core_id = data["bindingContract"]["admittedCoreIds"][0]

        cpp = CPP_HEADER.read_text(encoding="utf-8")
        self.assertRegex(
            cpp,
            rf"kCurrentSiteBindingContractVersion\s*=\s*{version}\s*;",
        )
        self.assertRegex(
            cpp,
            rf'kDefaultSiteBindingCoreId\s*=\s*"{re.escape(core_id)}"\s*;',
        )

        swift = SWIFT_GROUP.read_text(encoding="utf-8")
        self.assertRegex(
            swift,
            rf"static let currentVersion:\s*UInt32\s*=\s*{version}\b",
        )
        self.assertRegex(
            swift,
            rf'static let defaultCoreID\s*=\s*"{re.escape(core_id)}"',
        )


if __name__ == "__main__":
    unittest.main()
