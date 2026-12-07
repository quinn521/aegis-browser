// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_account_node_source.h"

#include <utility>

#include "base/check.h"
#include "base/functional/bind.h"
#include "base/functional/callback_helpers.h"
#include "base/strings/string_number_conversions.h"
#include "chrome/browser/aegis/access/access_build_channel.h"
#include "chrome/browser/aegis/access/access_identity_generation_source.h"
#include "chrome/browser/aegis/access/access_network_context_transport.h"
#include "chrome/browser/aegis/access/access_proxy_selection_generation_source.h"
#include "chrome/browser/aegis/access/access_published_request_runtime.h"
#include "chrome/browser/aegis/access/access_service_coordinator.h"
#include "chrome/browser/aegis/aegis_profile_support.h"
#include "chrome/browser/profiles/profile.h"
#include "content/public/browser/browser_thread.h"

namespace aegis::access {
namespace {

const void* const kAccessAccountNodeSourceKey = &kAccessAccountNodeSourceKey;

class LocalCoreManagerAdapter final
    : public AccessAccountNodeSource::CoreAdapter {
 public:
  LocalCoreManagerAdapter(scoped_refptr<AccessCoreLogStore> log_store,
                          const std::string& outbound_json)
      : manager_(AccessLocalCoreInput{.log_store = std::move(log_store)},
                 outbound_json) {}
  ~LocalCoreManagerAdapter() override = default;

  void Prepare(
      base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
    manager_.Prepare(std::move(completion));
  }
  void Verify(
      base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
    manager_.Verify(std::move(completion));
  }
  void Stop(base::OnceClosure completion) override {
    manager_.Stop(std::move(completion));
  }
  void SetStoppedCallback(
      base::RepeatingCallback<void(std::string)> callback) override {
    manager_.SetStoppedCallback(std::move(callback));
  }

 private:
  AccessLocalCoreManager manager_;
};

std::unique_ptr<AccessAccountNodeSource::CoreAdapter> MakeDefaultCoreAdapter(
    scoped_refptr<AccessCoreLogStore> log_store,
    const std::string& outbound_json) {
  return std::make_unique<LocalCoreManagerAdapter>(std::move(log_store),
                                                   outbound_json);
}

}  // namespace

// static
bool AccessAccountNodeSource::IsAdmittedForProfile(Profile* profile) {
  return profile && aegis::IsAegisProfileSupported(profile) &&
         profile->IsRegularProfile() && !profile->IsOffTheRecord() &&
         CanUseAccountAccelerationForCurrentBuild() &&
         aegis::link::IsAccountAccelerationAdmitted(profile);
}

// static
bool AccessAccountNodeSource::HasActiveAccountSession(Profile* profile) {
  return IsAdmittedForProfile(profile) &&
         !aegis::link::GetAccountCoreAccount(profile).empty();
}

// static
AccessAccountNodeSource* AccessAccountNodeSource::Get(Profile* profile) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!profile) {
    return nullptr;
  }
  return static_cast<AccessAccountNodeSource*>(
      profile->GetUserData(kAccessAccountNodeSourceKey));
}

// static
AccessAccountNodeSource* AccessAccountNodeSource::GetOrCreate(
    Profile* profile) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!IsAdmittedForProfile(profile)) {
    return nullptr;
  }
  if (auto* existing = Get(profile)) {
    return existing;
  }
  auto instance =
      std::unique_ptr<AccessAccountNodeSource>(new AccessAccountNodeSource(profile));
  auto* raw = instance.get();
  profile->SetUserData(kAccessAccountNodeSourceKey, std::move(instance));
  return raw;
}

AccessAccountNodeSource::AccessAccountNodeSource(Profile* profile)
    : profile_(profile),
      core_factory_(base::BindRepeating(&MakeDefaultCoreAdapter)) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  catalog_subscription_ = aegis::link::AddAccountCatalogObserver(
      profile_, base::BindRepeating(&AccessAccountNodeSource::OnCatalogUpdated,
                                    weak_factory_.GetWeakPtr()));
  ApplyCatalogSnapshot(aegis::link::GetAccountCatalogSnapshot(profile_));
}

AccessAccountNodeSource::~AccessAccountNodeSource() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  FenceAndRetireCurrentCore(/*publish_unavailable=*/false);
  SettleAllWaiters({.error = "Account proxy source is shutting down."},
                   /*request_ready=*/false);
}

void AccessAccountNodeSource::SetCoreLogStore(
    scoped_refptr<AccessCoreLogStore> log_store) {
  log_store_ = std::move(log_store);
}

base::CallbackListSubscription AccessAccountNodeSource::AddStateObserver(
    base::RepeatingCallback<void(bool purge_account_state)> observer) {
  return state_observers_.Add(std::move(observer));
}

std::optional<AccessLocalCoreReady>
AccessAccountNodeSource::CurrentReadyEndpoint() const {
  if (!core_ready_ || active_port_ == 0 || active_registration_id_.empty() ||
      !active_credentials_.has_value()) {
    return std::nullopt;
  }
  AccessLocalCoreReady ready;
  ready.ready = true;
  ready.port = active_port_;
  ready.registration_id = active_registration_id_;
  ready.local_credentials = active_credentials_;
  ready.transport = aegis_access::RegisteredProxyTransport::kHttp;
  return ready;
}

void AccessAccountNodeSource::SetContinuousDemand(bool active) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  continuous_demand_ = active;
  if (!continuous_demand_ || !IsAdmittedForProfile(profile_) ||
      scheduler_.account_id().empty()) {
    return;
  }
  if (scheduler_.state() ==
      aegis_access::AccountNodeSchedulerState::kAllNodesUnavailable) {
    scheduler_.BeginDemandCycle();
  }
  if (!core_ready_ && !preparing_ && scheduler_.active_node().has_value()) {
    StartPrepareSelectedNode();
  }
}

bool AccessAccountNodeSource::HasAcknowledgedEndpoint(
    const aegis_access::OwnershipKey& owner,
    const aegis_access::GenerationTuple& common) const {
  if (!core_ready_ || active_registration_id_.empty() || !bound_owner_ ||
      *bound_owner_ != owner) {
    return false;
  }
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  return transport && transport->HasAcknowledgedLegacyProxy(
                          owner, common,
                          std::string(aegis_access::kAccountManagedProxyGroupId),
                          active_registration_id_);
}

void AccessAccountNodeSource::OnCatalogUpdated() {
  ApplyCatalogSnapshot(aegis::link::GetAccountCatalogSnapshot(profile_));
}

void AccessAccountNodeSource::ApplyCatalogSnapshot(
    aegis::link::AccountCatalogSnapshot snapshot) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  const bool had_active_demand =
      continuous_demand_ || core_ != nullptr || preparing_ ||
      !publication_waiters_.empty() || !request_waiters_.empty();
  const auto transition = scheduler_.ApplyCatalog(
      std::move(snapshot.account_id), snapshot.generation, snapshot.loading,
      snapshot.failed, std::move(snapshot.nodes));
  ApplyTransition(transition, had_active_demand);
}

void AccessAccountNodeSource::ApplyTransition(
    const aegis_access::AccountNodeScheduleTransition& transition,
    bool had_active_demand) {
  using Action = aegis_access::AccountNodeScheduleAction;
  if (transition.action == Action::kIgnoreStale ||
      transition.action == Action::kKeepActive) {
    return;
  }

  if (transition.fence_before_stop || transition.retire_active_core) {
    FenceAndRetireCurrentCore(/*publish_unavailable=*/true);
  }

  CommitAccountIdentityIfNeeded(transition.account_id);

  if (!transition.selected_node.has_value()) {
    std::string reason = "No authorized account proxy nodes are available.";
    if (transition.state ==
        aegis_access::AccountNodeSchedulerState::kSignedOut) {
      reason = "Aegis Link account session is signed out.";
    } else if (transition.state ==
               aegis_access::AccountNodeSchedulerState::kCatalogFailed) {
      reason = "Account proxy catalog verification failed.";
    } else if (transition.state ==
               aegis_access::AccountNodeSchedulerState::kWaitingForCatalog) {
      // Keep pending callers waiting only while the initial catalog fetch is
      // actively loading; do not settle them with an error yet.
      state_observers_.Notify(transition.purge_account_state);
      return;
    }
    SettleAllWaiters({.error = std::move(reason)}, /*request_ready=*/false);
    state_observers_.Notify(transition.purge_account_state);
    return;
  }

  if (transition.purge_account_state) {
    state_observers_.Notify(/*purge_account_state=*/true);
  } else {
    state_observers_.Notify(/*purge_account_state=*/false);
  }

  if (continuous_demand_ || had_active_demand ||
      !publication_waiters_.empty() || !request_waiters_.empty()) {
    StartPrepareSelectedNode();
  }
}

void AccessAccountNodeSource::CommitAccountIdentityIfNeeded(
    const std::string& account_id) {
  auto* identity = AccessIdentityGenerationSource::GetOrCreate(profile_);
  if (!identity) {
    return;
  }
  const auto channel = AccessChannelForCurrentBuild();
  aegis_access::AccessIdentityBinding desired =
      account_id.empty()
          ? aegis_access::AccessIdentityBinding{
                aegis_access::AccessIdentityKind::kSignedOut,
                {},
                {},
                LocalAccessIdentityChannel(channel),
                "authorized-local-node"}
          : aegis_access::AccessIdentityBinding{
                aegis_access::AccessIdentityKind::kAuthenticated,
                account_id,
                account_id,
                LocalAccessIdentityChannel(channel),
                "aegis-link-portal"};
  if (identity->binding() == desired) {
    return;
  }
  const auto committed = identity->CommitIdentity(std::move(desired));
  if (committed.status !=
      aegis_access::IdentityGenerationCommitStatus::kCommitted) {
    return;
  }
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  const auto owner =
      transport ? transport->OwnerForPartition(channel, {}) : std::nullopt;
  if (owner) {
    PublishCurrentPolicyIfPresent(*owner, base::DoNothing());
  }
}

void AccessAccountNodeSource::FenceAndRetireCurrentCore(
    bool publish_unavailable) {
  health_timer_.Stop();
  preparing_ = false;
  core_ready_ = false;
  health_probe_in_flight_ = false;

  auto verify_callbacks = std::move(verify_waiters_);
  verify_waiters_.clear();
  for (auto& callback : verify_callbacks) {
    std::move(callback).Run(
        {.error = "The active account proxy node was retired."});
  }

  if (!active_registration_id_.empty() && bound_owner_) {
    if (auto* transport = AccessNetworkContextTransport::Get(profile_)) {
      transport->ForgetPreparedProxy(
          *bound_owner_,
          std::string(aegis_access::kAccountManagedProxyGroupId),
          active_registration_id_);
      if (publish_unavailable) {
        PublishCurrentPolicyIfPresent(*bound_owner_, base::DoNothing());
      }
    }
  }
  active_registration_id_.clear();
  active_port_ = 0;
  active_credentials_.reset();
  core_.reset();
}

void AccessAccountNodeSource::EnsureReadyForPublication(
    const aegis_access::OwnershipKey& owner,
    base::OnceCallback<void(AccessLocalCoreReady)> completion) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  const auto expected_owner =
      transport ? transport->OwnerForPartition(AccessChannelForCurrentBuild(),
                                               {})
                : std::nullopt;
  if (!IsAdmittedForProfile(profile_) || !expected_owner ||
      *expected_owner != owner || !transport->OwnsConfiguredPartition(owner) ||
      scheduler_.account_id().empty()) {
    std::move(completion)
        .Run({.error = "Account acceleration is unavailable for this Profile."});
    return;
  }
  bound_owner_ = owner;
  CommitAccountIdentityIfNeeded(scheduler_.account_id());

  if (scheduler_.state() ==
      aegis_access::AccountNodeSchedulerState::kAllNodesUnavailable) {
    scheduler_.BeginDemandCycle();
  }

  if (core_ready_ && !active_registration_id_.empty() &&
      active_credentials_.has_value() && active_port_ != 0) {
    const auto endpoint = transport->PreparedProxyForGroup(
        owner, std::string(aegis_access::kAccountManagedProxyGroupId));
    auto* runtime = AccessPublishedRequestRuntime::Get(profile_);
    const auto common =
        runtime ? runtime->CaptureCommonGenerationTupleOnUiThread(owner)
                : std::nullopt;
    if (endpoint && common &&
        endpoint->registration_id == active_registration_id_ &&
        endpoint->generations.identity_generation ==
            common->identity_generation &&
        endpoint->generations.network_epoch == common->network_epoch &&
        endpoint->generations.base_proxy_config_generation ==
            common->base_proxy_config_generation) {
      AccessLocalCoreReady ready;
      ready.ready = true;
      ready.port = active_port_;
      ready.registration_id = active_registration_id_;
      ready.local_credentials = active_credentials_;
      ready.transport = aegis_access::RegisteredProxyTransport::kHttp;
      std::move(completion).Run(std::move(ready));
      return;
    }
    if (RegisterPreparedEndpoint(
            owner, {.ready = true,
                    .port = active_port_,
                    .registration_id = active_registration_id_,
                    .local_credentials = active_credentials_,
                    .transport =
                        aegis_access::RegisteredProxyTransport::kHttp})) {
      std::move(completion)
          .Run({.ready = true,
                .port = active_port_,
                .registration_id = active_registration_id_,
                .local_credentials = active_credentials_,
                .transport = aegis_access::RegisteredProxyTransport::kHttp});
      return;
    }
  }

  if (scheduler_.state() ==
      aegis_access::AccountNodeSchedulerState::kWaitingForCatalog) {
    publication_waiters_.push_back(std::move(completion));
    return;
  }
  if (!scheduler_.active_node().has_value()) {
    std::move(completion)
        .Run({.error = "No authorized account proxy nodes are available."});
    return;
  }

  publication_waiters_.push_back(std::move(completion));
  if (!preparing_) {
    StartPrepareSelectedNode();
  }
}

void AccessAccountNodeSource::EnsureReadyForRequest(
    const aegis_access::OwnershipKey& owner,
    base::OnceCallback<void(bool)> completion) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  const auto expected_owner =
      transport ? transport->OwnerForPartition(AccessChannelForCurrentBuild(),
                                               {})
                : std::nullopt;
  if (!IsAdmittedForProfile(profile_) || !expected_owner ||
      *expected_owner != owner || !transport->OwnsConfiguredPartition(owner) ||
      scheduler_.account_id().empty()) {
    std::move(completion).Run(false);
    return;
  }
  bound_owner_ = owner;
  CommitAccountIdentityIfNeeded(scheduler_.account_id());

  if (scheduler_.state() ==
      aegis_access::AccountNodeSchedulerState::kAllNodesUnavailable) {
    scheduler_.BeginDemandCycle();
  }

  auto* runtime = AccessPublishedRequestRuntime::Get(profile_);
  const auto common =
      runtime ? runtime->CaptureCommonGenerationTupleOnUiThread(owner)
              : std::nullopt;
  if (core_ready_ && !active_registration_id_.empty() && common) {
    const auto endpoint = transport->PreparedProxyForGroup(
        owner, std::string(aegis_access::kAccountManagedProxyGroupId));
    if (endpoint && endpoint->registration_id == active_registration_id_ &&
        endpoint->generations.identity_generation ==
            common->identity_generation &&
        endpoint->generations.network_epoch == common->network_epoch &&
        endpoint->generations.base_proxy_config_generation ==
            common->base_proxy_config_generation) {
      std::move(completion).Run(true);
      return;
    }
    if (active_credentials_.has_value() && active_port_ != 0 &&
        RegisterPreparedEndpoint(
            owner, {.ready = true,
                    .port = active_port_,
                    .registration_id = active_registration_id_,
                    .local_credentials = active_credentials_,
                    .transport =
                        aegis_access::RegisteredProxyTransport::kHttp})) {
      request_waiters_.push_back(std::move(completion));
      PublishCurrentPolicyIfPresent(
          owner,
          base::BindOnce(&AccessAccountNodeSource::OnRequestPolicyPublished,
                         weak_factory_.GetWeakPtr(),
                         scheduler_.schedule_epoch(), owner));
      return;
    }
  }

  if (scheduler_.state() ==
      aegis_access::AccountNodeSchedulerState::kWaitingForCatalog) {
    request_waiters_.push_back(std::move(completion));
    return;
  }
  if (!scheduler_.active_node().has_value()) {
    std::move(completion).Run(false);
    return;
  }

  request_waiters_.push_back(std::move(completion));
  if (!preparing_) {
    StartPrepareSelectedNode();
  }
}

void AccessAccountNodeSource::VerifyActiveCore(
    base::OnceCallback<void(AccessLocalCoreReady)> completion) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!core_ || !core_ready_) {
    std::move(completion)
        .Run({.error = "The account proxy core is not ready."});
    return;
  }
  verify_waiters_.push_back(std::move(completion));
  if (!health_probe_in_flight_) {
    RunHealthProbe();
  }
}

void AccessAccountNodeSource::StartPrepareSelectedNode() {
  if (preparing_ || !scheduler_.active_node().has_value()) {
    return;
  }
  if (!bound_owner_) {
    if (auto* transport = AccessNetworkContextTransport::Get(profile_)) {
      bound_owner_ =
          transport->OwnerForPartition(AccessChannelForCurrentBuild(), {});
    }
  }
  if (!bound_owner_) {
    SettleAllWaiters({.error = "Missing Access partition owner."},
                     /*request_ready=*/false);
    return;
  }
  health_timer_.Stop();
  core_ready_ = false;
  health_probe_in_flight_ = false;
  preparing_ = true;

  const uint64_t epoch = scheduler_.schedule_epoch();
  auto* runtime = AccessPublishedRequestRuntime::GetOrCreate(profile_);
  if (!runtime ||
      !runtime->CaptureCommonGenerationTupleOnUiThread(*bound_owner_)) {
    auto* coordinator = AccessServiceCoordinator::GetOrCreate(profile_);
    if (!coordinator) {
      preparing_ = false;
      SettleAllWaiters({.error = "Access service coordinator is unavailable."},
                       /*request_ready=*/false);
      return;
    }
    coordinator->InitializeForProfile(
        *bound_owner_,
        base::BindOnce(&AccessAccountNodeSource::OnCoordinatorRestoredForPrepare,
                       weak_factory_.GetWeakPtr(), epoch));
    return;
  }
  LaunchSelectedNodeCore(epoch);
}

void AccessAccountNodeSource::OnCoordinatorRestoredForPrepare(
    uint64_t epoch,
    bool restored) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (epoch != scheduler_.schedule_epoch() || !preparing_) {
    return;
  }
  if (!restored || !scheduler_.active_node().has_value()) {
    preparing_ = false;
    SettleAllWaiters({.error = "Access rule startup restoration failed."},
                     /*request_ready=*/false);
    state_observers_.Notify(/*purge_account_state=*/false);
    return;
  }
  LaunchSelectedNodeCore(epoch);
}

void AccessAccountNodeSource::LaunchSelectedNodeCore(uint64_t epoch) {
  const std::string outbound_json = scheduler_.active_node()->outbound_json;
  core_ = core_factory_.Run(log_store_, outbound_json);
  if (!core_) {
    preparing_ = false;
    const auto next = scheduler_.RecordCoreExitOrPrepareFailure(epoch);
    ApplyTransition(next, /*had_active_demand=*/true);
    return;
  }
  core_->SetStoppedCallback(base::BindRepeating(
      &AccessAccountNodeSource::OnCoreUnexpectedStopped,
      weak_factory_.GetWeakPtr(), epoch));
  core_->Prepare(base::BindOnce(&AccessAccountNodeSource::OnCorePrepared,
                                weak_factory_.GetWeakPtr(), epoch));
}

void AccessAccountNodeSource::OnCorePrepared(uint64_t epoch,
                                             AccessLocalCoreReady result) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (epoch != scheduler_.schedule_epoch()) {
    return;
  }
  preparing_ = false;
  if (!result.ready || !result.local_credentials.has_value() ||
      result.port == 0 || result.registration_id.empty() || !bound_owner_ ||
      !RegisterPreparedEndpoint(*bound_owner_, result)) {
    const auto next = scheduler_.RecordCoreExitOrPrepareFailure(epoch);
    ApplyTransition(next, /*had_active_demand=*/true);
    return;
  }

  active_registration_id_ = result.registration_id;
  active_port_ = result.port;
  active_credentials_ = result.local_credentials;
  core_ready_ = scheduler_.RecordProbeSuccess(epoch);
  ScheduleHealthProbe(steady_health_interval_);
  state_observers_.Notify(/*purge_account_state=*/false);

  auto pub_callbacks = std::move(publication_waiters_);
  publication_waiters_.clear();
  for (auto& callback : pub_callbacks) {
    std::move(callback).Run(result);
  }

  if (!request_waiters_.empty()) {
    PublishCurrentPolicyIfPresent(
        *bound_owner_,
        base::BindOnce(&AccessAccountNodeSource::OnRequestPolicyPublished,
                       weak_factory_.GetWeakPtr(), epoch, *bound_owner_));
  } else {
    // Also refresh any already-published private policy referencing the group
    // (for example, after background failover or node rotation).
    PublishCurrentPolicyIfPresent(*bound_owner_, base::DoNothing());
  }
}

bool AccessAccountNodeSource::RegisterPreparedEndpoint(
    const aegis_access::OwnershipKey& owner,
    const AccessLocalCoreReady& result) {
  CommitAccountIdentityIfNeeded(scheduler_.account_id());
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  auto* runtime = AccessPublishedRequestRuntime::GetOrCreate(profile_);
  auto* selections = AccessProxySelectionGenerationSource::GetOrCreate(profile_);
  if (!transport || !runtime || !selections ||
      !transport->OwnsConfiguredPartition(owner)) {
    return false;
  }
  // Ensure AccessServiceCoordinator has initialized the profile policy snapshot
  // if not yet published; if no policy exists yet (before first site commit),
  // CaptureCommonGenerationTupleOnUiThread may still be nullopt only before
  // InitializeForProfile completes.
  const auto common = runtime->CaptureCommonGenerationTupleOnUiThread(owner);
  if (!common) {
    return false;
  }
  const std::string group(aegis_access::kAccountManagedProxyGroupId);
  const auto* old = selections->binding_for_group(group);
  const bool same = old && old->endpoint_id == result.registration_id;
  const uint64_t next_revision =
      same ? old->binding_revision : (old ? old->binding_revision + 1 : 1);
  const auto selected = selections->CommitSelection(
      {group, result.registration_id,
       "account-core:" + result.registration_id,
       "account-epoch:" + base::NumberToString(scheduler_.schedule_epoch()),
       next_revision});
  if (selected.status !=
          aegis_access::ProxySelectionGenerationCommitStatus::kCommitted &&
      selected.status !=
          aegis_access::ProxySelectionGenerationCommitStatus::kUnchanged) {
    return false;
  }
  auto generations = *common;
  generations.selection_generation = selected.generation;
  return selected.generation != 0 &&
         transport->RegisterPreparedProxy(
             {{result.registration_id, group, owner, generations,
               aegis_access::RegisteredProxyTransport::kHttp, "127.0.0.1",
               result.port},
              result.local_credentials});
}

void AccessAccountNodeSource::PublishCurrentPolicyIfPresent(
    const aegis_access::OwnershipKey& owner,
    base::OnceCallback<void(bool)> completion) {
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  auto* runtime = AccessPublishedRequestRuntime::Get(profile_);
  const auto* policy =
      runtime ? runtime->GetPublishedPolicySnapshot(owner) : nullptr;
  const auto common =
      runtime ? runtime->CaptureCommonGenerationTupleOnUiThread(owner)
              : std::nullopt;
  if (!transport || !policy || !common) {
    std::move(completion).Run(false);
    return;
  }
  if (!transport->HasReadyPrivateContext(owner)) {
    // No attached private NetworkContext yet (e.g. unit test or before first
    // URLLoaderFactory bind); the registered endpoint will be included when the
    // terminal binds.
    transport->PublishPrivatePolicy(*policy, *common, base::DoNothing());
    std::move(completion).Run(true);
    return;
  }
  transport->PublishPrivatePolicy(*policy, *common, std::move(completion));
}

void AccessAccountNodeSource::OnRequestPolicyPublished(
    uint64_t epoch,
    aegis_access::OwnershipKey owner,
    bool accepted) {
  if (epoch != scheduler_.schedule_epoch()) {
    return;
  }
  const bool ready = accepted && core_ready_ && bound_owner_ == owner;
  auto req_callbacks = std::move(request_waiters_);
  request_waiters_.clear();
  for (auto& callback : req_callbacks) {
    std::move(callback).Run(ready);
  }
}

void AccessAccountNodeSource::SettleAllWaiters(
    AccessLocalCoreReady publication_result,
    bool request_ready) {
  auto pub_callbacks = std::move(publication_waiters_);
  publication_waiters_.clear();
  for (auto& callback : pub_callbacks) {
    std::move(callback).Run(publication_result);
  }
  auto req_callbacks = std::move(request_waiters_);
  request_waiters_.clear();
  for (auto& callback : req_callbacks) {
    std::move(callback).Run(request_ready);
  }
}

void AccessAccountNodeSource::ScheduleHealthProbe(base::TimeDelta delay) {
  health_timer_.Stop();
  if (!core_ready_ || !core_) {
    return;
  }
  health_timer_.Start(FROM_HERE, delay,
                      base::BindOnce(&AccessAccountNodeSource::RunHealthProbe,
                                     weak_factory_.GetWeakPtr()));
}

void AccessAccountNodeSource::RunHealthProbe() {
  if (!core_ || !core_ready_ || health_probe_in_flight_) {
    return;
  }
  health_timer_.Stop();
  health_probe_in_flight_ = true;
  const uint64_t epoch = scheduler_.schedule_epoch();
  core_->Verify(base::BindOnce(&AccessAccountNodeSource::OnHealthProbeCompleted,
                               weak_factory_.GetWeakPtr(), epoch));
}

void AccessAccountNodeSource::OnHealthProbeCompleted(
    uint64_t epoch,
    AccessLocalCoreReady result) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (epoch != scheduler_.schedule_epoch()) {
    return;
  }
  health_probe_in_flight_ = false;

  auto waiters = std::move(verify_waiters_);
  verify_waiters_.clear();

  if (result.ready) {
    scheduler_.RecordProbeSuccess(epoch);
    for (auto& waiter : waiters) {
      std::move(waiter).Run(result);
    }
    ScheduleHealthProbe(steady_health_interval_);
    return;
  }

  for (auto& waiter : waiters) {
    std::move(waiter).Run(result);
  }

  const auto next = scheduler_.RecordProbeFailure(epoch);
  if (next.action ==
      aegis_access::AccountNodeScheduleAction::kRetryCurrentNode) {
    ScheduleHealthProbe(retry_health_interval_);
    return;
  }
  ApplyTransition(next, /*had_active_demand=*/true);
}

void AccessAccountNodeSource::OnCoreUnexpectedStopped(
    uint64_t epoch,
    std::string registration_id) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (epoch != scheduler_.schedule_epoch() ||
      registration_id != active_registration_id_) {
    return;
  }
  const auto next = scheduler_.RecordCoreExitOrPrepareFailure(epoch);
  ApplyTransition(next, /*had_active_demand=*/true);
}

void AccessAccountNodeSource::SetCoreFactoryForTesting(CoreFactory factory) {
  core_factory_ = std::move(factory);
}

void AccessAccountNodeSource::SetHealthIntervalsForTesting(
    base::TimeDelta steady_interval,
    base::TimeDelta retry_interval) {
  steady_health_interval_ = steady_interval;
  retry_health_interval_ = retry_interval;
}

void AccessAccountNodeSource::ApplyCatalogSnapshotForTesting(
    aegis::link::AccountCatalogSnapshot snapshot) {
  ApplyCatalogSnapshot(std::move(snapshot));
}

void AccessAccountNodeSource::TriggerHealthProbeForTesting() {
  RunHealthProbe();
}

}  // namespace aegis::access
