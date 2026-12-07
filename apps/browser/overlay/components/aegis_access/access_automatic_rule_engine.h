// Copyright 2026 GCSA
// Pure C++20 Automatic Website Acceleration rule & network-region engine:
// - Network region environment ("auto" via ip.gcsa.com / ip.erjinyi.com, or
//   manual "cn" / "non_cn") matching iOS AccessNetworkRegionLookup 1-to-1
// - Community whole-set GeoSite source (bundled 20261128011702 snapshot +
//   zero-dependency protobuf wire decoder for signed XTLS/Xray-rules-dat updates)
// - GCSA portal /api/v1/me/browser-rules v1-<sha256> whole-batch verifier
// - Dual-source merger enforcing:
//   Mandatory bypass (portal/LAN/region-probe) > Per-site choice >
//   Any enabled source DIRECT > Any enabled source PROXY > Native direct
#ifndef COMPONENTS_AEGIS_ACCESS_ACCESS_AUTOMATIC_RULE_ENGINE_H_
#define COMPONENTS_AEGIS_ACCESS_ACCESS_AUTOMATIC_RULE_ENGINE_H_

#include <cstddef>
#include <cstdint>
#include <functional>
#include <optional>
#include <set>
#include <span>
#include <string>
#include <string_view>
#include <vector>

namespace aegis_access {

enum class NetworkRegionSource {
  kFollowCurrentNetwork,  // "auto": ip.gcsa.com (ip.erjinyi.com on DEV/Alpha)
  kManual,                // "manual": user explicitly picked cn / non_cn
};

enum class NetworkRegion {
  kUnknown,
  kMainlandChina,         // "cn" (中国大陆 -> accelerate overseas)
  kOutsideMainlandChina,  // "non_cn" (中国大陆以外 -> accelerate Mainland China)
};

struct NetworkRegionDetection {
  bool ok = false;
  NetworkRegion region = NetworkRegion::kUnknown;
  std::string country_code;
};

std::optional<NetworkRegionSource> ParseNetworkRegionSource(
    std::string_view raw);
std::string_view NetworkRegionSourceToString(NetworkRegionSource source);

std::optional<NetworkRegion> ParseNetworkRegion(std::string_view raw);
std::string_view NetworkRegionToString(NetworkRegion region);

// Returns "ip.erjinyi.com" on DEV/Alpha and "ip.gcsa.com" on Beta.
std::string_view NetworkRegionEndpointHost(bool is_dev_or_alpha);

// Parses /api/ipasn?include_location=1 JSON payload using the same strict
// normalized_country_code / geo_consistency.location_country rules as iOS.
NetworkRegionDetection ParseNetworkRegionApiResponse(
    std::string_view json_body);

struct AutomaticRuleSet {
  std::vector<std::string> proxy_domains;       // '+' suffix + exact match
  std::vector<std::string> exact_proxy_hosts;   // '=' exact host only
  std::vector<std::string> direct_domains;      // '-' suffix + exact direct
  std::vector<std::string> exact_direct_hosts;  // '!' exact host direct

  size_t TotalEntryCount() const {
    return proxy_domains.size() + exact_proxy_hosts.size() +
           direct_domains.size() + exact_direct_hosts.size();
  }
};

struct CommunityGeoSiteSnapshot {
  std::string tag;
  std::string published_at;
  std::string raw_sha256;
  // Cross-region rules when effective region is Mainland China ("cn").
  AutomaticRuleSet mainland_to_overseas;
  // Cross-region rules when effective region is Outside Mainland ("non_cn").
  AutomaticRuleSet overseas_to_mainland;

  size_t EntryCountForRegion(NetworkRegion region) const;
  size_t TotalAdmittedEntryCount() const {
    return mainland_to_overseas.TotalEntryCount() +
           overseas_to_mainland.TotalEntryCount();
  }
};

// Returns the verified bundled Community GeoSite snapshot (tag 20261128011702,
// published 2026-11-28T01:18:08Z, sha256 ff32ecaf...).
const CommunityGeoSiteSnapshot& BundledCommunityGeoSiteSnapshot();

// Validates a 14-digit UTC GeoSite release tag (YYYYMMDDHHMMSS) and enforces
// monotonic non-rollback progression against |high_water_tag|.
bool IsValidGeoSiteReleaseSuccessor(std::string_view candidate_tag,
                                    std::string_view high_water_tag);

// Validates geosite.dat.sha256sum content against |expected_database_sha256|.
bool ValidateGeoSiteChecksumFile(std::string_view checksum_text,
                                 std::string_view expected_database_sha256);

// Decodes an official Xray geosite.dat protobuf binary into a verified
// whole-set CommunityGeoSiteSnapshot without external protobuf dependencies.
std::optional<CommunityGeoSiteSnapshot> DecodeOfficialGeoSiteDatabase(
    std::span<const uint8_t> database_bytes,
    std::string tag,
    std::string published_at,
    std::string raw_sha256);

struct GcsaPortalRuleSnapshot {
  std::string version;
  std::string updated_at;
  AutomaticRuleSet rules;
};

bool IsValidGcsaRuleVersionHeader(std::string_view version_header);

// Verifies X-Aegis-Rules-Version ("v1-<64hex>") against |body_sha256_hex| and
// parses the whole batch of +domain / =exact / -domain / !exact lines. Any
// invalid or unsorted/malformed row rejects the entire batch.
std::optional<GcsaPortalRuleSnapshot> ParseAndVerifyGcsaPortalRules(
    std::string_view version_header,
    std::string_view raw_body,
    std::string_view body_sha256_hex,
    std::string updated_at = {});

enum class AutomaticHostRouteDecision {
  kDirectMandatoryBypass,
  kDirectPerSiteOriginal,
  kDirectRule,
  kProxyRule,
  kDirectUnmatched,
};

struct MergedAutomaticRules {
  // Empty when zero positive proxy rules are active (all traffic stays direct).
  std::string link_v1_serialized_rule;
  AutomaticRuleSet merged;
  size_t active_community_entries = 0;
  size_t active_gcsa_entries = 0;
};

using AutomaticDomainValidator = std::function<bool(std::string_view)>;

bool IsSyntacticallyValidAutomaticRuleDomain(std::string_view host);

// Merges Community + GCSA sources with per-site "使用原有连接" overrides and
// mandatory direct hosts (portal, ip.gcsa.com, ip.erjinyi.com).
// Note: |gcsa_snapshot| is unconditionally ignored when |signed_in| is false.
MergedAutomaticRules MergeAutomaticRuleSources(
    NetworkRegion effective_region,
    bool community_enabled,
    const CommunityGeoSiteSnapshot& community_snapshot,
    bool gcsa_enabled,
    bool signed_in,
    const GcsaPortalRuleSnapshot* gcsa_snapshot,
    const std::set<std::string>& original_connection_sites,
    std::string_view portal_host,
    AutomaticDomainValidator domain_validator = {});

AutomaticHostRouteDecision EvaluateAutomaticHostRoute(
    std::string_view host,
    std::string_view portal_host,
    const std::set<std::string>& original_connection_sites,
    const MergedAutomaticRules& compiled);

}  // namespace aegis_access

#endif  // COMPONENTS_AEGIS_ACCESS_ACCESS_AUTOMATIC_RULE_ENGINE_H_
