// Copyright 2026 GCSA
#include "components/aegis_access/access_automatic_rule_engine.h"

#include <algorithm>
#include <array>
#include <cctype>
#include <map>
#include <set>
#include <utility>

#include "components/aegis_access/access_website_acceleration_mode.h"

namespace aegis_access {
namespace {

constexpr size_t kMaxGcsaRuleBytes = 512 * 1024;
constexpr size_t kMaxLinkV1Entries = 20000;
constexpr size_t kMaxLinkV1Bytes = 513 * 1024;
constexpr size_t kGeoSitePositiveLimit = 8192;
constexpr size_t kGeoSiteExclusionLimit = 512;
constexpr size_t kGeoSiteDomesticLimit = 128;

// ISO-3166-1 alpha-2 geographical territory codes (excluding macro-regions).
constexpr std::array<std::string_view, 249> kValidIsoTerritoryCodes = {
    "AD", "AE", "AF", "AG", "AI", "AL", "AM", "AO", "AQ", "AR", "AS", "AT",
    "AU", "AW", "AX", "AZ", "BA", "BB", "BD", "BE", "BF", "BG", "BH", "BI",
    "BJ", "BL", "BM", "BN", "BO", "BQ", "BR", "BS", "BT", "BV", "BW", "BY",
    "BZ", "CA", "CC", "CD", "CF", "CG", "CH", "CI", "CK", "CL", "CM", "CN",
    "CO", "CR", "CU", "CV", "CW", "CX", "CY", "CZ", "DE", "DJ", "DK", "DM",
    "DO", "DZ", "EC", "EE", "EG", "EH", "ER", "ES", "ET", "FI", "FJ", "FK",
    "FM", "FO", "FR", "GA", "GB", "GD", "GE", "GF", "GG", "GH", "GI", "GL",
    "GM", "GN", "GP", "GQ", "GR", "GS", "GT", "GU", "GW", "GY", "HK", "HM",
    "HN", "HR", "HT", "HU", "ID", "IE", "IL", "IM", "IN", "IO", "IQ", "IR",
    "IS", "IT", "JE", "JM", "JO", "JP", "KE", "KG", "KH", "KI", "KM", "KN",
    "KP", "KR", "KW", "KY", "KZ", "LA", "LB", "LC", "LI", "LK", "LR", "LS",
    "LT", "LU", "LV", "LY", "MA", "MC", "MD", "ME", "MF", "MG", "MH", "MK",
    "ML", "MM", "MN", "MO", "MP", "MQ", "MR", "MS", "MT", "MU", "MV", "MW",
    "MX", "MY", "MZ", "NA", "NC", "NE", "NF", "NG", "NI", "NL", "NO", "NP",
    "NR", "NU", "NZ", "OM", "PA", "PE", "PF", "PG", "PH", "PK", "PL", "PM",
    "PN", "PR", "PS", "PT", "PW", "PY", "QA", "RE", "RO", "RS", "RU", "RW",
    "SA", "SB", "SC", "SD", "SE", "SG", "SH", "SI", "SJ", "SK", "SL", "SM",
    "SN", "SO", "SR", "SS", "ST", "SV", "SX", "SY", "SZ", "TC", "TD", "TF",
    "TG", "TH", "TJ", "TK", "TL", "TM", "TN", "TO", "TR", "TT", "TV", "TW",
    "TZ", "UA", "UG", "UM", "US", "UY", "UZ", "VA", "VC", "VE", "VG", "VI",
    "VN", "VU", "WF", "WS", "YE", "YT", "ZA", "ZM", "ZW",
};

struct OverseasProjection {
  std::string_view host;
  std::string_view source;
};

constexpr std::array<OverseasProjection, 42> kOverseasProjections = {{
    {"www.youtube.com", "YOUTUBE"},
    {"www.netflix.com", "NETFLIX"},
    {"vimeo.com", "VIMEO"},
    {"www.twitch.tv", "TWITCH"},
    {"m.youtube.com", "YOUTUBE"},
    {"m.twitch.tv", "TWITCH"},
    {"chatgpt.com", "OPENAI"},
    {"openai.com", "OPENAI"},
    {"www.anthropic.com", "ANTHROPIC"},
    {"claude.ai", "ANTHROPIC"},
    {"gemini.google.com", "GOOGLE-GEMINI"},
    {"www.perplexity.ai", "PERPLEXITY"},
    {"www.google.com", "GOOGLE"},
    {"www.google.com.hk", "GOOGLE"},
    {"duckduckgo.com", "DUCKDUCKGO"},
    {"search.yahoo.com", "YAHOO"},
    {"x.com", "TWITTER"},
    {"www.instagram.com", "INSTAGRAM"},
    {"t.me", "TELEGRAM"},
    {"telegram.org", "TELEGRAM"},
    {"web.telegram.org", "TELEGRAM"},
    {"discord.com", "DISCORD"},
    {"www.bbc.com", "BBC"},
    {"www.nytimes.com", "NYTIMES"},
    {"www.reuters.com", "REUTERS"},
    {"www.dw.com", "DW"},
    {"github.com", "GITHUB"},
    {"gist.github.com", "GITHUB"},
    {"raw.githubusercontent.com", "GITHUB"},
    {"github.githubassets.com", "GITHUB"},
    {"avatars.githubusercontent.com", "GITHUB"},
    {"hub.docker.com", "DOCKER"},
    {"zh.wikipedia.org", "WIKIMEDIA"},
    {"www.wikipedia.org", "WIKIMEDIA"},
    {"en.wikipedia.org", "WIKIMEDIA"},
    {"scholar.google.com", "GOOGLE-SCHOLAR"},
    {"archive.org", "ARCHIVE"},
    {"drive.google.com", "GOOGLE"},
    {"docs.google.com", "GOOGLE"},
    {"accounts.google.com", "GOOGLE"},
    {"www.dropbox.com", "DROPBOX"},
    {"onedrive.live.com", "MICROSOFT"},
}};

std::string NormalizeHost(std::string_view raw) {
  while (!raw.empty() && raw.back() == '.') {
    raw.remove_suffix(1);
  }
  std::string out;
  out.reserve(raw.size());
  for (unsigned char ch : raw) {
    if (ch >= 'A' && ch <= 'Z') {
      out.push_back(static_cast<char>(ch - 'A' + 'a'));
    } else {
      out.push_back(static_cast<char>(ch));
    }
  }
  return out;
}

bool IsLowerHex64(std::string_view hex) {
  if (hex.size() != 64) {
    return false;
  }
  for (unsigned char ch : hex) {
    if (!((ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f'))) {
      return false;
    }
  }
  return true;
}

std::optional<std::string> ValidateCountryCode(std::string_view raw) {
  while (!raw.empty() && std::isspace(static_cast<unsigned char>(raw.front()))) {
    raw.remove_prefix(1);
  }
  while (!raw.empty() && std::isspace(static_cast<unsigned char>(raw.back()))) {
    raw.remove_suffix(1);
  }
  if (raw.size() != 2) {
    return std::nullopt;
  }
  std::string upper(2, '\0');
  for (size_t i = 0; i < 2; ++i) {
    const unsigned char ch = static_cast<unsigned char>(raw[i]);
    if (!((ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z'))) {
      return std::nullopt;
    }
    upper[i] = static_cast<char>(std::toupper(ch));
  }
  if (!std::binary_search(kValidIsoTerritoryCodes.begin(),
                          kValidIsoTerritoryCodes.end(), upper)) {
    return std::nullopt;
  }
  return upper;
}

// Minimal RFC-8259 scanner sufficient for /api/ipasn?include_location=1
// objects without pulling Chromium base::JSONReader into pure components tests.
class JsonScanner {
 public:
  explicit JsonScanner(std::string_view src) : src_(src) {}

  void SkipWs() {
    while (pos_ < src_.size() &&
           (src_[pos_] == ' ' || src_[pos_] == '\t' || src_[pos_] == '\r' ||
            src_[pos_] == '\n')) {
      ++pos_;
    }
  }

  bool Consume(char expected) {
    SkipWs();
    if (pos_ < src_.size() && src_[pos_] == expected) {
      ++pos_;
      return true;
    }
    return false;
  }

  std::optional<std::string> ParseString() {
    SkipWs();
    if (pos_ >= src_.size() || src_[pos_] != '"') {
      return std::nullopt;
    }
    ++pos_;
    std::string out;
    while (pos_ < src_.size()) {
      const char ch = src_[pos_++];
      if (ch == '"') {
        return out;
      }
      if (ch == '\\') {
        if (pos_ >= src_.size()) {
          return std::nullopt;
        }
        const char esc = src_[pos_++];
        switch (esc) {
          case '"':
          case '\\':
          case '/':
            out.push_back(esc);
            break;
          case 'b':
            out.push_back('\b');
            break;
          case 'f':
            out.push_back('\f');
            break;
          case 'n':
            out.push_back('\n');
            break;
          case 'r':
            out.push_back('\r');
            break;
          case 't':
            out.push_back('\t');
            break;
          case 'u':
            if (pos_ + 4 > src_.size()) {
              return std::nullopt;
            }
            pos_ += 4;
            out.push_back('?');
            break;
          default:
            return std::nullopt;
        }
      } else {
        out.push_back(ch);
      }
    }
    return std::nullopt;
  }

  std::optional<int64_t> ParseInt() {
    SkipWs();
    if (pos_ >= src_.size()) {
      return std::nullopt;
    }
    bool neg = false;
    if (src_[pos_] == '-') {
      neg = true;
      ++pos_;
    }
    if (pos_ >= src_.size() || src_[pos_] < '0' || src_[pos_] > '9') {
      return std::nullopt;
    }
    int64_t val = 0;
    while (pos_ < src_.size() && src_[pos_] >= '0' && src_[pos_] <= '9') {
      val = val * 10 + (src_[pos_] - '0');
      ++pos_;
    }
    if (pos_ < src_.size() &&
        (src_[pos_] == '.' || src_[pos_] == 'e' || src_[pos_] == 'E')) {
      return std::nullopt;
    }
    return neg ? -val : val;
  }

  std::optional<bool> ParseBool() {
    SkipWs();
    if (src_.substr(pos_).starts_with("true")) {
      pos_ += 4;
      return true;
    }
    if (src_.substr(pos_).starts_with("false")) {
      pos_ += 5;
      return false;
    }
    return std::nullopt;
  }

  bool TryConsumeNull() {
    SkipWs();
    if (src_.substr(pos_).starts_with("null")) {
      pos_ += 4;
      return true;
    }
    return false;
  }

  bool SkipValue(int depth = 0) {
    if (depth > 32) {
      return false;
    }
    SkipWs();
    if (pos_ >= src_.size()) {
      return false;
    }
    const char ch = src_[pos_];
    if (ch == '"') {
      return ParseString().has_value();
    }
    if (ch == '{') {
      ++pos_;
      if (Consume('}')) {
        return true;
      }
      while (true) {
        if (!ParseString().has_value() || !Consume(':') ||
            !SkipValue(depth + 1)) {
          return false;
        }
        if (Consume('}')) {
          return true;
        }
        if (!Consume(',')) {
          return false;
        }
      }
    }
    if (ch == '[') {
      ++pos_;
      if (Consume(']')) {
        return true;
      }
      while (true) {
        if (!SkipValue(depth + 1)) {
          return false;
        }
        if (Consume(']')) {
          return true;
        }
        if (!Consume(',')) {
          return false;
        }
      }
    }
    if (TryConsumeNull() || ParseBool().has_value()) {
      return true;
    }
    // Number
    if (ch == '-' || (ch >= '0' && ch <= '9')) {
      if (ch == '-') {
        ++pos_;
      }
      if (pos_ >= src_.size() || src_[pos_] < '0' || src_[pos_] > '9') {
        return false;
      }
      while (pos_ < src_.size() &&
             ((src_[pos_] >= '0' && src_[pos_] <= '9') || src_[pos_] == '.' ||
              src_[pos_] == 'e' || src_[pos_] == 'E' || src_[pos_] == '+' ||
              src_[pos_] == '-')) {
        ++pos_;
      }
      return true;
    }
    return false;
  }

  bool AtEnd() {
    SkipWs();
    return pos_ == src_.size();
  }

 private:
  std::string_view src_;
  size_t pos_ = 0;
};

bool IsValidUtcTag14(std::string_view tag) {
  if (tag.size() != 14) {
    return false;
  }
  for (unsigned char ch : tag) {
    if (ch < '0' || ch > '9') {
      return false;
    }
  }
  auto num = [&](size_t start, size_t len) {
    int v = 0;
    for (size_t i = 0; i < len; ++i) {
      v = v * 10 + (tag[start + i] - '0');
    }
    return v;
  };
  const int year = num(0, 4);
  const int month = num(4, 2);
  const int day = num(6, 2);
  const int hour = num(8, 2);
  const int minute = num(10, 2);
  const int second = num(12, 2);
  return year >= 2020 && month >= 1 && month <= 12 && day >= 1 && day <= 31 &&
         hour < 24 && minute < 60 && second < 60;
}

class ProtoWireReader {
 public:
  struct Field {
    uint64_t number = 0;
    uint64_t wire = 0;
  };

  ProtoWireReader(std::span<const uint8_t> bytes, size_t begin, size_t end)
      : bytes_(bytes), pos_(begin), end_(end) {}

  bool Done() const { return pos_ == end_; }

  std::optional<Field> Next(size_t* budget) {
    if (pos_ == end_) {
      return std::nullopt;
    }
    if (*budget == 0) {
      return std::nullopt;
    }
    --(*budget);
    const auto key = ReadVarint();
    if (!key) {
      return std::nullopt;
    }
    const uint64_t number = (*key) >> 3;
    const uint64_t wire = (*key) & 7;
    if (number == 0 || number > 0x1fffffffULL ||
        !(wire == 0 || wire == 1 || wire == 2 || wire == 5)) {
      return std::nullopt;
    }
    return Field{number, wire};
  }

  std::optional<std::pair<size_t, size_t>> ReadMessage(const Field& field) {
    if (field.wire != 2) {
      return std::nullopt;
    }
    const auto len = ReadVarint();
    if (!len || *len > (end_ - pos_)) {
      return std::nullopt;
    }
    const size_t start = pos_;
    pos_ += static_cast<size_t>(*len);
    return std::make_pair(start, pos_);
  }

  std::optional<uint64_t> ReadScalar(const Field& field) {
    if (field.wire != 0) {
      return std::nullopt;
    }
    return ReadVarint();
  }

  bool Skip(const Field& field) {
    switch (field.wire) {
      case 0:
        return ReadVarint().has_value();
      case 1:
        if (end_ - pos_ < 8) {
          return false;
        }
        pos_ += 8;
        return true;
      case 2:
        return ReadMessage(field).has_value();
      case 5:
        if (end_ - pos_ < 4) {
          return false;
        }
        pos_ += 4;
        return true;
      default:
        return false;
    }
  }

 private:
  std::optional<uint64_t> ReadVarint() {
    uint64_t result = 0;
    for (int index = 0; index < 10; ++index) {
      if (pos_ >= end_) {
        return std::nullopt;
      }
      const uint8_t byte = bytes_[pos_++];
      if (index == 9 && byte > 1) {
        return std::nullopt;
      }
      result |= static_cast<uint64_t>(byte & 0x7f) << (index * 7);
      if (byte < 0x80) {
        if (index > 0 && byte == 0) {
          return std::nullopt;
        }
        return result;
      }
    }
    return std::nullopt;
  }

  std::span<const uint8_t> bytes_;
  size_t pos_ = 0;
  size_t end_ = 0;
};

struct RawGeoRule {
  uint64_t kind = 0;  // 0=keyword, 1=regexp, 2=domain, 3=full
  std::string value;
  bool has_opaque_attr = false;
};

std::optional<std::string> PeekGroupName(std::span<const uint8_t> bytes,
                                         size_t start,
                                         size_t end,
                                         size_t budget) {
  ProtoWireReader reader(bytes, start, end);
  while (!reader.Done()) {
    const auto field = reader.Next(&budget);
    if (!field) {
      return std::nullopt;
    }
    if (field->number == 1) {
      const auto msg = reader.ReadMessage(*field);
      if (!msg) {
        return std::nullopt;
      }
      const size_t len = msg->second - msg->first;
      if (len == 0 || len > 64) {
        return std::nullopt;
      }
      std::string name;
      name.reserve(len);
      for (size_t i = msg->first; i < msg->second; ++i) {
        if (bytes[i] < 33 || bytes[i] > 126) {
          return std::nullopt;
        }
        name.push_back(static_cast<char>(bytes[i]));
      }
      return name;
    }
    if (!reader.Skip(*field)) {
      return std::nullopt;
    }
  }
  return std::nullopt;
}

bool DecodeGeoGroup(std::span<const uint8_t> bytes,
                    size_t start,
                    size_t end,
                    size_t* budget,
                    std::optional<size_t> max_entries,
                    bool strict,
                    std::vector<RawGeoRule>* out) {
  ProtoWireReader reader(bytes, start, end);
  bool has_name = false;
  size_t count = 0;
  while (!reader.Done()) {
    const auto field = reader.Next(budget);
    if (!field) {
      return false;
    }
    if (field->number == 1) {
      if (has_name || !reader.ReadMessage(*field).has_value()) {
        return false;
      }
      has_name = true;
    } else if (field->number == 2) {
      ++count;
      if (max_entries && count > *max_entries) {
        return false;
      }
      const auto msg = reader.ReadMessage(*field);
      if (!msg) {
        return false;
      }
      ProtoWireReader rule_reader(bytes, msg->first, msg->second);
      std::optional<uint64_t> kind;
      std::optional<std::pair<size_t, size_t>> val_range;
      bool opaque = false;
      while (!rule_reader.Done()) {
        const auto rf = rule_reader.Next(budget);
        if (!rf) {
          return false;
        }
        if (rf->number == 1) {
          if (kind.has_value()) {
            return false;
          }
          kind = rule_reader.ReadScalar(*rf);
          if (!kind) {
            return false;
          }
        } else if (rf->number == 2) {
          if (val_range.has_value()) {
            return false;
          }
          val_range = rule_reader.ReadMessage(*rf);
          if (!val_range) {
            return false;
          }
        } else {
          if (strict) {
            return false;
          }
          opaque = true;
          if (!rule_reader.Skip(*rf)) {
            return false;
          }
        }
      }
      const uint64_t k = kind.value_or(0);
      if (!val_range || val_range->first == val_range->second || k > 3) {
        return false;
      }
      std::string text;
      text.reserve(val_range->second - val_range->first);
      for (size_t i = val_range->first; i < val_range->second; ++i) {
        if (bytes[i] == 0 || bytes[i] >= 128) {
          if (strict) {
            return false;
          }
          opaque = true;
          break;
        }
        text.push_back(static_cast<char>(bytes[i]));
      }
      out->push_back(RawGeoRule{k, std::move(text), opaque});
    } else {
      if (strict || !reader.Skip(*field)) {
        return false;
      }
    }
  }
  return has_name;
}

}  // namespace

std::optional<NetworkRegionSource> ParseNetworkRegionSource(
    std::string_view raw) {
  if (raw == "auto") {
    return NetworkRegionSource::kFollowCurrentNetwork;
  }
  if (raw == "manual") {
    return NetworkRegionSource::kManual;
  }
  return std::nullopt;
}

std::string_view NetworkRegionSourceToString(NetworkRegionSource source) {
  switch (source) {
    case NetworkRegionSource::kFollowCurrentNetwork:
      return "auto";
    case NetworkRegionSource::kManual:
      return "manual";
  }
  return "auto";
}

std::optional<NetworkRegion> ParseNetworkRegion(std::string_view raw) {
  if (raw == "cn") {
    return NetworkRegion::kMainlandChina;
  }
  if (raw == "non_cn") {
    return NetworkRegion::kOutsideMainlandChina;
  }
  if (raw == "unknown" || raw.empty()) {
    return NetworkRegion::kUnknown;
  }
  return std::nullopt;
}

std::string_view NetworkRegionToString(NetworkRegion region) {
  switch (region) {
    case NetworkRegion::kUnknown:
      return "unknown";
    case NetworkRegion::kMainlandChina:
      return "cn";
    case NetworkRegion::kOutsideMainlandChina:
      return "non_cn";
  }
  return "unknown";
}

std::string_view NetworkRegionEndpointHost(bool is_dev_or_alpha) {
  return is_dev_or_alpha ? "ip.erjinyi.com" : "ip.gcsa.com";
}

NetworkRegionDetection ParseNetworkRegionApiResponse(
    std::string_view json_body) {
  if (json_body.empty() || json_body.size() > 64 * 1024) {
    return {};
  }
  JsonScanner scanner(json_body);
  if (!scanner.Consume('{')) {
    return {};
  }

  std::optional<int64_t> code;
  bool has_data = false;
  std::optional<bool> data_ok;
  bool invalid_field = false;
  std::optional<std::string> raw_country;
  std::optional<std::string> normalized_country;
  std::optional<std::string> consistency_country;

  auto parse_code_field = [&](std::optional<std::string>* target) -> bool {
    if (scanner.TryConsumeNull()) {
      return true;
    }
    const auto str = scanner.ParseString();
    if (!str) {
      return false;
    }
    const auto checked = ValidateCountryCode(*str);
    if (!checked) {
      invalid_field = true;
      return true;
    }
    *target = *checked;
    return true;
  };

  if (!scanner.Consume('}')) {
    while (true) {
      const auto key = scanner.ParseString();
      if (!key || !scanner.Consume(':')) {
        return {};
      }
      if (*key == "code") {
        code = scanner.ParseInt();
        if (!code) {
          return {};
        }
      } else if (*key == "data") {
        has_data = true;
        if (!scanner.Consume('{')) {
          return {};
        }
        if (!scanner.Consume('}')) {
          while (true) {
            const auto dkey = scanner.ParseString();
            if (!dkey || !scanner.Consume(':')) {
              return {};
            }
            if (*dkey == "ok") {
              data_ok = scanner.ParseBool();
              if (!data_ok) {
                return {};
              }
            } else if (*dkey == "location") {
              if (!scanner.TryConsumeNull()) {
                if (!scanner.Consume('{')) {
                  return {};
                }
                if (!scanner.Consume('}')) {
                  while (true) {
                    const auto lkey = scanner.ParseString();
                    if (!lkey || !scanner.Consume(':')) {
                      return {};
                    }
                    if (*lkey == "country_code") {
                      if (!parse_code_field(&raw_country)) {
                        return {};
                      }
                    } else if (*lkey == "normalized_country_code") {
                      if (!parse_code_field(&normalized_country)) {
                        return {};
                      }
                    } else if (!scanner.SkipValue()) {
                      return {};
                    }
                    if (scanner.Consume('}')) {
                      break;
                    }
                    if (!scanner.Consume(',')) {
                      return {};
                    }
                  }
                }
              }
            } else if (*dkey == "geo_consistency") {
              if (!scanner.TryConsumeNull()) {
                if (!scanner.Consume('{')) {
                  return {};
                }
                if (!scanner.Consume('}')) {
                  while (true) {
                    const auto gkey = scanner.ParseString();
                    if (!gkey || !scanner.Consume(':')) {
                      return {};
                    }
                    if (*gkey == "location_country") {
                      if (!parse_code_field(&consistency_country)) {
                        return {};
                      }
                    } else if (!scanner.SkipValue()) {
                      return {};
                    }
                    if (scanner.Consume('}')) {
                      break;
                    }
                    if (!scanner.Consume(',')) {
                      return {};
                    }
                  }
                }
              }
            } else if (!scanner.SkipValue()) {
              return {};
            }
            if (scanner.Consume('}')) {
              break;
            }
            if (!scanner.Consume(',')) {
              return {};
            }
          }
        }
      } else if (!scanner.SkipValue()) {
        return {};
      }
      if (scanner.Consume('}')) {
        break;
      }
      if (!scanner.Consume(',')) {
        return {};
      }
    }
  }

  if (!scanner.AtEnd() || invalid_field || !code || *code != 0 || !has_data ||
      !data_ok.value_or(false)) {
    return {};
  }
  if (normalized_country && consistency_country &&
      *normalized_country != *consistency_country) {
    return {};
  }
  const std::optional<std::string> authoritative =
      normalized_country ? normalized_country : consistency_country;
  if (authoritative) {
    return NetworkRegionDetection{
        .ok = true,
        .region = (*authoritative == "CN")
                      ? NetworkRegion::kMainlandChina
                      : NetworkRegion::kOutsideMainlandChina,
        .country_code = *authoritative,
    };
  }
  if (raw_country && *raw_country != "CN") {
    return NetworkRegionDetection{
        .ok = true,
        .region = NetworkRegion::kOutsideMainlandChina,
        .country_code = *raw_country,
    };
  }
  return {};
}

size_t CommunityGeoSiteSnapshot::EntryCountForRegion(
    NetworkRegion region) const {
  switch (region) {
    case NetworkRegion::kMainlandChina:
      return mainland_to_overseas.TotalEntryCount();
    case NetworkRegion::kOutsideMainlandChina:
      return overseas_to_mainland.TotalEntryCount();
    case NetworkRegion::kUnknown:
      return TotalAdmittedEntryCount();
  }
  return 0;
}

bool IsValidGeoSiteReleaseSuccessor(std::string_view candidate_tag,
                                    std::string_view high_water_tag) {
  if (!IsValidUtcTag14(candidate_tag)) {
    return false;
  }
  if (high_water_tag.empty()) {
    return true;
  }
  return IsValidUtcTag14(high_water_tag) && candidate_tag >= high_water_tag;
}

bool ValidateGeoSiteChecksumFile(std::string_view checksum_text,
                                 std::string_view expected_database_sha256) {
  if (!IsLowerHex64(expected_database_sha256) || checksum_text.size() > 4096) {
    return false;
  }
  if (checksum_text.ends_with("\r\n")) {
    checksum_text.remove_suffix(2);
  } else if (checksum_text.ends_with('\n')) {
    checksum_text.remove_suffix(1);
  }
  const std::string expected_space =
      std::string(expected_database_sha256) + "  geosite.dat";
  const std::string expected_star =
      std::string(expected_database_sha256) + " *geosite.dat";
  return checksum_text == expected_space || checksum_text == expected_star;
}

bool IsSyntacticallyValidAutomaticRuleDomain(std::string_view host) {
  if (host.empty() || host.size() > 253 || host.find('.') == host.npos) {
    return false;
  }
  for (unsigned char ch : host) {
    if (!((ch >= 'a' && ch <= 'z') || (ch >= '0' && ch <= '9') || ch == '.' ||
          ch == '-')) {
      return false;
    }
  }
  std::string_view rest = host;
  std::string_view last_label;
  while (true) {
    const size_t dot = rest.find('.');
    const std::string_view part = rest.substr(0, dot);
    if (part.empty() || part.size() > 63 || part.front() == '-' ||
        part.back() == '-') {
      return false;
    }
    last_label = part;
    if (dot == std::string_view::npos) {
      break;
    }
    rest.remove_prefix(dot + 1);
  }
  for (unsigned char ch : last_label) {
    if (ch >= '0' && ch <= '9') {
      return false;
    }
  }
  for (std::string_view reserved :
       {"localhost", "local", "internal", "lan", "arpa", "test", "invalid",
        "example", "onion"}) {
    if (last_label == reserved) {
      return false;
    }
  }
  return true;
}

std::optional<CommunityGeoSiteSnapshot> DecodeOfficialGeoSiteDatabase(
    std::span<const uint8_t> database_bytes,
    std::string tag,
    std::string published_at,
    std::string raw_sha256) {
  if (database_bytes.empty() || database_bytes.size() > 16 * 1024 * 1024 ||
      !IsValidUtcTag14(tag) || !IsLowerHex64(raw_sha256)) {
    return std::nullopt;
  }

  std::map<std::string, std::vector<std::string>> projections_by_source;
  for (const auto& item : kOverseasProjections) {
    projections_by_source[std::string(item.source)].emplace_back(item.host);
  }

  ProtoWireReader root(database_bytes, 0, database_bytes.size());
  size_t budget = 4000000;
  std::set<std::string> seen_categories;
  bool has_positive = false;
  bool has_exclusions = false;
  std::vector<RawGeoRule> positive_rows;
  std::vector<RawGeoRule> exclusion_rows;
  std::vector<RawGeoRule> domestic_rows;
  std::set<std::string> proven_projections;

  while (!root.Done()) {
    const auto field = root.Next(&budget);
    if (!field) {
      return std::nullopt;
    }
    if (field->number != 1) {
      if (!root.Skip(*field)) {
        return std::nullopt;
      }
      continue;
    }
    const auto msg = root.ReadMessage(*field);
    if (!msg) {
      return std::nullopt;
    }
    const auto name =
        PeekGroupName(database_bytes, msg->first, msg->second, budget);
    if (!name) {
      return std::nullopt;
    }
    std::string upper = *name;
    for (char& ch : upper) {
      ch = static_cast<char>(std::toupper(static_cast<unsigned char>(ch)));
    }
    if (seen_categories.size() >= 4096 ||
        !seen_categories.insert(upper).second) {
      return std::nullopt;
    }

    if (upper == "GFWLIST-CN") {
      if (*name != upper ||
          !DecodeGeoGroup(database_bytes, msg->first, msg->second, &budget,
                          kGeoSitePositiveLimit, /*strict=*/true,
                          &positive_rows)) {
        return std::nullopt;
      }
      has_positive = true;
      continue;
    }
    if (upper == "GFWLIST-CN-EXCLUDE") {
      if (*name != upper ||
          !DecodeGeoGroup(database_bytes, msg->first, msg->second, &budget,
                          kGeoSiteExclusionLimit, /*strict=*/true,
                          &exclusion_rows)) {
        return std::nullopt;
      }
      has_exclusions = true;
      continue;
    }
    if (upper == "DOUBAN" || upper == "MEITUAN") {
      std::vector<RawGeoRule> group_rows;
      if (*name != upper ||
          !DecodeGeoGroup(database_bytes, msg->first, msg->second, &budget,
                          kGeoSiteDomesticLimit, /*strict=*/true,
                          &group_rows)) {
        return std::nullopt;
      }
      for (auto& r : group_rows) {
        if (r.kind != 2 && r.kind != 3) {
          return std::nullopt;
        }
        domestic_rows.push_back(std::move(r));
      }
      continue;
    }
    const auto proj_it = projections_by_source.find(upper);
    if (proj_it != projections_by_source.end()) {
      std::vector<RawGeoRule> topic_rows;
      if (*name != upper ||
          !DecodeGeoGroup(database_bytes, msg->first, msg->second, &budget,
                          std::nullopt, /*strict=*/false, &topic_rows)) {
        return std::nullopt;
      }
      for (const auto& rule : topic_rows) {
        if (rule.has_opaque_attr || (rule.kind != 2 && rule.kind != 3)) {
          continue;
        }
        for (const std::string& cand : proj_it->second) {
          if (cand == rule.value ||
              (rule.kind == 2 && cand.size() > rule.value.size() &&
               cand.ends_with(rule.value) &&
               cand[cand.size() - rule.value.size() - 1] == '.')) {
            proven_projections.insert(cand);
          }
        }
      }
    }
  }

  if (!has_positive || !has_exclusions || domestic_rows.empty()) {
    return std::nullopt;
  }

  CommunityGeoSiteSnapshot snapshot;
  snapshot.tag = std::move(tag);
  snapshot.published_at = std::move(published_at);
  snapshot.raw_sha256 = std::move(raw_sha256);

  std::set<std::string> ov_dom, ov_full, ov_exc_dom, ov_exc_full;
  std::vector<std::string> ov_keywords;
  for (const auto& row : exclusion_rows) {
    if (row.kind == 1) {
      return std::nullopt;
    }
    if (row.kind == 0) {
      ov_keywords.push_back(row.value);
      if (row.value.starts_with('.') &&
          IsSyntacticallyValidAutomaticRuleDomain(row.value.substr(1))) {
        ov_exc_dom.insert(row.value.substr(1));
      }
    } else if (row.kind == 2 &&
               IsSyntacticallyValidAutomaticRuleDomain(row.value)) {
      ov_exc_dom.insert(row.value);
    } else if (row.kind == 3 &&
               IsSyntacticallyValidAutomaticRuleDomain(row.value)) {
      ov_exc_full.insert(row.value);
    }
  }

  auto keyword_excluded = [&](const std::string& host) {
    for (const auto& kw : ov_keywords) {
      if (host.find(kw) != std::string::npos) {
        return true;
      }
    }
    return false;
  };

  for (const auto& row : positive_rows) {
    if (row.kind == 2 && IsSyntacticallyValidAutomaticRuleDomain(row.value) &&
        !keyword_excluded(row.value)) {
      ov_dom.insert(row.value);
    } else if (row.kind == 3 &&
               IsSyntacticallyValidAutomaticRuleDomain(row.value) &&
               !keyword_excluded(row.value)) {
      ov_full.insert(row.value);
    }
  }
  for (const std::string& host : proven_projections) {
    if (IsSyntacticallyValidAutomaticRuleDomain(host) &&
        !keyword_excluded(host)) {
      ov_full.insert(host);
    }
  }

  std::set<std::string> cn_dom, cn_full;
  for (const auto& row : domestic_rows) {
    if (row.kind == 2 && IsSyntacticallyValidAutomaticRuleDomain(row.value)) {
      cn_dom.insert(row.value);
    } else if (row.kind == 3 &&
               IsSyntacticallyValidAutomaticRuleDomain(row.value)) {
      cn_full.insert(row.value);
    }
  }

  snapshot.mainland_to_overseas.proxy_domains.assign(ov_dom.begin(),
                                                     ov_dom.end());
  snapshot.mainland_to_overseas.exact_proxy_hosts.assign(ov_full.begin(),
                                                         ov_full.end());
  snapshot.mainland_to_overseas.direct_domains.assign(ov_exc_dom.begin(),
                                                      ov_exc_dom.end());
  snapshot.mainland_to_overseas.exact_direct_hosts.assign(ov_exc_full.begin(),
                                                          ov_exc_full.end());
  snapshot.overseas_to_mainland.proxy_domains.assign(cn_dom.begin(),
                                                     cn_dom.end());
  snapshot.overseas_to_mainland.exact_proxy_hosts.assign(cn_full.begin(),
                                                         cn_full.end());
  return snapshot;
}

bool IsValidGcsaRuleVersionHeader(std::string_view version_header) {
  return version_header.size() == 67 && version_header.starts_with("v1-") &&
         IsLowerHex64(version_header.substr(3));
}

std::optional<GcsaPortalRuleSnapshot> ParseAndVerifyGcsaPortalRules(
    std::string_view version_header,
    std::string_view raw_body,
    std::string_view body_sha256_hex,
    std::string updated_at) {
  if (!IsValidGcsaRuleVersionHeader(version_header) || raw_body.empty() ||
      raw_body.size() > kMaxGcsaRuleBytes || !raw_body.ends_with('\n') ||
      raw_body.find('|') != std::string_view::npos ||
      !IsLowerHex64(body_sha256_hex) ||
      body_sha256_hex != version_header.substr(3)) {
    return std::nullopt;
  }

  GcsaPortalRuleSnapshot snapshot;
  snapshot.version = std::string(version_header);
  snapshot.updated_at = std::move(updated_at);

  std::set<std::string> seen_entries;
  size_t pos = 0;
  size_t count = 0;
  while (pos < raw_body.size()) {
    const size_t nl = raw_body.find('\n', pos);
    if (nl == std::string_view::npos) {
      return std::nullopt;
    }
    const std::string_view line = raw_body.substr(pos, nl - pos);
    pos = nl + 1;
    if (line.size() < 2 || ++count > kMaxLinkV1Entries) {
      return std::nullopt;
    }
    const char prefix = line.front();
    const std::string_view host = line.substr(1);
    if ((prefix != '+' && prefix != '=' && prefix != '-' && prefix != '!') ||
        !IsSyntacticallyValidAutomaticRuleDomain(host) ||
        !seen_entries.emplace(line).second) {
      return std::nullopt;
    }
    switch (prefix) {
      case '+':
        snapshot.rules.proxy_domains.emplace_back(host);
        break;
      case '=':
        snapshot.rules.exact_proxy_hosts.emplace_back(host);
        break;
      case '-':
        snapshot.rules.direct_domains.emplace_back(host);
        break;
      case '!':
        snapshot.rules.exact_direct_hosts.emplace_back(host);
        break;
    }
  }

  if (snapshot.rules.TotalEntryCount() == 0) {
    return std::nullopt;
  }
  std::sort(snapshot.rules.proxy_domains.begin(),
            snapshot.rules.proxy_domains.end());
  std::sort(snapshot.rules.exact_proxy_hosts.begin(),
            snapshot.rules.exact_proxy_hosts.end());
  std::sort(snapshot.rules.direct_domains.begin(),
            snapshot.rules.direct_domains.end());
  std::sort(snapshot.rules.exact_direct_hosts.begin(),
            snapshot.rules.exact_direct_hosts.end());
  return snapshot;
}

MergedAutomaticRules MergeAutomaticRuleSources(
    NetworkRegion effective_region,
    bool community_enabled,
    const CommunityGeoSiteSnapshot& community_snapshot,
    bool gcsa_enabled,
    bool signed_in,
    const GcsaPortalRuleSnapshot* gcsa_snapshot,
    const std::set<std::string>& original_connection_sites,
    std::string_view portal_host,
    AutomaticDomainValidator domain_validator) {
  auto valid = [&](std::string_view candidate) {
    if (!IsSyntacticallyValidAutomaticRuleDomain(candidate)) {
      return false;
    }
    return !domain_validator || domain_validator(candidate);
  };

  MergedAutomaticRules out;
  std::set<std::string> proxy_dom, exact_proxy, direct_dom, exact_direct;

  auto absorb = [&](const AutomaticRuleSet& set, size_t* counter) {
    size_t added = 0;
    for (const auto& h : set.proxy_domains) {
      if (valid(h)) {
        proxy_dom.insert(h);
        ++added;
      }
    }
    for (const auto& h : set.exact_proxy_hosts) {
      if (valid(h)) {
        exact_proxy.insert(h);
        ++added;
      }
    }
    for (const auto& h : set.direct_domains) {
      if (valid(h)) {
        direct_dom.insert(h);
        ++added;
      }
    }
    for (const auto& h : set.exact_direct_hosts) {
      if (valid(h)) {
        exact_direct.insert(h);
        ++added;
      }
    }
    if (counter) {
      *counter += added;
    }
  };

  if (community_enabled) {
    if (effective_region == NetworkRegion::kMainlandChina) {
      absorb(community_snapshot.mainland_to_overseas,
             &out.active_community_entries);
    } else if (effective_region == NetworkRegion::kOutsideMainlandChina) {
      absorb(community_snapshot.overseas_to_mainland,
             &out.active_community_entries);
    }
  }

  // GCSA portal rules strictly require an authenticated portal session;
  // sign-out immediately excludes them even if the toggle pref remains true.
  if (gcsa_enabled && signed_in && gcsa_snapshot) {
    absorb(gcsa_snapshot->rules, &out.active_gcsa_entries);
  }

  // Mandatory direct endpoints for local network region detection so region
  // probes never measure the proxy egress IP.
  for (std::string_view region_probe : {"ip.gcsa.com", "ip.erjinyi.com"}) {
    if (valid(region_probe)) {
      direct_dom.emplace(region_probe);
    }
  }

  // Per-site "使用原有连接" overrides outrank every automatic proxy rule.
  for (const std::string& raw_site : original_connection_sites) {
    const std::string normalized = NormalizeHost(raw_site);
    if (valid(normalized)) {
      direct_dom.insert(normalized);
      exact_direct.insert(normalized);
    }
  }

  out.merged.proxy_domains.assign(proxy_dom.begin(), proxy_dom.end());
  out.merged.exact_proxy_hosts.assign(exact_proxy.begin(), exact_proxy.end());
  out.merged.direct_domains.assign(direct_dom.begin(), direct_dom.end());
  out.merged.exact_direct_hosts.assign(exact_direct.begin(),
                                       exact_direct.end());

  if (out.merged.proxy_domains.empty() &&
      out.merged.exact_proxy_hosts.empty()) {
    return out;
  }

  const std::string clean_portal = NormalizeHost(portal_host);
  const std::string effective_portal =
      clean_portal.empty() ? "localhost" : clean_portal;

  // LinkDomainRule::Parse requires global lexicographic order across entries:
  // '!' (0x21) < '+' (0x2B) < '-' (0x2D) < '=' (0x3D).
  std::vector<std::string> entries;
  entries.reserve(out.merged.TotalEntryCount());
  for (const auto& h : out.merged.exact_direct_hosts) {
    entries.push_back("!" + h);
  }
  for (const auto& h : out.merged.proxy_domains) {
    entries.push_back("+" + h);
  }
  for (const auto& h : out.merged.direct_domains) {
    entries.push_back("-" + h);
  }
  for (const auto& h : out.merged.exact_proxy_hosts) {
    entries.push_back("=" + h);
  }
  std::sort(entries.begin(), entries.end());
  entries.erase(std::unique(entries.begin(), entries.end()), entries.end());

  if (entries.size() > kMaxLinkV1Entries) {
    entries.resize(kMaxLinkV1Entries);
  }

  std::string serialized = "<aegis-link-v1:" + effective_portal + "|";
  for (const auto& entry : entries) {
    if (serialized.size() + entry.size() + 2 > kMaxLinkV1Bytes) {
      break;
    }
    serialized += entry;
    serialized.push_back('|');
  }
  serialized.push_back('>');
  out.link_v1_serialized_rule = std::move(serialized);
  return out;
}

AutomaticHostRouteDecision EvaluateAutomaticHostRoute(
    std::string_view raw_host,
    std::string_view portal_host,
    const std::set<std::string>& original_connection_sites,
    const MergedAutomaticRules& compiled) {
  const std::string host = NormalizeHost(raw_host);
  const std::string portal = NormalizeHost(portal_host);
  if (host.empty() || IsGlobalModeMandatoryBypassHost(host, portal) ||
      IsGlobalModeMandatoryBypassHost(host, "ip.gcsa.com") ||
      IsGlobalModeMandatoryBypassHost(host, "ip.erjinyi.com")) {
    return AutomaticHostRouteDecision::kDirectMandatoryBypass;
  }

  for (const std::string& orig : original_connection_sites) {
    const std::string clean_orig = NormalizeHost(orig);
    if (!clean_orig.empty() &&
        (host == clean_orig ||
         (host.size() > clean_orig.size() && host.ends_with(clean_orig) &&
          host[host.size() - clean_orig.size() - 1] == '.'))) {
      return AutomaticHostRouteDecision::kDirectPerSiteOriginal;
    }
  }

  if (std::binary_search(compiled.merged.exact_direct_hosts.begin(),
                         compiled.merged.exact_direct_hosts.end(), host)) {
    return AutomaticHostRouteDecision::kDirectRule;
  }

  bool proxy_match =
      std::binary_search(compiled.merged.exact_proxy_hosts.begin(),
                         compiled.merged.exact_proxy_hosts.end(), host);
  std::string_view suffix = host;
  while (!suffix.empty()) {
    if (std::binary_search(compiled.merged.direct_domains.begin(),
                           compiled.merged.direct_domains.end(), suffix)) {
      return AutomaticHostRouteDecision::kDirectRule;
    }
    proxy_match =
        proxy_match ||
        std::binary_search(compiled.merged.proxy_domains.begin(),
                           compiled.merged.proxy_domains.end(), suffix);
    const size_t dot = suffix.find('.');
    if (dot == std::string_view::npos) {
      break;
    }
    suffix.remove_prefix(dot + 1);
  }

  return proxy_match ? AutomaticHostRouteDecision::kProxyRule
                     : AutomaticHostRouteDecision::kDirectUnmatched;
}

}  // namespace aegis_access
