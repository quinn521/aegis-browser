// Copyright 2026 GCSA
#ifndef COMPONENTS_AEGIS_ACCESS_ACCESS_LINK_PORTAL_CONTRACT_H_
#define COMPONENTS_AEGIS_ACCESS_ACCESS_LINK_PORTAL_CONTRACT_H_

#include <cstdint>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

namespace aegis_access {

// Canonical read-only byte counters returned by /api/v1/me/subscription.
// Byte values are canonical non-negative decimal strings (may exceed 2^53)
// satisfying remaining_bytes == max(0, quota_bytes - used_bytes).
struct PortalSubscriptionUsage {
  std::string quota_bytes;
  std::string used_bytes;
  std::string remaining_bytes;
  std::string usage_measured_at;

  bool operator==(const PortalSubscriptionUsage&) const = default;
};

struct PortalProxyNodeInput {
  std::string id;
  std::string name;
  std::string host;
  int port = 0;
  std::string server_name;
  std::string public_key;
  bool has_short_id = false;
  std::string short_id;
  std::string uuid;
};

struct ValidatedPortalProxyNode {
  std::string node_id;        // "@node:" + id
  std::string display_name;   // display label without protocol suffix
  std::string host;
  uint16_t port = 0;
  std::string outbound_json;  // locked Xray v26.11.9 VLESS REALITY Vision JSON

  bool operator==(const ValidatedPortalProxyNode&) const = default;
};

// Validates optional byte-counter fields on /api/v1/me/subscription.
// Returns std::nullopt when any required byte field is absent, malformed, or
// inconsistent with remaining == max(0, quota - used), so callers omit the
// whole usage group and render "—" without affecting plan metadata or routing.
std::optional<PortalSubscriptionUsage> ValidatePortalSubscriptionUsage(
    std::optional<std::string_view> quota_bytes,
    std::optional<std::string_view> used_bytes,
    std::optional<std::string_view> remaining_bytes,
    std::optional<std::string_view> usage_measured_at = std::nullopt);

// Validates a single node row from /api/v1/me/browser-proxies against the
// strict field allowlist and builds a single-outbound Xray v26.11.9 VLESS TCP
// REALITY Vision configuration. Never accepts raw JSON configs, executable
// paths, or routing rules from the server.
std::optional<ValidatedPortalProxyNode> ValidatePortalProxyNode(
    const PortalProxyNodeInput& input);

// Validates an entire /api/v1/me/browser-proxies node catalog in server order.
// Rejects the entire catalog (returns std::nullopt) if any row fails validation
// or if duplicate node IDs appear.
std::optional<std::vector<ValidatedPortalProxyNode>> ValidatePortalProxyCatalog(
    const std::vector<PortalProxyNodeInput>& rows);

}  // namespace aegis_access

#endif  // COMPONENTS_AEGIS_ACCESS_ACCESS_LINK_PORTAL_CONTRACT_H_
