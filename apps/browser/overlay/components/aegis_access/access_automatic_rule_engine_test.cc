// Copyright 2026 GCSA
#include "components/aegis_access/access_automatic_rule_engine.h"

#include <cstdint>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <set>
#include <string>
#include <vector>

namespace {

void Require(bool condition, const char* message) {
  if (!condition) {
    std::cerr << "FAIL: " << message << "\n";
    std::exit(1);
  }
}

void TestNetworkRegionApiContract() {
  using aegis_access::NetworkRegion;
  using aegis_access::NetworkRegionEndpointHost;
  using aegis_access::ParseNetworkRegionApiResponse;

  Require(NetworkRegionEndpointHost(/*is_dev_or_alpha=*/true) ==
              "ip.erjinyi.com",
          "DEV/Alpha must query ip.erjinyi.com");
  Require(NetworkRegionEndpointHost(/*is_dev_or_alpha=*/false) == "ip.gcsa.com",
          "Beta must query ip.gcsa.com");

  const auto cn = ParseNetworkRegionApiResponse(
      R"({"code":0,"data":{"ok":true,"location":{"country_code":"CN","normalized_country_code":"CN"},"geo_consistency":{"location_country":"CN"}}})");
  Require(cn.ok && cn.region == NetworkRegion::kMainlandChina &&
              cn.country_code == "CN",
          "Mainland China response must resolve to kMainlandChina");

  const auto sg = ParseNetworkRegionApiResponse(
      R"({"code":0,"data":{"ok":true,"location":{"country_code":"SG","normalized_country_code":"SG"}}})");
  Require(sg.ok && sg.region == NetworkRegion::kOutsideMainlandChina &&
              sg.country_code == "SG",
          "Singapore response must resolve to kOutsideMainlandChina");

  // Consistency mismatch fails closed to unknown.
  const auto mismatch = ParseNetworkRegionApiResponse(
      R"({"code":0,"data":{"ok":true,"location":{"normalized_country_code":"CN"},"geo_consistency":{"location_country":"HK"}}})");
  Require(!mismatch.ok && mismatch.region == NetworkRegion::kUnknown,
          "Mismatched normalized vs geo_consistency must fail closed");

  // Unnormalized raw CN without normalized/consistency fails closed (iOS parity).
  const auto unnormalized_cn = ParseNetworkRegionApiResponse(
      R"({"code":0,"data":{"ok":true,"location":{"country_code":"CN"}}})");
  Require(!unnormalized_cn.ok,
          "Raw CN without normalized or consistency field must fail closed");
}

void TestBundledGeoSiteAndCrossRegionRouting() {
  using aegis_access::AutomaticHostRouteDecision;
  using aegis_access::BundledCommunityGeoSiteSnapshot;
  using aegis_access::EvaluateAutomaticHostRoute;
  using aegis_access::MergeAutomaticRuleSources;
  using aegis_access::NetworkRegion;

  const auto& bundled = BundledCommunityGeoSiteSnapshot();
  Require(bundled.tag == "20261128011702", "bundled GeoSite tag must match");
  Require(bundled.mainland_to_overseas.proxy_domains.size() > 4000,
          "bundled overseas domains must contain GFWLIST-CN inventory");
  Require(bundled.overseas_to_mainland.proxy_domains.size() == 22,
          "bundled Mainland China domains must contain DOUBAN + MEITUAN");

  // In Mainland China: cross-region overseas hits accelerate, same-region
  // Mainland China sites and GFWLIST-CN-EXCLUDE stay direct.
  const auto in_cn = MergeAutomaticRuleSources(
      NetworkRegion::kMainlandChina, /*community_enabled=*/true, bundled,
      /*gcsa_enabled=*/false, /*signed_in=*/false, nullptr, {},
      "link.gcsa.com");
  Require(!in_cn.link_v1_serialized_rule.empty(),
          "Mainland China automatic rule snapshot must serialize");
  Require(EvaluateAutomaticHostRoute("zh.wikipedia.org", "link.gcsa.com", {},
                                     in_cn) ==
              AutomaticHostRouteDecision::kProxyRule,
          "Wikipedia must accelerate in Mainland China");
  Require(EvaluateAutomaticHostRoute("douban.com", "link.gcsa.com", {},
                                     in_cn) ==
              AutomaticHostRouteDecision::kDirectUnmatched,
          "Douban must stay direct in Mainland China");
  Require(EvaluateAutomaticHostRoute("cdn.ampproject.org", "link.gcsa.com", {},
                                     in_cn) ==
              AutomaticHostRouteDecision::kDirectRule,
          "GFWLIST-CN-EXCLUDE host must stay direct in Mainland China");

  // Outside Mainland China: cross-region Mainland China sites accelerate,
  // same-region overseas sites stay direct.
  const auto outside_cn = MergeAutomaticRuleSources(
      NetworkRegion::kOutsideMainlandChina, /*community_enabled=*/true, bundled,
      /*gcsa_enabled=*/false, /*signed_in=*/false, nullptr, {},
      "link.gcsa.com");
  Require(EvaluateAutomaticHostRoute("www.douban.com", "link.gcsa.com", {},
                                     outside_cn) ==
              AutomaticHostRouteDecision::kProxyRule,
          "Douban must accelerate outside Mainland China");
  Require(EvaluateAutomaticHostRoute("meituan.com", "link.gcsa.com", {},
                                     outside_cn) ==
              AutomaticHostRouteDecision::kProxyRule,
          "Meituan must accelerate outside Mainland China");
  Require(EvaluateAutomaticHostRoute("zh.wikipedia.org", "link.gcsa.com", {},
                                     outside_cn) ==
              AutomaticHostRouteDecision::kDirectUnmatched,
          "Wikipedia must stay direct outside Mainland China");
}

void TestDualSourcePrecedenceAndGcsaDigestAndSignOutGate() {
  using aegis_access::AutomaticHostRouteDecision;
  using aegis_access::BundledCommunityGeoSiteSnapshot;
  using aegis_access::EvaluateAutomaticHostRoute;
  using aegis_access::MergeAutomaticRuleSources;
  using aegis_access::NetworkRegion;
  using aegis_access::ParseAndVerifyGcsaPortalRules;

  // Precomputed SHA-256 of:
  // "+gcsa-only.org\n-wikipedia.org\n=exact.gcsa.net\n!api.gcsa-only.org\n"
  const std::string body =
      "+gcsa-only.org\n-wikipedia.org\n=exact.gcsa.net\n!api.gcsa-only.org\n";
  const std::string digest =
      "93cffbfff3bbfea212682e2193928e04b8909130a15d8f34e4fa421f01ef24d7";

  // Tampered digest must reject whole batch.
  Require(!ParseAndVerifyGcsaPortalRules(
               "v1-0000000000000000000000000000000000000000000000000000000000000000",
               body, digest)
               .has_value(),
          "mismatched v1-<sha256> header must reject GCSA rules");

  const auto gcsa = ParseAndVerifyGcsaPortalRules(
      "v1-" + digest, body, digest, "2026-12-08T00:00:00Z");
  Require(gcsa.has_value() && gcsa->rules.TotalEntryCount() == 4,
          "valid GCSA rule batch must parse all 4 entries");

  // Precedence while signed in:
  // 1) Portal & region probe endpoints always direct
  // 2) Per-site "使用原有连接" overrides GCSA/Community PROXY
  // 3) GCSA DIRECT (-wikipedia.org, !api.gcsa-only.org) overrides Community/GCSA PROXY
  // 4) GCSA PROXY (+gcsa-only.org, =exact.gcsa.net) merges with Community PROXY
  const std::set<std::string> orig_sites = {"orig.gcsa-only.org"};
  const auto merged = MergeAutomaticRuleSources(
      NetworkRegion::kMainlandChina, /*community_enabled=*/true,
      BundledCommunityGeoSiteSnapshot(), /*gcsa_enabled=*/true,
      /*signed_in=*/true, &*gcsa, orig_sites, "link.gcsa.com");

  Require(EvaluateAutomaticHostRoute("auth.link.gcsa.com", "link.gcsa.com",
                                     orig_sites, merged) ==
              AutomaticHostRouteDecision::kDirectMandatoryBypass,
          "portal subdomain must always bypass automatic proxy");
  Require(EvaluateAutomaticHostRoute("ip.gcsa.com", "link.gcsa.com",
                                     orig_sites, merged) ==
              AutomaticHostRouteDecision::kDirectMandatoryBypass,
          "region detection host must always bypass automatic proxy");
  Require(EvaluateAutomaticHostRoute("orig.gcsa-only.org", "link.gcsa.com",
                                     orig_sites, merged) ==
              AutomaticHostRouteDecision::kDirectPerSiteOriginal,
          "per-site original connection must override GCSA proxy");
  Require(EvaluateAutomaticHostRoute("zh.wikipedia.org", "link.gcsa.com",
                                     orig_sites, merged) ==
              AutomaticHostRouteDecision::kDirectRule,
          "GCSA DIRECT rule must override Community PROXY rule");
  Require(EvaluateAutomaticHostRoute("api.gcsa-only.org", "link.gcsa.com",
                                     orig_sites, merged) ==
              AutomaticHostRouteDecision::kDirectRule,
          "exact DIRECT rule must override suffix PROXY rule");
  Require(EvaluateAutomaticHostRoute("app.gcsa-only.org", "link.gcsa.com",
                                     orig_sites, merged) ==
              AutomaticHostRouteDecision::kProxyRule,
          "GCSA suffix PROXY rule must accelerate matching subdomain");

  // Signed-out gate: GCSA rules must be excluded immediately when signed_in=false!
  const auto signed_out_merged = MergeAutomaticRuleSources(
      NetworkRegion::kMainlandChina, /*community_enabled=*/true,
      BundledCommunityGeoSiteSnapshot(), /*gcsa_enabled=*/true,
      /*signed_in=*/false, &*gcsa, {}, "link.gcsa.com");
  Require(signed_out_merged.active_gcsa_entries == 0,
          "signed-out profile must ignore GCSA rules");
  Require(EvaluateAutomaticHostRoute("app.gcsa-only.org", "link.gcsa.com", {},
                                     signed_out_merged) ==
              AutomaticHostRouteDecision::kDirectUnmatched,
          "GCSA-only domain must not match after sign-out");
}

void AppendVarint(std::vector<uint8_t>* out, uint64_t val) {
  while (val >= 0x80) {
    out->push_back(static_cast<uint8_t>((val & 0x7f) | 0x80));
    val >>= 7;
  }
  out->push_back(static_cast<uint8_t>(val));
}

void AppendLengthDelimited(std::vector<uint8_t>* out,
                           uint64_t field_no,
                           const std::vector<uint8_t>& payload) {
  AppendVarint(out, (field_no << 3) | 2);
  AppendVarint(out, payload.size());
  out->insert(out->end(), payload.begin(), payload.end());
}

std::vector<uint8_t> EncodeGeoRule(uint64_t kind, std::string_view host) {
  std::vector<uint8_t> msg;
  AppendVarint(&msg, (1 << 3) | 0);
  AppendVarint(&msg, kind);
  std::vector<uint8_t> str_bytes(host.begin(), host.end());
  AppendLengthDelimited(&msg, 2, str_bytes);
  return msg;
}

std::vector<uint8_t> EncodeGeoGroup(
    std::string_view name,
    const std::vector<std::pair<uint64_t, std::string_view>>& rules) {
  std::vector<uint8_t> group;
  std::vector<uint8_t> name_bytes(name.begin(), name.end());
  AppendLengthDelimited(&group, 1, name_bytes);
  for (const auto& [kind, host] : rules) {
    AppendLengthDelimited(&group, 2, EncodeGeoRule(kind, host));
  }
  return group;
}

void TestGeoSiteProtobufWireDecoderAndMonotonicReleaseGuard() {
  using aegis_access::DecodeOfficialGeoSiteDatabase;
  using aegis_access::IsValidGeoSiteReleaseSuccessor;
  using aegis_access::ValidateGeoSiteChecksumFile;

  const std::string sha =
      "ff32ecaf4a8c1d010fe89e1228fdd77f5f4d8e540ee0160b853cb13d6c2423a2";
  Require(ValidateGeoSiteChecksumFile(sha + "  geosite.dat\n", sha),
          "valid geosite.dat.sha256sum must pass");
  Require(!ValidateGeoSiteChecksumFile(sha + "  wrong.dat\n", sha),
          "wrong filename in sha256sum must fail");
  Require(IsValidGeoSiteReleaseSuccessor("20261201010101", "20261128011702"),
          "newer GeoSite release tag must succeed");
  Require(!IsValidGeoSiteReleaseSuccessor("20261120000000", "20261128011702"),
          "older GeoSite release tag rollback must fail");

  std::vector<uint8_t> db;
  AppendLengthDelimited(
      &db, 1,
      EncodeGeoGroup("GFWLIST-CN",
                     {{2, "wikipedia.org"}, {3, "api.openai.com"}}));
  AppendLengthDelimited(
      &db, 1, EncodeGeoGroup("GFWLIST-CN-EXCLUDE", {{2, "cdn.ampproject.org"}}));
  AppendLengthDelimited(&db, 1,
                        EncodeGeoGroup("DOUBAN", {{2, "douban.com"}}));

  const auto decoded = DecodeOfficialGeoSiteDatabase(
      db, "20261201010101", "2026-12-01T01:02:00Z", sha);
  Require(decoded.has_value(), "synthetic geosite.dat protobuf must decode");
  Require(decoded->mainland_to_overseas.proxy_domains.size() == 1 &&
              decoded->mainland_to_overseas.proxy_domains[0] == "wikipedia.org",
          "decoded GFWLIST-CN domain must match");
  Require(decoded->mainland_to_overseas.exact_proxy_hosts.size() == 1 &&
              decoded->mainland_to_overseas.exact_proxy_hosts[0] ==
                  "api.openai.com",
          "decoded GFWLIST-CN full host must match");
  Require(decoded->mainland_to_overseas.direct_domains.size() == 1 &&
              decoded->mainland_to_overseas.direct_domains[0] ==
                  "cdn.ampproject.org",
          "decoded GFWLIST-CN-EXCLUDE domain must match");
  Require(decoded->overseas_to_mainland.proxy_domains.size() == 1 &&
              decoded->overseas_to_mainland.proxy_domains[0] == "douban.com",
          "decoded DOUBAN domain must match");
}

}  // namespace

int main() {
  TestNetworkRegionApiContract();
  TestBundledGeoSiteAndCrossRegionRouting();
  TestDualSourcePrecedenceAndGcsaDigestAndSignOutGate();
  TestGeoSiteProtobufWireDecoderAndMonotonicReleaseGuard();
  std::cout << "PASS access_automatic_rule_engine_test\n";
  return 0;
}
