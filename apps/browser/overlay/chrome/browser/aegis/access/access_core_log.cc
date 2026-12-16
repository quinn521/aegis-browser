// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_core_log.h"

#include <algorithm>
#include <optional>
#include <utility>

#include "base/memory/raw_ref.h"
#include "base/strings/escape.h"
#include "base/strings/string_split.h"
#include "base/strings/string_tokenizer.h"
#include "base/strings/string_util.h"
#include "base/strings/utf_string_conversions.h"
#include "base/values.h"
#include "net/base/ip_address.h"
#include "url/gurl.h"

namespace aegis::access {
namespace {

constexpr size_t kMaxProtectedValues = 256;
constexpr size_t kMaxQueryFields = 256;
constexpr size_t kMaxQueryBytes = 8192;
constexpr std::string_view kLongS = "\xC5\xBF";
constexpr std::string_view kKelvinSign = "\xE2\x84\xAA";

// Outbound strings containing control bytes are rejected. A NUL prefix
// marks destination-only values. An empty suffix hides every destination.
constexpr char kDestinationOnly = '\0';

enum class PathFormat { kUrl, kRealityUrl, kTcpRequestTarget, kXhttpPath };
enum class MatchScope { kRecord, kDestination };

bool ContainsProtectedText(std::string_view text,
                           const std::vector<std::string>& values,
                           MatchScope scope) {
  if (values.empty())
    return false;
  const auto normalized = base::ToLowerASCII(text);
  return std::ranges::any_of(values, [&](std::string_view value) {
    if (value.starts_with(kDestinationOnly)) {
      if (scope == MatchScope::kRecord)
        return false;
      value.remove_prefix(1);
    }
    return normalized.find(value) != normalized.npos;
  });
}

bool HasControlBytes(std::string_view value) {
  return std::ranges::any_of(value, [](unsigned char c) {
    return c < 0x20 || c == 0x7f;
  });
}

bool HasEscapedControl(std::string_view text) {
  for (size_t at = text.find('%'); at != text.npos;
       at = text.find('%', at + 1)) {
    if (text.size() - at < 3 || !base::IsHexDigit(text[at + 1]) ||
        !base::IsHexDigit(text[at + 2])) {
      continue;
    }
    const int decoded = base::HexDigitToInt(text[at + 1]) * 16 +
                        base::HexDigitToInt(text[at + 2]);
    if (decoded < 0x20 || decoded == 0x7f)
      return true;
  }
  return false;
}

bool ValueHasEscapedControl(const base::Value& value);

bool DictHasEscapedControl(const base::DictValue& dict) {
  return std::ranges::any_of(dict, [](const auto& entry) {
    return ValueHasEscapedControl(entry.second);
  });
}

bool ValueHasEscapedControl(const base::Value& value) {
  if (const auto* text = value.GetIfString())
    return HasEscapedControl(*text);
  if (const auto* list = value.GetIfList())
    return std::ranges::any_of(*list, ValueHasEscapedControl);
  const auto* dict = value.GetIfDict();
  return dict && DictHasEscapedControl(*dict);
}

std::string CanonicalIpHost(const net::IPAddress &address) {
  if (address.IsIPv4MappedIPv6())
    return net::ConvertIPv4MappedIPv6ToIPv4(address).ToString();
  return address.IsIPv6() ? "[" + address.ToString() + "]" : address.ToString();
}

std::string CanonicalLogHost(std::string_view host) {
  if (host.starts_with('[') && host.ends_with(']')) {
    net::IPAddress address;
    if (address.AssignFromIPLiteral(host.substr(1, host.size() - 2)))
      return CanonicalIpHost(address);
  }
  if (host.ends_with('.'))
    host.remove_suffix(1);
  return std::string(host);
}

std::string_view WithoutTargetTransport(std::string_view target) {
  constexpr auto kIgnoreCase = base::CompareCase::INSENSITIVE_ASCII;
  if (base::StartsWith(target, "tcp:", kIgnoreCase) ||
      base::StartsWith(target, "udp:", kIgnoreCase)) {
    target.remove_prefix(4);
  }
  return target;
}

// Go's JSON matching folds long s and the Kelvin sign onto ASCII letters.
bool MatchesTransportKey(std::string_view field, std::string_view key) {
  for (char expected : key) {
    if (field.empty())
      return false;
    if (expected == 's' && field.starts_with(kLongS)) {
      field.remove_prefix(kLongS.size());
    } else if (expected == 'k' && field.starts_with(kKelvinSign)) {
      field.remove_prefix(kKelvinSign.size());
    } else if (base::ToLowerASCII(field.front()) == expected) {
      field.remove_prefix(1);
    } else {
      return false;
    }
  }
  return field.empty();
}

bool HasValidPercentEscapes(std::string_view field) {
  for (size_t percent = field.find('%'); percent != field.npos;
       percent = field.find('%', percent + 3)) {
    if (field.size() - percent < 3 || !base::IsHexDigit(field[percent + 1]) ||
        !base::IsHexDigit(field[percent + 2])) {
      return false;
    }
  }
  return true;
}

bool IsGoQueryField(std::string_view field) {
  return field.find(';') == field.npos && HasValidPercentEscapes(field);
}

bool ValidOptionalPort(std::string_view port) {
  return port.empty() ||
         (port.starts_with(':') &&
          std::ranges::all_of(port.substr(1), base::IsAsciiDigit<char>));
}

bool HasUriScheme(std::string_view value) {
  const auto colon = value.find(':');
  return colon != value.npos && colon > 0 && base::IsAsciiAlpha(value[0]) &&
         std::ranges::all_of(value.substr(1, colon - 1), [](char c) {
           return base::IsAsciiAlphaNumeric(c) || c == '+' || c == '-' ||
                  c == '.';
         });
}

bool IsGoAsciiHostByte(unsigned char c) {
  constexpr std::string_view kPunctuation = "!\"$&'()*+,-.:;<=>[]_~";
  return base::IsAsciiAlphaNumeric(c) ||
         kPunctuation.find(c) != kPunctuation.npos;
}

bool ValidGoHostBytes(std::string_view text, bool zone) {
  for (size_t i = 0; i < text.size(); ++i) {
    const unsigned char c = text[i];
    if (c == '%') {
      if (text.size() - i < 3 || !base::IsHexDigit(text[i + 1]) ||
          !base::IsHexDigit(text[i + 2])) {
        return false;
      }
      const auto decoded =
          static_cast<unsigned char>(base::HexDigitToInt(text[i + 1]) * 16 +
                                     base::HexDigitToInt(text[i + 2]));
      // Escaped ASCII is restricted to the IPv6 zone, apart from '%25'.
      if (decoded != '%' &&
          (zone ? decoded != ' ' && !IsGoAsciiHostByte(decoded)
                : decoded < 128)) {
        return false;
      }
      i += 2;
    } else if (c < 0x80 && !IsGoAsciiHostByte(c)) {
      return false;
    }
  }
  return true;
}

bool HasStrictEmbeddedIpv4(std::string_view literal) {
  if (literal.find('.') == literal.npos)
    return true;
  const size_t colon = literal.rfind(':');
  if (colon == literal.npos)
    return false;
  const auto octets =
      base::SplitStringPiece(literal.substr(colon + 1), ".",
                             base::KEEP_WHITESPACE, base::SPLIT_WANT_ALL);
  return octets.size() == 4 && std::ranges::all_of(octets, [](auto octet) {
           return !octet.empty() &&
                  !(octet.size() > 1 && octet.starts_with('0')) &&
                  std::ranges::all_of(octet, base::IsAsciiDigit<char>);
         });
}

bool ValidGoAuthority(std::string_view authority, bool strict_colons) {
  const size_t at = authority.rfind('@');
  if (at != authority.npos) {
    constexpr std::string_view kUserinfo = "-._:~!$&'()*+,;=%@";
    if (!std::ranges::all_of(authority.substr(0, at), [&](char c) {
          return base::IsAsciiAlphaNumeric(c) ||
                 kUserinfo.find(c) != kUserinfo.npos;
        })) {
      return false;
    }
    authority.remove_prefix(at + 1);
  }

  if (authority.starts_with('[')) {
    const size_t bracket = authority.rfind(']');
    if (authority.find('[', 1) != authority.npos || bracket == authority.npos ||
        !ValidOptionalPort(authority.substr(bracket + 1))) {
      return false;
    }
    const auto host = authority.substr(1, bracket - 1);
    const auto zone = host.find("%25");
    const auto literal = host.substr(0, zone);
    net::IPAddress ip;
    if (!HasStrictEmbeddedIpv4(literal) || !ip.AssignFromIPLiteral(literal) ||
        !ip.IsIPv6()) {
      return false;
    }
    if (zone == host.npos)
      return true;
    const auto zone_value = host.substr(zone + 3);
    return !zone_value.empty() && ValidGoHostBytes(zone_value, true);
  }

  const size_t colon =
      strict_colons ? authority.find(':') : authority.rfind(':');
  return authority.find('[') == authority.npos &&
         (colon == authority.npos ||
          ValidOptionalPort(authority.substr(colon))) &&
         ValidGoHostBytes(authority, false);
}

bool CanParseWebsocketUrl(std::string_view path, std::string_view fragment) {
  if (!HasValidPercentEscapes(fragment))
    return false;
  std::string_view scheme;
  const auto first_segment = path.substr(0, path.find('/'));
  if (const size_t colon = first_segment.find(':'); colon != path.npos) {
    scheme = first_segment.substr(0, colon);
    if (scheme.empty() || !base::IsAsciiAlpha(scheme.front()) ||
        !std::ranges::all_of(scheme, [](char c) {
          return base::IsAsciiAlphaNumeric(c) || c == '+' || c == '-' ||
                 c == '.';
        })) {
      return false;
    }
    path.remove_prefix(colon + 1);
    if (!path.starts_with('/'))
      return true;  // Go leaves a scheme's opaque path escaped.
  }
  if (!HasValidPercentEscapes(path))
    return false;
  if (path.starts_with("//") && (!scheme.empty() || !path.starts_with("///"))) {
    const auto after_slashes = path.substr(2);
    const bool strict_colons =
        base::EqualsCaseInsensitiveASCII(scheme, "http") ||
        base::EqualsCaseInsensitiveASCII(scheme, "https");
    return ValidGoAuthority(after_slashes.substr(0, after_slashes.find('/')),
                            strict_colons);
  }
  return true;
}

std::string NormalizeXraySelector(std::string_view value) {
  auto normalized = base::ToLowerASCII(value);
  // Go's simple mapping also lowers dotted capital I and the Kelvin sign
  // into ASCII. Other non-ASCII letters cannot form a supported selector.
  base::ReplaceSubstringsAfterOffset(&normalized, 0, "\xC4\xB0", "i");
  base::ReplaceSubstringsAfterOffset(&normalized, 0, kKelvinSign, "k");
  return normalized;
}

std::string TrimEndpointWhitespace(std::string_view value) {
  value = base::TrimWhitespaceASCII(value, base::TRIM_ALL);
  std::u16string unicode;
  if (!base::IsStringASCII(value) &&
      base::UTF8ToUTF16(value.data(), value.size(), &unicode)) {
    const auto trimmed =
        base::TrimWhitespace(std::u16string_view(unicode), base::TRIM_ALL);
    if (trimmed.size() != unicode.size())
      return base::UTF16ToUTF8(trimmed);
  }
  return std::string(value);
}

std::string DecodeQueryKey(std::string_view key) {
  return base::UnescapeBinaryURLComponent(
      key, base::UnescapeRule::REPLACE_PLUS_WITH_SPACE);
}

bool ConsumesEarlyData(std::string_view fields) {
  base::StringViewTokenizer tokenizer(fields, "&");
  while (tokenizer.GetNext()) {
    const auto field = tokenizer.token_piece();
    const size_t equals = field.find('=');
    if (IsGoQueryField(field) &&
        DecodeQueryKey(field.substr(0, equals)) == "ed")
      return equals != field.npos && equals + 1 < field.size();
  }
  return false;
}

class ProtectedValues {
 public:
  explicit ProtectedValues(std::vector<std::string>& values)
      : values_(values) {
    if (values.size() > kMaxProtectedValues ||
        std::ranges::find(values, "") != values.end()) {
      Suppress();
    }
  }

  void Add(std::string_view value) {
    if (!value.empty())
      AddNormalized(base::ToLowerASCII(value));
  }

  void AddDestination(std::string_view value) {
    if (!value.empty())
      AddNormalized(kDestinationOnly + base::ToLowerASCII(value));
  }

  void AddNormalized(std::string normalized) {
    if (exhausted_)
      return;
    if (std::ranges::find(*values_, normalized) != values_->end())
      return;
    if (values_->size() == kMaxProtectedValues) {
      Suppress();
      return;
    }
    values_->push_back(std::move(normalized));
  }

  bool Collect(const base::DictValue& outbound) {
    if (!AddFields(outbound))
      return false;
    if (const auto* stream = FindTransportDict(outbound, "streamsettings"))
      AddStreamPaths(*stream);
    return true;
  }

 private:
  const base::Value* FindTransportValue(const base::DictValue& dict,
                                        std::string_view key) {
    if (exhausted_)
      return nullptr;
    const base::Value* result = nullptr;
    bool ambiguous = false;
    for (auto entry : dict) {
      if (!MatchesTransportKey(entry.first, key))
        continue;
      if (result) {
        // Go can merge differently cased keys into one struct. Avoid
        // deriving a partial view of this field. Keep checking other fields.
        HideDestinations();
        if ((!ambiguous && ValueHasEscapedControl(*result)) ||
            ValueHasEscapedControl(entry.second)) {
          Suppress();
          return nullptr;
        }
        ambiguous = true;
      } else {
        result = &entry.second;
      }
    }
    return ambiguous ? nullptr : result;
  }

  const base::DictValue* FindTransportDict(const base::DictValue& dict,
                                           std::string_view key) {
    const auto* value = FindTransportValue(dict, key);
    return value ? value->GetIfDict() : nullptr;
  }

  std::optional<std::string_view> FindTransportString(
      const base::DictValue& dict,
      std::string_view key,
      bool nullable_pointer = false) {
    std::optional<std::string_view> result;
    // Chromium serializes dictionary entries in their iteration order. Go
    // applies repeated case-equivalent scalar keys in that same order.
    for (auto entry : dict) {
      if (!MatchesTransportKey(entry.first, key))
        continue;
      if (const auto* text = entry.second.GetIfString())
        result = *text;
      else if (nullable_pointer && entry.second.is_none())
        result.reset();
    }
    return result;
  }

  void AddStreamPaths(const base::DictValue& stream,
                      bool follow_download = true) {
    // Xray's method field takes precedence over network. Templates, masks,
    // and nested transport credentials can resolve at runtime. Their
    // destination is withheld while non-destination diagnostics still run.
    const auto configured_transport =
        FindTransportString(stream, "method", true)
            .value_or(
                FindTransportString(stream, "network", true).value_or(""));
    const auto transport = NormalizeXraySelector(configured_transport);
    const auto security = NormalizeXraySelector(
        FindTransportString(stream, "security").value_or(""));
    if (const auto* mask = FindTransportDict(stream, "finalmask")) {
      HideDestinations();
      if (DictHasEscapedControl(*mask))
        Suppress();
    }
    if (security == "tls") {
      if (const auto* tls = FindTransportDict(stream, "tlssettings")) {
        const auto ech =
            FindTransportString(*tls, "echconfiglist").value_or("");
        if (ech.find("://") != ech.npos) {
          HideDestinations();
          if (HasEscapedControl(ech))
            Suppress();
        }
      }
    }
    if (transport.empty() || transport == "tcp" || transport == "raw") {
      AddTcpRequestPaths(stream);
    } else if (transport == "ws" || transport == "websocket") {
      if (const auto* settings = FindTransportDict(stream, "wssettings")) {
        AddQueryValues(FindTransportString(*settings, "path").value_or(""),
                       PathFormat::kUrl);
      }
    } else if (transport != "grpc" && transport != "httpupgrade") {
      HideDestinations();
      if (transport == "xhttp" || transport == "splithttp") {
        CheckXhttpPaths(stream, follow_download);
      } else {
        constexpr std::pair<std::string_view, std::string_view> kOpaque[] = {
            {"kcp", "kcpsettings"},
            {"mkcp", "kcpsettings"},
            {"masque", "masquesettings"},
            {"xdrive", "xdrivesettings"},
            {"hysteria", "hysteriasettings"}};
        for (const auto& [selector, key] : kOpaque) {
          if (transport == selector) {
            if (const auto* settings = FindTransportDict(stream, key)) {
              if (DictHasEscapedControl(*settings))
                Suppress();
            }
            break;
          }
        }
      }
    }
    if (security == "reality") {
      if (const auto* settings = FindTransportDict(stream, "realitysettings")) {
        AddQueryValues(FindTransportString(*settings, "spiderx").value_or(""),
                       PathFormat::kRealityUrl);
      }
    }
  }

  bool HasEffectiveTransportObject(const base::DictValue& dict,
                                   std::string_view key) {
    bool present = false;
    for (auto entry : dict) {
      if (MatchesTransportKey(entry.first, key))
        present = entry.second.is_dict();
    }
    return present;
  }

  void CheckXhttpPaths(const base::DictValue& stream, bool follow_download) {
    const auto* settings = FindTransportDict(
        stream, HasEffectiveTransportObject(stream, "xhttpsettings")
                    ? "xhttpsettings"
                    : "splithttpsettings");
    if (!settings)
      return;
    // The XHTTP builder overwrites extra.Path with the outer path, then
    // uses download settings from the effective object.
    AddQueryValues(FindTransportString(*settings, "path").value_or(""),
                   PathFormat::kXhttpPath);
    if (!follow_download)
      return;
    // extra is json.RawMessage, so a present null selects an empty
    // object and does not inherit outer download settings.
    const base::Value* extra = nullptr;
    for (auto entry : *settings) {
      if (MatchesTransportKey(entry.first, "extra"))
        extra = &entry.second;
    }
    const auto* effective = extra ? extra->GetIfDict() : settings;
    if (effective) {
      if (const auto* download =
              FindTransportDict(*effective, "downloadsettings")) {
        AddStreamPaths(*download, false);
      }
    }
  }

  void AddTcpRequestPaths(const base::DictValue& stream) {
    const auto* settings = FindTransportDict(
        stream, HasEffectiveTransportObject(stream, "rawsettings")
                    ? "rawsettings"
                    : "tcpsettings");
    const auto* header =
        settings ? FindTransportDict(*settings, "header") : nullptr;
    // The upstream authenticator loader requires this exact discriminator.
    const auto* type = header ? header->FindString("type") : nullptr;
    if (!type || !base::EqualsCaseInsensitiveASCII(*type, "http"))
      return;
    const auto* request = FindTransportDict(*header, "request");
    const auto* path = request ? FindTransportValue(*request, "path") : nullptr;
    if (!path)
      return;
    if (const auto* paths = path->GetIfList()) {
      for (const auto& item : *paths) {
        if (const auto* text = item.GetIfString())
          AddQueryValues(*text, PathFormat::kTcpRequestTarget);
      }
    } else if (const auto* text = path->GetIfString()) {
      // The upstream StringList accepts a comma-separated scalar.
      const std::string_view paths_text = *text;
      base::StringViewTokenizer tokens(paths_text, ",");
      while (!exhausted_ && tokens.GetNext())
        AddQueryValues(tokens.token_piece(), PathFormat::kTcpRequestTarget);
    }
  }

  void AddQueryValues(std::string_view path, PathFormat format) {
    if (exhausted_)
      return;
    std::string_view fragment;
    const size_t fragment_start = path.find('#');
    if (fragment_start != path.npos)
      fragment = path.substr(fragment_start + 1);
    if (format == PathFormat::kUrl || format == PathFormat::kRealityUrl)
      path = path.substr(0, fragment_start);
    const size_t query = path.find('?');
    if (query == path.npos)
      return;
    auto fields = path.substr(query + 1);
    if (format == PathFormat::kXhttpPath)
      fields = fields.substr(0, fields.find('#'));
    if (fields.size() > kMaxQueryBytes - query_bytes_) {
      Suppress();
      return;
    }
    query_bytes_ += fields.size();
    const bool remove_early_data =
        format == PathFormat::kUrl &&
        CanParseWebsocketUrl(path.substr(0, query), fragment) &&
        ConsumesEarlyData(fields);
    const bool reality = format == PathFormat::kRealityUrl;
    constexpr std::string_view kRealityControls = "pctir";
    base::StringViewTokenizer tokenizer(fields, "&");
    while (!exhausted_ && tokenizer.GetNext()) {
      if (query_fields_++ == kMaxQueryFields) {
        Suppress();
        return;
      }
      const auto field = tokenizer.token_piece();
      const size_t equals = field.find('=');
      if (reality || remove_early_data) {
        if (!IsGoQueryField(field))
          continue;
        const auto key = DecodeQueryKey(field.substr(0, equals));
        if ((reality && key.size() == 1 &&
             kRealityControls.find(key[0]) != kRealityControls.npos) ||
            (remove_early_data && key == "ed")) {
          continue;
        }
      }
      if (equals == field.npos)
        continue;
      const auto encoded = field.substr(equals + 1);
      if (encoded.empty())
        continue;
      const auto decoded = base::UnescapeBinaryURLComponent(encoded);
      // A decoded control byte could split the value across log records.
      if (HasControlBytes(decoded)) {
        Suppress();
        return;
      }
      if (destinations_hidden_)
        continue;
      const auto form_decoded = base::UnescapeBinaryURLComponent(
          encoded, base::UnescapeRule::REPLACE_PLUS_WITH_SPACE);
      AddQueryValue(encoded, decoded, form_decoded);
    }
  }

  // Preserve protection for all other legacy outbound strings.
  bool AddFields(const base::Value& value, std::string_view field = {}) {
    if (value.is_dict())
      return AddFields(value.GetDict());
    if (value.is_list())
      return std::ranges::all_of(value.GetList(), [this](const auto& item) {
        return AddFields(item);
      });
    if (!value.is_string())
      return true;
    const auto& text = value.GetString();
    if (HasControlBytes(text))
      return false;
    const bool structural = (field == "protocol" && text == "vless") ||
                            (field == "network" && text == "tcp") ||
                            (field == "security" && text == "reality") ||
                            (field == "flow" && text == "xtls-rprx-vision") ||
                            (field == "encryption" && text == "none");
    if (!structural)
      Add(text);
    return true;
  }

  bool AddFields(const base::DictValue& dict) {
    for (auto entry : dict) {
      if (!AddFields(entry.second, entry.first))
        return false;
    }
    return true;
  }

   void AddHost(std::string_view host) {
     AddDestination(host);
     AddDestination(CanonicalLogHost(host));
   }

  std::string AddQueryLiteral(std::string_view value) {
    AddDestination(value);
    auto trimmed = TrimEndpointWhitespace(value);
    AddDestination(trimmed);
    return trimmed;
  }

  static std::optional<std::string_view> ExplicitQueryAuthority(
      std::string_view target) {
    target = WithoutTargetTransport(target);
    if (target.starts_with("//"))
      return target.substr(2);
    if (HasUriScheme(target)) {
      const auto colon = target.find(':');
      if (target.substr(colon).starts_with("://"))
        return target.substr(colon + 3);
    }
    return std::nullopt;
  }

  enum class QueryTargetFormat { kBare, kLiteralUrl, kEncodedUrl };

  struct QueryAuthority {
    std::string_view raw;
    QueryTargetFormat format;
  };

  static std::optional<QueryAuthority> FindRawQueryAuthority(
      std::string_view raw) {
    if (const auto authority = ExplicitQueryAuthority(raw))
      return QueryAuthority{*authority, QueryTargetFormat::kLiteralUrl};
    for (auto rule :
         {base::UnescapeRule::NORMAL,
          base::UnescapeRule::REPLACE_PLUS_WITH_SPACE}) {
      const auto decoded = base::UnescapeBinaryURLComponent(raw, rule);
      const auto trimmed = TrimEndpointWhitespace(decoded);
      if (const auto authority = ExplicitQueryAuthority(trimmed)) {
        const auto target = WithoutTargetTransport(trimmed);
        const size_t start =
            decoded.find(trimmed) + (target.data() - trimmed.data());
        const auto url_prefix =
            target.substr(0, authority->data() - target.data());
        const auto raw_start = PrefixBeforeDecodedOffset(raw, start).size();
        const auto raw_end =
            PrefixBeforeDecodedOffset(raw, start + url_prefix.size()).size();
        // Padding and transport prefixes do not determine URL spelling.
        const bool literal =
            raw.substr(raw_start, raw_end - raw_start) == url_prefix;
        return QueryAuthority{raw.substr(raw_end),
                              literal ? QueryTargetFormat::kLiteralUrl
                                      : QueryTargetFormat::kEncodedUrl};
      }
    }
    return std::nullopt;
  }

  static std::string_view WithoutBracketedQueryUserinfo(
      std::string_view target) {
    if (!target.starts_with('['))
      return target;
    const auto close = target.find(']');
    if (close != target.npos && target.substr(close + 1).starts_with('@'))
      return target.substr(close + 2);
    return target;
  }

  void AddQueryValue(std::string_view encoded,
                     std::string_view decoded,
                     std::string_view form_decoded) {
    AddQueryLiteral(encoded);
    AddQueryLiteral(decoded);
    const auto form_literal = AddQueryLiteral(form_decoded);
    if (form_literal.empty())
      return;
    const size_t literal_offset = form_decoded.find(form_literal);
    if (literal_offset == form_decoded.npos)
      return;
    const auto raw_trimmed = TrimEndpointWhitespace(encoded.substr(
        PrefixBeforeDecodedOffset(encoded, literal_offset).size()));
    const std::string_view raw = raw_trimmed;
    // The access-log grammar ends its target at the first space.
    const auto raw_token = raw.substr(0, raw.find(' '));
    if (const auto authority = FindRawQueryAuthority(raw_token)) {
      AddExplicitQueryHost(authority->raw, authority->format);
      return;
    }

    auto target = form_decoded.substr(literal_offset, form_literal.size());
    const auto unprefixed = WithoutTargetTransport(target);
    const auto endpoint = WithoutBracketedQueryUserinfo(unprefixed);
    if (endpoint.size() != unprefixed.size()) {
      // Consume the group in both encodings so no subsequent host check
      // interprets an escaped delimiter inside userinfo as a path.
      const size_t offset = endpoint.data() - form_decoded.data();
      const auto prefix = PrefixBeforeDecodedOffset(encoded, offset);
      if (prefix.find_first_of("/?#\\") != prefix.npos)
        return;
      encoded.remove_prefix(prefix.size());
      form_decoded.remove_prefix(offset);
      target = endpoint;
    }
    AddBareQueryTarget(encoded, form_decoded, target);
  }

  void AddBareQueryTarget(std::string_view encoded,
                          std::string_view form_decoded,
                          std::string_view trimmed) {
    const auto target = trimmed.substr(0, trimmed.find(' '));
    if (target.empty() || !CanDeriveBareEndpoint(target))
      return;
    const auto unprefixed = WithoutTargetTransport(target);
    // A numeric suffix is the port of a bare host named tcp or udp.
    const bool has_transport_prefix =
        unprefixed.size() != target.size() &&
        !std::ranges::all_of(unprefixed, base::IsAsciiDigit<char>);
    const auto decoded_target =
        has_transport_prefix ? WithoutTargetTransport(trimmed) : trimmed;
    const size_t offset = decoded_target.data() - form_decoded.data();
    const auto raw_target =
        encoded.substr(PrefixBeforeDecodedOffset(encoded, offset).size());
    const auto endpoint = SelectQueryEndpoint(raw_target, decoded_target,
                                              QueryTargetFormat::kBare);
    if (endpoint.empty())
      return;
    const size_t host_start = endpoint.data() - decoded_target.data();
    const size_t host_end = host_start + endpoint.size();
    // A bare endpoint has no path. The raw spelling must respect the same
    // boundary as the decoded spelling.
    const auto suffix = decoded_target.substr(host_end);
    if (!suffix.empty() && !suffix.starts_with(' '))
      return;
    const auto raw_prefix = PrefixBeforeDecodedOffset(raw_target, host_start);
    if (raw_prefix.find_first_of("/?#\\") != raw_prefix.npos)
      return;
    AddQueryTarget(endpoint);
    const auto raw_host = PrefixBeforeDecodedOffset(raw_target, host_end)
                              .substr(raw_prefix.size());
    if (raw_host != endpoint)
      AddQueryTarget(raw_host);
    const auto percent_host = base::UnescapeBinaryURLComponent(raw_host);
    if (percent_host != raw_host && percent_host != endpoint)
      AddQueryTarget(percent_host);
  }

  void AddQueryTarget(std::string_view value) {
    if (value.empty() || exhausted_)
      return;
    if (value.starts_with('[')) {
      if (BracketedQueryEndpointEnd(value) == value.size())
        AddAuthorityHost(value);
      return;
    }
    if (value.find_first_of(" /?#\\") != value.npos)
      return;
    if (AddIpHost(value))
      return;
    AddBareEndpointHost(value);
  }

  static bool CanDeriveBareEndpoint(std::string_view value) {
    if (value.starts_with('/') || value.starts_with('\\'))
      return false;
    // Explicit URL authorities are extracted separately. An @ in
    // an opaque URI or network path does not identify bare endpoint userinfo.
    const auto at = value.rfind('@');
    return at == value.npos ||
           WithoutTargetTransport(value).size() != value.size() ||
           !HasUriScheme(value.substr(0, at));
  }

  static size_t QueryEndpointEnd(std::string_view value) {
    // One query decode has already occurred. A remaining %20 belongs to
    // the value itself and can be an inner URL escape.
    return value.find_first_of(" /?#\\");
  }

  static bool IsQueryHost(std::string_view host) {
    if (host.empty() || host.find_first_of(" /?#\\@[]") != host.npos)
      return false;
    if (host.find(':') != host.npos)
      return ParseQueryIpHost(host).has_value();
    return GURL("https://" + std::string(host)).is_valid();
  }

  static std::optional<size_t> BracketedQueryEndpointEnd(
      std::string_view value) {
    if (!value.starts_with('['))
      return std::nullopt;
    const auto close = value.find(']');
    if (close >= value.find_first_of("/?#\\"))
      return std::nullopt;
    const auto host = TrimEndpointWhitespace(value.substr(1, close - 1));
    if (!IsQueryHost(host))
      return std::nullopt;
    const auto suffix = value.substr(close + 1);
    const auto port = suffix.substr(0, QueryEndpointEnd(suffix));
    if (!ValidOptionalPort(port))
      return std::nullopt;
    return close + 1 + port.size();
  }

  static std::string_view BoundQueryEndpoint(std::string_view value) {
    if (const auto end = BracketedQueryEndpointEnd(value))
      return value.substr(0, *end);
    const auto boundary = QueryEndpointEnd(value);
    const auto userinfo = value.rfind("@[", boundary);
    if (userinfo != value.npos) {
      const auto endpoint = value.substr(userinfo + 1);
      if (const auto end = BracketedQueryEndpointEnd(endpoint))
        return endpoint.substr(0, *end);
    }
    value = value.substr(0, boundary);
    if (const auto final_userinfo = value.rfind('@');
        final_userinfo != value.npos) {
      value.remove_prefix(final_userinfo + 1);
    }
    if (value.starts_with('['))
      return BracketedQueryEndpointEnd(value) ? value : std::string_view();
    if (ParseQueryIpHost(value))
      return value;
    const auto port = value.find(':');
    const auto host = value.substr(0, port);
    if (!IsQueryHost(host) ||
        (port != value.npos && !ValidOptionalPort(value.substr(port)))) {
      return {};
    }
    return value;
  }

  static std::string_view SelectQueryEndpoint(std::string_view raw,
                                             std::string_view decoded,
                                             QueryTargetFormat format) {
    const bool bare = format == QueryTargetFormat::kBare;
    // A raw separator can belong to a note when the URL itself was encoded.
    const auto literal_userinfo = format == QueryTargetFormat::kLiteralUrl
                                      ? raw.find('@')
                                      : raw.npos;
    const auto ungrouped = WithoutBracketedQueryUserinfo(decoded);
    if (ungrouped.size() != decoded.size()) {
      const auto raw_group = PrefixBeforeDecodedOffset(
          raw, ungrouped.data() - decoded.data());
      if (literal_userinfo == raw.npos || raw_group.ends_with('@'))
        return BoundQueryEndpoint(ungrouped);
    }
    if (const auto end = BracketedQueryEndpointEnd(decoded);
        end && (literal_userinfo == raw.npos || raw.starts_with('['))) {
      return decoded.substr(0, *end);
    }
    if (bare && decoded.starts_with('['))
      return {};

    const auto userinfo = decoded.find('@');
    if (userinfo == decoded.npos)
      return BoundQueryEndpoint(decoded);
    const auto space = decoded.find(' ');
    if (const auto boundary = QueryEndpointEnd(decoded); boundary < userinfo) {
      const auto endpoint = BoundQueryEndpoint(decoded);
      if (bare && boundary == space)
        return endpoint;
      const auto raw_tail =
          raw.substr(PrefixBeforeDecodedOffset(raw, boundary).size());
      if (literal_userinfo == raw.npos && !endpoint.empty() &&
          endpoint.size() == boundary &&
          (raw_tail.starts_with('+') ||
           endpoint.find_first_of(".:") != endpoint.npos)) {
        return endpoint;
      }
    }
    // A decoded @ may be part of escaped userinfo. Advance past it only
    // when the following span cannot supply a complete endpoint.
    const auto path = decoded.find_first_of("/?#\\");
    const auto limit = bare ? space : decoded.npos;
    for (auto separator = userinfo; separator < limit;
         separator = decoded.find('@', separator + 1)) {
      if (separator > path &&
          !raw.substr(PrefixBeforeDecodedOffset(raw, separator).size())
               .starts_with('@')) {
        continue;
      }
      if (const auto endpoint =
              BoundQueryEndpoint(decoded.substr(separator + 1));
          !endpoint.empty()) {
        const size_t start = endpoint.data() - decoded.data();
        const size_t end = start + endpoint.size();
        const auto suffix = decoded.substr(end);
        // Raw brackets establish an authority before a later note.
        const bool literal_bracketed_host =
            endpoint.starts_with('[') &&
            raw.substr(PrefixBeforeDecodedOffset(raw, start).size())
                .starts_with('[');
        if (literal_userinfo != raw.npos && !literal_bracketed_host &&
            !suffix.empty() &&
            literal_userinfo >= PrefixBeforeDecodedOffset(raw, end).size()) {
          continue;
        }
        return endpoint;
      }
    }
    return BoundQueryEndpoint(decoded);
  }

  void AddExplicitQueryHost(std::string_view raw, QueryTargetFormat format) {
    raw = raw.substr(0, raw.find_first_of("/?#\\"));
    const auto decoded = base::UnescapeBinaryURLComponent(
        raw, base::UnescapeRule::REPLACE_PLUS_WITH_SPACE);
    const auto trimmed = TrimEndpointWhitespace(decoded);
    if (trimmed.empty())
      return;
    const auto start = decoded.find(trimmed);
    const auto authority = SelectQueryEndpoint(
        raw.substr(PrefixBeforeDecodedOffset(raw, start).size()),
        std::string_view(decoded).substr(start, trimmed.size()), format);
    if (authority.empty())
      return;
    AddAuthorityHost(authority);
    const size_t offset = authority.data() - decoded.data();
    const auto raw_end = PrefixBeforeDecodedOffset(raw, offset + authority.size());
    const auto raw_host =
        raw_end.substr(PrefixBeforeDecodedOffset(raw, offset).size());
    AddAuthorityHost(raw_host);
    const auto percent_host = base::UnescapeBinaryURLComponent(raw_host);
    if (percent_host != authority && percent_host != raw_host)
      AddAuthorityHost(percent_host);
  }

  static std::string_view PrefixBeforeDecodedOffset(std::string_view raw,
                                                   size_t offset) {
    if (offset == raw.npos)
      return raw;
    size_t raw_offset = 0;
    while (offset > 0 && raw_offset < raw.size()) {
      const bool escaped = raw[raw_offset] == '%' &&
          raw.size() - raw_offset >= 3 &&
          base::IsHexDigit(raw[raw_offset + 1]) &&
          base::IsHexDigit(raw[raw_offset + 2]);
      raw_offset += escaped ? 3 : 1;
      --offset;
    }
    return raw.substr(0, raw_offset);
  }

  void AddBareEndpointHost(std::string_view authority) {
    const auto userinfo =
        authority.starts_with('[') ? authority.npos : authority.rfind('@');
    const auto endpoint = userinfo == authority.npos
                              ? authority
                              : authority.substr(userinfo + 1);
    if (endpoint.starts_with('[')) {
      if (!BracketedQueryEndpointEnd(endpoint))
        return;
    } else {
      const auto separator = endpoint.find(':');
      if (!IsQueryHost(endpoint.substr(0, separator)) ||
          (separator != endpoint.npos &&
           !ValidOptionalPort(endpoint.substr(separator)))) {
        return;
      }
    }
    AddAuthorityHost(endpoint);
  }

  static std::optional<net::IPAddress> ParseQueryIpHost(std::string_view value) {
    const size_t zone = value.find('%');
    net::IPAddress address;
    if (!address.AssignFromIPLiteral(value.substr(0, zone)))
      return std::nullopt;
    // The Go HTTP wire authority has no IPv6 zone even when the dial uses one.
    if (zone != value.npos && (!address.IsIPv6() || zone + 1 == value.size()))
      return std::nullopt;
    return address;
  }

  bool AddIpHost(std::string_view value) {
    const auto address = ParseQueryIpHost(value);
    if (!address)
      return false;
    AddDestination(CanonicalIpHost(*address));
    return true;
  }

  void AddAuthorityHost(std::string_view authority) {
    const GURL as_endpoint("https://" + std::string(authority));
    if (as_endpoint.has_host())
      AddHost(as_endpoint.host());
    if (authority.starts_with('[')) {
      const auto bracket = authority.find(']');
      AddHost(authority.substr(0, bracket == authority.npos ? bracket
                                                            : bracket + 1));
      if (bracket != authority.npos) {
        // Go's SplitHostPort accepts bracketed DNS names as well as IPv6.
        const auto unbracketed =
            TrimEndpointWhitespace(authority.substr(1, bracket - 1));
        if (!AddIpHost(unbracketed) &&
            unbracketed.find(':') == unbracketed.npos) {
          const GURL canonical("https://" + unbracketed);
          if (canonical.has_host())
            AddHost(canonical.host());
          AddHost(unbracketed);
        }
      }
    } else {
      AddHost(TrimEndpointWhitespace(authority.substr(0, authority.find(':'))));
    }
  }

  void HideDestinations() {
    AddNormalized(std::string(1, kDestinationOnly));
    destinations_hidden_ = true;
  }

  void Suppress() {
    *values_ = {""};
    exhausted_ = true;
  }

  const raw_ref<std::vector<std::string>> values_;
  size_t query_bytes_ = 0;
  size_t query_fields_ = 0;
  bool exhausted_ = false;
  bool destinations_hidden_ = false;
};

}  // namespace

bool CollectAccessCoreLogProtectedValues(const base::DictValue& outbound,
                                         std::vector<std::string>& values) {
  return ProtectedValues(values).Collect(outbound);
}

AccessCoreLog::AccessCoreLog() = default;
AccessCoreLog::~AccessCoreLog() = default;

bool AccessCoreLog::ContainsProtectedValue(
    std::string_view text,
    const std::vector<std::string>& secrets) {
  return ContainsProtectedText(text, secrets, MatchScope::kRecord);
}

bool AccessCoreLog::ContainsProtectedTarget(
    std::string_view target,
    const std::vector<std::string>& active,
    const std::vector<std::string>& history) {
  const auto authority = LogTargetEndpoint(target);
  if (ContainsProtectedText(authority, active, MatchScope::kDestination) ||
      ContainsProtectedText(authority, history, MatchScope::kDestination) ||
      (authority.size() != target.size() &&
       (ContainsProtectedValue(target, active) ||
        ContainsProtectedValue(target, history)))) {
    return true;
  }
  if (active.empty() && history.empty())
    return false;
  // SafeTarget has already restricted this token to an authority.
  const GURL canonical("https://" + std::string(authority));
  if (!canonical.is_valid())
    return false;
  const auto host = CanonicalLogHost(canonical.host());
  return ContainsProtectedText(host, active, MatchScope::kDestination) ||
         ContainsProtectedText(host, history, MatchScope::kDestination);
}
}  // namespace aegis::access
