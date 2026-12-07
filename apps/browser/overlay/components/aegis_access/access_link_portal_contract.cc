// Copyright 2026 GCSA
#include "components/aegis_access/access_link_portal_contract.h"

#include <algorithm>
#include <set>

namespace aegis_access {
namespace {

constexpr size_t kMaxDecimalDigits = 39;  // Full 128-bit unsigned range.
constexpr size_t kMaxNodeIdLength = 13;
constexpr size_t kMaxNodeNameLength = 512;
constexpr size_t kMaxHostLength = 253;
constexpr size_t kRealityPublicKeyLength = 43;
constexpr size_t kMaxShortIdLength = 16;
constexpr size_t kMaxMeasuredAtLength = 64;
constexpr std::string_view kVisionSuffix = " · VLESS + REALITY + Vision";

constexpr bool IsAsciiAlpha(char ch) {
  return (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z');
}

constexpr bool IsAsciiDigit(char ch) {
  return ch >= '0' && ch <= '9';
}

constexpr bool IsAsciiAlphaNum(char ch) {
  return IsAsciiAlpha(ch) || IsAsciiDigit(ch);
}

constexpr bool IsAsciiHex(char ch) {
  return IsAsciiDigit(ch) || (ch >= 'a' && ch <= 'f') ||
         (ch >= 'A' && ch <= 'F');
}

bool IsCanonicalUnsignedDecimal(std::string_view value) {
  if (value.empty() || value.size() > kMaxDecimalDigits) {
    return false;
  }
  if (value.size() > 1 && value.front() == '0') {
    return false;
  }
  return std::ranges::all_of(value, IsAsciiDigit);
}

int CompareCanonicalDecimals(std::string_view lhs, std::string_view rhs) {
  if (lhs.size() != rhs.size()) {
    return lhs.size() < rhs.size() ? -1 : 1;
  }
  if (lhs == rhs) {
    return 0;
  }
  return lhs < rhs ? -1 : 1;
}

// Assumes lhs > rhs and both are canonical unsigned decimal strings.
std::string SubtractCanonicalDecimals(std::string_view lhs,
                                      std::string_view rhs) {
  std::string reversed;
  reversed.reserve(lhs.size());
  int borrow = 0;
  for (size_t idx = 0; idx < lhs.size(); ++idx) {
    const int lhs_digit = lhs[lhs.size() - 1 - idx] - '0';
    const int rhs_digit =
        idx < rhs.size() ? (rhs[rhs.size() - 1 - idx] - '0') : 0;
    int diff = lhs_digit - rhs_digit - borrow;
    if (diff < 0) {
      diff += 10;
      borrow = 1;
    } else {
      borrow = 0;
    }
    reversed.push_back(static_cast<char>('0' + diff));
  }
  while (reversed.size() > 1 && reversed.back() == '0') {
    reversed.pop_back();
  }
  std::ranges::reverse(reversed);
  return reversed;
}

bool IsValidSafeDisplayName(std::string_view name) {
  if (name.empty() || name.size() > kMaxNodeNameLength) {
    return false;
  }
  return std::ranges::all_of(name, [](unsigned char ch) {
    return ch >= 0x20 && ch != 0x7F;
  });
}

bool IsValidHostChars(std::string_view host, bool allow_colon) {
  if (host.empty() || host.size() > kMaxHostLength) {
    return false;
  }
  return std::ranges::all_of(host, [allow_colon](char ch) {
    return IsAsciiAlphaNum(ch) || ch == '.' || ch == '-' ||
           (allow_colon && ch == ':');
  });
}

bool IsValidRfcUuid(std::string_view value) {
  if (value.size() != 36) {
    return false;
  }
  for (size_t i = 0; i < value.size(); ++i) {
    if (i == 8 || i == 13 || i == 18 || i == 23) {
      if (value[i] != '-') {
        return false;
      }
    } else if (!IsAsciiHex(value[i])) {
      return false;
    }
  }
  return true;
}

}  // namespace

std::optional<PortalSubscriptionUsage> ValidatePortalSubscriptionUsage(
    std::optional<std::string_view> quota_bytes,
    std::optional<std::string_view> used_bytes,
    std::optional<std::string_view> remaining_bytes,
    std::optional<std::string_view> usage_measured_at) {
  if (!quota_bytes || !used_bytes || !remaining_bytes ||
      !IsCanonicalUnsignedDecimal(*quota_bytes) ||
      !IsCanonicalUnsignedDecimal(*used_bytes) ||
      !IsCanonicalUnsignedDecimal(*remaining_bytes)) {
    return std::nullopt;
  }

  const std::string expected_remaining =
      CompareCanonicalDecimals(*quota_bytes, *used_bytes) > 0
          ? SubtractCanonicalDecimals(*quota_bytes, *used_bytes)
          : std::string("0");
  if (*remaining_bytes != expected_remaining) {
    return std::nullopt;
  }

  std::string measured;
  if (usage_measured_at && !usage_measured_at->empty()) {
    if (usage_measured_at->size() > kMaxMeasuredAtLength ||
        !std::ranges::all_of(*usage_measured_at, [](unsigned char ch) {
          return ch >= 0x21 && ch <= 0x7E;
        })) {
      return std::nullopt;
    }
    measured.assign(*usage_measured_at);
  }

  return PortalSubscriptionUsage{
      .quota_bytes = std::string(*quota_bytes),
      .used_bytes = std::string(*used_bytes),
      .remaining_bytes = std::string(*remaining_bytes),
      .usage_measured_at = std::move(measured),
  };
}

std::optional<ValidatedPortalProxyNode> ValidatePortalProxyNode(
    const PortalProxyNodeInput& input) {
  if (input.id.empty() || input.id.size() > kMaxNodeIdLength ||
      !std::ranges::all_of(input.id, IsAsciiAlphaNum) ||
      !IsValidSafeDisplayName(input.name) ||
      !IsValidHostChars(input.host, /*allow_colon=*/true) ||
      !IsValidHostChars(input.server_name, /*allow_colon=*/false) ||
      input.public_key.size() != kRealityPublicKeyLength ||
      !std::ranges::all_of(input.public_key,
                           [](char ch) {
                             return IsAsciiAlphaNum(ch) || ch == '-' ||
                                    ch == '_';
                           }) ||
      !input.has_short_id || input.short_id.size() > kMaxShortIdLength ||
      (input.short_id.size() % 2) != 0 ||
      !std::ranges::all_of(input.short_id, IsAsciiHex) ||
      !IsValidRfcUuid(input.uuid) || input.port <= 0 || input.port > 65535) {
    return std::nullopt;
  }

  std::string display_name = input.name;
  if (display_name.ends_with(kVisionSuffix) &&
      display_name.size() > kVisionSuffix.size()) {
    display_name.resize(display_name.size() - kVisionSuffix.size());
  }

  // Every serialized string field (host, port, uuid, public_key, server_name,
  // short_id) is strictly restricted to [A-Za-z0-9._:-], preventing any JSON
  // syntax, path, or multi-outbound injection.
  std::string outbound_json =
      "{\"outbounds\":[{\"protocol\":\"vless\",\"settings\":{\"vnext\":[{"
      "\"address\":\"" +
      input.host + "\",\"port\":" + std::to_string(input.port) +
      ",\"users\":[{\"encryption\":\"none\",\"flow\":\"xtls-rprx-vision\","
      "\"id\":\"" +
      input.uuid +
      "\"}]}]},\"streamSettings\":{\"network\":\"tcp\",\"realitySettings\":{"
      "\"fingerprint\":\"chrome\",\"publicKey\":\"" +
      input.public_key + "\",\"serverName\":\"" + input.server_name +
      "\",\"shortId\":\"" + input.short_id +
      "\"},\"security\":\"reality\"}}]}";

  return ValidatedPortalProxyNode{
      .node_id = "@node:" + input.id,
      .display_name = std::move(display_name),
      .host = input.host,
      .port = static_cast<uint16_t>(input.port),
      .outbound_json = std::move(outbound_json),
  };
}

std::optional<std::vector<ValidatedPortalProxyNode>> ValidatePortalProxyCatalog(
    const std::vector<PortalProxyNodeInput>& rows) {
  std::vector<ValidatedPortalProxyNode> validated;
  validated.reserve(rows.size());
  std::set<std::string> seen_ids;
  for (const auto& row : rows) {
    auto node = ValidatePortalProxyNode(row);
    if (!node || !seen_ids.insert(node->node_id).second) {
      return std::nullopt;
    }
    validated.push_back(std::move(*node));
  }
  return validated;
}

}  // namespace aegis_access
