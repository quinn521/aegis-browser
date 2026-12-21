// Copyright 2026 GCSA
#include "chrome/browser/ui/webui/aegis/link_account_core.h"

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <memory>
#include <optional>
#include <utility>

#include "base/functional/bind.h"
#include "base/json/json_reader.h"
#include "base/memory/raw_ptr.h"
#include "base/strings/string_number_conversions.h"
#include "base/strings/stringprintf.h"
#include "base/supports_user_data.h"
#include "base/time/time.h"
#include "base/timer/timer.h"
#include "build/build_config.h"
#include "chrome/browser/aegis/access/access_build_channel.h"
#include "chrome/browser/profiles/profile.h"
#include "chrome/browser/ui/webui/aegis/link_portal_origin.h"
#include "chrome/common/aegis/link_account.h"
#include "components/prefs/pref_service.h"
#include "content/public/browser/storage_partition.h"
#include "crypto/hash.h"
#include "mojo/public/cpp/bindings/receiver.h"
#include "net/base/isolation_info.h"
#include "net/base/load_flags.h"
#include "net/base/network_change_notifier.h"
#include "net/cookies/cookie_change_dispatcher.h"
#include "net/traffic_annotation/network_traffic_annotation.h"
#include "services/network/public/cpp/resource_request.h"
#include "services/network/public/cpp/simple_url_loader.h"
#include "services/network/public/mojom/cookie_manager.mojom.h"
#include "services/network/public/mojom/url_response_head.mojom.h"
#include "url/gurl.h"
#include "url/origin.h"

namespace aegis::link {
namespace {

const char kAccountCoreKey[] = "aegis.link.account_core";
constexpr char kPortalRuleVersionHeader[] = "X-Aegis-Rules-Version";
constexpr size_t kMaxPortalRuleBytes = 512 * 1024;
constexpr uint32_t kMaxSessionRetryAttempts = 5;
constexpr base::TimeDelta kInitialSessionRetryDelay = base::Seconds(5);
constexpr uint32_t kMaxCookieListenerRebindExponent = 6;
constexpr base::TimeDelta kInitialCookieListenerRebindDelay =
    base::Milliseconds(100);

std::string FormatUtcIso8601(base::Time time) {
  base::Time::Exploded exp{};
  time.UTCExplode(&exp);
  if (!exp.HasValidValues()) {
    return std::string();
  }
  return base::StringPrintf("%04d-%02d-%02dT%02d:%02d:%02dZ", exp.year,
                            exp.month, exp.day_of_month, exp.hour, exp.minute,
                            exp.second);
}

std::string Field(const base::DictValue& row, std::string_view key) {
  const auto* value = row.FindString(key);
  return value ? *value : std::string();
}

std::optional<std::string_view> OptionalField(const base::DictValue& row,
                                              std::string_view key) {
  const auto* value = row.FindString(key);
  if (!value) {
    return std::nullopt;
  }
  return std::string_view(*value);
}

std::optional<std::string> OptionalByteCounterField(const base::DictValue& row,
                                                    std::string_view key) {
  const base::Value* value = row.Find(key);
  if (!value) {
    return std::nullopt;
  }
  if (const auto* text = value->GetIfString()) {
    return *text;
  }
  if (const auto int_val = value->GetIfInt()) {
    if (*int_val < 0) {
      return std::nullopt;
    }
    return base::NumberToString(static_cast<uint64_t>(*int_val));
  }
  if (const auto dbl_val = value->GetIfDouble()) {
    // JSON integers > INT32_MAX decode as double in base::Value; admit exact
    // non-negative integers within the IEEE-754 53-bit safe range (<= 8 PiB).
    constexpr double kMaxExactJsonInteger = 9007199254740992.0;  // 2^53
    if (!std::isfinite(*dbl_val) || *dbl_val < 0.0 ||
        *dbl_val > kMaxExactJsonInteger || std::trunc(*dbl_val) != *dbl_val) {
      return std::nullopt;
    }
    return base::NumberToString(static_cast<uint64_t>(*dbl_val));
  }
  return std::nullopt;
}

aegis_access::PortalProxyNodeInput ToNodeInput(const base::DictValue& row) {
  const auto* short_id = row.FindString("short_id");
  const std::string auth = row.FindString("auth") ? Field(row, "auth")
                                                  : Field(row, "password");
  const std::string path = row.FindString("xhttp_path")
                               ? Field(row, "xhttp_path")
                               : Field(row, "path");
  const std::string xhttp_host = row.FindString("xhttp_host")
                                     ? Field(row, "xhttp_host")
                                     : Field(row, "http_host");
  const std::string xhttp_mode = row.FindString("xhttp_mode")
                                     ? Field(row, "xhttp_mode")
                                     : Field(row, "mode");
  const bool allow_insecure =
      row.FindBool("allow_insecure").value_or(false) ||
      row.FindBool("allowInsecure").value_or(false);
  return aegis_access::PortalProxyNodeInput{
      .id = Field(row, "id"),
      .name = Field(row, "name"),
      .host = Field(row, "host"),
      .port = row.FindInt("port").value_or(0),
      .server_name = Field(row, "server_name"),
      .public_key = Field(row, "public_key"),
      .has_short_id = short_id != nullptr,
      .short_id = short_id ? *short_id : std::string(),
      .uuid = Field(row, "uuid"),
      .protocol = Field(row, "protocol"),
      .transport = Field(row, "transport"),
      .security = Field(row, "security"),
      .flow = Field(row, "flow"),
      .role = Field(row, "role"),
      .fingerprint = Field(row, "fingerprint"),
      .auth = auth,
      .path = path,
      .xhttp_host = xhttp_host,
      .xhttp_mode = xhttp_mode,
      .up_mbps = row.FindInt("up_mbps").value_or(0),
      .down_mbps = row.FindInt("down_mbps").value_or(0),
      .allow_insecure = allow_insecure,
  };
}

class AccountCore final
    : public base::SupportsUserData::Data,
      public network::mojom::CookieChangeListener,
      public net::NetworkChangeNotifier::NetworkChangeObserver {
 public:
  explicit AccountCore(Profile* profile) : profile_(profile) {
    net::NetworkChangeNotifier::AddNetworkChangeObserver(this);
  }

  ~AccountCore() override {
    net::NetworkChangeNotifier::RemoveNetworkChangeObserver(this);
  }

  void Bind(const std::string& account) {
    const std::string admitted =
        IsAccountAccelerationAdmitted(profile_) ? account : std::string();
    session_verification_pending_ = false;
    session_retry_attempts_ = 0;
    session_retry_timer_.Stop();
    cookie_listener_rebind_attempts_ = 0;
    cookie_rebind_timer_.Stop();
    const bool revoking = admitted.empty();
    if (revoking) {
      session_loader_.reset();
      ClearCachedAccountIdentityPrefs();
    }
    if (account_ == admitted) {
      if (revoking && !session_revoked_) {
        session_revoked_ = true;
        ++generation_;
        observers_.Notify();
      }
      return;
    }
    ++generation_;
    timer_.Stop();
    listener_.reset();
    session_loader_.reset();
    loader_.reset();
    rule_loader_.reset();
    pending_rule_version_.clear();
    nodes_.clear();
    gcsa_rules_.reset();
    failed_ = false;
    account_ = admitted;
    session_revoked_ = account_.empty();
    if (account_.empty()) {
      observers_.Notify();
      return;
    }
    RestoreCachedRulesForSession();
    BindCookieChangeListener();
    Refresh();
    observers_.Notify();
  }

  const std::string& account() const { return account_; }

  AccountCatalogSnapshot Snapshot() const {
    return AccountCatalogSnapshot{
        .account_id = account_,
        .generation = generation_,
        .loading = loader_ != nullptr,
        .failed = failed_,
        .session_revoked = session_revoked_,
        .nodes = nodes_,
    };
  }

  base::CallbackListSubscription AddObserver(base::RepeatingClosure observer) {
    return observers_.Add(std::move(observer));
  }

  std::optional<aegis_access::GcsaPortalRuleSnapshot> GcsaRules() const {
    if (account_.empty()) {
      return std::nullopt;
    }
    return gcsa_rules_;
  }

  bool IsRulesLoading() const { return rule_loader_ != nullptr; }

  void TriggerRefresh() {
    if (!account_.empty() && !loader_) {
      Refresh();
    } else if (account_.empty() && !session_loader_) {
      session_retry_attempts_ = 0;
      RefreshSession();
    }
  }

  void RefreshSession() {
    session_retry_timer_.Stop();
    // 本机解除关联后门户 Cookie 可能仍然有效。只有显式登录能恢复关联。
    if (profile_->GetPrefs()->GetBoolean(kLocallyUnlinked)) {
      RevokeSession();
      return;
    }
    if (!IsAccountAccelerationAdmitted(profile_) || session_loader_) {
      return;
    }
    session_verification_pending_ = true;
    constexpr auto annotation = net::DefineNetworkTrafficAnnotation(
        "aegis_link_account_core_session_restore", R"(
        semantics {
          sender: "Aegis account session restore"
          description: "Validates the persisted first-party portal session after startup or process recycle."
          trigger: "Profile startup when managed website acceleration protection is enabled."
          data: "First-party portal session cookie. No browsing history."
          destination: OTHER
          destination_other: "Configured Aegis Link portal"
        }
        policy {
          cookies_allowed: YES
          cookies_store: "Regular profile"
          setting: "Sign out of Aegis Link or switch Website Acceleration to Manual."
          policy_exception_justification: "Fail-closed startup verification for persisted acceleration intent."
        })");
    auto request = BuildPortalGetRequest("/api/v1/auth/session");
    request->headers.RemoveHeader("X-Aegis-Browser-Account");
    session_loader_ =
        network::SimpleURLLoader::Create(std::move(request), annotation);
    session_loader_->SetTimeoutDuration(base::Seconds(10));
    session_loader_->SetAllowHttpErrorResults(true);
    session_loader_->DownloadToString(
        profile_->GetDefaultStoragePartition()
            ->GetURLLoaderFactoryForBrowserProcess()
            .get(),
        base::BindOnce(&AccountCore::SessionReceived, base::Unretained(this)),
        128 * 1024);
  }

  void SetGcsaRulesForTesting(
      std::optional<aegis_access::GcsaPortalRuleSnapshot> rules) {
    gcsa_rules_ = std::move(rules);
    observers_.Notify();
  }

 private:
  void OnNetworkChanged(
      net::NetworkChangeNotifier::ConnectionType type) override {
    if (type != net::NetworkChangeNotifier::CONNECTION_NONE &&
        session_verification_pending_ && !session_loader_) {
      session_retry_attempts_ = 0;
      RefreshSession();
    }
  }

  void BindCookieChangeListener() {
    listener_.reset();
    if (account_.empty() || !profile_ ||
        !profile_->GetDefaultStoragePartition()) {
      return;
    }
    profile_->GetDefaultStoragePartition()
        ->GetCookieManagerForBrowserProcess()
        ->AddCookieChangeListener(portal_, std::nullopt,
                                  listener_.BindNewPipeAndPassRemote());
    listener_.set_disconnect_handler(base::BindOnce(
        &AccountCore::OnCookieListenerDisconnected, base::Unretained(this)));
  }

  void OnCookieListenerDisconnected() {
    listener_.reset();
    if (account_.empty() || !IsAccountAccelerationAdmitted(profile_)) {
      return;
    }
    // NetworkService crash/restart drops CookieChangeListener without meaning
    // the user signed out. Defer re-attachment onto the replacement
    // CookieManager and re-verify the first-party portal session (which
    // revokes only on explicit 401/403 or invalid session response).
    const uint32_t shift = std::min(cookie_listener_rebind_attempts_,
                                    kMaxCookieListenerRebindExponent);
    const base::TimeDelta delay =
        kInitialCookieListenerRebindDelay * (1u << shift);
    ++cookie_listener_rebind_attempts_;
    cookie_rebind_timer_.Start(FROM_HERE, delay, this,
                               &AccountCore::RebindCookieListenerAndVerify);
  }

  void RebindCookieListenerAndVerify() {
    if (account_.empty() || !IsAccountAccelerationAdmitted(profile_)) {
      return;
    }
    BindCookieChangeListener();
    session_retry_attempts_ = 0;
    RefreshSession();
  }

  void ClearCachedAccountIdentityPrefs() {
    auto* prefs = profile_->GetPrefs();
    if (!prefs) {
      return;
    }
    if (prefs->FindPreference(kEmail)) {
      prefs->ClearPref(kEmail);
    }
    if (prefs->FindPreference(kDisplayName)) {
      prefs->ClearPref(kDisplayName);
    }
  }

  void RevokeSession() { Bind(std::string()); }

  void OnCookieChange(const net::CookieChangeInfo& change) override {
    cookie_listener_rebind_attempts_ = 0;
    using Cause = net::CookieChangeCause;
    if (change.cause == Cause::OVERWRITE ||
        change.cause == Cause::INSERTED_NO_CHANGE_OVERWRITE ||
        change.cause == Cause::INSERTED_NO_VALUE_CHANGE_OVERWRITE) {
      return;
    }
    if (change.cookie.Name() == "aegis_dev_user" ||
        change.cookie.Name() == "__Host-aegis_user") {
      RevokeSession();
    }
  }

  std::unique_ptr<network::ResourceRequest> BuildPortalGetRequest(
      const char* path) const {
    auto request = std::make_unique<network::ResourceRequest>();
    const auto origin = url::Origin::Create(portal_);
    request->url = portal_.Resolve(path);
    request->headers.SetHeader("X-Aegis-Browser-Account", account_);
    request->load_flags = net::LOAD_DISABLE_CACHE;
    request->redirect_mode = network::mojom::RedirectMode::kError;
    request->credentials_mode = network::mojom::CredentialsMode::kInclude;
    request->request_initiator = origin;
    request->site_for_cookies = net::SiteForCookies::FromOrigin(origin);
    request->trusted_params.emplace();
    request->trusted_params->isolation_info =
        net::IsolationInfo::CreateForInternalRequest(origin);
    return request;
  }

  std::unique_ptr<network::ResourceRequest> BuildCatalogRequest() const {
    return BuildPortalGetRequest("/api/v1/me/browser-proxies");
  }

  void RestoreCachedRulesForSession() {
    if (account_.empty() || !profile_->GetPrefs() ||
        !profile_->GetPrefs()->FindPreference(kProxyRuleCache)) {
      return;
    }
    const auto& saved = profile_->GetPrefs()->GetDict(kProxyRuleCache);
    const auto* origin = saved.FindString("origin");
    const auto* version = saved.FindString("version");
    const auto* body = saved.FindString("body");
    const auto* updated_at = saved.FindString("updated_at");
    if (!origin || *origin != AEGIS_LINK_PORTAL_ORIGIN || !version || !body) {
      return;
    }
    const std::string digest =
        base::HexEncodeLower(crypto::hash::Sha256(*body));
    auto parsed = aegis_access::ParseAndVerifyGcsaPortalRules(
        *version, *body, digest, updated_at ? *updated_at : std::string());
    if (parsed) {
      gcsa_rules_ = std::move(parsed);
    }
  }

  void SyncRules(const std::string& version) {
    if (account_.empty() || !aegis_access::IsValidGcsaRuleVersionHeader(version)) {
      return;
    }
    if (gcsa_rules_ && gcsa_rules_->version == version) {
      return;
    }
    if (rule_loader_ && pending_rule_version_ == version) {
      return;
    }
    rule_loader_.reset();
    pending_rule_version_ = version;
    constexpr auto annotation = net::DefineNetworkTrafficAnnotation(
        "aegis_link_account_core_rules", R"(
        semantics {
          sender: "Aegis GCSA browser rules"
          description: "Downloads digest-verified automatic domain routing rules for the signed-in Aegis Link account."
          trigger: "Portal catalog advertises a new X-Aegis-Rules-Version while signed in."
          data: "Account ID and first-party portal session cookie. No browsing history."
          destination: OTHER
          destination_other: "Configured Aegis Link portal"
        }
        policy {
          cookies_allowed: YES
          cookies_store: "Regular profile"
          setting: "Disable GCSA rules in Website Acceleration settings or sign out."
          policy_exception_justification: "Signed-in account rule sync."
        })");
    rule_loader_ = network::SimpleURLLoader::Create(
        BuildPortalGetRequest("/api/v1/me/browser-rules"), annotation);
    rule_loader_->SetTimeoutDuration(base::Seconds(15));
    rule_loader_->SetAllowHttpErrorResults(true);
    rule_loader_->DownloadToString(
        profile_->GetDefaultStoragePartition()
            ->GetURLLoaderFactoryForBrowserProcess()
            .get(),
        base::BindOnce(&AccountCore::RulesReceived, base::Unretained(this)),
        kMaxPortalRuleBytes);
    observers_.Notify();
  }

  void RulesReceived(std::optional<std::string> body) {
    auto loader = std::move(rule_loader_);
    const auto* info = loader->ResponseInfo();
    const int code =
        info && info->headers ? info->headers->response_code() : 0;
    if (code == 401 || code == 403) {
      RevokeSession();
      return;
    }
    if (!account_.empty() && code == 200 && body && info && info->headers &&
        info->headers->GetNormalizedHeader(kPortalRuleVersionHeader) ==
            pending_rule_version_) {
      const std::string digest =
          base::HexEncodeLower(crypto::hash::Sha256(*body));
      const std::string stamp = FormatUtcIso8601(base::Time::Now());
      auto parsed = aegis_access::ParseAndVerifyGcsaPortalRules(
          pending_rule_version_, *body, digest, stamp);
      if (parsed) {
        gcsa_rules_ = std::move(parsed);
        if (profile_->GetPrefs() &&
            profile_->GetPrefs()->FindPreference(kProxyRuleCache)) {
          profile_->GetPrefs()->SetDict(
              kProxyRuleCache,
              base::DictValue()
                  .Set("origin", AEGIS_LINK_PORTAL_ORIGIN)
                  .Set("version", pending_rule_version_)
                  .Set("updated_at", stamp)
                  .Set("body", *body));
        }
      }
    }
    observers_.Notify();
  }

  void Refresh() {
    timer_.Stop();
    if (account_.empty()) {
      return;
    }
    constexpr auto annotation = net::DefineNetworkTrafficAnnotation(
        "aegis_link_account_core_catalog", R"(
        semantics {
          sender: "Aegis account node catalog"
          description: "Fetches validated proxy endpoints for the signed-in Aegis Link account."
          trigger: "While signed in to Aegis Link on an admitted build."
          data: "Account ID and first-party portal session cookie."
          destination: OTHER
          destination_other: "Configured Aegis Link portal"
        }
        policy {
          cookies_allowed: YES
          cookies_store: "Regular profile"
          setting: "Sign out of Aegis Link to stop."
          policy_exception_justification: "Signed-in account entitlement check."
        })");
    loader_ =
        network::SimpleURLLoader::Create(BuildCatalogRequest(), annotation);
    loader_->SetTimeoutDuration(base::Seconds(10));
    loader_->SetAllowHttpErrorResults(true);
    loader_->DownloadToString(
        profile_->GetDefaultStoragePartition()
            ->GetURLLoaderFactoryForBrowserProcess()
            .get(),
        base::BindOnce(&AccountCore::Received, base::Unretained(this)),
        512 * 1024);
  }

  void Received(std::optional<std::string> body) {
    auto loader = std::move(loader_);
    const auto* info = loader->ResponseInfo();
    const int code =
        info && info->headers ? info->headers->response_code() : 0;
    if (code == 401 || code == 403) {
      RevokeSession();
      return;
    }
    const auto root =
        code == 200 && body
            ? base::JSONReader::ReadDict(*body, base::JSON_PARSE_RFC)
            : std::nullopt;
    const auto* list = root ? root->FindList("data") : nullptr;
    nodes_.clear();
    failed_ = !list;
    if (list) {
      std::vector<aegis_access::PortalProxyNodeInput> inputs;
      inputs.reserve(list->size());
      bool all_dicts = true;
      for (const auto& item : *list) {
        const auto* row = item.GetIfDict();
        if (!row) {
          all_dicts = false;
          break;
        }
        inputs.push_back(ToNodeInput(*row));
      }
      if (all_dicts) {
        auto parsed = aegis_access::ValidatePortalProxyCatalog(inputs);
        if (parsed) {
          nodes_ = std::move(*parsed);
        } else {
          failed_ = true;
        }
      } else {
        failed_ = true;
      }
    }
    if (!nodes_.empty() && info && info->headers) {
      SyncRules(
          info->headers->GetNormalizedHeader(kPortalRuleVersionHeader)
              .value_or(std::string()));
    } else {
      rule_loader_.reset();
    }
    observers_.Notify();
    timer_.Start(FROM_HERE, base::Seconds(60), this, &AccountCore::Refresh);
  }

  void SessionReceived(std::optional<std::string> body) {
    auto loader = std::move(session_loader_);
    if (profile_->GetPrefs()->GetBoolean(kLocallyUnlinked)) {
      RevokeSession();
      return;
    }
    const auto* info = loader->ResponseInfo();
    const int code =
        info && info->headers ? info->headers->response_code() : 0;
    if (code == 401 || code == 403) {
      RevokeSession();
      return;
    }
    if (code == 200 && body) {
      const auto root = base::JSONReader::ReadDict(*body, base::JSON_PARSE_RFC);
      const auto* data = root ? root->FindDict("data") : nullptr;
      if (root && data) {
        const auto* principal = data->FindDict("principal");
        const auto* csrf = data->FindString("csrf_token");
        const auto* kind = principal ? principal->FindString("kind") : nullptr;
        const auto* id = principal ? principal->FindString("id") : nullptr;
        const auto* email =
            principal ? principal->FindString("email") : nullptr;
        if (!principal || !kind || *kind != "user" || !id || id->empty() ||
            !email || email->empty() || !csrf || csrf->empty()) {
          RevokeSession();
          return;
        }
        if (auto* prefs = profile_->GetPrefs()) {
          const auto* name = principal->FindString("display_name");
          if (prefs->FindPreference(kEmail)) {
            prefs->SetString(kEmail, *email);
          }
          if (prefs->FindPreference(kDisplayName)) {
            prefs->SetString(kDisplayName, name ? *name : std::string());
          }
        }
        Bind(*id);
        return;
      }
      // Malformed / non-JSON 200 (for example, a captive portal HTML page):
      // do not permanently revoke cached account state or lift the fail-closed
      // startup fence; fall through to bounded retry.
    }
    // Transient startup/network failure before session verification completes:
    // retry with bounded exponential backoff while keeping the startup
    // fail-closed fence engaged; OnNetworkChanged resumes immediately once
    // connectivity returns.
    if (session_verification_pending_ &&
        IsAccountAccelerationAdmitted(profile_) &&
        session_retry_attempts_ < kMaxSessionRetryAttempts) {
      const base::TimeDelta delay =
          kInitialSessionRetryDelay * (1u << session_retry_attempts_);
      ++session_retry_attempts_;
      session_retry_timer_.Start(FROM_HERE, delay, this,
                                 &AccountCore::RefreshSession);
    }
  }

  raw_ptr<Profile> profile_;
  const GURL portal_{AEGIS_LINK_PORTAL_ORIGIN};
  std::string account_;
  uint64_t generation_ = 0;
  std::vector<aegis_access::ValidatedPortalProxyNode> nodes_;
  std::optional<aegis_access::GcsaPortalRuleSnapshot> gcsa_rules_;
  std::string pending_rule_version_;
  bool failed_ = false;
  bool session_revoked_ = false;
  bool session_verification_pending_ = false;
  uint32_t session_retry_attempts_ = 0;
  uint32_t cookie_listener_rebind_attempts_ = 0;
  base::OneShotTimer timer_;
  base::OneShotTimer session_retry_timer_;
  base::OneShotTimer cookie_rebind_timer_;
  mojo::Receiver<network::mojom::CookieChangeListener> listener_{this};
  std::unique_ptr<network::SimpleURLLoader> session_loader_;
  std::unique_ptr<network::SimpleURLLoader> loader_;
  std::unique_ptr<network::SimpleURLLoader> rule_loader_;
  base::RepeatingClosureList observers_;
};

AccountCore* Get(Profile* profile) {
  if (!profile) {
    return nullptr;
  }
  return static_cast<AccountCore*>(profile->GetUserData(kAccountCoreKey));
}

AccountCore* GetOrCreate(Profile* profile) {
  if (!profile || !profile->IsRegularProfile() || profile->IsOffTheRecord()) {
    return nullptr;
  }
  if (!Get(profile)) {
    profile->SetUserData(kAccountCoreKey,
                         std::make_unique<AccountCore>(profile));
  }
  return Get(profile);
}

}  // namespace

bool IsAccountAccelerationAdmitted(Profile* profile) {
  if (!profile || !profile->IsRegularProfile() || profile->IsOffTheRecord()) {
    return false;
  }
#if BUILDFLAG(IS_MAC) || BUILDFLAG(IS_ANDROID)
  return aegis::access::CanUseAccountAccelerationForCurrentBuild();
#elif BUILDFLAG(IS_WIN) && defined(ARCH_CPU_X86_64)
  return true;
#else
  return false;
#endif
}

void SetAccountCoreSession(Profile* profile, const std::string& account) {
  if (!profile || !profile->IsRegularProfile() || profile->IsOffTheRecord()) {
    return;
  }
  if (!Get(profile) && account.empty()) {
    return;
  }
  if (auto* core = GetOrCreate(profile)) {
    core->Bind(account);
  }
}

std::string GetAccountCoreAccount(Profile* profile) {
  const auto* core = Get(profile);
  return core ? core->account() : std::string();
}

AccountCatalogSnapshot GetAccountCatalogSnapshot(Profile* profile) {
  const auto* core = Get(profile);
  return core ? core->Snapshot() : AccountCatalogSnapshot{};
}

std::optional<aegis_access::GcsaPortalRuleSnapshot>
GetAccountGcsaRulesSnapshot(Profile* profile) {
  const auto* core = Get(profile);
  return core ? core->GcsaRules() : std::nullopt;
}

bool IsAccountGcsaRulesLoading(Profile* profile) {
  const auto* core = Get(profile);
  return core && core->IsRulesLoading();
}

void RequestAccountGcsaRulesRefresh(Profile* profile) {
  if (auto* core = Get(profile)) {
    core->TriggerRefresh();
  }
}

void SetAccountGcsaRulesForTesting(
    Profile* profile,
    std::optional<aegis_access::GcsaPortalRuleSnapshot> rules) {
  if (auto* core = GetOrCreate(profile)) {
    core->SetGcsaRulesForTesting(std::move(rules));
  }
}

base::CallbackListSubscription AddAccountCatalogObserver(
    Profile* profile,
    base::RepeatingClosure observer) {
  auto* core = GetOrCreate(profile);
  return core ? core->AddObserver(std::move(observer))
              : base::CallbackListSubscription();
}

void RefreshAccountSession(Profile* profile) {
  if (!IsAccountAccelerationAdmitted(profile)) {
    return;
  }
  if (auto* core = GetOrCreate(profile)) {
    core->RefreshSession();
  }
}

base::DictValue BuildPortalSubscriptionSummary(const base::DictValue& data) {
  base::DictValue summary;
  summary.Set("state", Field(data, "state"));
  if (const auto* period = data.FindDict("current_period")) {
    summary.Set("plan", Field(*period, "plan_name"));
    summary.Set("end", Field(*period, "end_at"));
    const bool has_explicit_usage = period->contains("quota_bytes") ||
                                    period->contains("used_bytes") ||
                                    period->contains("remaining_bytes");
    std::optional<aegis_access::PortalSubscriptionUsage> usage;
    if (has_explicit_usage) {
      const auto quota = OptionalByteCounterField(*period, "quota_bytes");
      const auto used = OptionalByteCounterField(*period, "used_bytes");
      const auto remaining =
          OptionalByteCounterField(*period, "remaining_bytes");
      usage = aegis_access::ValidatePortalSubscriptionUsage(
          quota ? std::optional<std::string_view>(*quota) : std::nullopt,
          used ? std::optional<std::string_view>(*used) : std::nullopt,
          remaining ? std::optional<std::string_view>(*remaining)
                    : std::nullopt,
          OptionalField(*period, "usage_measured_at"));
    } else {
      const auto total = OptionalByteCounterField(*period, "total_bytes");
      const auto up = OptionalByteCounterField(*period, "up_bytes");
      const auto down = OptionalByteCounterField(*period, "down_bytes");
      usage =
          aegis_access::ValidatePortalSubscriptionUsageFromDirectionalCounters(
              total ? std::optional<std::string_view>(*total) : std::nullopt,
              up ? std::optional<std::string_view>(*up) : std::nullopt,
              down ? std::optional<std::string_view>(*down) : std::nullopt,
              OptionalField(*period, "usage_measured_at"));
    }
    if (usage) {
      summary.Set("quotaBytes", usage->quota_bytes);
      summary.Set("usedBytes", usage->used_bytes);
      summary.Set("remainingBytes", usage->remaining_bytes);
      if (!usage->usage_measured_at.empty()) {
        summary.Set("usageMeasuredAt", usage->usage_measured_at);
      }
    }
  }
  return summary;
}

}  // namespace aegis::link
