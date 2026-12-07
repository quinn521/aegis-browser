// Copyright 2026 GCSA
#include "components/aegis_access/access_link_portal_contract.h"

#include <cstdlib>
#include <iostream>
#include <string>

namespace {

int g_failures = 0;

void Expect(bool condition, const char* message) {
  if (!condition) {
    ++g_failures;
    std::cerr << "FAIL: " << message << '\n';
  }
}

aegis_access::PortalProxyNodeInput ValidNodeSample() {
  return aegis_access::PortalProxyNodeInput{
      .id = "hk01",
      .name = "Hong Kong 01 · VLESS + REALITY + Vision",
      .host = "edge-hk01.example.net",
      .port = 443,
      .server_name = "sni.example.net",
      .public_key = "0123456789abcdefghijklmnopqrstuvwxyzABCDE_-",
      .has_short_id = true,
      .short_id = "0a1b2c3d",
      .uuid = "550e8400-e29b-41d4-a716-446655440000",
  };
}

void TestSubscriptionUsageValidation() {
  // Exact 64-bit / > 2^53 arithmetic.
  const auto valid = aegis_access::ValidatePortalSubscriptionUsage(
      "9007199254741037", "9007199254740997", "40", "2026-12-08T01:30:00Z");
  Expect(valid.has_value(), "valid large decimal counters must succeed");
  if (valid) {
    Expect(valid->quota_bytes == "9007199254741037", "quota preserved");
    Expect(valid->used_bytes == "9007199254740997", "used preserved");
    Expect(valid->remaining_bytes == "40", "remaining preserved");
    Expect(valid->usage_measured_at == "2026-12-08T01:30:00Z",
           "measured timestamp preserved");
  }

  // Overage clamps remaining to "0".
  const auto exhausted = aegis_access::ValidatePortalSubscriptionUsage(
      "107374182400", "107374182999", "0");
  Expect(exhausted.has_value(), "exhausted overage with remaining 0 succeeds");

  // Missing, non-canonical, or inconsistent remaining must fail closed (omitted).
  Expect(!aegis_access::ValidatePortalSubscriptionUsage(
              std::nullopt, "0", "0")
              .has_value(),
         "missing quota rejected");
  Expect(!aegis_access::ValidatePortalSubscriptionUsage(
              "100", "20", "79")
              .has_value(),
         "inconsistent remaining rejected");
  Expect(!aegis_access::ValidatePortalSubscriptionUsage(
              "0100", "20", "80")
              .has_value(),
         "leading zero rejected");
  Expect(!aegis_access::ValidatePortalSubscriptionUsage(
              "100", "-1", "101")
              .has_value(),
         "negative number rejected");
  Expect(!aegis_access::ValidatePortalSubscriptionUsage(
              "100", "20", "80", "2026-12-08\nmalicious")
              .has_value(),
         "control char in measured timestamp rejected");
}

void TestNodeAndCatalogValidation() {
  const auto base = ValidNodeSample();
  const auto parsed = aegis_access::ValidatePortalProxyNode(base);
  Expect(parsed.has_value(), "valid node sample must parse");
  if (parsed) {
    Expect(parsed->node_id == "@node:hk01", "prefixed node_id");
    Expect(parsed->display_name == "Hong Kong 01",
           "strips VLESS + REALITY + Vision suffix");
    Expect(parsed->outbound_json.find("\"protocol\":\"vless\"") !=
               std::string::npos,
           "produces vless outbound");
    Expect(parsed->outbound_json.find("\"flow\":\"xtls-rprx-vision\"") !=
               std::string::npos,
           "produces xtls-rprx-vision flow");
    Expect(parsed->outbound_json.find("Hong Kong") == std::string::npos,
           "display name never enters Xray config JSON");
  }

  // Injection / malformed field tests.
  auto bad_host = base;
  bad_host.host = "edge.example.net\",\"inbounds\":[{}]";
  Expect(!aegis_access::ValidatePortalProxyNode(bad_host).has_value(),
         "JSON injection in host rejected");

  auto bad_id = base;
  bad_id.id = "../etc";
  Expect(!aegis_access::ValidatePortalProxyNode(bad_id).has_value(),
         "non-alphanumeric id rejected");

  auto bad_sid = base;
  bad_sid.short_id = "abc";  // odd hex length
  Expect(!aegis_access::ValidatePortalProxyNode(bad_sid).has_value(),
         "odd short_id rejected");

  auto missing_sid = base;
  missing_sid.has_short_id = false;
  Expect(!aegis_access::ValidatePortalProxyNode(missing_sid).has_value(),
         "missing short_id field rejected");

  auto second = base;
  second.id = "sg02";
  second.name = "Singapore 02";
  second.host = "2001:db8::1";
  const auto catalog =
      aegis_access::ValidatePortalProxyCatalog({base, second});
  Expect(catalog.has_value() && catalog->size() == 2,
         "ordered valid catalog succeeds");
  if (catalog) {
    Expect((*catalog)[0].node_id == "@node:hk01" &&
               (*catalog)[1].node_id == "@node:sg02",
           "preserves server order");
  }

  // Duplicate ID or one bad row must reject the entire catalog!
  Expect(!aegis_access::ValidatePortalProxyCatalog({base, base}).has_value(),
         "duplicate node id rejects entire catalog");
  Expect(!aegis_access::ValidatePortalProxyCatalog({base, bad_host}).has_value(),
         "any invalid row rejects entire catalog");
  const auto empty_catalog = aegis_access::ValidatePortalProxyCatalog({});
  Expect(empty_catalog.has_value() && empty_catalog->empty(),
         "empty catalog is valid (no active nodes)");
}

}  // namespace

int main() {
  TestSubscriptionUsageValidation();
  TestNodeAndCatalogValidation();
  return g_failures == 0 ? EXIT_SUCCESS : EXIT_FAILURE;
}
