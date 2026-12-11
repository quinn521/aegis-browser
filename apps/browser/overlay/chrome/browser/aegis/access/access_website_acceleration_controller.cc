// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_website_acceleration_controller.h"

#include <algorithm>
#include <utility>

#include "base/auto_reset.h"
#include "base/base64.h"
#include "base/functional/bind.h"
#include "base/functional/callback_helpers.h"
#include "base/json/json_reader.h"
#include "base/strings/string_number_conversions.h"
#include "base/strings/string_util.h"
#include "base/strings/stringprintf.h"
#include "base/strings/utf_string_conversions.h"
#include "build/build_config.h"
#include "chrome/browser/aegis/access/access_account_node_source.h"
#include "chrome/browser/aegis/access/access_build_channel.h"
#include "chrome/browser/aegis/access/access_network_context_transport.h"
#if !BUILDFLAG(IS_ANDROID)
#include "chrome/browser/aegis/access/access_site_proxy_bubble_controller.h"
#endif
#include "chrome/browser/aegis/access/access_site_proxy_bubble_model.h"
#include "chrome/browser/aegis/aegis_profile_support.h"
#if BUILDFLAG(IS_ANDROID)
#include "chrome/browser/android/tab_android.h"
#endif
#include "chrome/browser/profiles/profile.h"
#if BUILDFLAG(IS_ANDROID)
#include "chrome/browser/ui/android/tab_model/tab_model.h"
#include "chrome/browser/ui/android/tab_model/tab_model_list.h"
#else
#include "chrome/browser/ui/browser_window/public/browser_window_interface.h"
#include "chrome/browser/ui/browser_window/public/browser_window_interface_iterator.h"
#include "chrome/browser/ui/tabs/tab_strip_model.h"
#endif
#include "chrome/browser/ui/webui/aegis/link_account_core.h"
#include "chrome/browser/ui/webui/aegis/link_portal_origin.h"
#include "chrome/common/aegis/pref_names.h"
#include "components/download/public/common/download_item.h"
#include "components/performance_manager/public/decorators/page_live_state_decorator.h"
#include "components/performance_manager/public/graph/page_node.h"
#include "components/performance_manager/public/performance_manager.h"
#include "components/prefs/pref_service.h"
#include "components/proxy_config/proxy_config_pref_names.h"
#include "content/public/browser/browser_thread.h"
#include "content/public/browser/download_manager.h"
#include "content/public/browser/navigation_controller.h"
#include "content/public/browser/navigation_entry.h"
#include "content/public/browser/storage_partition.h"
#include "content/public/browser/web_contents.h"
#include "crypto/hash.h"
#include "net/base/load_flags.h"
#include "net/base/proxy_server.h"
#include "net/base/registry_controlled_domains/registry_controlled_domain.h"
#include "net/base/schemeful_site.h"
#include "net/http/http_request_headers.h"
#include "net/proxy_resolution/proxy_config.h"
#include "net/traffic_annotation/network_traffic_annotation.h"
#include "services/network/public/cpp/resource_request.h"
#include "services/network/public/cpp/simple_url_loader.h"
#include "services/network/public/mojom/network_context.mojom.h"
#include "services/network/public/mojom/url_response_head.mojom.h"

namespace aegis::access {
namespace {

const void* const kAccessWebsiteAccelerationControllerKey =
    &kAccessWebsiteAccelerationControllerKey;
constexpr base::TimeDelta kRegionTtl = base::Seconds(180);
constexpr base::TimeDelta kRegionBackoff = base::Seconds(30);
constexpr char kGeoSiteLatestApiUrl[] =
    "https://api.github.com/repos/XTLS/Xray-rules-dat/releases/latest";
constexpr char kGeoSiteDownloadPrefix[] =
    "https://github.com/XTLS/Xray-rules-dat/releases/download/";

std::string FormatUtcIso8601Now() {
  base::Time::Exploded exp{};
  base::Time::Now().UTCExplode(&exp);
  if (!exp.HasValidValues()) {
    return std::string();
  }
  return base::StringPrintf("%04d-%02d-%02dT%02d:%02d:%02dZ", exp.year,
                            exp.month, exp.day_of_month, exp.hour, exp.minute,
                            exp.second);
}

std::string PortalCanonicalHost() {
  const GURL portal(AEGIS_LINK_PORTAL_ORIGIN);
  if (!portal.is_valid() || !portal.has_host()) {
    return std::string();
  }
  const GURL site = net::SchemefulSite(portal).GetURL();
  return site.has_host() ? std::string(site.host())
                         : std::string(portal.host());
}

bool IsRegistrableAutomaticDomain(std::string_view host) {
  return aegis_access::IsSyntacticallyValidAutomaticRuleDomain(host) &&
         !net::registry_controlled_domains::GetDomainAndRegistry(
              host,
              net::registry_controlled_domains::EXCLUDE_PRIVATE_REGISTRIES)
              .empty();
}

#if !BUILDFLAG(IS_ANDROID)
void AddBypassDomainAndSubdomains(net::ProxyHostMatchingRules& rules,
                                  const std::string& host) {
  if (host.empty()) {
    return;
  }
  rules.AddAegisExactSite(host);
  rules.AddRuleFromString("*." + host);
  rules.AddRuleFromString("*." + host + ".");
}

void AttachLoopbackAuthHeader(const AccessLocalCoreReady* ready_endpoint,
                              network::mojom::CustomProxyConfig* config) {
  std::string auth;
  if (ready_endpoint && ready_endpoint->ready &&
      ready_endpoint->local_credentials.has_value() &&
      ready_endpoint->port != 0) {
    const auto& creds = *ready_endpoint->local_credentials;
    auth = "Basic " + base::Base64Encode(base::UTF16ToUTF8(
                          creds.username() + u":" + creds.password()));
  }
  config->connect_tunnel_headers.SetHeader(
      net::HttpRequestHeaders::kProxyAuthorization, auth);
}

network::mojom::CustomProxyConfigPtr BuildGlobalCustomProxyConfig(
    const AccessLocalCoreReady* ready_endpoint,
    const std::set<std::string>& original_connection_sites) {
  auto config = network::mojom::CustomProxyConfig::New();
  const uint16_t port =
      (ready_endpoint && ready_endpoint->ready &&
       ready_endpoint->local_credentials.has_value() &&
       ready_endpoint->port != 0)
          ? ready_endpoint->port
          : 1;

  net::ProxyConfig::ProxyRules rules;
  rules.type = net::ProxyConfig::ProxyRules::Type::PROXY_LIST;
  rules.single_proxies.SetSingleProxyServer(
      net::ProxyServer::FromSchemeHostAndPort(net::ProxyServer::SCHEME_HTTP,
                                              "127.0.0.1", port));
  rules.reverse_bypass = false;

  const std::string portal_host = PortalCanonicalHost();
  if (!portal_host.empty()) {
    AddBypassDomainAndSubdomains(rules.bypass_rules, portal_host);
  }
  const GURL exact_portal(AEGIS_LINK_PORTAL_ORIGIN);
  if (exact_portal.is_valid() && exact_portal.has_host() &&
      exact_portal.host() != portal_host) {
    AddBypassDomainAndSubdomains(rules.bypass_rules,
                                 std::string(exact_portal.host()));
  }
  for (const char* region_host : {"ip.gcsa.com", "ip.erjinyi.com"}) {
    AddBypassDomainAndSubdomains(rules.bypass_rules, region_host);
  }
  for (const char* suffix : {"local", "lan", "home.arpa", "internal"}) {
    AddBypassDomainAndSubdomains(rules.bypass_rules, suffix);
  }
  for (const char* pattern :
       {"<local>", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        "100.64.0.0/10", "fc00::/7"}) {
    rules.bypass_rules.AddRuleFromString(pattern);
  }
  for (const std::string& site : original_connection_sites) {
    AddBypassDomainAndSubdomains(rules.bypass_rules, site);
  }

  config->rules = std::move(rules);
  config->should_override_existing_config = false;
  config->allow_non_idempotent_methods = true;
  AttachLoopbackAuthHeader(ready_endpoint, config.get());
  return config;
}

network::mojom::CustomProxyConfigPtr BuildAutomaticCustomProxyConfig(
    const AccessLocalCoreReady* ready_endpoint,
    const std::vector<std::string>& link_v1_rules) {
  if (link_v1_rules.empty()) {
    return nullptr;
  }
  net::ProxyHostMatchingRules matching;
  for (const std::string& rule : link_v1_rules) {
    if (!matching.AddRuleFromString(rule)) {
      return nullptr;
    }
  }

  auto config = network::mojom::CustomProxyConfig::New();
  const uint16_t port =
      (ready_endpoint && ready_endpoint->ready &&
       ready_endpoint->local_credentials.has_value() &&
       ready_endpoint->port != 0)
          ? ready_endpoint->port
          : 1;

  net::ProxyConfig::ProxyRules rules;
  rules.type = net::ProxyConfig::ProxyRules::Type::PROXY_LIST;
  rules.single_proxies.SetSingleProxyServer(
      net::ProxyServer::FromSchemeHostAndPort(net::ProxyServer::SCHEME_HTTP,
                                              "127.0.0.1", port));
  rules.reverse_bypass = true;
  rules.bypass_rules = std::move(matching);

  config->rules = std::move(rules);
  config->should_override_existing_config = false;
  config->allow_non_idempotent_methods = true;
  AttachLoopbackAuthHeader(ready_endpoint, config.get());
  return config;
}
#endif

bool IsMandatoryBypassHost(std::string_view host) {
  const std::string portal_host = PortalCanonicalHost();
  const GURL exact_portal(AEGIS_LINK_PORTAL_ORIGIN);
  const std::string_view exact_portal_host =
      (exact_portal.is_valid() && exact_portal.has_host())
          ? std::string_view(exact_portal.host())
          : std::string_view();
  return aegis_access::IsGlobalModeMandatoryBypassHost(host, portal_host) ||
         (!exact_portal_host.empty() &&
          aegis_access::IsGlobalModeMandatoryBypassHost(host,
                                                        exact_portal_host)) ||
         aegis_access::IsGlobalModeMandatoryBypassHost(host, "ip.gcsa.com") ||
         aegis_access::IsGlobalModeMandatoryBypassHost(host, "ip.erjinyi.com");
}

bool HasActiveDownloadForTab(Profile* profile, const GURL& url) {
  if (!profile || !url.is_valid()) {
    return false;
  }
  auto* manager = profile->GetDownloadManager();
  if (!manager) {
    return false;
  }
  content::DownloadManager::DownloadVector downloads;
  manager->GetAllDownloads(&downloads);
  manager->GetUninitializedActiveDownloadsIfAny(&downloads);
  for (const auto& item : downloads) {
    if (item->GetState() != download::DownloadItem::IN_PROGRESS) {
      continue;
    }
    if (item->GetTabUrl().host() == url.host()) {
      return true;
    }
  }
  return false;
}

base::ListValue ToListValue(const std::vector<std::string>& items) {
  base::ListValue out;
  for (const auto& s : items) {
    out.Append(s);
  }
  return out;
}

bool ReadValidatedStringList(const base::ListValue* list,
                             std::vector<std::string>* out) {
  if (!list) {
    return false;
  }
  out->clear();
  out->reserve(list->size());
  for (const auto& v : *list) {
    if (!v.is_string() || !IsRegistrableAutomaticDomain(v.GetString())) {
      return false;
    }
    out->push_back(v.GetString());
  }
  std::sort(out->begin(), out->end());
  out->erase(std::unique(out->begin(), out->end()), out->end());
  return true;
}

}  // namespace

// static
bool AccessWebsiteAccelerationController::IsAdmittedForBubble(
    Profile* profile) {
  if (!profile || !aegis::IsAegisProfileSupported(profile) ||
      !CanUseAccountAccelerationForCurrentBuild()) {
    return false;
  }
  if (profile->IsOffTheRecord()) {
    return aegis::link::IsAccountAccelerationAdmitted(
        profile->GetOriginalProfile());
  }
  return aegis::link::IsAccountAccelerationAdmitted(profile);
}

// static
AccessWebsiteAccelerationController* AccessWebsiteAccelerationController::Get(
    Profile* profile) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!profile) {
    return nullptr;
  }
  return static_cast<AccessWebsiteAccelerationController*>(
      profile->GetUserData(kAccessWebsiteAccelerationControllerKey));
}

// static
AccessWebsiteAccelerationController*
AccessWebsiteAccelerationController::GetOrCreate(Profile* profile) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!IsAdmittedForBubble(profile)) {
    return nullptr;
  }
  if (auto* existing = Get(profile)) {
    return existing;
  }
  auto controller = std::unique_ptr<AccessWebsiteAccelerationController>(
      new AccessWebsiteAccelerationController(profile));
  auto* raw = controller.get();
  profile->SetUserData(kAccessWebsiteAccelerationControllerKey,
                       std::move(controller));
  return raw;
}

AccessWebsiteAccelerationController::AccessWebsiteAccelerationController(
    Profile* profile)
    : profile_(profile),
      community_snapshot_(aegis_access::BundledCommunityGeoSiteSnapshot()),
      community_updated_at_(community_snapshot_.published_at) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  net::NetworkChangeNotifier::AddNetworkChangeObserver(this);
  if (!profile_->IsOffTheRecord()) {
#if !BUILDFLAG(IS_ANDROID)
    RestoreCachedCommunityRules();
    RestoreLocalCustomRules();
#endif
    if (auto* prefs = profile_->GetPrefs()) {
      pref_registrar_.Init(prefs);
      for (const char* pref_name : {
               aegis::prefs::kWebsiteAccelerationMode,
               aegis::prefs::kWebsiteOriginalConnectionSites,
#if BUILDFLAG(IS_ANDROID)
               aegis::prefs::kWebsiteAcceleratedSites,
#else
               aegis::prefs::kWebsiteAccelerationRegionSource,
               aegis::prefs::kWebsiteAccelerationManualRegion,
               aegis::prefs::kWebsiteAccelerationCommunityRulesEnabled,
               aegis::prefs::kWebsiteAccelerationGcsaRulesEnabled,
               aegis::prefs::kWebsiteAccelerationCommunityScope,
               aegis::prefs::kWebsiteAccelerationOverseasCategories,
               aegis::prefs::kWebsiteAccelerationMainlandCategories,
               aegis::prefs::kWebsiteAccelerationCustomRulesEnabled,
#endif
               proxy_config::prefs::kProxy,
           }) {
        if (prefs->FindPreference(pref_name)) {
          pref_registrar_.Add(
              pref_name,
              base::BindRepeating(
                  &AccessWebsiteAccelerationController::OnPrefChanged,
                  weak_factory_.GetWeakPtr()));
        }
      }
    }
    catalog_subscription_ = aegis::link::AddAccountCatalogObserver(
        profile_,
        base::BindRepeating(&AccessWebsiteAccelerationController::
                                OnAccountCatalogOrRulesChanged,
                            weak_factory_.GetWeakPtr()));
    ObserveNodeSourceIfRegular();
#if !BUILDFLAG(IS_ANDROID)
    StartAutomaticRegionLookupIfNeeded(/*force=*/false);
    ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
#endif
  }
}

AccessWebsiteAccelerationController::~AccessWebsiteAccelerationController() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  net::NetworkChangeNotifier::RemoveNetworkChangeObserver(this);
}

base::CallbackListSubscription
AccessWebsiteAccelerationController::AddStateObserver(
    base::RepeatingClosure observer) {
  return state_observers_.Add(std::move(observer));
}

void AccessWebsiteAccelerationController::NotifyStateObservers() {
  state_observers_.Notify();
}

void AccessWebsiteAccelerationController::OnNetworkChanged(
    net::NetworkChangeNotifier::ConnectionType) {
  if (profile_->IsOffTheRecord()) {
    return;
  }
#if BUILDFLAG(IS_ANDROID)
  ++state_revision_;
  NotifyStateObservers();
  return;
#else
  ++region_lookup_attempt_;
  region_loader_.reset();
  region_checking_ = false;
  region_expiry_timer_.Stop();
  detected_region_ = aegis_access::NetworkRegion::kUnknown;
  detected_country_code_.clear();
  region_expires_at_ = base::TimeTicks();
  region_backoff_until_ = base::TimeTicks();
  ++state_revision_;
  NotifyStateObservers();
  StartAutomaticRegionLookupIfNeeded(/*force=*/true);
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
#endif
}

void AccessWebsiteAccelerationController::ObserveNodeSourceIfRegular() {
  if (profile_->IsOffTheRecord()) {
    return;
  }
  if (auto* source = AccessAccountNodeSource::GetOrCreate(profile_)) {
#if !BUILDFLAG(IS_ANDROID)
    if (auto* bubble = AccessSiteProxyBubbleController::GetOrCreate(profile_)) {
      source->SetCoreLogStore(bubble->core_logs());
    }
#endif
    if (!node_source_subscription_) {
      node_source_subscription_ = source->AddStateObserver(base::BindRepeating(
          &AccessWebsiteAccelerationController::OnNodeSourceStateChanged,
          weak_factory_.GetWeakPtr()));
    }
  }
}

void AccessWebsiteAccelerationController::OnAccountCatalogOrRulesChanged() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  ObserveNodeSourceIfRegular();
  ++state_revision_;
  NotifyStateObservers();
#if !BUILDFLAG(IS_ANDROID)
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
#endif
}

void AccessWebsiteAccelerationController::OnNodeSourceStateChanged(
    bool purge_account_state) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (purge_account_state) {
    PurgeAccountSiteOverrides();
#if BUILDFLAG(IS_ANDROID)
    pending_global_ready_reload_ = false;
#endif
  }
#if BUILDFLAG(IS_ANDROID)
  const auto* source = AccessAccountNodeSource::Get(profile_);
  const bool android_core_ready =
      source && source->is_ready() && source->CurrentReadyEndpoint().has_value();
  if (android_core_ready && !partition_reconcile_in_flight_ &&
      !partition_config_acknowledged_) {
    partition_config_acknowledged_ = true;
  }
#endif
  ++state_revision_;
  NotifyStateObservers();
#if BUILDFLAG(IS_ANDROID)
  if (pending_global_ready_reload_ && android_core_ready &&
      !partition_reconcile_in_flight_ && !IsEnterpriseProxyManaged() &&
      EffectiveMode() == aegis_access::WebsiteAccelerationMode::kGlobal) {
    pending_global_ready_reload_ = false;
    ReloadSafeTabsAfterModeChange();
  }
#else
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
#endif
}

void AccessWebsiteAccelerationController::OnPrefChanged() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (updating_prefs_internally_) {
    return;
  }
#if BUILDFLAG(IS_ANDROID)
  if (auto* source = AccessAccountNodeSource::Get(profile_);
      source && source->in_transition()) {
    ++state_revision_;
    NotifyStateObservers();
    return;
  }
#endif
  ++state_revision_;
  NotifyStateObservers();
#if !BUILDFLAG(IS_ANDROID)
  StartAutomaticRegionLookupIfNeeded(/*force=*/false);
#endif
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
}

aegis_access::WebsiteAccelerationMode
AccessWebsiteAccelerationController::ConfiguredMode() const {
  if (profile_->IsOffTheRecord()) {
    return aegis_access::WebsiteAccelerationMode::kManual;
  }
  const auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(aegis::prefs::kWebsiteAccelerationMode)) {
    return aegis_access::WebsiteAccelerationMode::kManual;
  }
  const auto parsed = aegis_access::ParseWebsiteAccelerationMode(
      prefs->GetString(aegis::prefs::kWebsiteAccelerationMode));
  return parsed.value_or(aegis_access::WebsiteAccelerationMode::kManual);
}

aegis_access::WebsiteAccelerationMode
AccessWebsiteAccelerationController::EffectiveMode() const {
  return aegis_access::EffectiveWebsiteAccelerationMode(
      ConfiguredMode(), profile_->IsOffTheRecord(),
      IsAdmittedForBubble(profile_) && !profile_->IsOffTheRecord(),
      IsGlobalModeAdmitted());
}

bool AccessWebsiteAccelerationController::IsEnterpriseProxyManaged() const {
  if (enterprise_managed_for_testing_.has_value()) {
    return *enterprise_managed_for_testing_;
  }
  const auto* prefs = profile_->GetPrefs();
  if (!prefs) {
    return false;
  }
  const auto* pref = prefs->FindPreference(proxy_config::prefs::kProxy);
  return pref && pref->IsManaged();
}

aegis_access::NetworkRegionSource
AccessWebsiteAccelerationController::ConfiguredRegionSource() const {
  if (profile_->IsOffTheRecord()) {
    return aegis_access::NetworkRegionSource::kFollowCurrentNetwork;
  }
  const auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(aegis::prefs::kWebsiteAccelerationRegionSource)) {
    return aegis_access::NetworkRegionSource::kFollowCurrentNetwork;
  }
  return aegis_access::ParseNetworkRegionSource(
             prefs->GetString(aegis::prefs::kWebsiteAccelerationRegionSource))
      .value_or(aegis_access::NetworkRegionSource::kFollowCurrentNetwork);
}

aegis_access::NetworkRegion
AccessWebsiteAccelerationController::EffectiveNetworkRegion() const {
  if (profile_->IsOffTheRecord()) {
    return aegis_access::NetworkRegion::kUnknown;
  }
  if (ConfiguredRegionSource() == aegis_access::NetworkRegionSource::kManual) {
    const auto* prefs = profile_->GetPrefs();
    if (!prefs || !prefs->FindPreference(
                      aegis::prefs::kWebsiteAccelerationManualRegion)) {
      return aegis_access::NetworkRegion::kUnknown;
    }
    return aegis_access::ParseNetworkRegion(
               prefs->GetString(aegis::prefs::kWebsiteAccelerationManualRegion))
        .value_or(aegis_access::NetworkRegion::kUnknown);
  }
  if (!region_expires_at_.is_null() &&
      base::TimeTicks::Now() < region_expires_at_) {
    return detected_region_;
  }
  return aegis_access::NetworkRegion::kUnknown;
}

bool AccessWebsiteAccelerationController::SetRegionPreference(
    aegis_access::NetworkRegionSource source,
    aegis_access::NetworkRegion manual_region) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (profile_->IsOffTheRecord() || !IsAdmittedForBubble(profile_)) {
    return false;
  }
  if (source == aegis_access::NetworkRegionSource::kManual &&
      manual_region == aegis_access::NetworkRegion::kUnknown) {
    return false;
  }
  auto* prefs = profile_->GetPrefs();
  if (!prefs) {
    return false;
  }
  {
    base::AutoReset<bool> guard(&updating_prefs_internally_, true);
    if (prefs->FindPreference(aegis::prefs::kWebsiteAccelerationRegionSource)) {
      prefs->SetString(
          aegis::prefs::kWebsiteAccelerationRegionSource,
          std::string(aegis_access::NetworkRegionSourceToString(source)));
    }
    if (source == aegis_access::NetworkRegionSource::kManual &&
        prefs->FindPreference(aegis::prefs::kWebsiteAccelerationManualRegion)) {
      prefs->SetString(
          aegis::prefs::kWebsiteAccelerationManualRegion,
          std::string(aegis_access::NetworkRegionToString(manual_region)));
    }
  }
  ++state_revision_;
  StartAutomaticRegionLookupIfNeeded(/*force=*/false);
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/true);
  return true;
}

void AccessWebsiteAccelerationController::RefreshNetworkRegion() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (profile_->IsOffTheRecord()) {
    return;
  }
  StartAutomaticRegionLookupIfNeeded(/*force=*/true);
}

bool AccessWebsiteAccelerationController::IsCommunityRulesEnabled() const {
  if (profile_->IsOffTheRecord()) {
    return false;
  }
  const auto* prefs = profile_->GetPrefs();
  return !prefs ||
         !prefs->FindPreference(
             aegis::prefs::kWebsiteAccelerationCommunityRulesEnabled) ||
         prefs->GetBoolean(
             aegis::prefs::kWebsiteAccelerationCommunityRulesEnabled);
}

bool AccessWebsiteAccelerationController::IsGcsaRulesEnabled() const {
  if (profile_->IsOffTheRecord()) {
    return false;
  }
  const auto* prefs = profile_->GetPrefs();
  return !prefs ||
         !prefs->FindPreference(
             aegis::prefs::kWebsiteAccelerationGcsaRulesEnabled) ||
         prefs->GetBoolean(aegis::prefs::kWebsiteAccelerationGcsaRulesEnabled);
}

void AccessWebsiteAccelerationController::SetCommunityRulesEnabled(
    bool enabled) {
  if (profile_->IsOffTheRecord()) {
    return;
  }
  if (auto* prefs = profile_->GetPrefs();
      prefs && prefs->FindPreference(
                   aegis::prefs::kWebsiteAccelerationCommunityRulesEnabled)) {
    base::AutoReset<bool> guard(&updating_prefs_internally_, true);
    prefs->SetBoolean(aegis::prefs::kWebsiteAccelerationCommunityRulesEnabled,
                      enabled);
  }
  ++state_revision_;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/true);
}

void AccessWebsiteAccelerationController::SetGcsaRulesEnabled(bool enabled) {
  if (profile_->IsOffTheRecord()) {
    return;
  }
  if (auto* prefs = profile_->GetPrefs();
      prefs && prefs->FindPreference(
                   aegis::prefs::kWebsiteAccelerationGcsaRulesEnabled)) {
    base::AutoReset<bool> guard(&updating_prefs_internally_, true);
    prefs->SetBoolean(aegis::prefs::kWebsiteAccelerationGcsaRulesEnabled,
                      enabled);
  }
  ++state_revision_;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/true);
}

void AccessWebsiteAccelerationController::RefreshGcsaRules() {
  if (profile_->IsOffTheRecord()) {
    return;
  }
  aegis::link::RequestAccountGcsaRulesRefresh(profile_);
}

bool AccessWebsiteAccelerationController::IsDevAlphaExtensionsAdmitted() const {
  if (profile_->IsOffTheRecord() || !IsAdmittedForBubble(profile_)) {
    return false;
  }
  if (dev_alpha_extensions_for_testing_.has_value()) {
    return *dev_alpha_extensions_for_testing_;
  }
  return CanUseAutomaticCategoriesAndCustomRulesForCurrentBuild();
}

bool AccessWebsiteAccelerationController::IsGlobalModeAdmitted() const {
  if (profile_->IsOffTheRecord() || !IsAdmittedForBubble(profile_)) {
    return false;
  }
  if (dev_alpha_extensions_for_testing_.has_value()) {
    return *dev_alpha_extensions_for_testing_;
  }
  return CanUseGlobalAccelerationModeForCurrentBuild();
}

aegis_access::CommunityRuleScope
AccessWebsiteAccelerationController::ConfiguredCommunityScope() const {
  if (!IsDevAlphaExtensionsAdmitted()) {
    return aegis_access::CommunityRuleScope::kAll;
  }
  const auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(aegis::prefs::kWebsiteAccelerationCommunityScope)) {
    return aegis_access::CommunityRuleScope::kAll;
  }
  return aegis_access::ParseCommunityRuleScope(
             prefs->GetString(aegis::prefs::kWebsiteAccelerationCommunityScope))
      .value_or(aegis_access::CommunityRuleScope::kAll);
}

bool AccessWebsiteAccelerationController::SetCommunityScope(
    aegis_access::CommunityRuleScope scope) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!IsDevAlphaExtensionsAdmitted()) {
    return false;
  }
  auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(aegis::prefs::kWebsiteAccelerationCommunityScope)) {
    return false;
  }
  {
    base::AutoReset<bool> guard(&updating_prefs_internally_, true);
    prefs->SetString(
        aegis::prefs::kWebsiteAccelerationCommunityScope,
        std::string(aegis_access::CommunityRuleScopeToString(scope)));
  }
  ++state_revision_;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/true);
  return true;
}

std::set<aegis_access::OverseasCategory>
AccessWebsiteAccelerationController::SelectedOverseasCategories() const {
  std::set<aegis_access::OverseasCategory> out;
  if (!IsDevAlphaExtensionsAdmitted()) {
    return out;
  }
  const auto* prefs = profile_->GetPrefs();
  if (!prefs || !prefs->FindPreference(
                    aegis::prefs::kWebsiteAccelerationOverseasCategories)) {
    for (auto cat : aegis_access::AllOverseasCategories()) {
      out.insert(cat);
    }
    return out;
  }
  for (const auto& v :
       prefs->GetList(aegis::prefs::kWebsiteAccelerationOverseasCategories)) {
    if (v.is_string()) {
      if (const auto parsed =
              aegis_access::ParseOverseasCategory(v.GetString())) {
        out.insert(*parsed);
      }
    }
  }
  return out;
}

bool AccessWebsiteAccelerationController::SetSelectedOverseasCategories(
    const std::set<aegis_access::OverseasCategory>& categories) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!IsDevAlphaExtensionsAdmitted()) {
    return false;
  }
  auto* prefs = profile_->GetPrefs();
  if (!prefs || !prefs->FindPreference(
                    aegis::prefs::kWebsiteAccelerationOverseasCategories)) {
    return false;
  }
  base::ListValue list;
  for (auto cat : categories) {
    list.Append(std::string(aegis_access::OverseasCategoryToString(cat)));
  }
  {
    base::AutoReset<bool> guard(&updating_prefs_internally_, true);
    prefs->SetList(aegis::prefs::kWebsiteAccelerationOverseasCategories,
                   std::move(list));
  }
  ++state_revision_;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/true);
  return true;
}

std::set<aegis_access::MainlandCategory>
AccessWebsiteAccelerationController::SelectedMainlandCategories() const {
  std::set<aegis_access::MainlandCategory> out;
  if (!IsDevAlphaExtensionsAdmitted()) {
    return out;
  }
  const auto* prefs = profile_->GetPrefs();
  if (!prefs || !prefs->FindPreference(
                    aegis::prefs::kWebsiteAccelerationMainlandCategories)) {
    for (auto cat : aegis_access::AllMainlandCategories()) {
      out.insert(cat);
    }
    return out;
  }
  for (const auto& v :
       prefs->GetList(aegis::prefs::kWebsiteAccelerationMainlandCategories)) {
    if (v.is_string()) {
      if (const auto parsed =
              aegis_access::ParseMainlandCategory(v.GetString())) {
        out.insert(*parsed);
      }
    }
  }
  return out;
}

bool AccessWebsiteAccelerationController::SetSelectedMainlandCategories(
    const std::set<aegis_access::MainlandCategory>& categories) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!IsDevAlphaExtensionsAdmitted()) {
    return false;
  }
  auto* prefs = profile_->GetPrefs();
  if (!prefs || !prefs->FindPreference(
                    aegis::prefs::kWebsiteAccelerationMainlandCategories)) {
    return false;
  }
  base::ListValue list;
  for (auto cat : categories) {
    list.Append(std::string(aegis_access::MainlandCategoryToString(cat)));
  }
  {
    base::AutoReset<bool> guard(&updating_prefs_internally_, true);
    prefs->SetList(aegis::prefs::kWebsiteAccelerationMainlandCategories,
                   std::move(list));
  }
  ++state_revision_;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/true);
  return true;
}

bool AccessWebsiteAccelerationController::IsCustomRulesEnabled() const {
  if (!IsDevAlphaExtensionsAdmitted() || !custom_rules_snapshot_.has_value()) {
    return false;
  }
  const auto* prefs = profile_->GetPrefs();
  return prefs &&
         prefs->FindPreference(
             aegis::prefs::kWebsiteAccelerationCustomRulesEnabled) &&
         prefs->GetBoolean(
             aegis::prefs::kWebsiteAccelerationCustomRulesEnabled);
}

bool AccessWebsiteAccelerationController::SetCustomRulesEnabled(bool enabled) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!IsDevAlphaExtensionsAdmitted() || !custom_rules_snapshot_.has_value()) {
    return false;
  }
  auto* prefs = profile_->GetPrefs();
  if (!prefs || !prefs->FindPreference(
                    aegis::prefs::kWebsiteAccelerationCustomRulesEnabled)) {
    return false;
  }
  {
    base::AutoReset<bool> guard(&updating_prefs_internally_, true);
    prefs->SetBoolean(aegis::prefs::kWebsiteAccelerationCustomRulesEnabled,
                      enabled);
  }
  ++state_revision_;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/true);
  return true;
}

aegis_access::CustomRulesParseResult
AccessWebsiteAccelerationController::ImportCustomLocalRules(
    std::string_view raw_text,
    std::string file_name) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  aegis_access::CustomRulesParseResult rejected;
  if (!IsDevAlphaExtensionsAdmitted()) {
    rejected.error = aegis_access::CustomRulesParseError::kInvalidSyntaxOrDomain;
    return rejected;
  }
  auto parsed = aegis_access::ParseCustomLocalRules(
      raw_text, &IsRegistrableAutomaticDomain, std::move(file_name),
      FormatUtcIso8601Now());
  if (!parsed.ok) {
    last_custom_import_error_ = parsed.error;
    last_custom_import_error_line_ = parsed.error_line;
    ++state_revision_;
    return parsed;
  }
  last_custom_import_error_ = aegis_access::CustomRulesParseError::kNone;
  last_custom_import_error_line_ = 0;
  custom_rules_snapshot_ = parsed.snapshot;
  PersistLocalCustomRules(*custom_rules_snapshot_);
  if (auto* prefs = profile_->GetPrefs();
      prefs && prefs->FindPreference(
                   aegis::prefs::kWebsiteAccelerationCustomRulesEnabled)) {
    base::AutoReset<bool> guard(&updating_prefs_internally_, true);
    prefs->SetBoolean(aegis::prefs::kWebsiteAccelerationCustomRulesEnabled,
                      true);
  }
  ++state_revision_;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/true);
  return parsed;
}

bool AccessWebsiteAccelerationController::ClearCustomLocalRules() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!IsDevAlphaExtensionsAdmitted()) {
    return false;
  }
  custom_rules_snapshot_.reset();
  last_custom_import_error_ = aegis_access::CustomRulesParseError::kNone;
  last_custom_import_error_line_ = 0;
  if (auto* prefs = profile_->GetPrefs()) {
    base::AutoReset<bool> guard(&updating_prefs_internally_, true);
    if (prefs->FindPreference(
            aegis::prefs::kWebsiteAccelerationCustomRulesLocal)) {
      prefs->SetDict(aegis::prefs::kWebsiteAccelerationCustomRulesLocal,
                     base::DictValue());
    }
    if (prefs->FindPreference(
            aegis::prefs::kWebsiteAccelerationCustomRulesEnabled)) {
      prefs->SetBoolean(aegis::prefs::kWebsiteAccelerationCustomRulesEnabled,
                        false);
    }
  }
  ++state_revision_;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/true);
  return true;
}

void AccessWebsiteAccelerationController::StartAutomaticRegionLookupIfNeeded(
    bool force) {
  if (profile_->IsOffTheRecord() || !IsAdmittedForBubble(profile_)) {
    return;
  }
  const bool needed =
      EffectiveMode() == aegis_access::WebsiteAccelerationMode::kAutomatic &&
      ConfiguredRegionSource() ==
          aegis_access::NetworkRegionSource::kFollowCurrentNetwork &&
      IsCommunityRulesEnabled();
  if (!needed && !force) {
    return;
  }
  if (ConfiguredRegionSource() !=
      aegis_access::NetworkRegionSource::kFollowCurrentNetwork) {
    return;
  }
  if (region_checking_) {
    return;
  }
  const base::TimeTicks now = base::TimeTicks::Now();
  if (!force && !region_expires_at_.is_null() && now < region_expires_at_) {
    return;
  }
  if (!region_backoff_until_.is_null() && now < region_backoff_until_ &&
      !force) {
    return;
  }

  region_checking_ = true;
  const uint64_t attempt = ++region_lookup_attempt_;
  ++state_revision_;

  if (region_lookup_for_testing_) {
    region_lookup_for_testing_.Run(base::BindOnce(
        [](base::WeakPtr<AccessWebsiteAccelerationController> self,
           uint64_t attempt, aegis_access::NetworkRegionDetection detection) {
          if (self) {
            self->ApplyRegionDetectionResult(attempt, std::move(detection),
                                             kRegionBackoff);
          }
        },
        weak_factory_.GetWeakPtr(), attempt));
    return;
  }

  const auto channel = AccessChannelForCurrentBuild();
  const bool dev_or_alpha =
      channel == aegis_access::ChannelNamespace::kDev ||
      channel == aegis_access::ChannelNamespace::kAlpha;
  const std::string host(
      aegis_access::NetworkRegionEndpointHost(dev_or_alpha));

  auto request = std::make_unique<network::ResourceRequest>();
  request->url = GURL("https://" + host + "/api/ipasn?include_location=1");
  request->load_flags = net::LOAD_DISABLE_CACHE | net::LOAD_BYPASS_PROXY;
  request->credentials_mode = network::mojom::CredentialsMode::kOmit;
  request->redirect_mode = network::mojom::RedirectMode::kError;

  constexpr auto annotation = net::DefineNetworkTrafficAnnotation(
      "aegis_access_network_region_probe", R"(
      semantics {
        sender: "Aegis Website Acceleration Region Resolver"
        description: "Detects whether the current local network egress is inside or outside Mainland China for Automatic cross-region routing."
        trigger: "Enabling Automatic Website Acceleration with 'Follow current network' or clicking Re-detect."
        data: "Direct HTTPS GET without cookies, account identifiers, or browsing history."
        destination: OTHER
        destination_other: "ip.gcsa.com or ip.erjinyi.com on DEV/Alpha"
      }
      policy {
        cookies_allowed: NO
        setting: "Switch Network Environment to manual Mainland China / Outside Mainland China or choose Manual acceleration mode."
        policy_exception_justification: "User-selected automatic region detection."
      })");

  region_loader_ =
      network::SimpleURLLoader::Create(std::move(request), annotation);
  region_loader_->SetTimeoutDuration(base::Seconds(6));
  region_loader_->SetAllowHttpErrorResults(true);
  region_loader_->DownloadToString(
      profile_->GetDefaultStoragePartition()
          ->GetURLLoaderFactoryForBrowserProcess()
          .get(),
      base::BindOnce(
          &AccessWebsiteAccelerationController::OnRegionHttpCompleted,
          weak_factory_.GetWeakPtr(), attempt),
      64 * 1024);
}

void AccessWebsiteAccelerationController::OnRegionHttpCompleted(
    uint64_t attempt,
    std::optional<std::string> body) {
  auto loader = std::move(region_loader_);
  const auto* info = loader ? loader->ResponseInfo() : nullptr;
  const int code =
      info && info->headers ? info->headers->response_code() : 0;
  base::TimeDelta backoff = kRegionBackoff;
  if (code == 429 && info && info->headers) {
    int retry_sec = 0;
    if (base::StringToInt(
            info->headers->GetNormalizedHeader("Retry-After").value_or(""),
            &retry_sec) &&
        retry_sec > 30) {
      backoff = base::Seconds(retry_sec);
    }
  }
  aegis_access::NetworkRegionDetection parsed;
  if (code == 200 && body) {
    parsed = aegis_access::ParseNetworkRegionApiResponse(*body);
  }
  ApplyRegionDetectionResult(attempt, std::move(parsed), backoff);
}

void AccessWebsiteAccelerationController::ApplyRegionDetectionResult(
    uint64_t attempt,
    aegis_access::NetworkRegionDetection result,
    base::TimeDelta backoff) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (attempt != region_lookup_attempt_) {
    return;
  }
  region_checking_ = false;
  const base::TimeTicks now = base::TimeTicks::Now();
  if (result.ok && result.region != aegis_access::NetworkRegion::kUnknown) {
    const bool region_changed = detected_region_ != result.region;
    detected_region_ = result.region;
    detected_country_code_ = std::move(result.country_code);
    region_expires_at_ = now + kRegionTtl;
    region_backoff_until_ = base::TimeTicks();
    region_expiry_timer_.Start(
        FROM_HERE, kRegionTtl,
        base::BindOnce(
            &AccessWebsiteAccelerationController::ExpireAutomaticRegion,
            weak_factory_.GetWeakPtr()));
    ++state_revision_;
    ReconcilePartitionRoute(/*reload_tabs_after_ack=*/region_changed);
    return;
  }
  region_backoff_until_ = now + backoff;
  ++state_revision_;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
}

void AccessWebsiteAccelerationController::ExpireAutomaticRegion() {
  detected_region_ = aegis_access::NetworkRegion::kUnknown;
  detected_country_code_.clear();
  region_expires_at_ = base::TimeTicks();
  ++state_revision_;
  if (EffectiveMode() == aegis_access::WebsiteAccelerationMode::kAutomatic &&
      ConfiguredRegionSource() ==
          aegis_access::NetworkRegionSource::kFollowCurrentNetwork) {
    StartAutomaticRegionLookupIfNeeded(/*force=*/true);
  }
}

void AccessWebsiteAccelerationController::RestoreCachedCommunityRules() {
  const auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(
          aegis::prefs::kWebsiteAccelerationCommunityRulesCache)) {
    return;
  }
  const auto& dict =
      prefs->GetDict(aegis::prefs::kWebsiteAccelerationCommunityRulesCache);
  const std::string* tag = dict.FindString("tag");
  const std::string* published_at = dict.FindString("published_at");
  const std::string* updated_at = dict.FindString("updated_at");
  const std::string* raw_sha256 = dict.FindString("raw_sha256");
  if (!tag || !published_at || !raw_sha256 ||
      !aegis_access::IsValidGeoSiteReleaseSuccessor(
          *tag, community_snapshot_.tag) ||
      *tag == community_snapshot_.tag) {
    return;
  }
  aegis_access::CommunityGeoSiteSnapshot candidate;
  candidate.tag = *tag;
  candidate.published_at = *published_at;
  candidate.raw_sha256 = *raw_sha256;
  if (!ReadValidatedStringList(
          dict.FindList("ov_proxy_domains"),
          &candidate.mainland_to_overseas.proxy_domains) ||
      !ReadValidatedStringList(
          dict.FindList("ov_exact_proxy"),
          &candidate.mainland_to_overseas.exact_proxy_hosts) ||
      !ReadValidatedStringList(
          dict.FindList("ov_direct_domains"),
          &candidate.mainland_to_overseas.direct_domains) ||
      !ReadValidatedStringList(
          dict.FindList("cn_proxy_domains"),
          &candidate.overseas_to_mainland.proxy_domains) ||
      candidate.mainland_to_overseas.proxy_domains.empty() ||
      candidate.overseas_to_mainland.proxy_domains.empty()) {
    return;
  }
  // Lists added after the first cache schema are optional for legacy caches,
  // but a present list must validate completely.
  if (const base::ListValue* cn_exact = dict.FindList("cn_exact_proxy");
      cn_exact && !ReadValidatedStringList(
                      cn_exact,
                      &candidate.overseas_to_mainland.exact_proxy_hosts)) {
    return;
  }
  if (const base::ListValue* ov_exact_direct = dict.FindList("ov_exact_direct");
      ov_exact_direct &&
      !ReadValidatedStringList(
          ov_exact_direct, &candidate.mainland_to_overseas.exact_direct_hosts)) {
    return;
  }
  // Restore the decoded category membership. Only legacy caches without it
  // fall back to inference in PopulateDefaultCategoryProjections().
  if (const base::ListValue* membership = dict.FindList("category_membership")) {
    std::vector<std::string> entries;
    entries.reserve(membership->size());
    for (const auto& v : *membership) {
      if (!v.is_string() || !IsRegistrableAutomaticDomain(
                                v.GetString().substr(
                                    v.GetString().rfind(':') + 1))) {
        return;
      }
      entries.push_back(v.GetString());
    }
    if (!entries.empty() &&
        !aegis_access::RestoreCategoryMembership(entries, &candidate)) {
      return;
    }
  }
  aegis_access::PopulateDefaultCategoryProjections(&candidate);
  community_snapshot_ = std::move(candidate);
  community_updated_at_ =
      (updated_at && !updated_at->empty()) ? *updated_at : *published_at;
}

void AccessWebsiteAccelerationController::RestoreLocalCustomRules() {
  const auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(
          aegis::prefs::kWebsiteAccelerationCustomRulesLocal)) {
    return;
  }
  const auto& dict =
      prefs->GetDict(aegis::prefs::kWebsiteAccelerationCustomRulesLocal);
  const std::string* version = dict.FindString("version");
  if (!version || version->empty()) {
    return;
  }
  aegis_access::CustomImportedRuleSnapshot snap;
  snap.version = *version;
  if (const std::string* fn = dict.FindString("file_name")) {
    snap.file_name = *fn;
  }
  if (const std::string* ua = dict.FindString("updated_at")) {
    snap.updated_at = *ua;
  }
  if (!ReadValidatedStringList(dict.FindList("proxy_domains"),
                               &snap.rules.proxy_domains) ||
      !ReadValidatedStringList(dict.FindList("exact_proxy_hosts"),
                               &snap.rules.exact_proxy_hosts) ||
      !ReadValidatedStringList(dict.FindList("direct_domains"),
                               &snap.rules.direct_domains) ||
      !ReadValidatedStringList(dict.FindList("exact_direct_hosts"),
                               &snap.rules.exact_direct_hosts)) {
    return;
  }
  const size_t total = snap.rules.TotalEntryCount();
  if (total == 0 || total > aegis_access::kMaxCustomImportedRuleEntries) {
    return;
  }
  custom_rules_snapshot_ = std::move(snap);
}

void AccessWebsiteAccelerationController::PersistLocalCustomRules(
    const aegis_access::CustomImportedRuleSnapshot& snapshot) {
  if (profile_->IsOffTheRecord()) {
    return;
  }
  auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(
          aegis::prefs::kWebsiteAccelerationCustomRulesLocal)) {
    return;
  }
  base::AutoReset<bool> guard(&updating_prefs_internally_, true);
  prefs->SetDict(
      aegis::prefs::kWebsiteAccelerationCustomRulesLocal,
      base::DictValue()
          .Set("version", snapshot.version)
          .Set("file_name", snapshot.file_name)
          .Set("updated_at", snapshot.updated_at)
          .Set("proxy_domains", ToListValue(snapshot.rules.proxy_domains))
          .Set("exact_proxy_hosts",
               ToListValue(snapshot.rules.exact_proxy_hosts))
          .Set("direct_domains", ToListValue(snapshot.rules.direct_domains))
          .Set("exact_direct_hosts",
               ToListValue(snapshot.rules.exact_direct_hosts)));
}

void AccessWebsiteAccelerationController::PersistCommunityRulesSnapshot(
    const aegis_access::CommunityGeoSiteSnapshot& snapshot,
    const std::string& updated_at) {
  if (profile_->IsOffTheRecord()) {
    return;
  }
  auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(
          aegis::prefs::kWebsiteAccelerationCommunityRulesCache)) {
    return;
  }
  base::AutoReset<bool> guard(&updating_prefs_internally_, true);
  prefs->SetDict(
      aegis::prefs::kWebsiteAccelerationCommunityRulesCache,
      base::DictValue()
          .Set("tag", snapshot.tag)
          .Set("published_at", snapshot.published_at)
          .Set("updated_at", updated_at)
          .Set("raw_sha256", snapshot.raw_sha256)
          .Set("ov_proxy_domains",
               ToListValue(snapshot.mainland_to_overseas.proxy_domains))
          .Set("ov_exact_proxy",
               ToListValue(snapshot.mainland_to_overseas.exact_proxy_hosts))
          .Set("ov_direct_domains",
               ToListValue(snapshot.mainland_to_overseas.direct_domains))
          .Set("cn_proxy_domains",
               ToListValue(snapshot.overseas_to_mainland.proxy_domains))
          .Set("cn_exact_proxy",
               ToListValue(snapshot.overseas_to_mainland.exact_proxy_hosts))
          .Set("ov_exact_direct",
               ToListValue(snapshot.mainland_to_overseas.exact_direct_hosts))
          .Set("category_membership",
               ToListValue(
                   aegis_access::SerializeCategoryMembership(snapshot))));
}

void AccessWebsiteAccelerationController::RefreshCommunityRules() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (profile_->IsOffTheRecord() || community_updating_) {
    return;
  }
  community_updating_ = true;
  community_update_failed_ = false;
  ++state_revision_;

  auto request = std::make_unique<network::ResourceRequest>();
  request->url = GURL(kGeoSiteLatestApiUrl);
  request->load_flags = net::LOAD_DISABLE_CACHE;
  request->credentials_mode = network::mojom::CredentialsMode::kOmit;
  request->redirect_mode = network::mojom::RedirectMode::kError;

  constexpr auto annotation = net::DefineNetworkTrafficAnnotation(
      "aegis_access_geosite_community_update", R"(
      semantics {
        sender: "Aegis Community GeoSite Rule Updater"
        description: "Checks and downloads SHA-256 verified official GeoSite release bundles."
        trigger: "User clicks Check Update on Community rules in Website Acceleration settings."
        data: "Unauthenticated HTTPS GET without cookies or account data."
        destination: OTHER
        destination_other: "api.github.com and github.com/XTLS/Xray-rules-dat"
      }
      policy {
        cookies_allowed: NO
        setting: "Triggered manually by user in Website Acceleration settings."
        policy_exception_justification: "Manual rule update action."
      })");

  geosite_loader_ =
      network::SimpleURLLoader::Create(std::move(request), annotation);
  geosite_loader_->SetTimeoutDuration(base::Seconds(15));
  geosite_loader_->DownloadToString(
      profile_->GetDefaultStoragePartition()
          ->GetURLLoaderFactoryForBrowserProcess()
          .get(),
      base::BindOnce(&AccessWebsiteAccelerationController::
                         OnGeoSiteReleaseMetadataLoaded,
                     weak_factory_.GetWeakPtr()),
      256 * 1024);
}

void AccessWebsiteAccelerationController::OnGeoSiteReleaseMetadataLoaded(
    std::optional<std::string> body) {
  geosite_loader_.reset();
  auto fail = [&]() {
    community_updating_ = false;
    community_update_failed_ = true;
    ++state_revision_;
  };
  const auto json =
      body ? base::JSONReader::ReadDict(*body, base::JSON_PARSE_RFC)
           : std::nullopt;
  if (!json || json->FindBool("draft").value_or(true) ||
      json->FindBool("prerelease").value_or(true)) {
    fail();
    return;
  }
  const std::string* tag = json->FindString("tag_name");
  const std::string* published_at = json->FindString("published_at");
  const auto* assets = json->FindList("assets");
  if (!tag || !published_at || !assets ||
      !aegis_access::IsValidGeoSiteReleaseSuccessor(
          *tag, community_snapshot_.tag)) {
    fail();
    return;
  }
  if (*tag == community_snapshot_.tag) {
    community_updating_ = false;
    community_update_failed_ = false;
    community_updated_at_ = FormatUtcIso8601Now();
    ++state_revision_;
    return;
  }
  std::string db_url, checksum_url, expected_sha256;
  const std::string expected_db_url =
      std::string(kGeoSiteDownloadPrefix) + *tag + "/geosite.dat";
  const std::string expected_sum_url =
      std::string(kGeoSiteDownloadPrefix) + *tag + "/geosite.dat.sha256sum";
  for (const auto& item : *assets) {
    const auto* asset = item.GetIfDict();
    if (!asset) {
      continue;
    }
    const std::string* name = asset->FindString("name");
    const std::string* dl = asset->FindString("browser_download_url");
    const std::string* digest = asset->FindString("digest");
    if (!name || !dl) {
      continue;
    }
    if (*name == "geosite.dat" && *dl == expected_db_url && digest &&
        digest->starts_with("sha256:")) {
      db_url = *dl;
      expected_sha256 = digest->substr(7);
    } else if (*name == "geosite.dat.sha256sum" && *dl == expected_sum_url) {
      checksum_url = *dl;
    }
  }
  if (db_url.empty() || checksum_url.empty() || expected_sha256.size() != 64) {
    fail();
    return;
  }

  auto req = std::make_unique<network::ResourceRequest>();
  req->url = GURL(checksum_url);
  req->load_flags = net::LOAD_DISABLE_CACHE;
  req->credentials_mode = network::mojom::CredentialsMode::kOmit;
  constexpr auto annotation = net::DefineNetworkTrafficAnnotation(
      "aegis_access_geosite_checksum", R"(
      semantics { sender: "Aegis Community GeoSite Rule Updater"
        description: "Downloads SHA-256 checksum for official geosite.dat."
        trigger: "Manual rule update check." data: "None."
        destination: OTHER destination_other: "github.com/XTLS/Xray-rules-dat" }
      policy { cookies_allowed: NO setting: "Manual check."
        policy_exception_justification: "Manual rule update action." })");
  geosite_loader_ =
      network::SimpleURLLoader::Create(std::move(req), annotation);
  geosite_loader_->SetTimeoutDuration(base::Seconds(15));
  geosite_loader_->DownloadToString(
      profile_->GetDefaultStoragePartition()
          ->GetURLLoaderFactoryForBrowserProcess()
          .get(),
      base::BindOnce(
          &AccessWebsiteAccelerationController::OnGeoSiteChecksumLoaded,
          weak_factory_.GetWeakPtr(), *tag, *published_at, db_url,
          expected_sha256),
      4096);
}

void AccessWebsiteAccelerationController::OnGeoSiteChecksumLoaded(
    std::string tag,
    std::string published_at,
    std::string db_url,
    std::string expected_db_sha256,
    std::optional<std::string> checksum_body) {
  geosite_loader_.reset();
  if (!checksum_body ||
      !aegis_access::ValidateGeoSiteChecksumFile(*checksum_body,
                                                 expected_db_sha256)) {
    community_updating_ = false;
    community_update_failed_ = true;
    ++state_revision_;
    return;
  }
  auto req = std::make_unique<network::ResourceRequest>();
  req->url = GURL(db_url);
  req->load_flags = net::LOAD_DISABLE_CACHE;
  req->credentials_mode = network::mojom::CredentialsMode::kOmit;
  constexpr auto annotation = net::DefineNetworkTrafficAnnotation(
      "aegis_access_geosite_database", R"(
      semantics { sender: "Aegis Community GeoSite Rule Updater"
        description: "Downloads official geosite.dat after verifying release digest."
        trigger: "Manual rule update check." data: "None."
        destination: OTHER destination_other: "github.com/XTLS/Xray-rules-dat" }
      policy { cookies_allowed: NO setting: "Manual check."
        policy_exception_justification: "Manual rule update action." })");
  geosite_loader_ =
      network::SimpleURLLoader::Create(std::move(req), annotation);
  geosite_loader_->SetTimeoutDuration(base::Seconds(60));
  geosite_loader_->DownloadToString(
      profile_->GetDefaultStoragePartition()
          ->GetURLLoaderFactoryForBrowserProcess()
          .get(),
      base::BindOnce(
          &AccessWebsiteAccelerationController::OnGeoSiteDatabaseLoaded,
          weak_factory_.GetWeakPtr(), std::move(tag), std::move(published_at),
          std::move(expected_db_sha256)),
      16 * 1024 * 1024);
}

void AccessWebsiteAccelerationController::OnGeoSiteDatabaseLoaded(
    std::string tag,
    std::string published_at,
    std::string expected_db_sha256,
    std::optional<std::string> db_body) {
  geosite_loader_.reset();
  if (!db_body) {
    community_updating_ = false;
    community_update_failed_ = true;
    ++state_revision_;
    return;
  }
  const auto bytes = base::as_byte_span(*db_body);
  const std::string actual_sha =
      base::HexEncodeLower(crypto::hash::Sha256(bytes));
  if (actual_sha != expected_db_sha256 ||
      !ApplyCommunityGeoSiteDatabaseForTesting(
          bytes, std::move(tag), std::move(published_at),
          expected_db_sha256 + "  geosite.dat\n")) {
    community_updating_ = false;
    community_update_failed_ = true;
    ++state_revision_;
  }
}

bool AccessWebsiteAccelerationController::
    ApplyCommunityGeoSiteDatabaseForTesting(
        std::span<const uint8_t> database_bytes,
        std::string tag,
        std::string published_at,
        std::string checksum_text) {
  const std::string sha =
      base::HexEncodeLower(crypto::hash::Sha256(database_bytes));
  if (!aegis_access::IsValidGeoSiteReleaseSuccessor(
          tag, community_snapshot_.tag) ||
      !aegis_access::ValidateGeoSiteChecksumFile(checksum_text, sha)) {
    return false;
  }
  auto decoded = aegis_access::DecodeOfficialGeoSiteDatabase(
      database_bytes, std::move(tag), std::move(published_at), sha);
  if (!decoded) {
    return false;
  }
  auto filter_registrable = [](std::vector<std::string>* vec) {
    std::erase_if(*vec, [](const std::string& h) {
      return !IsRegistrableAutomaticDomain(h);
    });
  };
  filter_registrable(&decoded->mainland_to_overseas.proxy_domains);
  filter_registrable(&decoded->mainland_to_overseas.exact_proxy_hosts);
  filter_registrable(&decoded->mainland_to_overseas.direct_domains);
  filter_registrable(&decoded->mainland_to_overseas.exact_direct_hosts);
  filter_registrable(&decoded->overseas_to_mainland.proxy_domains);
  filter_registrable(&decoded->overseas_to_mainland.exact_proxy_hosts);
  for (auto& [cat, hosts] : decoded->overseas_category_hosts) {
    filter_registrable(&hosts);
  }
  for (auto& [cat, domains] : decoded->mainland_category_domains) {
    filter_registrable(&domains);
  }
  for (auto& [cat, hosts] : decoded->mainland_category_exact_hosts) {
    filter_registrable(&hosts);
  }
  aegis_access::PopulateDefaultCategoryProjections(&*decoded);
  if (decoded->mainland_to_overseas.proxy_domains.empty() ||
      decoded->overseas_to_mainland.proxy_domains.empty()) {
    return false;
  }
  community_snapshot_ = std::move(*decoded);
  community_updated_at_ = FormatUtcIso8601Now();
  community_updating_ = false;
  community_update_failed_ = false;
  PersistCommunityRulesSnapshot(community_snapshot_, community_updated_at_);
  ++state_revision_;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
  return true;
}

aegis_access::GlobalModeEvaluation
AccessWebsiteAccelerationController::EvaluateGlobalState() const {
  const bool admitted =
      IsAdmittedForBubble(profile_) && !profile_->IsOffTheRecord();
  const bool global_admitted = IsGlobalModeAdmitted();
  const auto configured = ConfiguredMode();
  if (profile_->IsOffTheRecord() || !admitted || !global_admitted) {
    return aegis_access::EvaluateWebsiteGlobalMode(
        configured, profile_->IsOffTheRecord(), admitted,
        /*enterprise_proxy_managed=*/false, /*signed_in=*/false,
        /*catalog_loading=*/false, /*catalog_has_nodes=*/false,
        /*core_preparing=*/false, /*core_ready=*/false,
        /*catalog_failed=*/false, global_admitted);
  }
  auto* source = AccessAccountNodeSource::Get(profile_);
  const std::string link_account = aegis::link::GetAccountCoreAccount(profile_);
  const std::string source_account = source ? source->account_id() : "";
  const bool signed_in = !link_account.empty() || !source_account.empty();
  const auto catalog = aegis::link::GetAccountCatalogSnapshot(profile_);
  const bool catalog_loading =
      (source && source->catalog_loading()) ||
      (!link_account.empty() && catalog.loading);
  const bool catalog_failed =
      (source && source->catalog_failed()) ||
      (!link_account.empty() && catalog.failed);
  const bool catalog_has_nodes =
      (source && source->catalog_node_count() > 0) || !catalog.nodes.empty();
  const bool core_preparing = source && source->is_preparing();
  const bool core_ready =
      source && source->is_ready() && source->CurrentReadyEndpoint().has_value();

  return aegis_access::EvaluateWebsiteGlobalMode(
      configured, /*is_off_the_record=*/false, admitted,
      IsEnterpriseProxyManaged(), signed_in, catalog_loading, catalog_has_nodes,
      core_preparing, core_ready, catalog_failed, global_admitted);
}

aegis_access::MergedAutomaticRules
AccessWebsiteAccelerationController::CompileAutomaticRules() const {
  auto* source = AccessAccountNodeSource::Get(profile_);
  const bool signed_in =
      !aegis::link::GetAccountCoreAccount(profile_).empty() ||
      (source && !source->account_id().empty());
  const auto gcsa = aegis::link::GetAccountGcsaRulesSnapshot(profile_);

  aegis_access::AutomaticDevAlphaRuleExtensions extensions;
  extensions.admitted = IsDevAlphaExtensionsAdmitted();
  if (extensions.admitted) {
    extensions.community_scope = ConfiguredCommunityScope();
    extensions.overseas_categories = SelectedOverseasCategories();
    extensions.mainland_categories = SelectedMainlandCategories();
    extensions.custom_rules_enabled = IsCustomRulesEnabled();
    extensions.custom_snapshot =
        custom_rules_snapshot_ ? &*custom_rules_snapshot_ : nullptr;
  }

  return aegis_access::MergeAutomaticRuleSources(
      EffectiveNetworkRegion(), IsCommunityRulesEnabled(), community_snapshot_,
      IsGcsaRulesEnabled(), signed_in, gcsa ? &*gcsa : nullptr,
      ReadOriginalConnectionSiteSet(), PortalCanonicalHost(),
      &IsRegistrableAutomaticDomain, extensions);
}

bool AccessWebsiteAccelerationController::SetMode(
    aegis_access::WebsiteAccelerationMode mode,
    base::OnceCallback<void(bool)> completion) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (profile_->IsOffTheRecord() || !IsAdmittedForBubble(profile_)) {
    if (mode != aegis_access::WebsiteAccelerationMode::kManual) {
      if (completion) {
        std::move(completion).Run(false);
      }
      return false;
    }
    if (completion) {
      std::move(completion).Run(true);
    }
    return true;
  }
  if (mode == aegis_access::WebsiteAccelerationMode::kGlobal &&
      !IsGlobalModeAdmitted()) {
    if (completion) {
      std::move(completion).Run(false);
    }
    return false;
  }
  if (mode == aegis_access::WebsiteAccelerationMode::kAutomatic &&
      !automatic_supported_) {
    if (completion) {
      std::move(completion).Run(false);
    }
    return false;
  }
  auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(aegis::prefs::kWebsiteAccelerationMode)) {
    if (completion) {
      std::move(completion).Run(false);
    }
    return false;
  }
  const auto previous = ConfiguredMode();
  skipped_unsafe_reload_ = false;
  if (previous == mode) {
#if !BUILDFLAG(IS_ANDROID)
    StartAutomaticRegionLookupIfNeeded(/*force=*/false);
#endif
    ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false,
                            std::move(completion));
    return true;
  }
  {
    base::AutoReset<bool> guard(&updating_prefs_internally_, true);
    prefs->SetString(
        aegis::prefs::kWebsiteAccelerationMode,
        std::string(aegis_access::WebsiteAccelerationModeToString(mode)));
  }
  ++state_revision_;
  NotifyStateObservers();
#if BUILDFLAG(IS_ANDROID)
  const auto* source = AccessAccountNodeSource::Get(profile_);
  const bool reload_on_ack =
      mode != aegis_access::WebsiteAccelerationMode::kGlobal ||
      (source && source->is_ready() &&
       source->CurrentReadyEndpoint().has_value());
  pending_global_ready_reload_ =
      mode == aegis_access::WebsiteAccelerationMode::kGlobal && !reload_on_ack;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/reload_on_ack,
                          std::move(completion));
#else
  StartAutomaticRegionLookupIfNeeded(/*force=*/false);
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/true,
                          std::move(completion));
#endif
  return true;
}

void AccessWebsiteAccelerationController::SwitchToManualMode(
    base::OnceCallback<void(bool)> completion) {
  SetMode(aegis_access::WebsiteAccelerationMode::kManual,
          std::move(completion));
}

std::set<std::string>
AccessWebsiteAccelerationController::ReadOriginalConnectionSiteSet() const {
  if (profile_->IsOffTheRecord()) {
#if BUILDFLAG(IS_ANDROID)
    return {};
#else
    return otr_original_sites_;
#endif
  }
  std::set<std::string> sites;
  const auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(aegis::prefs::kWebsiteOriginalConnectionSites)) {
    return sites;
  }
  for (const auto& item :
       prefs->GetList(aegis::prefs::kWebsiteOriginalConnectionSites)) {
    if (!item.is_string()) {
      continue;
    }
    const auto host = MakeAccessSiteHost(item.GetString());
    const auto website =
        host.host ? CanonicalWebsiteHost(*host.host).host : std::nullopt;
    if (website) {
      sites.insert(website->value);
    }
  }
  return sites;
}

void AccessWebsiteAccelerationController::SaveRegularOriginalConnectionSites(
    const std::set<std::string>& sites) {
  if (profile_->IsOffTheRecord()) {
    return;
  }
  auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(aegis::prefs::kWebsiteOriginalConnectionSites)) {
    return;
  }
  base::ListValue list;
  for (const std::string& site : sites) {
    list.Append(site);
  }
  base::AutoReset<bool> guard(&updating_prefs_internally_, true);
  prefs->SetList(aegis::prefs::kWebsiteOriginalConnectionSites,
                 std::move(list));
}

#if BUILDFLAG(IS_ANDROID)
std::set<std::string>
AccessWebsiteAccelerationController::ReadAcceleratedSiteSet() const {
  if (profile_->IsOffTheRecord()) {
    return {};
  }
  std::set<std::string> sites;
  const auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(aegis::prefs::kWebsiteAcceleratedSites)) {
    return sites;
  }
  for (const auto& item :
       prefs->GetList(aegis::prefs::kWebsiteAcceleratedSites)) {
    if (!item.is_string()) {
      continue;
    }
    const auto host = MakeAccessSiteHost(item.GetString());
    const auto website =
        host.host ? CanonicalWebsiteHost(*host.host).host : std::nullopt;
    if (website) {
      sites.insert(website->value);
    }
  }
  return sites;
}

void AccessWebsiteAccelerationController::SaveRegularAcceleratedSites(
    const std::set<std::string>& sites) {
  if (profile_->IsOffTheRecord()) {
    return;
  }
  auto* prefs = profile_->GetPrefs();
  if (!prefs ||
      !prefs->FindPreference(aegis::prefs::kWebsiteAcceleratedSites)) {
    return;
  }
  base::ListValue list;
  for (const std::string& site : sites) {
    list.Append(site);
  }
  base::AutoReset<bool> guard(&updating_prefs_internally_, true);
  prefs->SetList(aegis::prefs::kWebsiteAcceleratedSites, std::move(list));
}

std::vector<std::string>
AccessWebsiteAccelerationController::AcceleratedSites() const {
  const auto set = ReadAcceleratedSiteSet();
  return std::vector<std::string>(set.begin(), set.end());
}

bool AccessWebsiteAccelerationController::IsAcceleratedSite(
    const AccessSiteHost& requested_host) const {
  const auto website = CanonicalWebsiteHost(requested_host);
  if (!website.host) {
    return false;
  }
  return ReadAcceleratedSiteSet().contains(website.host->value);
}

void AccessWebsiteAccelerationController::RequestFailedNavigationProxy(
    const GURL& original_url,
    base::OnceCallback<void(bool)> completion) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (profile_->IsOffTheRecord() || !IsAdmittedForBubble(profile_) ||
      IsEnterpriseProxyManaged() || !original_url.is_valid() ||
      !original_url.SchemeIsHTTPOrHTTPS() ||
      EffectiveMode() == aegis_access::WebsiteAccelerationMode::kGlobal ||
      IsMandatoryBypassHost(original_url.host())) {
    std::move(completion).Run(false);
    return;
  }
  const auto resolved = ResolveTrustedNavigationHost(original_url);
  const auto website =
      resolved.host ? CanonicalWebsiteHost(*resolved.host).host : std::nullopt;
  if (!website || IsMandatoryBypassHost(website->value)) {
    std::move(completion).Run(false);
    return;
  }
  auto* source = AccessAccountNodeSource::GetOrCreate(profile_);
  const bool signed_in =
      AccessAccountNodeSource::HasActiveAccountSession(profile_) ||
      (source && !source->account_id().empty());
  if (!source || !signed_in) {
    std::move(completion).Run(false);
    return;
  }
  auto& rollback = pending_retry_rollbacks_[*website];
  if (rollback.in_flight_count == 0) {
    rollback.baseline_choice = GetSiteChoice(*website);
    ++rollback.generation;
  }
  ++rollback.in_flight_count;
  const uint64_t retry_generation = rollback.generation;

  auto original_sites = ReadOriginalConnectionSiteSet();
  if (original_sites.erase(website->value) > 0) {
    SaveRegularOriginalConnectionSites(original_sites);
  }
  auto accelerated_sites = ReadAcceleratedSiteSet();
  if (accelerated_sites.insert(website->value).second) {
    SaveRegularAcceleratedSites(accelerated_sites);
  }
  ++state_revision_;
  NotifyStateObservers();
  source->EnsureAndroidAccountRouteReady(base::BindOnce(
      &AccessWebsiteAccelerationController::OnFailedNavigationRetrySettled,
      weak_factory_.GetWeakPtr(), *website, retry_generation,
      std::move(completion)));
}

void AccessWebsiteAccelerationController::OnFailedNavigationRetrySettled(
    AccessSiteHost host,
    uint64_t retry_generation,
    base::OnceCallback<void(bool)> completion,
    bool ready) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  auto it = pending_retry_rollbacks_.find(host);
  if (ready) {
    if (it != pending_retry_rollbacks_.end() &&
        it->second.generation == retry_generation) {
      pending_retry_rollbacks_.erase(it);
    }
    ++state_revision_;
    NotifyStateObservers();
    std::move(completion).Run(true);
    return;
  }
  if (it == pending_retry_rollbacks_.end() ||
      it->second.generation != retry_generation) {
    ++state_revision_;
    NotifyStateObservers();
    std::move(completion).Run(false);
    return;
  }
  if (it->second.in_flight_count > 1) {
    --it->second.in_flight_count;
    std::move(completion).Run(false);
    return;
  }
  const auto baseline_choice = it->second.baseline_choice;
  pending_retry_rollbacks_.erase(it);

  auto accelerated_sites = ReadAcceleratedSiteSet();
  auto original_sites = ReadOriginalConnectionSiteSet();
  if (baseline_choice == aegis_access::WebsiteSiteRouteChoice::kUseService) {
    accelerated_sites.insert(host.value);
    original_sites.erase(host.value);
  } else if (baseline_choice ==
             aegis_access::WebsiteSiteRouteChoice::kUseOriginal) {
    accelerated_sites.erase(host.value);
    original_sites.insert(host.value);
  } else {
    accelerated_sites.erase(host.value);
    original_sites.erase(host.value);
  }
  SaveRegularAcceleratedSites(accelerated_sites);
  SaveRegularOriginalConnectionSites(original_sites);
  ++state_revision_;
  NotifyStateObservers();
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
  std::move(completion).Run(false);
}

base::RepeatingCallback<void(const GURL&, base::OnceCallback<void(bool)>)>
AccessWebsiteAccelerationController::GetFailedNavigationRetryHandler() {
  return base::BindRepeating(
      &AccessWebsiteAccelerationController::RequestFailedNavigationProxy,
      weak_factory_.GetWeakPtr());
}
#endif

std::vector<std::string>
AccessWebsiteAccelerationController::OriginalConnectionSites() const {
  const auto set = ReadOriginalConnectionSiteSet();
  return std::vector<std::string>(set.begin(), set.end());
}

bool AccessWebsiteAccelerationController::IsOriginalConnectionSite(
    const AccessSiteHost& requested_host) const {
  const auto website = CanonicalWebsiteHost(requested_host);
  if (!website.host) {
    return false;
  }
  return ReadOriginalConnectionSiteSet().contains(website.host->value);
}

aegis_access::WebsiteSiteRouteChoice
AccessWebsiteAccelerationController::GetSiteChoice(
    const AccessSiteHost& requested_host) const {
#if BUILDFLAG(IS_ANDROID)
  if (profile_->IsOffTheRecord()) {
    return aegis_access::WebsiteSiteRouteChoice::kFollowMode;
  }
#endif
  const auto website = CanonicalWebsiteHost(requested_host);
  if (!website.host) {
    return aegis_access::WebsiteSiteRouteChoice::kFollowMode;
  }
  if (ReadOriginalConnectionSiteSet().contains(website.host->value)) {
    return aegis_access::WebsiteSiteRouteChoice::kUseOriginal;
  }
#if BUILDFLAG(IS_ANDROID)
  if (ReadAcceleratedSiteSet().contains(website.host->value)) {
    return aegis_access::WebsiteSiteRouteChoice::kUseService;
  }
#else
  if (const auto* bubble = AccessSiteProxyBubbleController::Get(profile_)) {
    if (bubble->intent_store().Get(*website.host) == AccessSiteIntent::kAllow) {
      return aegis_access::WebsiteSiteRouteChoice::kUseService;
    }
  }
#endif
  return aegis_access::WebsiteSiteRouteChoice::kFollowMode;
}

bool AccessWebsiteAccelerationController::SetSiteChoice(
    const AccessSiteHost& requested_host,
    aegis_access::WebsiteSiteRouteChoice choice,
    base::OnceClosure on_settled) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  const auto website = CanonicalWebsiteHost(requested_host);
  if (!website.host) {
    return false;
  }
  const AccessSiteHost host = *website.host;

  if (choice == aegis_access::WebsiteSiteRouteChoice::kUseService &&
      IsMandatoryBypassHost(host.value)) {
    return false;
  }

#if BUILDFLAG(IS_ANDROID)
  if (profile_->IsOffTheRecord() || !IsAdmittedForBubble(profile_) ||
      IsEnterpriseProxyManaged()) {
    return false;
  }
  if (choice == aegis_access::WebsiteSiteRouteChoice::kUseService) {
    const auto* source = AccessAccountNodeSource::Get(profile_);
    const bool signed_in =
        AccessAccountNodeSource::HasActiveAccountSession(profile_) ||
        (source && !source->account_id().empty());
    if (!signed_in) {
      return false;
    }
  }
  // Explicit user mutation supersedes any pending retry rollback baseline.
  pending_retry_rollbacks_.erase(host);
  auto original_sites = ReadOriginalConnectionSiteSet();
  auto accelerated_sites = ReadAcceleratedSiteSet();
  bool original_changed = false;
  bool accelerated_changed = false;
  if (choice == aegis_access::WebsiteSiteRouteChoice::kUseService) {
    original_changed = original_sites.erase(host.value) > 0;
    accelerated_changed = accelerated_sites.insert(host.value).second;
  } else if (choice == aegis_access::WebsiteSiteRouteChoice::kUseOriginal) {
    accelerated_changed = accelerated_sites.erase(host.value) > 0;
    original_changed = original_sites.insert(host.value).second;
  } else {
    original_changed = original_sites.erase(host.value) > 0;
    accelerated_changed = accelerated_sites.erase(host.value) > 0;
  }
  if (original_changed) {
    SaveRegularOriginalConnectionSites(original_sites);
  }
  if (accelerated_changed) {
    SaveRegularAcceleratedSites(accelerated_sites);
  }
  ++state_revision_;
  NotifyStateObservers();
  const bool needs_live_route =
      choice == aegis_access::WebsiteSiteRouteChoice::kUseService ||
      (choice == aegis_access::WebsiteSiteRouteChoice::kFollowMode &&
       EffectiveMode() == aegis_access::WebsiteAccelerationMode::kGlobal);
  auto* source = AccessAccountNodeSource::GetOrCreate(profile_);
  if (needs_live_route && source &&
      (!source->is_ready() || !source->CurrentReadyEndpoint().has_value())) {
    // Install the fail-closed fence and kick off core startup immediately, but
    // wait until the live activated loopback port + NetworkService ACK finish
    // before invoking `on_settled` (tab reload) so the tab does not reload
    // straight into the 127.0.0.1:1 fence.
    ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
    if (on_settled) {
      source->EnsureAndroidAccountRouteReady(base::BindOnce(
          [](base::OnceClosure done, bool ready) {
            if (ready && done) {
              std::move(done).Run();
            }
          },
          std::move(on_settled)));
    }
    return true;
  }
  ReconcilePartitionRoute(
      /*reload_tabs_after_ack=*/false,
      base::BindOnce(
          [](base::OnceClosure done, bool accepted) {
            if (accepted && done) {
              std::move(done).Run();
            }
          },
          std::move(on_settled)));
  return true;
#else
  auto* bubble = AccessSiteProxyBubbleController::GetOrCreate(profile_);
  if (!bubble) {
    return false;
  }

  auto sites = ReadOriginalConnectionSiteSet();
  const bool was_original = sites.contains(host.value);
  const bool was_service =
      bubble->intent_store().Get(host) == AccessSiteIntent::kAllow;
  const bool partition_managed =
      !profile_->IsOffTheRecord() &&
      EffectiveMode() != aegis_access::WebsiteAccelerationMode::kManual;

  if (choice == aegis_access::WebsiteSiteRouteChoice::kUseService) {
    if (was_original) {
      sites.erase(host.value);
      if (profile_->IsOffTheRecord()) {
        otr_original_sites_ = std::move(sites);
      } else {
        SaveRegularOriginalConnectionSites(sites);
      }
      ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
    }
    ++state_revision_;
    NotifyStateObservers();
    return bubble->RequestHostProxySession(host, /*enabled=*/true,
                                           std::move(on_settled));
  }

  if (choice == aegis_access::WebsiteSiteRouteChoice::kUseOriginal) {
    sites.insert(host.value);
  } else {
    sites.erase(host.value);
  }

  if (profile_->IsOffTheRecord()) {
    otr_original_sites_ = std::move(sites);
  } else {
    SaveRegularOriginalConnectionSites(sites);
  }
  ++state_revision_;
  NotifyStateObservers();

  if (was_service) {
    if (partition_managed) {
      ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
    }
    return bubble->RequestHostProxySession(host, /*enabled=*/false,
                                           std::move(on_settled));
  }

  if (partition_managed) {
    ReconcilePartitionRoute(
        /*reload_tabs_after_ack=*/false,
        base::BindOnce(
            [](base::OnceClosure done, bool accepted) {
              if (accepted && done) {
                std::move(done).Run();
              }
            },
            std::move(on_settled)));
    return true;
  }

  if (on_settled) {
    std::move(on_settled).Run();
  }
  return true;
#endif
}

void AccessWebsiteAccelerationController::PurgeAccountSiteOverrides() {
  if (profile_->IsOffTheRecord()) {
    otr_original_sites_.clear();
  } else {
    SaveRegularOriginalConnectionSites({});
#if BUILDFLAG(IS_ANDROID)
    SaveRegularAcceleratedSites({});
#else
    if (auto* bubble = AccessSiteProxyBubbleController::Get(profile_)) {
      bubble->PurgeAccountBoundSiteChoices();
    }
#endif
  }
  ++state_revision_;
  NotifyStateObservers();
}

void AccessWebsiteAccelerationController::ReconcilePartitionRoute(
    bool reload_tabs_after_ack,
    base::OnceCallback<void(bool)> completion) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (profile_->IsOffTheRecord()) {
    if (completion) {
      std::move(completion).Run(true);
    }
    return;
  }

  ObserveNodeSourceIfRegular();
  auto* source = AccessAccountNodeSource::GetOrCreate(profile_);
#if BUILDFLAG(IS_ANDROID)
  if (!source) {
    partition_reconcile_in_flight_ = false;
    partition_config_acknowledged_ = false;
    if (completion) {
      std::move(completion).Run(false);
    }
    return;
  }
  const bool enterprise_managed = IsEnterpriseProxyManaged();
  const bool has_intent =
      !enterprise_managed &&
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile_);
  has_active_partition_config_ = has_intent;
  partition_reconcile_in_flight_ = true;
  partition_config_acknowledged_ = false;
  const uint64_t pub_id = ++partition_publication_id_;
  source->ReconcileAndroidSiteAndModeConfig(
      enterprise_managed,
      base::BindOnce(
          &AccessWebsiteAccelerationController::OnPartitionConfigPublished,
          weak_factory_.GetWeakPtr(), pub_id, reload_tabs_after_ack,
          std::move(completion)));
  return;
#else
  auto* transport = AccessNetworkContextTransport::GetOrCreate(profile_);
  if (!transport) {
    partition_config_acknowledged_ = false;
    if (completion) {
      std::move(completion).Run(false);
    }
    return;
  }

  const auto effective = EffectiveMode();
  const bool enterprise_managed = IsEnterpriseProxyManaged();
  network::mojom::CustomProxyConfigPtr desired_config;
  bool demand_node = false;

  if (!enterprise_managed &&
      effective == aegis_access::WebsiteAccelerationMode::kGlobal) {
    const auto eval = EvaluateGlobalState();
    demand_node = true;
    const auto endpoint =
        (source &&
         eval.availability == aegis_access::GlobalModeAvailability::kReady)
            ? source->CurrentReadyEndpoint()
            : std::nullopt;
    desired_config = BuildGlobalCustomProxyConfig(
        endpoint ? &*endpoint : nullptr, ReadOriginalConnectionSiteSet());
  } else if (!enterprise_managed &&
             effective == aegis_access::WebsiteAccelerationMode::kAutomatic) {
    const auto compiled = CompileAutomaticRules();
    if (compiled.HasActiveProxyRules()) {
      demand_node = true;
      const auto endpoint =
          (source && source->is_ready()) ? source->CurrentReadyEndpoint()
                                         : std::nullopt;
      desired_config = BuildAutomaticCustomProxyConfig(
          endpoint ? &*endpoint : nullptr, compiled.link_v1_serialized_rules);
    }
  }

  if (source) {
    source->SetContinuousDemand(demand_node);
  }

  if (!desired_config) {
    if (!has_active_partition_config_ && !reload_tabs_after_ack) {
      partition_config_acknowledged_ = true;
      if (completion) {
        std::move(completion).Run(true);
      }
      return;
    }
    has_active_partition_config_ = false;
    partition_config_acknowledged_ = false;
    const uint64_t pub_id = ++partition_publication_id_;
    transport->SetSubscriptionConfig(
        nullptr,
        base::BindOnce(
            &AccessWebsiteAccelerationController::OnPartitionConfigPublished,
            weak_factory_.GetWeakPtr(), pub_id, reload_tabs_after_ack,
            std::move(completion)));
    return;
  }

  has_active_partition_config_ = true;
  partition_config_acknowledged_ = false;
  const uint64_t pub_id = ++partition_publication_id_;
  transport->SetSubscriptionConfig(
      std::move(desired_config),
      base::BindOnce(
          &AccessWebsiteAccelerationController::OnPartitionConfigPublished,
          weak_factory_.GetWeakPtr(), pub_id, reload_tabs_after_ack,
          std::move(completion)));
#endif
}

void AccessWebsiteAccelerationController::OnPartitionConfigPublished(
    uint64_t publication_id,
    bool reload_tabs_after_ack,
    base::OnceCallback<void(bool)> completion,
    bool accepted) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (publication_id == partition_publication_id_) {
#if BUILDFLAG(IS_ANDROID)
    partition_reconcile_in_flight_ = false;
#endif
    partition_config_acknowledged_ = accepted;
    ++state_revision_;
    NotifyStateObservers();
    bool should_reload = accepted && reload_tabs_after_ack;
#if BUILDFLAG(IS_ANDROID)
    if (accepted && pending_global_ready_reload_ &&
        !IsEnterpriseProxyManaged() &&
        EffectiveMode() == aegis_access::WebsiteAccelerationMode::kGlobal) {
      const auto* source = AccessAccountNodeSource::Get(profile_);
      if (source && source->is_ready() &&
          source->CurrentReadyEndpoint().has_value()) {
        pending_global_ready_reload_ = false;
        should_reload = true;
      }
    }
#endif
    if (should_reload) {
      ReloadSafeTabsAfterModeChange();
    }
  }
  if (completion) {
    std::move(completion).Run(accepted);
  }
}

void AccessWebsiteAccelerationController::ReloadSafeTabsAfterModeChange() {
  bool skipped_unsafe = false;
  auto maybe_reload_tab = [&](content::WebContents* tab) {
    if (!tab) {
      return;
    }
    auto& history = tab->GetController();
    const auto* entry = history.GetLastCommittedEntry();
    if (!entry || !entry->GetURL().SchemeIsHTTPOrHTTPS()) {
      return;
    }
    if (IsMandatoryBypassHost(entry->GetURL().host())) {
      return;
    }
    const auto host = ResolveTrustedNavigationHost(entry->GetURL()).host;
    if (host && IsOriginalConnectionSite(*host)) {
      return;
    }
    using Media = performance_manager::PageLiveStateDecorator;
    const auto page =
        performance_manager::PerformanceManager::
            GetPrimaryPageNodeForWebContents(tab);
    if (history.GetPendingEntry() ||
        tab->HasUncommittedNavigationInPrimaryMainFrame() ||
        entry->GetHasPostData() || (page && page->HadUserEdits()) ||
        tab->NeedToFireBeforeUnload() || Media::IsCapturingVideo(tab) ||
        Media::IsCapturingAudio(tab) || Media::IsBeingMirrored(tab) ||
        Media::IsCapturingWindow(tab) || Media::IsCapturingDisplay(tab) ||
        HasActiveDownloadForTab(profile_, entry->GetURL())) {
      if (entry->GetHasPostData() || (page && page->HadUserEdits()) ||
          tab->NeedToFireBeforeUnload()) {
        skipped_unsafe = true;
      }
      return;
    }
    history.Reload(content::ReloadType::NORMAL,
                   /*check_for_repost=*/true);
  };
#if BUILDFLAG(IS_ANDROID)
  for (TabModel* model : TabModelList::models()) {
    if (!model || model->GetProfile() != profile_ || model->IsOffTheRecord() ||
        model->GetTabModelType() == TabModel::TabModelType::kArchived ||
        model->GetTabModelType() == TabModel::TabModelType::kHeadless) {
      continue;
    }
    const int count = model->GetTabCount();
    for (int i = 0; i < count; ++i) {
      TabAndroid* tab_android = model->GetTabAt(i);
      if (!tab_android || tab_android->IsCustomTab() ||
          tab_android->IsIncognito()) {
        continue;
      }
      maybe_reload_tab(tab_android->web_contents());
    }
  }
#else
  ForEachCurrentBrowserWindowInterfaceOrderedByActivation(
      [&](BrowserWindowInterface* window) {
        if (!window || window->GetProfile() != profile_) {
          return true;
        }
        auto* strip = window->GetTabStripModel();
        if (!strip) {
          return true;
        }
        for (int i = 0; i < strip->count(); ++i) {
          maybe_reload_tab(strip->GetWebContentsAt(i));
        }
        return true;
      });
#endif
  if (skipped_unsafe != skipped_unsafe_reload_) {
    skipped_unsafe_reload_ = skipped_unsafe;
    ++state_revision_;
    NotifyStateObservers();
  }
}

WebsiteAccelerationSiteSnapshot
AccessWebsiteAccelerationController::SnapshotForCommittedUrl(
    const GURL& committed_url) const {
  WebsiteAccelerationSiteSnapshot snap;
  snap.admitted = IsAdmittedForBubble(profile_);
  snap.is_off_the_record = profile_->IsOffTheRecord();
  snap.configured_mode = ConfiguredMode();
  snap.effective_mode = EffectiveMode();
  snap.global_evaluation = EvaluateGlobalState();
  snap.region_source = ConfiguredRegionSource();
  snap.effective_region = EffectiveNetworkRegion();
  snap.region_checking = region_checking_;
  snap.enterprise_proxy_managed = IsEnterpriseProxyManaged();
  snap.partition_config_acknowledged = partition_config_acknowledged_;
  snap.skipped_unsafe_reload = skipped_unsafe_reload_;
  snap.automatic_supported = automatic_supported_;
  snap.offer_switch_to_manual = snap.global_evaluation.offer_switch_to_manual;

  if (snap.enterprise_proxy_managed) {
    snap.account_service_status = "enterprise_managed";
  } else if (snap.is_off_the_record) {
    snap.account_service_status = "incognito_isolated";
  } else {
    const auto* source = AccessAccountNodeSource::Get(profile_);
    const std::string link_account = aegis::link::GetAccountCoreAccount(profile_);
    const bool signed_in =
        !link_account.empty() || (source && !source->account_id().empty());
    const auto catalog = aegis::link::GetAccountCatalogSnapshot(profile_);
    const bool catalog_loading =
        (source && source->catalog_loading()) || (signed_in && catalog.loading);
    const bool catalog_failed =
        (source && source->catalog_failed()) || (signed_in && catalog.failed);
    const bool catalog_has_nodes =
        (source && source->catalog_node_count() > 0) || !catalog.nodes.empty();
    const bool core_preparing = source && source->is_preparing();
    const bool core_ready = source && source->is_ready() &&
                            source->CurrentReadyEndpoint().has_value();
    if (!signed_in) {
      snap.account_service_status = "signed_out";
    } else if (core_ready) {
      snap.account_service_status =
          partition_config_acknowledged_ ? "ready" : "connecting";
    } else if (catalog_loading || core_preparing) {
      snap.account_service_status = "connecting";
    } else if (catalog_failed) {
      snap.account_service_status = "unavailable";
    } else if (!catalog_has_nodes) {
      snap.account_service_status = "no_nodes";
    } else if (source &&
               source->scheduler_state() ==
                   aegis_access::AccountNodeSchedulerState::
                       kAllNodesUnavailable) {
      snap.account_service_status = "unavailable";
    } else {
      snap.account_service_status = "standby";
    }
  }

  const auto compiled =
      (snap.effective_mode == aegis_access::WebsiteAccelerationMode::kAutomatic)
          ? CompileAutomaticRules()
          : aegis_access::MergedAutomaticRules{};

  if (snap.effective_mode ==
          aegis_access::WebsiteAccelerationMode::kAutomatic &&
      !snap.enterprise_proxy_managed && compiled.HasActiveProxyRules()) {
    const auto* source = AccessAccountNodeSource::Get(profile_);
    const bool signed_in =
        !aegis::link::GetAccountCoreAccount(profile_).empty() ||
        (source && !source->account_id().empty());
    const bool ready = source && source->is_ready() &&
                       source->CurrentReadyEndpoint().has_value();
    const bool preparing =
        (source && (source->is_preparing() || source->catalog_loading()));
    if (!ready && !preparing) {
      snap.automatic_fail_closed = true;
      snap.offer_switch_to_manual = true;
    } else if (!signed_in) {
      snap.automatic_fail_closed = true;
      snap.offer_switch_to_manual = true;
    }
  }

  const auto resolved = ResolveTrustedNavigationHost(committed_url);
  const auto website =
      resolved.host ? CanonicalWebsiteHost(*resolved.host).host : std::nullopt;
  if (website) {
    snap.has_trusted_site = true;
    snap.website_host = *website;
    snap.site_choice = GetSiteChoice(*website);
    snap.mandatory_global_bypass =
        IsMandatoryBypassHost(committed_url.host()) ||
        IsMandatoryBypassHost(website->value);
    if (snap.effective_mode ==
        aegis_access::WebsiteAccelerationMode::kAutomatic) {
      snap.automatic_site_decision = aegis_access::EvaluateAutomaticHostRoute(
          committed_url.host(), PortalCanonicalHost(),
          ReadOriginalConnectionSiteSet(), compiled);
    }
    snap.site_accelerated_effectively =
        !snap.is_off_the_record && !snap.enterprise_proxy_managed &&
        !snap.mandatory_global_bypass &&
        snap.site_choice !=
            aegis_access::WebsiteSiteRouteChoice::kUseOriginal &&
        (snap.site_choice ==
             aegis_access::WebsiteSiteRouteChoice::kUseService ||
         snap.effective_mode == aegis_access::WebsiteAccelerationMode::kGlobal ||
         (snap.effective_mode ==
              aegis_access::WebsiteAccelerationMode::kAutomatic &&
          snap.automatic_site_decision ==
              aegis_access::AutomaticHostRouteDecision::kProxyRule));
    if (snap.site_accelerated_effectively &&
        aegis_access::IsHighBandwidthVideoHost(committed_url.host())) {
      if (auto* source = AccessAccountNodeSource::Get(profile_);
          source && source->is_ready()) {
        source->NotifyHighBandwidthVideoDemand();
      }
    }
  }
  return snap;
}

base::DictValue AccessWebsiteAccelerationController::HandleWebUiAction(
    const base::DictValue& input) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!profile_->IsRegularProfile() || profile_->IsOffTheRecord() ||
      !IsAdmittedForBubble(profile_)) {
    return base::DictValue();
  }
  if (input.FindBool("switchToManual").value_or(false)) {
    SwitchToManualMode();
    return BuildWebUiState();
  }
  if (const std::string* mode_raw = input.FindString("mode")) {
    if (const auto parsed =
            aegis_access::ParseWebsiteAccelerationMode(*mode_raw)) {
      SetMode(*parsed);
    }
  }
  if (const std::string* region_choice = input.FindString("regionChoice")) {
    if (*region_choice == "auto") {
      SetRegionPreference(
          aegis_access::NetworkRegionSource::kFollowCurrentNetwork);
    } else if (*region_choice == "cn") {
      SetRegionPreference(aegis_access::NetworkRegionSource::kManual,
                          aegis_access::NetworkRegion::kMainlandChina);
    } else if (*region_choice == "non_cn") {
      SetRegionPreference(aegis_access::NetworkRegionSource::kManual,
                          aegis_access::NetworkRegion::kOutsideMainlandChina);
    }
  }
  if (input.FindBool("refreshRegion").value_or(false)) {
    RefreshNetworkRegion();
  }
  if (const auto community_enabled = input.FindBool("communityEnabled")) {
    SetCommunityRulesEnabled(*community_enabled);
  }
  if (input.FindBool("refreshCommunityRules").value_or(false)) {
    RefreshCommunityRules();
  }
  if (const auto gcsa_enabled = input.FindBool("gcsaEnabled")) {
    SetGcsaRulesEnabled(*gcsa_enabled);
  }
  if (input.FindBool("refreshGcsaRules").value_or(false)) {
    RefreshGcsaRules();
  }
  if (IsDevAlphaExtensionsAdmitted()) {
    if (const std::string* scope_raw = input.FindString("communityScope")) {
      if (const auto parsed =
              aegis_access::ParseCommunityRuleScope(*scope_raw)) {
        SetCommunityScope(*parsed);
      }
    }
    if (const auto* ov_list = input.FindList("overseasCategories")) {
      std::set<aegis_access::OverseasCategory> cats;
      for (const auto& item : *ov_list) {
        if (item.is_string()) {
          if (const auto parsed =
                  aegis_access::ParseOverseasCategory(item.GetString())) {
            cats.insert(*parsed);
          }
        }
      }
      SetSelectedOverseasCategories(cats);
    }
    if (const auto* cn_list = input.FindList("mainlandCategories")) {
      std::set<aegis_access::MainlandCategory> cats;
      for (const auto& item : *cn_list) {
        if (item.is_string()) {
          if (const auto parsed =
                  aegis_access::ParseMainlandCategory(item.GetString())) {
            cats.insert(*parsed);
          }
        }
      }
      SetSelectedMainlandCategories(cats);
    }
    if (const auto custom_enabled = input.FindBool("customRulesEnabled")) {
      SetCustomRulesEnabled(*custom_enabled);
    }
    if (const auto* import_dict = input.FindDict("importCustomRules")) {
      const std::string* content = import_dict->FindString("content");
      const std::string* file_name = import_dict->FindString("fileName");
      ImportCustomLocalRules(content ? *content : std::string_view(),
                             file_name ? *file_name : std::string());
    }
    if (input.FindBool("clearCustomRules").value_or(false)) {
      ClearCustomLocalRules();
    }
  }
  return BuildWebUiState();
}

base::DictValue AccessWebsiteAccelerationController::BuildWebUiState() const {
  using Mode = aegis_access::WebsiteAccelerationMode;
  using Avail = aegis_access::GlobalModeAvailability;

  const auto effective = EffectiveMode();
  const auto global_eval = EvaluateGlobalState();
  auto* source = AccessAccountNodeSource::Get(profile_);
  const std::string account_id = aegis::link::GetAccountCoreAccount(profile_);
  const bool signed_in =
      !account_id.empty() || (source && !source->account_id().empty());
  const auto catalog = aegis::link::GetAccountCatalogSnapshot(profile_);
  const bool catalog_loading =
      (source && source->catalog_loading()) || (signed_in && catalog.loading);
  const bool catalog_has_nodes =
      (source && source->catalog_node_count() > 0) || !catalog.nodes.empty();
  const bool core_preparing = source && source->is_preparing();
  const bool core_ready =
      source && source->is_ready() && source->CurrentReadyEndpoint().has_value();

  std::string status = "manual";
  bool fail_closed = false;
  bool offer_switch_manual = false;

  if (IsEnterpriseProxyManaged() && effective != Mode::kManual) {
    status = "enterprise_managed";
  } else if (effective == Mode::kGlobal) {
    fail_closed = global_eval.fail_closed;
    offer_switch_manual = global_eval.offer_switch_to_manual;
    switch (global_eval.availability) {
      case Avail::kManagedByEnterprisePolicy:
        status = "enterprise_managed";
        break;
      case Avail::kSignedOut:
        status = "signed_out";
        break;
      case Avail::kNoNodesOrQuotaExhausted:
        status = "no_nodes";
        break;
      case Avail::kServiceUnavailable:
        status = "unavailable";
        break;
      case Avail::kConnecting:
        status = "connecting";
        break;
      case Avail::kReady:
        status = partition_config_acknowledged_ ? "ready" : "connecting";
        break;
      case Avail::kNotGlobal:
        status = "manual";
        break;
    }
  } else if (effective == Mode::kAutomatic) {
    const auto compiled = CompileAutomaticRules();
    const auto eff_region = EffectiveNetworkRegion();
    if (!compiled.HasActiveProxyRules()) {
      if (IsCommunityRulesEnabled() &&
          eff_region == aegis_access::NetworkRegion::kUnknown) {
        status = region_checking_ ? "region_checking" : "region_unknown";
      } else {
        status = "no_rules";
      }
    } else if (!signed_in) {
      status = "signed_out";
      fail_closed = true;
      offer_switch_manual = true;
    } else if (core_ready) {
      status = partition_config_acknowledged_ ? "ready" : "connecting";
    } else if (catalog_loading || (catalog_has_nodes && core_preparing)) {
      status = "connecting";
      fail_closed = true;
    } else if (!catalog_has_nodes) {
      status = "no_nodes";
      fail_closed = true;
      offer_switch_manual = true;
    } else {
      status = "unavailable";
      fail_closed = true;
      offer_switch_manual = true;
    }
  }

  const auto region_src = ConfiguredRegionSource();
  const auto eff_region = EffectiveNetworkRegion();
  const std::string region_choice =
      region_src == aegis_access::NetworkRegionSource::kFollowCurrentNetwork
          ? "auto"
          : std::string(aegis_access::NetworkRegionToString(eff_region));

  const auto gcsa = aegis::link::GetAccountGcsaRulesSnapshot(profile_);
  const std::string short_gcsa_version =
      (gcsa && gcsa->version.size() >= 11) ? gcsa->version.substr(0, 11)
                                           : std::string();

  const bool dev_alpha_admitted = IsDevAlphaExtensionsAdmitted();
  const auto comm_scope =
      dev_alpha_admitted ? ConfiguredCommunityScope()
                         : aegis_access::CommunityRuleScope::kAll;
  const auto ov_cats =
      dev_alpha_admitted ? SelectedOverseasCategories()
                         : std::set<aegis_access::OverseasCategory>{};
  const auto cn_cats =
      dev_alpha_admitted ? SelectedMainlandCategories()
                         : std::set<aegis_access::MainlandCategory>{};

  base::DictValue community_dict;
  community_dict.Set("enabled", IsCommunityRulesEnabled());
  community_dict.Set("count",
                     static_cast<int>(community_snapshot_.ScopedEntryCountForRegion(
                         eff_region, comm_scope, ov_cats, cn_cats)));
  community_dict.Set("version", community_snapshot_.tag);
  community_dict.Set("updatedAt", community_updated_at_);
  community_dict.Set("updating", community_updating_);
  community_dict.Set("updateFailed", community_update_failed_);
  if (dev_alpha_admitted) {
    community_dict.Set(
        "scope", std::string(aegis_access::CommunityRuleScopeToString(comm_scope)));
    base::ListValue ov_list;
    for (auto cat : ov_cats) {
      ov_list.Append(std::string(aegis_access::OverseasCategoryToString(cat)));
    }
    base::ListValue cn_list;
    for (auto cat : cn_cats) {
      cn_list.Append(std::string(aegis_access::MainlandCategoryToString(cat)));
    }
    community_dict.Set("overseasCategories", std::move(ov_list));
    community_dict.Set("mainlandCategories", std::move(cn_list));
  }

  base::DictValue gcsa_dict;
  gcsa_dict.Set("enabled", signed_in && IsGcsaRulesEnabled());
  gcsa_dict.Set("available", signed_in);
  gcsa_dict.Set(
      "count",
      (signed_in && gcsa) ? static_cast<int>(gcsa->rules.TotalEntryCount()) : 0);
  gcsa_dict.Set("version", signed_in ? short_gcsa_version : std::string());
  gcsa_dict.Set("updatedAt",
                (signed_in && gcsa) ? gcsa->updated_at : std::string());
  gcsa_dict.Set("loading",
                signed_in && aegis::link::IsAccountGcsaRulesLoading(profile_));

  auto out = base::DictValue()
                 .Set("account", account_id)
                 .Set("mode",
                      std::string(aegis_access::WebsiteAccelerationModeToString(
                          effective)))
                 .Set("automaticSupported", automatic_supported_)
                 .Set("devAlphaExtensions", dev_alpha_admitted)
                 .Set("globalModeAdmitted", IsGlobalModeAdmitted())
                 .Set("status", status)
                 .Set("failClosed", fail_closed)
                 .Set("offerSwitchToManual", offer_switch_manual)
                 .Set("skippedUnsafeReload", skipped_unsafe_reload_)
                 .Set("originalSiteCount",
                      static_cast<int>(ReadOriginalConnectionSiteSet().size()))
                 .Set("regionChoice", region_choice)
                 .Set("effectiveRegion",
                      std::string(
                          aegis_access::NetworkRegionToString(eff_region)))
                 .Set("regionChecking", region_checking_)
                 .Set("countryCode", detected_country_code_)
                 .Set("communityRules", std::move(community_dict))
                 .Set("gcsaRules", std::move(gcsa_dict));

  if (dev_alpha_admitted) {
    base::DictValue custom_dict;
    custom_dict.Set("available", true);
    custom_dict.Set("hasSnapshot", custom_rules_snapshot_.has_value());
    custom_dict.Set("enabled",
                    custom_rules_snapshot_.has_value() && IsCustomRulesEnabled());
    custom_dict.Set(
        "count",
        custom_rules_snapshot_
            ? static_cast<int>(custom_rules_snapshot_->rules.TotalEntryCount())
            : 0);
    custom_dict.Set("fileName", custom_rules_snapshot_
                                    ? custom_rules_snapshot_->file_name
                                    : std::string());
    custom_dict.Set("version", custom_rules_snapshot_
                                   ? custom_rules_snapshot_->version
                                   : std::string());
    custom_dict.Set("updatedAt", custom_rules_snapshot_
                                     ? custom_rules_snapshot_->updated_at
                                     : std::string());
    custom_dict.Set(
        "errorCode",
        last_custom_import_error_ != aegis_access::CustomRulesParseError::kNone
            ? std::string(aegis_access::CustomRulesParseErrorToString(
                  last_custom_import_error_))
            : std::string());
    custom_dict.Set("errorLine",
                    static_cast<int>(last_custom_import_error_line_));
    out.Set("customRules", std::move(custom_dict));
  }
  return out;
}

void AccessWebsiteAccelerationController::
    SetDevAlphaExtensionsAllowedForTesting(
        std::optional<bool> allowed_override) {
  dev_alpha_extensions_for_testing_ = allowed_override;
  if (auto* transport = AccessNetworkContextTransport::Get(profile_)) {
    transport->SetGlobalModeAdmittedForTesting(allowed_override);
  }
  ++state_revision_;
  NotifyStateObservers();
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
}

void AccessWebsiteAccelerationController::
    SetEnterpriseProxyManagedForTesting(std::optional<bool> managed_override) {
  enterprise_managed_for_testing_ = managed_override;
  ++state_revision_;
  NotifyStateObservers();
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
}

void AccessWebsiteAccelerationController::SetRegionLookupForTesting(
    RegionLookupCallback callback) {
  region_lookup_for_testing_ = std::move(callback);
}

}  // namespace aegis::access
