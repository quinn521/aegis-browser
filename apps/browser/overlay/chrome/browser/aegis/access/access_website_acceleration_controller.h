// Copyright 2026 GCSA
// Profile-owned macOS Website Acceleration controller implementing Manual
// (default) and Global modes, 3-state per-site overrides ("使用连接服务",
// "使用原有连接", "清除站点选择"), Private/OTR isolation, mandatory Global
// bypasses (portal domain, loopback, LAN/RFC1918/CGNAT/ULA), Enterprise Policy
// precedence, fail-closed Global gating with explicit "切回手动" recovery, and
// safe GET-only tab reload coordination.
#ifndef CHROME_BROWSER_AEGIS_ACCESS_ACCESS_WEBSITE_ACCELERATION_CONTROLLER_H_
#define CHROME_BROWSER_AEGIS_ACCESS_ACCESS_WEBSITE_ACCELERATION_CONTROLLER_H_

#include <cstdint>
#include <optional>
#include <set>
#include <string>
#include <vector>

#include "base/callback_list.h"
#include "base/functional/callback.h"
#include "base/memory/raw_ptr.h"
#include "base/memory/weak_ptr.h"
#include "base/supports_user_data.h"
#include "base/values.h"
#include "chrome/browser/aegis/access/access_site_intent.h"
#include "components/aegis_access/access_website_acceleration_mode.h"
#include "components/prefs/pref_change_registrar.h"
#include "url/gurl.h"

class Profile;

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
  bool enterprise_proxy_managed = false;
  bool mandatory_global_bypass = false;
  bool partition_config_acknowledged = true;
  bool skipped_unsafe_reload = false;
  bool automatic_supported = false;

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
           a.enterprise_proxy_managed == b.enterprise_proxy_managed &&
           a.mandatory_global_bypass == b.mandatory_global_bypass &&
           a.partition_config_acknowledged == b.partition_config_acknowledged &&
           a.skipped_unsafe_reload == b.skipped_unsafe_reload &&
           a.automatic_supported == b.automatic_supported;
  }
};

class AccessWebsiteAccelerationController : public base::SupportsUserData::Data {
 public:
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

  // Switches regular-profile acceleration mode (Manual or Global in M-A3;
  // Automatic in M-A4). Rejects non-Manual modes on Private/OTR Profiles.
  bool SetMode(aegis_access::WebsiteAccelerationMode mode,
               base::OnceCallback<void(bool)> completion = {});

  // Explicit fail-closed recovery action ("切回手动") available even while
  // signed out or when all nodes/quota are unavailable.
  void SwitchToManualMode(base::OnceCallback<void(bool)> completion = {});

  // 3-state per-site choice ("使用连接服务", "使用原有连接", "清除站点选择").
  aegis_access::WebsiteSiteRouteChoice GetSiteChoice(
      const AccessSiteHost& host) const;
  bool SetSiteChoice(const AccessSiteHost& requested_host,
                     aegis_access::WebsiteSiteRouteChoice choice,
                     base::OnceClosure on_settled = {});

  std::vector<std::string> OriginalConnectionSites() const;
  bool IsOriginalConnectionSite(const AccessSiteHost& host) const;

  WebsiteAccelerationSiteSnapshot SnapshotForCommittedUrl(
      const GURL& committed_url) const;

  // Sanitized WebUI RPC handler for chrome://settings/aegisProxy. Never exposes
  // node IDs, node names, latencies, egress addresses, or credentials.
  base::DictValue HandleWebUiAction(const base::DictValue& input);
  base::DictValue BuildWebUiState() const;

  void SetEnterpriseProxyManagedForTesting(std::optional<bool> managed_override);

 private:
  explicit AccessWebsiteAccelerationController(Profile* profile);

  void ObserveNodeSourceIfRegular();
  void OnNodeSourceStateChanged(bool purge_account_state);
  void OnPrefChanged();
  aegis_access::GlobalModeEvaluation EvaluateGlobalState() const;
  void ReconcilePartitionRoute(bool reload_tabs_after_ack,
                               base::OnceCallback<void(bool)> completion = {});
  void OnPartitionConfigPublished(uint64_t publication_id,
                                  bool reload_tabs_after_ack,
                                  base::OnceCallback<void(bool)> completion,
                                  bool accepted);
  void ReloadSafeTabsAfterModeChange();
  void SaveRegularOriginalConnectionSites(const std::set<std::string>& sites);
  std::set<std::string> ReadOriginalConnectionSiteSet() const;
  void PurgeAccountSiteOverrides();

  const raw_ptr<Profile> profile_;
  PrefChangeRegistrar pref_registrar_;
  base::CallbackListSubscription node_source_subscription_;
  base::CallbackListSubscription catalog_subscription_;

  // Ephemeral per-site "使用原有连接" overrides for Private/OTR Profiles only.
  std::set<std::string> otr_original_sites_;
  std::optional<bool> enterprise_managed_for_testing_;

  bool automatic_supported_ = false;
  bool updating_prefs_internally_ = false;
  bool partition_config_acknowledged_ = true;
  bool has_active_partition_config_ = false;
  bool skipped_unsafe_reload_ = false;
  uint64_t partition_publication_id_ = 0;
  uint64_t state_revision_ = 0;

  base::WeakPtrFactory<AccessWebsiteAccelerationController> weak_factory_{this};
};

}  // namespace aegis::access

#endif  // CHROME_BROWSER_AEGIS_ACCESS_ACCESS_WEBSITE_ACCELERATION_CONTROLLER_H_
