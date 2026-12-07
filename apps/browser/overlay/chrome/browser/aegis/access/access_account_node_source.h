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
#include "base/supports_user_data.h"
#include "base/time/time.h"
#include "base/timer/timer.h"
#include "chrome/browser/aegis/access/access_core_log_store.h"
#include "chrome/browser/aegis/access/access_local_core_manager.h"
#include "chrome/browser/ui/webui/aegis/link_account_core.h"
#include "components/aegis_access/access_account_node_scheduler.h"
#include "components/aegis_access/access_route_types.h"
#include "net/base/auth.h"

class Profile;

namespace aegis::access {

class AccessAccountNodeSource : public base::SupportsUserData::Data {
 public:
  class CoreAdapter {
   public:
    virtual ~CoreAdapter() = default;
    virtual void Prepare(
        base::OnceCallback<void(AccessLocalCoreReady)> completion) = 0;
    virtual void Verify(
        base::OnceCallback<void(AccessLocalCoreReady)> completion) = 0;
    virtual void Stop(base::OnceClosure completion) = 0;
    virtual void SetStoppedCallback(
        base::RepeatingCallback<void(std::string)> callback) = 0;
  };

  using CoreFactory = base::RepeatingCallback<std::unique_ptr<CoreAdapter>(
      scoped_refptr<AccessCoreLogStore> log_store,
      const std::string& outbound_json)>;

  static bool IsAdmittedForProfile(Profile* profile);
  static bool HasActiveAccountSession(Profile* profile);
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

  void SetCoreFactoryForTesting(CoreFactory factory);
  void SetHealthIntervalsForTesting(base::TimeDelta steady_interval,
                                    base::TimeDelta retry_interval);
  void ApplyCatalogSnapshotForTesting(
      aegis::link::AccountCatalogSnapshot snapshot);
  void TriggerHealthProbeForTesting();

 private:
  explicit AccessAccountNodeSource(Profile* profile);

  void OnCatalogUpdated();
  void ApplyCatalogSnapshot(aegis::link::AccountCatalogSnapshot snapshot);
  void ApplyTransition(
      const aegis_access::AccountNodeScheduleTransition& transition,
      bool had_active_demand);
  void CommitAccountIdentityIfNeeded(const std::string& account_id);
  void FenceAndRetireCurrentCore(bool publish_unavailable);
  void StartPrepareSelectedNode();
  void LaunchSelectedNodeCore(uint64_t epoch);
  void OnCoordinatorRestoredForPrepare(uint64_t epoch, bool restored);
  void OnCorePrepared(uint64_t epoch, AccessLocalCoreReady result);
  bool RegisterPreparedEndpoint(const aegis_access::OwnershipKey& owner,
                                const AccessLocalCoreReady& result);
  void PublishCurrentPolicyIfPresent(const aegis_access::OwnershipKey& owner,
                                     base::OnceCallback<void(bool)> completion);
  void OnRequestPolicyPublished(uint64_t epoch,
                                aegis_access::OwnershipKey owner,
                                bool accepted);
  void SettleAllWaiters(AccessLocalCoreReady publication_result,
                        bool request_ready);
  void ScheduleHealthProbe(base::TimeDelta delay);
  void RunHealthProbe();
  void OnHealthProbeCompleted(uint64_t epoch, AccessLocalCoreReady result);
  void OnCoreUnexpectedStopped(uint64_t epoch, std::string registration_id);

  const raw_ptr<Profile> profile_;
  scoped_refptr<AccessCoreLogStore> log_store_;
  CoreFactory core_factory_;
  base::CallbackListSubscription catalog_subscription_;
  base::RepeatingCallbackList<void(bool)> state_observers_;

  aegis_access::AccountNodeScheduler scheduler_;
  std::unique_ptr<CoreAdapter> core_;
  std::optional<aegis_access::OwnershipKey> bound_owner_;
  std::string active_registration_id_;
  uint16_t active_port_ = 0;
  std::optional<net::AuthCredentials> active_credentials_;
  bool preparing_ = false;
  bool core_ready_ = false;
  bool continuous_demand_ = false;
  bool health_probe_in_flight_ = false;

  base::TimeDelta steady_health_interval_ = base::Seconds(30);
  base::TimeDelta retry_health_interval_ = base::Seconds(2);
  base::OneShotTimer health_timer_;

  std::vector<base::OnceCallback<void(AccessLocalCoreReady)>>
      publication_waiters_;
  std::vector<base::OnceCallback<void(bool)>> request_waiters_;
  std::vector<base::OnceCallback<void(AccessLocalCoreReady)>> verify_waiters_;

  base::WeakPtrFactory<AccessAccountNodeSource> weak_factory_{this};
};

}  // namespace aegis::access

#endif  // CHROME_BROWSER_AEGIS_ACCESS_ACCESS_ACCOUNT_NODE_SOURCE_H_
