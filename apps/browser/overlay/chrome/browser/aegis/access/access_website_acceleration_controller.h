// Copyright 2026 GCSA
// Profile-owned macOS Website Acceleration controller implementing Manual
// (default), Automatic (network-region aware dual-source Community + GCSA
// routing), and Global modes, 3-state per-site overrides ("使用连接服务",
// "使用原有连接", "清除站点选择"), Private/OTR isolation, mandatory bypasses,
// Enterprise Policy precedence, fail-closed gating with explicit "切回手动"
// recovery, and safe GET-only tab reload coordination.
#ifndef CHROME_BROWSER_AEGIS_ACCESS_ACCESS_WEBSITE_ACCELERATION_CONTROLLER_H_
#define CHROME_BROWSER_AEGIS_ACCESS_ACCESS_WEBSITE_ACCELERATION_CONTROLLER_H_

#include <cstdint>
#include <memory>
#include <optional>
#include <set>
#include <span>
#include <string>
#include <string_view>
#include <vector>

#include "base/callback_list.h"
#include "base/functional/callback.h"
#include "base/memory/raw_ptr.h"
#include "base/memory/weak_ptr.h"
#include "base/supports_user_data.h"
#include "base/time/time.h"
#include "base/timer/timer.h"
#include "base/values.h"
#include "build/build_config.h"
#include "chrome/browser/aegis/access/access_site_intent.h"
#include "components/aegis_access/access_automatic_rule_engine.h"
#include "components/aegis_access/access_website_acceleration_mode.h"
#include "components/prefs/pref_change_registrar.h"
#include "net/base/network_change_notifier.h"
#include "url/gurl.h"

class Profile;
namespace network {
class SimpleURLLoader;
}

namespace aegis::access {

struct WebsiteAccelerationSiteSnapshot {
  bool admitted = false;
  bool is_off_the_record = false;
  bool has_trusted_site = false;
  AccessSiteHost website_host;
  aegis_access::WebsiteAccelerationMode configured_mode =
      aegis_access::WebsiteAccelerationMode::kManual;
  aegis_access::WebsiteAccelerationMode effective_mode =
      aegis_access::WebsiteAccelerationMode::kManual;
  aegis_access::WebsiteSiteRouteChoice site_choice =
      aegis_access::WebsiteSiteRouteChoice::kFollowMode;
  aegis_access::GlobalModeEvaluation global_evaluation;
  aegis_access::NetworkRegionSource region_source =
      aegis_access::NetworkRegionSource::kFollowCurrentNetwork;
  aegis_access::NetworkRegion effective_region =
      aegis_access::NetworkRegion::kUnknown;
  aegis_access::AutomaticHostRouteDecision automatic_site_decision =
      aegis_access::AutomaticHostRouteDecision::kDirectUnmatched;
  bool region_checking = false;
  bool enterprise_proxy_managed = false;
  bool mandatory_global_bypass = false;
  bool automatic_fail_closed = false;
  bool offer_switch_to_manual = false;
  bool partition_config_acknowledged = true;
  bool skipped_unsafe_reload = false;
  bool automatic_supported = true;
  bool site_accelerated_effectively = false;
  std::string account_service_status;

  friend bool operator==(const WebsiteAccelerationSiteSnapshot& a,
                         const WebsiteAccelerationSiteSnapshot& b) {
    return a.admitted == b.admitted &&
           a.is_off_the_record == b.is_off_the_record &&
           a.has_trusted_site == b.has_trusted_site &&
           a.website_host == b.website_host &&
           a.configured_mode == b.configured_mode &&
           a.effective_mode == b.effective_mode &&
           a.site_choice == b.site_choice &&
           a.global_evaluation.effective_mode ==
               b.global_evaluation.effective_mode &&
           a.global_evaluation.availability ==
               b.global_evaluation.availability &&
           a.global_evaluation.fail_closed == b.global_evaluation.fail_closed &&
           a.global_evaluation.offer_switch_to_manual ==
               b.global_evaluation.offer_switch_to_manual &&
           a.region_source == b.region_source &&
           a.effective_region == b.effective_region &&
           a.automatic_site_decision == b.automatic_site_decision &&
           a.region_checking == b.region_checking &&
           a.enterprise_proxy_managed == b.enterprise_proxy_managed &&
           a.mandatory_global_bypass == b.mandatory_global_bypass &&
           a.automatic_fail_closed == b.automatic_fail_closed &&
           a.offer_switch_to_manual == b.offer_switch_to_manual &&
           a.partition_config_acknowledged == b.partition_config_acknowledged &&
           a.skipped_unsafe_reload == b.skipped_unsafe_reload &&
           a.automatic_supported == b.automatic_supported &&
           a.site_accelerated_effectively == b.site_accelerated_effectively &&
           a.account_service_status == b.account_service_status;
  }
};

class AccessWebsiteAccelerationController
    : public base::SupportsUserData::Data,
      public net::NetworkChangeNotifier::NetworkChangeObserver {
 public:
  using RegionLookupCallback = base::RepeatingCallback<void(
      base::OnceCallback<void(aegis_access::NetworkRegionDetection)>)>;

  // True on DEV/Alpha/Beta macOS builds for supported regular and OTR Profiles.
  static bool IsAdmittedForBubble(Profile* profile);
  static AccessWebsiteAccelerationController* Get(Profile* profile);
  static AccessWebsiteAccelerationController* GetOrCreate(Profile* profile);

  AccessWebsiteAccelerationController(
      const AccessWebsiteAccelerationController&) = delete;
  AccessWebsiteAccelerationController& operator=(
      const AccessWebsiteAccelerationController&) = delete;
  ~AccessWebsiteAccelerationController() override;

  uint64_t state_revision() const { return state_revision_; }

  aegis_access::WebsiteAccelerationMode ConfiguredMode() const;
  aegis_access::WebsiteAccelerationMode EffectiveMode() const;
  bool IsEnterpriseProxyManaged() const;
  bool IsAutomaticModeSupported() const { return automatic_supported_; }

  // Switches regular-profile acceleration mode (Manual, Automatic, or Global).
  // Rejects non-Manual modes on Private/OTR Profiles.
  bool SetMode(aegis_access::WebsiteAccelerationMode mode,
               base::OnceCallback<void(bool)> completion = {});

  // Explicit fail-closed recovery action ("切回手动") available even while
  // signed out or when all nodes/quota are unavailable.
  void SwitchToManualMode(base::OnceCallback<void(bool)> completion = {});

  // Network environment ("auto" via ip.gcsa.com / ip.erjinyi.com, or manual
  // "cn" / "non_cn").
  aegis_access::NetworkRegionSource ConfiguredRegionSource() const;
  aegis_access::NetworkRegion EffectiveNetworkRegion() const;
  bool SetRegionPreference(aegis_access::NetworkRegionSource source,
                           aegis_access::NetworkRegion manual_region =
                               aegis_access::NetworkRegion::kUnknown);
  void RefreshNetworkRegion();

  // Rule sources (Community + GCSA on DEV/Alpha/Beta; per-category Community
  // scope, local custom .txt rule import, and Global mode strictly on DEV/Alpha only).
  bool IsDevAlphaExtensionsAdmitted() const;
  bool IsGlobalModeAdmitted() const;
  bool IsCommunityRulesEnabled() const;
  bool IsGcsaRulesEnabled() const;
  void SetCommunityRulesEnabled(bool enabled);
  void SetGcsaRulesEnabled(bool enabled);
  void RefreshCommunityRules();
  void RefreshGcsaRules();
  const aegis_access::CommunityGeoSiteSnapshot& ActiveCommunitySnapshot() const {
    return community_snapshot_;
  }

  aegis_access::CommunityRuleScope ConfiguredCommunityScope() const;
  bool SetCommunityScope(aegis_access::CommunityRuleScope scope);
  std::set<aegis_access::OverseasCategory> SelectedOverseasCategories() const;
  bool SetSelectedOverseasCategories(
      const std::set<aegis_access::OverseasCategory>& categories);
  std::set<aegis_access::MainlandCategory> SelectedMainlandCategories() const;
  bool SetSelectedMainlandCategories(
      const std::set<aegis_access::MainlandCategory>& categories);

  bool IsCustomRulesEnabled() const;
  bool SetCustomRulesEnabled(bool enabled);
  aegis_access::CustomRulesParseResult ImportCustomLocalRules(
      std::string_view raw_text,
      std::string file_name);
  bool ClearCustomLocalRules();
  const std::optional<aegis_access::CustomImportedRuleSnapshot>&
  ActiveCustomRulesSnapshot() const {
    return custom_rules_snapshot_;
  }

  // 3-state per-site choice ("使用连接服务", "使用原有连接", "清除站点选择").
  aegis_access::WebsiteSiteRouteChoice GetSiteChoice(
      const AccessSiteHost& host) const;
  bool SetSiteChoice(const AccessSiteHost& requested_host,
                     aegis_access::WebsiteSiteRouteChoice choice,
                     base::OnceClosure on_settled = {});

  std::vector<std::string> OriginalConnectionSites() const;
  bool IsOriginalConnectionSite(const AccessSiteHost& host) const;
#if BUILDFLAG(IS_ANDROID)
  std::vector<std::string> AcceleratedSites() const;
  bool IsAcceleratedSite(const AccessSiteHost& host) const;
  void RequestFailedNavigationProxy(const GURL& original_url,
                                    base::OnceCallback<void(bool)> completion);
  base::RepeatingCallback<void(const GURL&, base::OnceCallback<void(bool)>)>
  GetFailedNavigationRetryHandler();
#endif
  base::CallbackListSubscription AddStateObserver(
      base::RepeatingClosure observer);

  WebsiteAccelerationSiteSnapshot SnapshotForCommittedUrl(
      const GURL& committed_url) const;

  // Sanitized WebUI RPC handler for chrome://settings/aegisProxy. Never exposes
  // node IDs, node names, latencies, egress addresses, or credentials.
  base::DictValue HandleWebUiAction(const base::DictValue& input);
  base::DictValue BuildWebUiState() const;

  void SetEnterpriseProxyManagedForTesting(std::optional<bool> managed_override);
  void SetDevAlphaExtensionsAllowedForTesting(
      std::optional<bool> allowed_override);
  void SetRegionLookupForTesting(RegionLookupCallback callback);
  bool ApplyCommunityGeoSiteDatabaseForTesting(
      std::span<const uint8_t> database_bytes,
      std::string tag,
      std::string published_at,
      std::string checksum_text);

 private:
  explicit AccessWebsiteAccelerationController(Profile* profile);

  // net::NetworkChangeNotifier::NetworkChangeObserver:
  void OnNetworkChanged(
      net::NetworkChangeNotifier::ConnectionType type) override;

  void ObserveNodeSourceIfRegular();
  void OnAccountCatalogOrRulesChanged();
  void OnNodeSourceStateChanged(bool purge_account_state);
  void OnPrefChanged();
  aegis_access::GlobalModeEvaluation EvaluateGlobalState() const;
  aegis_access::MergedAutomaticRules CompileAutomaticRules() const;
  void ReconcilePartitionRoute(bool reload_tabs_after_ack,
                               base::OnceCallback<void(bool)> completion = {});
  void OnPartitionConfigPublished(uint64_t publication_id,
                                  bool reload_tabs_after_ack,
                                  base::OnceCallback<void(bool)> completion,
                                  bool accepted);
  void ReloadSafeTabsAfterModeChange();
  void SaveRegularOriginalConnectionSites(const std::set<std::string>& sites);
  std::set<std::string> ReadOriginalConnectionSiteSet() const;
#if BUILDFLAG(IS_ANDROID)
  void SaveRegularAcceleratedSites(const std::set<std::string>& sites);
  std::set<std::string> ReadAcceleratedSiteSet() const;
  void OnFailedNavigationRetrySettled(
      AccessSiteHost host,
      uint64_t retry_generation,
      base::OnceCallback<void(bool)> completion,
      bool ready);
#endif
  void PurgeAccountSiteOverrides();
  void NotifyStateObservers();

  void StartAutomaticRegionLookupIfNeeded(bool force);
  void OnRegionHttpCompleted(uint64_t attempt, std::optional<std::string> body);
  void ApplyRegionDetectionResult(uint64_t attempt,
                                  aegis_access::NetworkRegionDetection result,
                                  base::TimeDelta backoff);
  void ExpireAutomaticRegion();

  void RestoreCachedCommunityRules();
  void RestoreLocalCustomRules();
  void PersistLocalCustomRules(
      const aegis_access::CustomImportedRuleSnapshot& snapshot);
  void PersistCommunityRulesSnapshot(
      const aegis_access::CommunityGeoSiteSnapshot& snapshot,
      const std::string& updated_at);
  void OnGeoSiteReleaseMetadataLoaded(std::optional<std::string> body);
  void OnGeoSiteChecksumLoaded(std::string tag,
                               std::string published_at,
                               std::string db_url,
                               std::string expected_db_sha256,
                               std::optional<std::string> checksum_body);
  void OnGeoSiteDatabaseLoaded(std::string tag,
                               std::string published_at,
                               std::string expected_db_sha256,
                               std::optional<std::string> db_body);

  const raw_ptr<Profile> profile_;
  PrefChangeRegistrar pref_registrar_;
  base::CallbackListSubscription node_source_subscription_;
  base::CallbackListSubscription catalog_subscription_;

  // Ephemeral per-site "使用原有连接" overrides for Private/OTR Profiles only.
  std::set<std::string> otr_original_sites_;
  std::optional<bool> enterprise_managed_for_testing_;
  std::optional<bool> dev_alpha_extensions_for_testing_;
  RegionLookupCallback region_lookup_for_testing_;

  aegis_access::CommunityGeoSiteSnapshot community_snapshot_;
  std::string community_updated_at_;
  bool community_updating_ = false;
  bool community_update_failed_ = false;
  std::unique_ptr<network::SimpleURLLoader> geosite_loader_;

  std::optional<aegis_access::CustomImportedRuleSnapshot>
      custom_rules_snapshot_;
  aegis_access::CustomRulesParseError last_custom_import_error_ =
      aegis_access::CustomRulesParseError::kNone;
  size_t last_custom_import_error_line_ = 0;

  std::unique_ptr<network::SimpleURLLoader> region_loader_;
  uint64_t region_lookup_attempt_ = 0;
  bool region_checking_ = false;
  aegis_access::NetworkRegion detected_region_ =
      aegis_access::NetworkRegion::kUnknown;
  std::string detected_country_code_;
  base::TimeTicks region_expires_at_;
  base::TimeTicks region_backoff_until_;
  base::OneShotTimer region_expiry_timer_;

#if BUILDFLAG(IS_ANDROID)
  bool automatic_supported_ = false;
#else
  bool automatic_supported_ = true;
#endif
  bool updating_prefs_internally_ = false;
  bool partition_config_acknowledged_ = true;
#if BUILDFLAG(IS_ANDROID)
  struct PendingRetryRollbackState {
    size_t in_flight_count = 0;
    aegis_access::WebsiteSiteRouteChoice baseline_choice =
        aegis_access::WebsiteSiteRouteChoice::kFollowMode;
    uint64_t generation = 0;
  };
  std::map<AccessSiteHost, PendingRetryRollbackState> pending_retry_rollbacks_;
  bool partition_reconcile_in_flight_ = false;
  bool pending_global_ready_reload_ = false;
#endif
  bool has_active_partition_config_ = false;
  bool skipped_unsafe_reload_ = false;
  uint64_t partition_publication_id_ = 0;
  uint64_t state_revision_ = 0;
  base::RepeatingClosureList state_observers_;

  base::WeakPtrFactory<AccessWebsiteAccelerationController> weak_factory_{this};
};

}  // namespace aegis::access

#endif  // CHROME_BROWSER_AEGIS_ACCESS_ACCESS_WEBSITE_ACCELERATION_CONTROLLER_H_
