// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_website_acceleration_controller.h"

#include <algorithm>
#include <utility>

#include "base/auto_reset.h"
#include "base/base64.h"
#include "base/functional/bind.h"
#include "base/functional/callback_helpers.h"
#include "base/strings/utf_string_conversions.h"
#include "chrome/browser/aegis/access/access_account_node_source.h"
#include "chrome/browser/aegis/access/access_build_channel.h"
#include "chrome/browser/aegis/access/access_network_context_transport.h"
#include "chrome/browser/aegis/access/access_site_proxy_bubble_controller.h"
#include "chrome/browser/aegis/access/access_site_proxy_bubble_model.h"
#include "chrome/browser/aegis/aegis_profile_support.h"
#include "chrome/browser/profiles/profile.h"
#include "chrome/browser/ui/browser_window/public/browser_window_interface.h"
#include "chrome/browser/ui/browser_window/public/browser_window_interface_iterator.h"
#include "chrome/browser/ui/tabs/tab_strip_model.h"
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
#include "content/public/browser/web_contents.h"
#include "net/base/proxy_server.h"
#include "net/base/schemeful_site.h"
#include "net/http/http_request_headers.h"
#include "net/proxy_resolution/proxy_config.h"
#include "services/network/public/mojom/network_context.mojom.h"

namespace aegis::access {
namespace {

const void* const kAccessWebsiteAccelerationControllerKey =
    &kAccessWebsiteAccelerationControllerKey;

std::string PortalCanonicalHost() {
  const GURL portal(AEGIS_LINK_PORTAL_ORIGIN);
  if (!portal.is_valid() || !portal.has_host()) {
    return std::string();
  }
  const GURL site = net::SchemefulSite(portal).GetURL();
  return site.has_host() ? std::string(site.host())
                         : std::string(portal.host());
}

void AddBypassDomainAndSubdomains(net::ProxyHostMatchingRules& rules,
                                  const std::string& host) {
  if (host.empty()) {
    return;
  }
  rules.AddAegisExactSite(host);
  rules.AddRuleFromString("*." + host);
  rules.AddRuleFromString("*." + host + ".");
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

  // Mandatory Global bypasses: Aegis Link portal, single-label intranet hosts,
  // private/CGNAT/ULA ranges (loopback & link-local are bypassed by Chromium
  // automatically because <-loopback> is never added), and mDNS/LAN suffixes.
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
  for (const char* suffix : {"local", "lan", "home.arpa", "internal"}) {
    AddBypassDomainAndSubdomains(rules.bypass_rules, suffix);
  }
  for (const char* pattern :
       {"<local>", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        "100.64.0.0/10", "fc00::/7"}) {
    rules.bypass_rules.AddRuleFromString(pattern);
  }

  // Per-site "使用原有连接" overrides bypass Global mode across the site and
  // its subdomains.
  for (const std::string& site : original_connection_sites) {
    AddBypassDomainAndSubdomains(rules.bypass_rules, site);
  }

  config->rules = std::move(rules);
  // Keep should_override_existing_config false so Enterprise Policy or explicit
  // managed proxy configurations retain precedence.
  config->should_override_existing_config = false;
  config->allow_non_idempotent_methods = true;

  // Empty Proxy-Authorization marks an unready/revoked tunnel so
  // NetworkServiceProxyDelegate fails non-bypassed traffic closed without
  // sending CONNECT or falling back to DIRECT.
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
  return config;
}

std::string GlobalAvailabilityToWebUiStatus(
    const aegis_access::GlobalModeEvaluation& eval,
    bool partition_acknowledged) {
  using Mode = aegis_access::WebsiteAccelerationMode;
  using Avail = aegis_access::GlobalModeAvailability;
  if (eval.effective_mode == Mode::kManual) {
    return "manual";
  }
  switch (eval.availability) {
    case Avail::kNotGlobal:
      return "manual";
    case Avail::kManagedByEnterprisePolicy:
      return "enterprise_managed";
    case Avail::kSignedOut:
      return "signed_out";
    case Avail::kNoNodesOrQuotaExhausted:
      return "no_nodes";
    case Avail::kServiceUnavailable:
      return "unavailable";
    case Avail::kConnecting:
      return "connecting";
    case Avail::kReady:
      return partition_acknowledged ? "ready" : "connecting";
  }
  return "unavailable";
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
    : profile_(profile) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!profile_->IsOffTheRecord()) {
    if (auto* prefs = profile_->GetPrefs()) {
      pref_registrar_.Init(prefs);
      if (prefs->FindPreference(aegis::prefs::kWebsiteAccelerationMode)) {
        pref_registrar_.Add(
            aegis::prefs::kWebsiteAccelerationMode,
            base::BindRepeating(
                &AccessWebsiteAccelerationController::OnPrefChanged,
                weak_factory_.GetWeakPtr()));
      }
      if (prefs->FindPreference(
              aegis::prefs::kWebsiteOriginalConnectionSites)) {
        pref_registrar_.Add(
            aegis::prefs::kWebsiteOriginalConnectionSites,
            base::BindRepeating(
                &AccessWebsiteAccelerationController::OnPrefChanged,
                weak_factory_.GetWeakPtr()));
      }
      if (prefs->FindPreference(proxy_config::prefs::kProxy)) {
        pref_registrar_.Add(
            proxy_config::prefs::kProxy,
            base::BindRepeating(
                &AccessWebsiteAccelerationController::OnPrefChanged,
                weak_factory_.GetWeakPtr()));
      }
    }
    catalog_subscription_ = aegis::link::AddAccountCatalogObserver(
        profile_,
        base::BindRepeating(
            &AccessWebsiteAccelerationController::ObserveNodeSourceIfRegular,
            weak_factory_.GetWeakPtr()));
    ObserveNodeSourceIfRegular();
    ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
  }
}

AccessWebsiteAccelerationController::~AccessWebsiteAccelerationController() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
}

void AccessWebsiteAccelerationController::ObserveNodeSourceIfRegular() {
  if (profile_->IsOffTheRecord()) {
    return;
  }
  if (auto* source = AccessAccountNodeSource::GetOrCreate(profile_)) {
    if (auto* bubble = AccessSiteProxyBubbleController::GetOrCreate(profile_)) {
      source->SetCoreLogStore(bubble->core_logs());
    }
    if (!node_source_subscription_) {
      node_source_subscription_ = source->AddStateObserver(base::BindRepeating(
          &AccessWebsiteAccelerationController::OnNodeSourceStateChanged,
          weak_factory_.GetWeakPtr()));
    }
  }
}

void AccessWebsiteAccelerationController::OnNodeSourceStateChanged(
    bool purge_account_state) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (purge_account_state) {
    PurgeAccountSiteOverrides();
  }
  ++state_revision_;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
}

void AccessWebsiteAccelerationController::OnPrefChanged() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (updating_prefs_internally_) {
    return;
  }
  ++state_revision_;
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
  if (!parsed) {
    return aegis_access::WebsiteAccelerationMode::kManual;
  }
  if (*parsed == aegis_access::WebsiteAccelerationMode::kAutomatic &&
      !automatic_supported_) {
    return aegis_access::WebsiteAccelerationMode::kManual;
  }
  return *parsed;
}

aegis_access::WebsiteAccelerationMode
AccessWebsiteAccelerationController::EffectiveMode() const {
  return aegis_access::EffectiveWebsiteAccelerationMode(
      ConfiguredMode(), profile_->IsOffTheRecord(),
      IsAdmittedForBubble(profile_) && !profile_->IsOffTheRecord());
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

aegis_access::GlobalModeEvaluation
AccessWebsiteAccelerationController::EvaluateGlobalState() const {
  const bool admitted =
      IsAdmittedForBubble(profile_) && !profile_->IsOffTheRecord();
  const auto configured = ConfiguredMode();
  if (profile_->IsOffTheRecord() || !admitted) {
    return aegis_access::EvaluateWebsiteGlobalMode(
        configured, profile_->IsOffTheRecord(), admitted,
        /*enterprise_proxy_managed=*/false, /*signed_in=*/false,
        /*catalog_loading=*/false, /*catalog_has_nodes=*/false,
        /*core_preparing=*/false, /*core_ready=*/false,
        /*catalog_failed=*/false);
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
      core_preparing, core_ready, catalog_failed);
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
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/true,
                          std::move(completion));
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
    return otr_original_sites_;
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
  const auto website = CanonicalWebsiteHost(requested_host);
  if (!website.host) {
    return aegis_access::WebsiteSiteRouteChoice::kFollowMode;
  }
  if (ReadOriginalConnectionSiteSet().contains(website.host->value)) {
    return aegis_access::WebsiteSiteRouteChoice::kUseOriginal;
  }
  if (const auto* bubble = AccessSiteProxyBubbleController::Get(profile_)) {
    if (bubble->intent_store().Get(*website.host) == AccessSiteIntent::kAllow) {
      return aegis_access::WebsiteSiteRouteChoice::kUseService;
    }
  }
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

  // Never allow routing the Aegis Link portal domain or loopback/LAN addresses
  // through the proxy service, preserving portal login/revocation reachability.
  if (choice == aegis_access::WebsiteSiteRouteChoice::kUseService &&
      aegis_access::IsGlobalModeMandatoryBypassHost(host.value,
                                                    PortalCanonicalHost())) {
    return false;
  }

  auto* bubble = AccessSiteProxyBubbleController::GetOrCreate(profile_);
  if (!bubble) {
    return false;
  }

  auto sites = ReadOriginalConnectionSiteSet();
  const bool was_original = sites.contains(host.value);
  const bool was_service =
      bubble->intent_store().Get(host) == AccessSiteIntent::kAllow;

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

  // Coordinate per-site rule store disable and Global partition bypass update.
  if (was_service) {
    if (!profile_->IsOffTheRecord() &&
        EffectiveMode() == aegis_access::WebsiteAccelerationMode::kGlobal) {
      ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
    }
    return bubble->RequestHostProxySession(host, /*enabled=*/false,
                                           std::move(on_settled));
  }

  if (!profile_->IsOffTheRecord() &&
      EffectiveMode() == aegis_access::WebsiteAccelerationMode::kGlobal) {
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
}

void AccessWebsiteAccelerationController::PurgeAccountSiteOverrides() {
  if (profile_->IsOffTheRecord()) {
    otr_original_sites_.clear();
  } else {
    SaveRegularOriginalConnectionSites({});
    if (auto* bubble = AccessSiteProxyBubbleController::Get(profile_)) {
      bubble->PurgeAccountBoundSiteChoices();
    }
  }
  ++state_revision_;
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
  const auto eval = EvaluateGlobalState();
  if (source) {
    source->SetContinuousDemand(
        eval.effective_mode == aegis_access::WebsiteAccelerationMode::kGlobal &&
        eval.availability !=
            aegis_access::GlobalModeAvailability::kManagedByEnterprisePolicy);
  }

  auto* transport = AccessNetworkContextTransport::GetOrCreate(profile_);
  if (!transport) {
    partition_config_acknowledged_ = false;
    if (completion) {
      std::move(completion).Run(false);
    }
    return;
  }

  if (!eval.install_partition_config) {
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

  const auto endpoint =
      (source && eval.availability == aegis_access::GlobalModeAvailability::kReady)
          ? source->CurrentReadyEndpoint()
          : std::nullopt;
  auto config = BuildGlobalCustomProxyConfig(
      endpoint ? &*endpoint : nullptr, ReadOriginalConnectionSiteSet());

  has_active_partition_config_ = true;
  partition_config_acknowledged_ = false;
  const uint64_t pub_id = ++partition_publication_id_;
  transport->SetSubscriptionConfig(
      std::move(config),
      base::BindOnce(
          &AccessWebsiteAccelerationController::OnPartitionConfigPublished,
          weak_factory_.GetWeakPtr(), pub_id, reload_tabs_after_ack,
          std::move(completion)));
}

void AccessWebsiteAccelerationController::OnPartitionConfigPublished(
    uint64_t publication_id,
    bool reload_tabs_after_ack,
    base::OnceCallback<void(bool)> completion,
    bool accepted) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (publication_id == partition_publication_id_) {
    partition_config_acknowledged_ = accepted;
    ++state_revision_;
    if (accepted && reload_tabs_after_ack) {
      ReloadSafeTabsAfterModeChange();
    }
  }
  if (completion) {
    std::move(completion).Run(accepted);
  }
}

void AccessWebsiteAccelerationController::ReloadSafeTabsAfterModeChange() {
  bool skipped_unsafe = false;
  const std::string portal_host = PortalCanonicalHost();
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
          auto* tab = strip->GetWebContentsAt(i);
          if (!tab) {
            continue;
          }
          auto& history = tab->GetController();
          const auto* entry = history.GetLastCommittedEntry();
          if (!entry || !entry->GetURL().SchemeIsHTTPOrHTTPS()) {
            continue;
          }
          if (aegis_access::IsGlobalModeMandatoryBypassHost(
                  entry->GetURL().host(), portal_host)) {
            continue;
          }
          const auto host = ResolveTrustedNavigationHost(entry->GetURL()).host;
          if (host && IsOriginalConnectionSite(*host)) {
            continue;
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
            continue;
          }
          history.Reload(content::ReloadType::NORMAL,
                         /*check_for_repost=*/true);
        }
        return true;
      });
  if (skipped_unsafe != skipped_unsafe_reload_) {
    skipped_unsafe_reload_ = skipped_unsafe;
    ++state_revision_;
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
  snap.enterprise_proxy_managed = IsEnterpriseProxyManaged();
  snap.partition_config_acknowledged = partition_config_acknowledged_;
  snap.skipped_unsafe_reload = skipped_unsafe_reload_;
  snap.automatic_supported = automatic_supported_;

  const auto resolved = ResolveTrustedNavigationHost(committed_url);
  const auto website =
      resolved.host ? CanonicalWebsiteHost(*resolved.host).host : std::nullopt;
  if (website) {
    snap.has_trusted_site = true;
    snap.website_host = *website;
    snap.site_choice = GetSiteChoice(*website);
    snap.mandatory_global_bypass =
        aegis_access::IsGlobalModeMandatoryBypassHost(
            committed_url.host(), PortalCanonicalHost()) ||
        aegis_access::IsGlobalModeMandatoryBypassHost(website->value,
                                                      PortalCanonicalHost());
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
  return BuildWebUiState();
}

base::DictValue AccessWebsiteAccelerationController::BuildWebUiState() const {
  const auto eval = EvaluateGlobalState();
  const std::string status =
      GlobalAvailabilityToWebUiStatus(eval, partition_config_acknowledged_);
  return base::DictValue()
      .Set("account", aegis::link::GetAccountCoreAccount(profile_))
      .Set("mode", std::string(aegis_access::WebsiteAccelerationModeToString(
                       eval.effective_mode)))
      .Set("automaticSupported", automatic_supported_)
      .Set("status", status)
      .Set("failClosed", eval.fail_closed)
      .Set("offerSwitchToManual", eval.offer_switch_to_manual)
      .Set("skippedUnsafeReload", skipped_unsafe_reload_)
      .Set("originalSiteCount",
           static_cast<int>(ReadOriginalConnectionSiteSet().size()));
}

void AccessWebsiteAccelerationController::
    SetEnterpriseProxyManagedForTesting(std::optional<bool> managed_override) {
  enterprise_managed_for_testing_ = managed_override;
  ++state_revision_;
  ReconcilePartitionRoute(/*reload_tabs_after_ack=*/false);
}

}  // namespace aegis::access
