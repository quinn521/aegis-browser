// Copyright 2026 GCSA
// Profile-owned macOS account node source bridging headless Aegis Link catalog
// updates onto the pure C++20 hidden node scheduler, bundled Helpers/xray
// process manager, and Access generation/private-endpoint runtime.
#ifndef CHROME_BROWSER_AEGIS_ACCESS_ACCESS_ACCOUNT_NODE_SOURCE_H_
#define CHROME_BROWSER_AEGIS_ACCESS_ACCESS_ACCOUNT_NODE_SOURCE_H_

#include <cstdint>
#include <memory>
#include <optional>
#include <string>
#include <vector>

#include "base/callback_list.h"
#include "base/functional/callback.h"
#include "base/memory/raw_ptr.h"
#include "base/memory/scoped_refptr.h"
#include "base/memory/weak_ptr.h"
#include "base/power_monitor/power_observer.h"
#include "base/supports_user_data.h"
#include "base/time/time.h"
#include "base/timer/timer.h"
#include "build/build_config.h"
#if BUILDFLAG(IS_ANDROID)
#include "base/memory/ref_counted.h"
#include "chrome/browser/aegis/access/access_android_core_manager.h"
#else
#include "chrome/browser/aegis/access/access_core_log_store.h"
#include "chrome/browser/aegis/access/access_local_core_manager.h"
#endif
#include "chrome/browser/ui/webui/aegis/link_account_core.h"
#include "components/aegis_access/access_account_node_scheduler.h"
#include "components/aegis_access/access_android_loopback_lease.h"
#include "components/aegis_access/access_route_types.h"
#include "net/base/auth.h"
#include "net/base/network_change_notifier.h"

class Profile;

namespace aegis::access {

#if BUILDFLAG(IS_ANDROID)
class AccessCoreLogStore
    : public base::RefCountedThreadSafe<AccessCoreLogStore> {
 private:
  friend class base::RefCountedThreadSafe<AccessCoreLogStore>;
  ~AccessCoreLogStore() = default;
};

using AccessLocalCoreReady = AccessAndroidLoopbackReady;
#endif

class AccessAccountNodeSource
    : public base::SupportsUserData::Data,
      public base::PowerSuspendObserver,
      public net::NetworkChangeNotifier::NetworkChangeObserver {
 public:
  using BootTimeClock = base::RepeatingCallback<base::TimeDelta()>;
  class CoreAdapter {
   public:
    virtual ~CoreAdapter() = default;
    virtual bool RequiresPostRegistrationActivation() const;
    virtual void Prepare(
        base::OnceCallback<void(AccessLocalCoreReady)> completion) = 0;
    virtual void Activate(base::TimeDelta remaining_lease,
                          base::OnceCallback<void(bool)> completion);
    virtual void Verify(
        base::OnceCallback<void(AccessLocalCoreReady)> completion) = 0;
    virtual void RevokeForwarding();
    virtual void Stop(base::OnceClosure completion) = 0;
    virtual void SetStoppedCallback(
        base::RepeatingCallback<void(std::string)> callback) = 0;
  };

  using CoreFactory = base::RepeatingCallback<std::unique_ptr<CoreAdapter>(
      scoped_refptr<AccessCoreLogStore> log_store,
      const std::string& outbound_json)>;

  static bool IsAdmittedForProfile(Profile* profile);
  static bool HasActiveAccountSession(Profile* profile);
  static void RestoreAfterProcessStartup(Profile* profile);
  static AccessAccountNodeSource* Get(Profile* profile);
  static AccessAccountNodeSource* GetOrCreate(Profile* profile);

  AccessAccountNodeSource(const AccessAccountNodeSource&) = delete;
  AccessAccountNodeSource& operator=(const AccessAccountNodeSource&) = delete;
  ~AccessAccountNodeSource() override;

  void SetCoreLogStore(scoped_refptr<AccessCoreLogStore> log_store);

  // Observer argument |purge_account_state| is true when an authenticated
  // account signed out, suffered 401/403/cookie revocation, or switched to a
  // different account.
  base::CallbackListSubscription AddStateObserver(
      base::RepeatingCallback<void(bool purge_account_state)> observer);

  aegis_access::AccountNodeSchedulerState scheduler_state() const {
    return scheduler_.state();
  }
  uint64_t schedule_epoch() const { return scheduler_.schedule_epoch(); }
  const std::string& account_id() const { return scheduler_.account_id(); }
  uint32_t consecutive_probe_failures() const {
    return scheduler_.consecutive_probe_failures();
  }
  size_t catalog_node_count() const { return scheduler_.catalog_size(); }
  bool catalog_loading() const {
    return scheduler_.state() ==
           aegis_access::AccountNodeSchedulerState::kWaitingForCatalog;
  }
  bool catalog_failed() const {
    return scheduler_.state() ==
           aegis_access::AccountNodeSchedulerState::kCatalogFailed;
  }
  bool is_preparing() const { return preparing_; }
  bool is_ready() const { return core_ready_; }
  bool in_transition() const { return in_transition_; }
  const std::string& active_registration_id() const {
    return active_registration_id_;
  }
  uint16_t active_port() const { return active_port_; }

  // Browser-internal loopback endpoint snapshot for partition-wide Global/Auto
  // CustomProxyConfig construction. Credentials never cross WebUI/prefs.
  std::optional<AccessLocalCoreReady> CurrentReadyEndpoint() const;

  // Marks whether profile-level Global or Automatic mode requires a live
  // hidden account node even before per-site requests arrive.
  void SetContinuousDemand(bool active);

#if BUILDFLAG(IS_ANDROID)
  // Reconciles Android regular-profile website acceleration mode and per-site
  // preferences against the active authenticated loopback registration or
  // fail-closed fence, invoking |completion| once the Network Service ACKs
  // the updated CustomProxyConfig.
  void ReconcileAndroidSiteAndModeConfig(
      bool enterprise_proxy_managed = false,
      base::OnceCallback<void(bool)> completion = {});

  // Ensures the Android authenticated loopback core is prepared, registered
  // with the latest profile preferences, and activated before completing
  // failed-navigation accelerated retry.
  void EnsureAndroidAccountRouteReady(base::OnceCallback<void(bool)> completion);
#endif

  bool HasAcknowledgedEndpoint(
      const aegis_access::OwnershipKey& owner,
      const aegis_access::GenerationTuple& common) const;

  // Prepares the active hidden node and registers kAccountManagedProxyGroupId
  // in AccessNetworkContextTransport for site-policy publication.
  void EnsureReadyForPublication(
      const aegis_access::OwnershipKey& owner,
      base::OnceCallback<void(AccessLocalCoreReady)> completion);

  // Ensures kAccountManagedProxyGroupId is prepared, registered, and published
  // to the private NetworkContext before dispatching a request or WebSocket.
  void EnsureReadyForRequest(const aegis_access::OwnershipKey& owner,
                             base::OnceCallback<void(bool)> completion);

  // Re-verifies the active core with an authenticated HTTPS 204 probe; two
  // consecutive failures trigger hidden failover to the next server node.
  void VerifyActiveCore(
      base::OnceCallback<void(AccessLocalCoreReady)> completion);

  // Signals that an accelerated navigation matched high-bandwidth video traffic
  // (e.g. Community VIDEO category), allowing congestion-triggered trial of
  // Tier 2 Hysteria2 when UDP is not marked throttled in the current network.
  void NotifyHighBandwidthVideoDemand();

  void SetCoreFactoryForTesting(CoreFactory factory);
  void SetHealthIntervalsForTesting(base::TimeDelta steady_interval,
                                    base::TimeDelta retry_interval);
  void SetLoopbackLeaseForTesting(base::TimeDelta lease);
  void SetBootTimeClockForTesting(BootTimeClock clock);
  void SetProbeLatencyOverrideForTesting(std::optional<uint32_t> latency_ms);
  bool udp_throttled_in_current_network_for_testing() const {
    return scheduler_.udp_throttled_in_current_network();
  }
  std::optional<aegis_access::PortalNodeTier> active_tier_for_testing() const {
    return scheduler_.active_node()
               ? std::optional<aegis_access::PortalNodeTier>(
                     scheduler_.active_node()->tier)
               : std::nullopt;
  }
  aegis_access::AndroidLoopbackLeaseStage
  loopback_lease_stage_for_testing() const;
  void ApplyCatalogSnapshotForTesting(
      aegis::link::AccountCatalogSnapshot snapshot);
  void TriggerHealthProbeForTesting();
  void TriggerSuspendResumeForTesting();
  void TriggerLeaseRenewalForTesting();
  size_t retained_retiring_core_count_for_testing() const;

 private:
  explicit AccessAccountNodeSource(Profile* profile);

  // base::PowerSuspendObserver:
  void OnResume() override;

  // net::NetworkChangeNotifier::NetworkChangeObserver:
  void OnNetworkChanged(
      net::NetworkChangeNotifier::ConnectionType type) override;

  base::TimeDelta CurrentBootTime() const;
  bool ReconcileLeaseAfterSuspendOrClockAdvance();
  void OnCatalogUpdated();
  void OnDefaultContextEvent(bool clients_disconnected);
  void OnNetworkEpochChanged();
  void ApplyCatalogSnapshot(aegis::link::AccountCatalogSnapshot snapshot);
  void ApplyTransition(
      const aegis_access::AccountNodeScheduleTransition& transition,
      bool had_active_demand,
      bool explicit_session_revoked = false);
  void ReconcileAndroidAutomaticRulesIfNeeded();
  struct RetiringCoreEntry {
    RetiringCoreEntry(
        std::unique_ptr<CoreAdapter> core,
        std::unique_ptr<aegis_access::AndroidLoopbackLeaseController> lease);
    RetiringCoreEntry(RetiringCoreEntry&&);
    RetiringCoreEntry& operator=(RetiringCoreEntry&&);
    ~RetiringCoreEntry();

    std::unique_ptr<CoreAdapter> core;
    std::unique_ptr<aegis_access::AndroidLoopbackLeaseController> lease;
  };

  void CommitAccountIdentityIfNeeded(const std::string& account_id);
  void FenceAndRetireCurrentCore(bool publish_unavailable,
                                 bool clear_loopback_subscription = false,
                                 base::OnceCallback<void(bool)> on_ack = {});
  void CancelPendingSeamlessRenewal();
  void DrainRetainedRetiringCores();
  void OnRetainedCoresRemovalAck(bool acked);
  static void DestroyRetiringCoreAfterRemovalAck(
      base::WeakPtr<AccessAccountNodeSource> self,
      std::unique_ptr<CoreAdapter> retiring,
      std::unique_ptr<aegis_access::AndroidLoopbackLeaseController> lease,
      bool fence_loopback,
      base::OnceCallback<void(bool)> on_ack,
      bool acked);
  void StartPrepareSelectedNode();
  void StartSeamlessLeaseRenewal();
  void OnRenewalCorePrepared(uint64_t epoch,
                             uint64_t active_attempt_id,
                             uint64_t renewal_id,
                             uint64_t prep_network_epoch,
                             AccessLocalCoreReady result);
  void OnRenewalLoopbackRegistered(uint64_t epoch,
                                   uint64_t active_attempt_id,
                                   uint64_t renewal_id,
                                   uint64_t prep_network_epoch,
                                   uint64_t renewal_selection_generation,
                                   AccessLocalCoreReady result,
                                   bool network_context_attached,
                                   bool accepted);
  void LaunchSelectedNodeCore(uint64_t epoch, uint64_t attempt_id);
  void OnCoordinatorRestoredForPrepare(uint64_t epoch,
                                       uint64_t attempt_id,
                                       bool restored);
  void OnCorePrepared(uint64_t epoch,
                      uint64_t attempt_id,
                      uint64_t prep_network_epoch,
                      AccessLocalCoreReady result);
  void OnLoopbackRegisteredWithNetworkService(uint64_t epoch,
                                              uint64_t attempt_id,
                                              uint64_t prep_network_epoch,
                                              AccessLocalCoreReady result,
                                              bool network_context_attached,
                                              bool accepted);
  void OnCoreActivated(uint64_t epoch,
                       uint64_t attempt_id,
                       uint64_t prep_network_epoch,
                       AccessLocalCoreReady result,
                       bool activated);
  void CompleteCoreReady(uint64_t epoch,
                         uint64_t attempt_id,
                         AccessLocalCoreReady result);
  void OnLeaseRenewalDue();
  void RenewActiveNodeAfterHardExpiry();
  bool RegisterPreparedEndpoint(const aegis_access::OwnershipKey& owner,
                                uint64_t prep_network_epoch,
                                const AccessLocalCoreReady& result,
                                uint64_t* out_selection_generation = nullptr);
  void PublishCurrentPolicyIfPresent(const aegis_access::OwnershipKey& owner,
                                     base::OnceCallback<void(bool)> completion);
  void OnRequestPolicyPublished(uint64_t epoch,
                                uint64_t attempt_id,
                                aegis_access::OwnershipKey owner,
                                bool accepted);
  void SettleAllWaiters(AccessLocalCoreReady publication_result,
                        bool request_ready);
  void ScheduleHealthProbe(base::TimeDelta delay);
  void RunHealthProbe();
  void OnHealthProbeCompleted(uint64_t epoch,
                              uint64_t attempt_id,
                              AccessLocalCoreReady result);
  void OnCoreUnexpectedStopped(uint64_t epoch,
                               uint64_t attempt_id,
                               std::string registration_id);

  const raw_ptr<Profile> profile_;
  scoped_refptr<AccessCoreLogStore> log_store_;
  CoreFactory core_factory_;
  BootTimeClock boot_time_clock_;
  base::CallbackListSubscription catalog_subscription_;
  base::CallbackListSubscription context_event_subscription_;
  base::CallbackListSubscription network_epoch_subscription_;
  base::RepeatingCallbackList<void(bool)> state_observers_;

  aegis_access::AccountNodeScheduler scheduler_;
  std::unique_ptr<CoreAdapter> core_;
  std::unique_ptr<aegis_access::AndroidLoopbackLeaseController> lease_controller_;
  std::unique_ptr<CoreAdapter> renewal_core_;
  std::unique_ptr<aegis_access::AndroidLoopbackLeaseController>
      renewal_lease_controller_;
  uint64_t renewal_attempt_id_ = 0;
  bool renewal_published_to_network_ = false;
  std::vector<RetiringCoreEntry> retained_retiring_cores_;
  bool retained_removal_retry_in_flight_ = false;
  std::optional<aegis_access::OwnershipKey> bound_owner_;
  std::string active_registration_id_;
  std::string last_published_gcsa_rules_version_;
  uint16_t active_port_ = 0;
  std::u16string active_username_;
  std::u16string active_password_;
  uint64_t active_selection_generation_ = 0;
  uint64_t core_attempt_id_ = 0;
  bool preparing_ = false;
  bool core_ready_ = false;
  bool continuous_demand_ = false;
  bool rebind_demand_pending_ = false;
  bool health_probe_in_flight_ = false;
  bool in_transition_ = false;
  bool android_config_republish_pending_ = false;
  bool destroying_ = false;

  base::TimeDelta steady_health_interval_ = base::Seconds(30);
  base::TimeDelta retry_health_interval_ = base::Seconds(2);
  base::TimeDelta loopback_lease_duration_ = base::Hours(6);
  base::TimeDelta lease_renewal_boottime_deadline_;
  base::TimeDelta lease_expiry_boottime_deadline_;
  base::TimeTicks health_probe_started_at_;
  std::optional<uint32_t> probe_latency_override_for_testing_;
  base::OneShotTimer health_timer_;
  base::OneShotTimer lease_renewal_timer_;

  std::vector<base::OnceCallback<void(AccessLocalCoreReady)>>
      publication_waiters_;
  std::vector<base::OnceCallback<void(bool)>> request_waiters_;
  std::vector<base::OnceCallback<void(AccessLocalCoreReady)>> verify_waiters_;
  std::vector<base::OnceCallback<void(bool)>> android_republish_waiters_;

  base::WeakPtrFactory<AccessAccountNodeSource> weak_factory_{this};
};

}  // namespace aegis::access

#endif  // CHROME_BROWSER_AEGIS_ACCESS_ACCESS_ACCOUNT_NODE_SOURCE_H_
