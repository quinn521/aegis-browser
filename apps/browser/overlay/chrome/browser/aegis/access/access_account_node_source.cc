// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_account_node_source.h"

#include <algorithm>
#include <limits>
#include <utility>

#include "base/auto_reset.h"
#include "base/check.h"
#include "base/functional/bind.h"
#include "base/functional/callback_helpers.h"
#include "base/power_monitor/power_monitor.h"
#include "base/strings/string_number_conversions.h"
#include "base/strings/utf_string_conversions.h"
#include "chrome/browser/aegis/access/access_build_channel.h"
#include "chrome/browser/aegis/access/access_identity_generation_source.h"
#include "chrome/browser/aegis/access/access_network_context_transport.h"
#include "chrome/browser/aegis/access/access_proxy_selection_generation_source.h"
#if !BUILDFLAG(IS_ANDROID)
#include "chrome/browser/aegis/access/access_published_request_runtime.h"
#include "chrome/browser/aegis/access/access_service_coordinator.h"
#endif
#include "chrome/browser/aegis/aegis_profile_support.h"
#include "chrome/browser/profiles/profile.h"
#include "chrome/common/aegis/link_account.h"
#include "chrome/common/aegis/pref_names.h"
#include "components/aegis_access/access_website_acceleration_mode.h"
#include "components/prefs/pref_service.h"
#include "content/public/browser/browser_thread.h"
#include "openssl/mem.h"

#if BUILDFLAG(IS_ANDROID) || BUILDFLAG(IS_LINUX)
#include <time.h>
#endif

namespace aegis::access {
namespace {

const void* const kAccessAccountNodeSourceKey = &kAccessAccountNodeSourceKey;

void CleanseSecretString(std::string& secret) {
  if (!secret.empty()) {
    OPENSSL_cleanse(secret.data(), secret.size());
    secret.clear();
  }
}

void CleanseSecretU16String(std::u16string& secret) {
  if (!secret.empty()) {
    OPENSSL_cleanse(secret.data(), secret.size() * sizeof(char16_t));
    secret.clear();
  }
}

base::TimeDelta DefaultBootTimeElapsed() {
#if BUILDFLAG(IS_ANDROID) || BUILDFLAG(IS_LINUX)
  struct timespec ts{};
  if (clock_gettime(CLOCK_BOOTTIME, &ts) == 0) {
    return base::Seconds(ts.tv_sec) + base::Nanoseconds(ts.tv_nsec);
  }
#endif
  return base::Time::Now() - base::Time::UnixEpoch();
}

base::TimeDelta ComputeLeaseRenewalDelay(base::TimeDelta lease) {
  if (lease > base::Minutes(35)) {
    return lease - base::Minutes(30);
  }
  const base::TimeDelta scaled = (lease * 3) / 4;
  return std::clamp(scaled, std::min(lease, base::Milliseconds(100)), lease);
}

std::string FormatAuthorizationHeader(const net::AuthCredentials& creds) {
  std::string user = base::UTF16ToUTF8(creds.username());
  std::string pass = base::UTF16ToUTF8(creds.password());
  auto header =
      aegis_access::FormatLoopbackBasicAuthorizationHeader(user, pass);
  CleanseSecretString(user);
  CleanseSecretString(pass);
  return header ? std::move(*header) : std::string();
}

#if BUILDFLAG(IS_ANDROID)
class AndroidCoreManagerAdapter final
    : public AccessAccountNodeSource::CoreAdapter {
 public:
  explicit AndroidCoreManagerAdapter(const std::string& outbound_json)
      : manager_(outbound_json) {}
  ~AndroidCoreManagerAdapter() override = default;

  bool RequiresPostRegistrationActivation() const override { return true; }

  void Prepare(
      base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
    manager_.Prepare(std::move(completion));
  }
  void Activate(base::TimeDelta remaining_lease,
                base::OnceCallback<void(bool)> completion) override {
    manager_.Activate(remaining_lease, std::move(completion));
  }
  void Verify(
      base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
    manager_.Verify(std::move(completion));
  }
  void RevokeForwarding() override {
    manager_.RevokeForwarding(base::DoNothing());
  }
  void Stop(base::OnceClosure completion) override {
    manager_.Stop(std::move(completion));
  }
  void SetStoppedCallback(
      base::RepeatingCallback<void(std::string)> callback) override {
    manager_.SetStoppedCallback(std::move(callback));
  }

 private:
  AccessAndroidCoreManager manager_;
};
#else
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
#endif

std::unique_ptr<AccessAccountNodeSource::CoreAdapter> MakeDefaultCoreAdapter(
    scoped_refptr<AccessCoreLogStore> log_store,
    const std::string& outbound_json) {
#if BUILDFLAG(IS_ANDROID)
  (void)log_store;
  return std::make_unique<AndroidCoreManagerAdapter>(outbound_json);
#else
  return std::make_unique<LocalCoreManagerAdapter>(std::move(log_store),
                                                   outbound_json);
#endif
}

}  // namespace

bool AccessAccountNodeSource::CoreAdapter::RequiresPostRegistrationActivation()
    const {
  return false;
}

void AccessAccountNodeSource::CoreAdapter::Activate(
    base::TimeDelta,
    base::OnceCallback<void(bool)> completion) {
  std::move(completion).Run(true);
}

void AccessAccountNodeSource::CoreAdapter::RevokeForwarding() {}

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
void AccessAccountNodeSource::RestoreAfterProcessStartup(Profile* profile) {
#if BUILDFLAG(IS_ANDROID)
  if (!IsAdmittedForProfile(profile) ||
      !AccessNetworkContextTransport::ProfileNeedsStartupAccountSessionRestore(
          profile)) {
    return;
  }
  const bool has_protection_intent =
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile);
  if (auto* transport = AccessNetworkContextTransport::GetOrCreate(profile)) {
    if (has_protection_intent) {
      transport->EnsureAndroidAccountFenceIfNeeded();
    }
  }
  if (auto* source = GetOrCreate(profile)) {
    if (has_protection_intent) {
      source->SetContinuousDemand(true);
    }
  }
  aegis::link::RefreshAccountSession(profile);
#elif BUILDFLAG(IS_MAC)
  if (!IsAdmittedForProfile(profile)) {
    return;
  }
  const auto* prefs = profile->GetPrefs();
  if (!prefs) {
    return;
  }
  bool needs_restore = false;
  if (prefs->FindPreference(aegis::prefs::kWebsiteAccelerationMode)) {
    const auto mode = aegis_access::ParseWebsiteAccelerationMode(
        prefs->GetString(aegis::prefs::kWebsiteAccelerationMode));
    if (mode == aegis_access::WebsiteAccelerationMode::kAutomatic ||
        mode == aegis_access::WebsiteAccelerationMode::kGlobal) {
      needs_restore = true;
    }
  }
  if (!needs_restore &&
      prefs->FindPreference(aegis::prefs::kWebsiteAcceleratedSites) &&
      !prefs->GetList(aegis::prefs::kWebsiteAcceleratedSites).empty()) {
    needs_restore = true;
  }
  if (!needs_restore && prefs->FindPreference(aegis::link::kEmail) &&
      !prefs->GetString(aegis::link::kEmail).empty()) {
    needs_restore = true;
  }
  if (!needs_restore) {
    return;
  }
  GetOrCreate(profile);
  aegis::link::RefreshAccountSession(profile);
#else
  (void)profile;
#endif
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
  auto instance = std::unique_ptr<AccessAccountNodeSource>(
      new AccessAccountNodeSource(profile));
  auto* raw = instance.get();
  profile->SetUserData(kAccessAccountNodeSourceKey, std::move(instance));
  return raw;
}

AccessAccountNodeSource::AccessAccountNodeSource(Profile* profile)
    : profile_(profile),
      core_factory_(base::BindRepeating(&MakeDefaultCoreAdapter)),
      boot_time_clock_(base::BindRepeating(&DefaultBootTimeElapsed)) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  base::PowerMonitor::GetInstance()->AddPowerSuspendObserver(this);
  net::NetworkChangeNotifier::AddNetworkChangeObserver(this);
  if (auto* transport = AccessNetworkContextTransport::GetOrCreate(profile_)) {
#if BUILDFLAG(IS_ANDROID)
    if (AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
            profile_)) {
      continuous_demand_ = true;
      transport->EnsureAndroidAccountFenceIfNeeded();
    }
#endif
    context_event_subscription_ = transport->AddDefaultContextEventObserver(
        base::BindRepeating(&AccessAccountNodeSource::OnDefaultContextEvent,
                            weak_factory_.GetWeakPtr()));
    network_epoch_subscription_ = transport->AddNetworkEpochChangedObserver(
        base::BindRepeating(&AccessAccountNodeSource::OnNetworkEpochChanged,
                            weak_factory_.GetWeakPtr()));
  }
  catalog_subscription_ = aegis::link::AddAccountCatalogObserver(
      profile_, base::BindRepeating(&AccessAccountNodeSource::OnCatalogUpdated,
                                    weak_factory_.GetWeakPtr()));
  ApplyCatalogSnapshot(aegis::link::GetAccountCatalogSnapshot(profile_));
}

AccessAccountNodeSource::RetiringCoreEntry::RetiringCoreEntry(
    std::unique_ptr<CoreAdapter> core,
    std::unique_ptr<aegis_access::AndroidLoopbackLeaseController> lease)
    : core(std::move(core)), lease(std::move(lease)) {}
AccessAccountNodeSource::RetiringCoreEntry::RetiringCoreEntry(
    RetiringCoreEntry&&) = default;
AccessAccountNodeSource::RetiringCoreEntry&
AccessAccountNodeSource::RetiringCoreEntry::operator=(RetiringCoreEntry&&) =
    default;
AccessAccountNodeSource::RetiringCoreEntry::~RetiringCoreEntry() = default;

AccessAccountNodeSource::~AccessAccountNodeSource() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  destroying_ = true;
  net::NetworkChangeNotifier::RemoveNetworkChangeObserver(this);
  base::PowerMonitor::GetInstance()->RemovePowerSuspendObserver(this);
  FenceAndRetireCurrentCore(/*publish_unavailable=*/false);
  DrainRetainedRetiringCores();
  SettleAllWaiters({.error = "Account proxy source is shutting down."},
                   /*request_ready=*/false);
}

void AccessAccountNodeSource::OnResume() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  ReconcileLeaseAfterSuspendOrClockAdvance();
}

void AccessAccountNodeSource::OnNetworkChanged(
    net::NetworkChangeNotifier::ConnectionType type) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (type == net::NetworkChangeNotifier::CONNECTION_NONE) {
    return;
  }
  const auto transition = scheduler_.OnNetworkChanged();
  if (transition.action ==
      aegis_access::AccountNodeScheduleAction::kRecoverToPrimaryDirect) {
    ApplyTransition(transition, /*had_active_demand=*/true);
  }
}

void AccessAccountNodeSource::NotifyHighBandwidthVideoDemand() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  scheduler_.RecordHighBandwidthVideoDemand();
}

base::TimeDelta AccessAccountNodeSource::CurrentBootTime() const {
  return boot_time_clock_ ? boot_time_clock_.Run() : DefaultBootTimeElapsed();
}

bool AccessAccountNodeSource::ReconcileLeaseAfterSuspendOrClockAdvance() {
  if (!core_ready_ || lease_renewal_boottime_deadline_.is_zero()) {
    return false;
  }
  const base::TimeDelta now_boot = CurrentBootTime();
  if (now_boot >= lease_renewal_boottime_deadline_) {
    OnLeaseRenewalDue();
    return true;
  }
  lease_renewal_timer_.Start(
      FROM_HERE, lease_renewal_boottime_deadline_ - now_boot,
      base::BindOnce(&AccessAccountNodeSource::OnLeaseRenewalDue,
                     weak_factory_.GetWeakPtr()));
  return false;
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
      active_username_.empty() || active_password_.empty()) {
    return std::nullopt;
  }
  if (!lease_expiry_boottime_deadline_.is_zero() &&
      CurrentBootTime() >= lease_expiry_boottime_deadline_) {
    return std::nullopt;
  }
  AccessLocalCoreReady ready;
  ready.ready = true;
  ready.port = active_port_;
  ready.registration_id = active_registration_id_;
  ready.local_credentials.emplace(active_username_, active_password_);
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

#if BUILDFLAG(IS_ANDROID)
void AccessAccountNodeSource::ReconcileAndroidSiteAndModeConfig(
    bool enterprise_proxy_managed,
    base::OnceCallback<void(bool)> completion) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (destroying_ || in_transition_) {
    if (completion) {
      std::move(completion).Run(true);
    }
    return;
  }
  auto* transport = AccessNetworkContextTransport::GetOrCreate(profile_);
  if (!transport) {
    if (completion) {
      std::move(completion).Run(false);
    }
    return;
  }
  const bool had_continuous_demand = continuous_demand_;
  const bool has_intent =
      !enterprise_proxy_managed &&
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile_);
  continuous_demand_ = has_intent;

  if (!has_intent) {
    if (core_ || lease_controller_ || preparing_ ||
        !active_registration_id_.empty()) {
      FenceAndRetireCurrentCore(/*publish_unavailable=*/false,
                                /*clear_loopback_subscription=*/true,
                                std::move(completion));
      return;
    }
    transport->ClearOrFenceAccountLoopbackWithAck(
        /*publish_unavailable=*/false,
        completion ? std::move(completion) : base::DoNothing());
    return;
  }

  ReconcileLeaseAfterSuspendOrClockAdvance();
  if (!bound_owner_) {
    bound_owner_ =
        transport->OwnerForPartition(AccessChannelForCurrentBuild(), {});
  }
  if (const auto ready = CurrentReadyEndpoint();
      ready && ready->port > 1 && ready->local_credentials.has_value() &&
      bound_owner_) {
    if (transport->HasDefaultPartitionClients()) {
      std::string auth_header =
          FormatAuthorizationHeader(*ready->local_credentials);
      if (!auth_header.empty()) {
        const auto gcsa = aegis::link::GetAccountGcsaRulesSnapshot(profile_);
        last_published_gcsa_rules_version_ =
            gcsa ? gcsa->version : std::string();
        transport->PublishAccountLoopbackRegistrationWithAck(
            *bound_owner_, ready->port, auth_header,
            completion ? std::move(completion) : base::DoNothing());
        CleanseSecretString(auth_header);
        return;
      }
    } else {
      RegisterPreparedEndpoint(*bound_owner_, transport->network_epoch(), *ready);
      if (completion) {
        std::move(completion).Run(true);
      }
      return;
    }
  }

  // If a prepared loopback port has already been sent to NetworkService and is
  // currently awaiting core_->Activate(), do not overwrite it with 127.0.0.1:1.
  // Queue a republish right after activation completes so the latest prefs are
  // published without disrupting the live activation handshake.
  if (preparing_ && lease_controller_) {
    android_config_republish_pending_ = true;
    if (completion) {
      android_republish_waiters_.push_back(std::move(completion));
    }
    return;
  }

  transport->ClearOrFenceAccountLoopbackWithAck(
      /*publish_unavailable=*/true,
      completion ? std::move(completion) : base::DoNothing());

  if (!preparing_ && !core_ready_ && IsAdmittedForProfile(profile_) &&
      !scheduler_.account_id().empty()) {
    if (!had_continuous_demand &&
        scheduler_.state() ==
            aegis_access::AccountNodeSchedulerState::kAllNodesUnavailable) {
      scheduler_.BeginDemandCycle();
    }
    if (scheduler_.active_node().has_value()) {
      StartPrepareSelectedNode();
    }
  }
}

void AccessAccountNodeSource::EnsureAndroidAccountRouteReady(
    base::OnceCallback<void(bool)> completion) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  auto* transport = AccessNetworkContextTransport::GetOrCreate(profile_);
  const auto owner =
      transport
          ? transport->OwnerForPartition(AccessChannelForCurrentBuild(), {})
          : std::nullopt;
  if (destroying_ || !IsAdmittedForProfile(profile_) ||
      scheduler_.account_id().empty() || !transport || !owner ||
      !transport->OwnsConfiguredPartition(*owner)) {
    std::move(completion).Run(false);
    return;
  }
  continuous_demand_ = true;
  ReconcileLeaseAfterSuspendOrClockAdvance();
  if (CurrentReadyEndpoint().has_value()) {
    ReconcileAndroidSiteAndModeConfig(/*enterprise_proxy_managed=*/false,
                                      std::move(completion));
    return;
  }
  if (preparing_ && lease_controller_) {
    android_config_republish_pending_ = true;
    android_republish_waiters_.push_back(std::move(completion));
    return;
  }
  EnsureReadyForRequest(*owner, std::move(completion));
}
#endif

bool AccessAccountNodeSource::HasAcknowledgedEndpoint(
    const aegis_access::OwnershipKey& owner,
    const aegis_access::GenerationTuple& common) const {
  if (!core_ready_ || active_registration_id_.empty() || !bound_owner_ ||
      *bound_owner_ != owner) {
    return false;
  }
  auto* transport = AccessNetworkContextTransport::Get(profile_);
#if BUILDFLAG(IS_MAC)
  return transport &&
         transport->HasAcknowledgedLegacyProxy(
             owner, common,
             std::string(aegis_access::kAccountManagedProxyGroupId),
             active_registration_id_);
#else
  if (!transport || !lease_controller_ ||
      lease_controller_->stage() !=
          aegis_access::AndroidLoopbackLeaseStage::kActive ||
      common.network_epoch != transport->network_epoch()) {
    return false;
  }
  const auto endpoint = transport->PreparedProxyForGroup(
      owner, std::string(aegis_access::kAccountManagedProxyGroupId));
  return endpoint.has_value() &&
         endpoint->registration_id == active_registration_id_ &&
         endpoint->generations.network_epoch == common.network_epoch;
#endif
}

void AccessAccountNodeSource::OnCatalogUpdated() {
  ApplyCatalogSnapshot(aegis::link::GetAccountCatalogSnapshot(profile_));
}

void AccessAccountNodeSource::OnDefaultContextEvent(bool clients_disconnected) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (clients_disconnected) {
    const bool had_active_or_waiters =
        core_ != nullptr || preparing_ || !publication_waiters_.empty() ||
        !request_waiters_.empty();
    if (had_active_or_waiters) {
      rebind_demand_pending_ = true;
    }
    // Never reuse old loopback credentials or ports across a NetworkService
    // disconnect/restart. Immediately revoke & retire the active core; any
    // replacement NetworkContext will kick off re-preparation via the posted
    // NotifyDefaultContextAttachedIfNeeded event.
    FenceAndRetireCurrentCore(/*publish_unavailable=*/true);
    auto* transport = AccessNetworkContextTransport::Get(profile_);
    if (!transport || (!transport->HasDefaultPartitionClients() &&
                       !transport->HasRetiringClients())) {
      DrainRetainedRetiringCores();
    }
    state_observers_.Notify(/*purge_account_state=*/false);
    return;
  }
  // Replacement or newly attached NetworkContext: re-prepare when demand exists.
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  if (transport && !bound_owner_) {
    bound_owner_ =
        transport->OwnerForPartition(AccessChannelForCurrentBuild(), {});
  }
  if ((continuous_demand_ || rebind_demand_pending_ ||
       !publication_waiters_.empty() || !request_waiters_.empty()) &&
      !scheduler_.account_id().empty() &&
      scheduler_.active_node().has_value() && !preparing_ && !core_ready_) {
    StartPrepareSelectedNode();
  }
}

void AccessAccountNodeSource::OnNetworkEpochChanged() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (preparing_) {
    const bool had_waiters =
        !publication_waiters_.empty() || !request_waiters_.empty();
    FenceAndRetireCurrentCore(/*publish_unavailable=*/true);
    if ((continuous_demand_ || had_waiters) &&
        !scheduler_.account_id().empty() &&
        scheduler_.active_node().has_value()) {
      StartPrepareSelectedNode();
    }
    return;
  }
  if (!core_ready_ && !core_ &&
      scheduler_.state() ==
          aegis_access::AccountNodeSchedulerState::kAllNodesUnavailable &&
      !scheduler_.account_id().empty() &&
      (continuous_demand_ || rebind_demand_pending_ ||
       !publication_waiters_.empty() || !request_waiters_.empty())) {
    scheduler_.BeginDemandCycle();
    if (scheduler_.active_node().has_value()) {
      StartPrepareSelectedNode();
    }
    return;
  }
  if (!core_ready_ || !core_ || !bound_owner_) {
    return;
  }
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  if (!transport || transport->network_epoch() == 0) {
    return;
  }
  const auto ready = CurrentReadyEndpoint();
  if (!ready ||
      !RegisterPreparedEndpoint(*bound_owner_, transport->network_epoch(),
                                 *ready)) {
    FenceAndRetireCurrentCore(/*publish_unavailable=*/true);
    if (continuous_demand_ && scheduler_.active_node().has_value()) {
      StartPrepareSelectedNode();
    }
    return;
  }
  RunHealthProbe();
}

void AccessAccountNodeSource::ApplyCatalogSnapshot(
    aegis::link::AccountCatalogSnapshot snapshot) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  const bool had_active_demand =
      continuous_demand_ || core_ != nullptr || preparing_ ||
      !publication_waiters_.empty() || !request_waiters_.empty();
  const bool explicit_session_revoked =
      snapshot.account_id.empty() && snapshot.session_revoked;
  const auto transition = scheduler_.ApplyCatalog(
      std::move(snapshot.account_id), snapshot.generation, snapshot.loading,
      snapshot.failed, std::move(snapshot.nodes));
  ApplyTransition(transition, had_active_demand, explicit_session_revoked);
  ReconcileAndroidAutomaticRulesIfNeeded();
}

void AccessAccountNodeSource::ApplyTransition(
    const aegis_access::AccountNodeScheduleTransition& transition,
    bool had_active_demand,
    bool explicit_session_revoked) {
  base::AutoReset<bool> transition_guard(&in_transition_, true);
  using Action = aegis_access::AccountNodeScheduleAction;
  if (transition.action == Action::kIgnoreStale ||
      transition.action == Action::kKeepActive) {
    return;
  }

  const bool is_signed_out =
      transition.state == aegis_access::AccountNodeSchedulerState::kSignedOut;
  const bool purge_account_state =
      transition.purge_account_state || explicit_session_revoked;
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  const bool android_managed =
      transport && transport->IsAndroidAccountConfigManaged();
  if (purge_account_state) {
    rebind_demand_pending_ = false;
    last_published_gcsa_rules_version_.clear();
    if (android_managed) {
      if (auto* prefs = profile_->GetPrefs()) {
        if (prefs->FindPreference(aegis::prefs::kWebsiteAcceleratedSites)) {
          prefs->ClearPref(aegis::prefs::kWebsiteAcceleratedSites);
        }
        if (prefs->FindPreference(
                aegis::prefs::kWebsiteOriginalConnectionSites)) {
          prefs->ClearPref(aegis::prefs::kWebsiteOriginalConnectionSites);
        }
      }
    }
#if BUILDFLAG(IS_ANDROID)
    if (!transition.account_switched) {
      continuous_demand_ =
          AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
              profile_);
    }
#endif
  }
#if BUILDFLAG(IS_ANDROID)
  if (!is_signed_out &&
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile_)) {
    continuous_demand_ = true;
  }
#endif

  const bool keep_fail_closed_fence =
      !is_signed_out ||
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile_);
  if (transition.fence_before_stop || transition.retire_active_core) {
    FenceAndRetireCurrentCore(
        /*publish_unavailable=*/keep_fail_closed_fence,
        /*clear_loopback_subscription=*/!keep_fail_closed_fence);
  } else if (android_managed && is_signed_out && purge_account_state) {
    // Only reconcile or lift the Android startup fence after an explicit
    // sign-out or verified 401/403/invalid session revocation — never on the
    // initial cold-start empty snapshot while /api/v1/auth/session is pending,
    // and never overriding macOS AccessWebsiteAccelerationController ownership.
    transport->ClearOrFenceAccountLoopbackWithAck(
        /*publish_unavailable=*/keep_fail_closed_fence, base::DoNothing());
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
      state_observers_.Notify(purge_account_state);
      return;
    }
    SettleAllWaiters({.error = std::move(reason)}, /*request_ready=*/false);
    state_observers_.Notify(purge_account_state);
    return;
  }

  state_observers_.Notify(purge_account_state);

  if (continuous_demand_ || had_active_demand ||
      !publication_waiters_.empty() || !request_waiters_.empty()) {
    StartPrepareSelectedNode();
  }
}

void AccessAccountNodeSource::ReconcileAndroidAutomaticRulesIfNeeded() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  if (!transport || !transport->IsAndroidAccountConfigManaged() ||
      scheduler_.account_id().empty()) {
    return;
  }
  const auto gcsa = aegis::link::GetAccountGcsaRulesSnapshot(profile_);
  const std::string gcsa_version = gcsa ? gcsa->version : std::string();
  const bool has_intent =
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile_);
  if (has_intent) {
    continuous_demand_ = true;
    if (!core_ready_) {
      // Ensure fail-closed fence is active whenever protection intent activates
      // (including cached GCSA rules restored during kWaitingForCatalog).
      transport->EnsureAndroidAccountFenceIfNeeded();
    }
    if (!core_ready_ && !preparing_ && scheduler_.active_node().has_value()) {
      StartPrepareSelectedNode();
      return;
    }
  }
  if (core_ready_ && bound_owner_ && active_port_ > 1 &&
      !active_username_.empty() && !active_password_.empty() &&
      gcsa_version != last_published_gcsa_rules_version_) {
    std::string auth_header = FormatAuthorizationHeader(
        net::AuthCredentials(active_username_, active_password_));
    if (!auth_header.empty()) {
      last_published_gcsa_rules_version_ = gcsa_version;
      transport->PublishAccountLoopbackRegistrationWithAck(
          *bound_owner_, active_port_, auth_header, base::DoNothing());
      CleanseSecretString(auth_header);
    }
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
    bool publish_unavailable,
    bool clear_loopback_subscription,
    base::OnceCallback<void(bool)> on_ack) {
  ++core_attempt_id_;
  CancelPendingSeamlessRenewal();
  lease_renewal_timer_.Stop();
  health_timer_.Stop();
  lease_renewal_boottime_deadline_ = base::TimeDelta();
  lease_expiry_boottime_deadline_ = base::TimeDelta();
  preparing_ = false;
  core_ready_ = false;
  health_probe_in_flight_ = false;
  android_config_republish_pending_ = false;
  auto republish_callbacks = std::move(android_republish_waiters_);
  android_republish_waiters_.clear();
  for (auto& callback : republish_callbacks) {
    std::move(callback).Run(false);
  }

  auto verify_callbacks = std::move(verify_waiters_);
  verify_waiters_.clear();
  for (auto& callback : verify_callbacks) {
    std::move(callback).Run(
        {.error = "The active account proxy node was retired."});
  }

  auto* transport =
      destroying_ ? nullptr : AccessNetworkContextTransport::Get(profile_);
  if (!active_registration_id_.empty() && bound_owner_ && transport) {
    transport->ForgetPreparedProxy(
        *bound_owner_,
        std::string(aegis_access::kAccountManagedProxyGroupId),
        active_registration_id_);
  }
  active_registration_id_.clear();
  if (clear_loopback_subscription) {
    last_published_gcsa_rules_version_.clear();
  }
  active_port_ = 0;
  CleanseSecretU16String(active_username_);
  CleanseSecretU16String(active_password_);
  active_selection_generation_ = 0;

  const bool fence_loopback =
      publish_unavailable && !clear_loopback_subscription;
  std::unique_ptr<CoreAdapter> retiring = std::move(core_);
  std::unique_ptr<aegis_access::AndroidLoopbackLeaseController> retiring_lease =
      std::move(lease_controller_);
  if (!retiring) {
    if (transport && clear_loopback_subscription) {
#if BUILDFLAG(IS_ANDROID)
      transport->ClearOrFenceAccountLoopbackWithAck(
          false, on_ack ? std::move(on_ack) : base::DoNothing());
      return;
#endif
    } else if (transport && publish_unavailable && bound_owner_) {
      PublishCurrentPolicyIfPresent(*bound_owner_, base::DoNothing());
#if BUILDFLAG(IS_ANDROID)
      transport->ClearOrFenceAccountLoopbackWithAck(
          true, on_ack ? std::move(on_ack) : base::DoNothing());
      return;
#endif
    }
    if (on_ack) {
      std::move(on_ack).Run(true);
    }
    return;
  }

  retiring->SetStoppedCallback(base::DoNothing());
  if (retiring->RequiresPostRegistrationActivation()) {
    // Stage 4a: Immediately wipe credentials and abort streams while retaining
    // the bound 127.0.0.1 listener port until NetworkService confirms removal.
    retiring->RevokeForwarding();
    const bool has_clients =
        transport && transport->HasDefaultPartitionClients();
    const bool network_holds_port =
        retiring_lease
            ? (retiring_lease->network_service_holds_port() || has_clients)
            : has_clients;
    if (retiring_lease) {
      retiring_lease->BeginRevocation(network_holds_port);
    }
    if (!destroying_ && transport && has_clients && retiring_lease &&
        retiring_lease->network_service_holds_port()) {
      transport->ClearOrFenceAccountLoopbackWithAck(
          fence_loopback,
          base::BindOnce(
              &AccessAccountNodeSource::DestroyRetiringCoreAfterRemovalAck,
              weak_factory_.GetWeakPtr(), std::move(retiring),
              std::move(retiring_lease), fence_loopback, std::move(on_ack)));
      return;
    }
    if (!destroying_ && transport) {
      transport->ClearOrFenceAccountLoopbackWithAck(
          fence_loopback, on_ack ? std::move(on_ack) : base::DoNothing());
    } else if (on_ack) {
      std::move(on_ack).Run(true);
    }
    if (retiring_lease) {
      retiring_lease->ConfirmNetworkServicePortRemoved();
      retiring_lease->MarkDestroyed();
    }
    CoreAdapter* raw = retiring.get();
    raw->Stop(base::BindOnce([](std::unique_ptr<CoreAdapter>) {},
                             std::move(retiring)));
    return;
  }

  if (publish_unavailable && transport && bound_owner_) {
    PublishCurrentPolicyIfPresent(
        *bound_owner_, on_ack ? std::move(on_ack) : base::DoNothing());
    return;
  }
  if (on_ack) {
    std::move(on_ack).Run(true);
  }
}

void AccessAccountNodeSource::CancelPendingSeamlessRenewal() {
  ++renewal_attempt_id_;
  const bool was_published = renewal_published_to_network_;
  renewal_published_to_network_ = false;
  std::unique_ptr<CoreAdapter> standby = std::move(renewal_core_);
  std::unique_ptr<aegis_access::AndroidLoopbackLeaseController> standby_lease =
      std::move(renewal_lease_controller_);
  if (!standby) {
    return;
  }
  standby->SetStoppedCallback(base::DoNothing());
  standby->RevokeForwarding();
  auto* transport =
      destroying_ ? nullptr : AccessNetworkContextTransport::Get(profile_);
  const bool live_contexts_remain =
      transport && (transport->HasDefaultPartitionClients() ||
                    transport->HasRetiringClients());
  if (was_published && !destroying_ && live_contexts_remain) {
    if (standby_lease) {
      standby_lease->BeginRevocation(/*network_holds_port=*/true);
    }
    retained_retiring_cores_.emplace_back(std::move(standby),
                                          std::move(standby_lease));
    return;
  }
  if (standby_lease) {
    standby_lease->BeginRevocation(/*network_holds_port=*/false);
    standby_lease->ConfirmNetworkServicePortRemoved();
    standby_lease->MarkDestroyed();
  }
  CoreAdapter* raw = standby.get();
  raw->Stop(
      base::BindOnce([](std::unique_ptr<CoreAdapter>) {}, std::move(standby)));
}

void AccessAccountNodeSource::DrainRetainedRetiringCores() {
  auto parked = std::move(retained_retiring_cores_);
  retained_retiring_cores_.clear();
  for (auto& entry : parked) {
    if (entry.lease) {
      entry.lease->ConfirmNetworkServicePortRemoved();
      entry.lease->MarkDestroyed();
    }
    if (entry.core) {
      CoreAdapter* raw = entry.core.get();
      raw->Stop(base::BindOnce([](std::unique_ptr<CoreAdapter>) {},
                               std::move(entry.core)));
    }
  }
}

void AccessAccountNodeSource::OnRetainedCoresRemovalAck(bool acked) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  retained_removal_retry_in_flight_ = false;
  auto* transport =
      destroying_ ? nullptr : AccessNetworkContextTransport::Get(profile_);
  const bool live_contexts_remain =
      transport && (transport->HasDefaultPartitionClients() ||
                    transport->HasRetiringClients());
  if (acked || destroying_ || !live_contexts_remain) {
    DrainRetainedRetiringCores();
  }
}

// static
void AccessAccountNodeSource::DestroyRetiringCoreAfterRemovalAck(
    base::WeakPtr<AccessAccountNodeSource> self,
    std::unique_ptr<CoreAdapter> retiring,
    std::unique_ptr<aegis_access::AndroidLoopbackLeaseController> lease,
    bool fence_loopback,
    base::OnceCallback<void(bool)> on_ack,
    bool acked) {
  auto* transport = (self && !self->destroying_)
                        ? AccessNetworkContextTransport::Get(self->profile_)
                        : nullptr;
  const bool live_contexts_remain =
      transport && (transport->HasDefaultPartitionClients() ||
                    transport->HasRetiringClients());
  if (!acked && self && !self->destroying_ && live_contexts_remain) {
    // Do not release the bound 127.0.0.1:<port> socket when removal ACK failed
    // while live NetworkContexts may still hold the port; keep the revoked core
    // parked until a subsequent config update ACKs or all contexts disconnect.
    self->retained_retiring_cores_.emplace_back(std::move(retiring),
                                                std::move(lease));
    if (transport->HasDefaultPartitionClients() && !self->preparing_ &&
        !self->core_ready_ && !self->retained_removal_retry_in_flight_) {
      self->retained_removal_retry_in_flight_ = true;
      transport->ClearOrFenceAccountLoopbackWithAck(
          fence_loopback,
          base::BindOnce(&AccessAccountNodeSource::OnRetainedCoresRemovalAck,
                         self));
    }
    if (on_ack) {
      std::move(on_ack).Run(false);
    }
    return;
  }
  if (lease) {
    lease->ConfirmNetworkServicePortRemoved();
    lease->MarkDestroyed();
  }
  if (retiring) {
    CoreAdapter* raw = retiring.get();
    raw->Stop(base::BindOnce([](std::unique_ptr<CoreAdapter>) {},
                             std::move(retiring)));
  }
  if (self && (acked || self->destroying_ || !live_contexts_remain)) {
    self->DrainRetainedRetiringCores();
  }
  if (on_ack) {
    std::move(on_ack).Run(acked);
  }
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

  ReconcileLeaseAfterSuspendOrClockAdvance();

  if (core_ready_ && !active_registration_id_.empty() &&
      !active_username_.empty() && !active_password_.empty() &&
      active_port_ != 0) {
    const auto endpoint = transport->PreparedProxyForGroup(
        owner, std::string(aegis_access::kAccountManagedProxyGroupId));
    const net::AuthCredentials current_creds(active_username_,
                                             active_password_);
#if BUILDFLAG(IS_ANDROID)
    if (endpoint && endpoint->registration_id == active_registration_id_ &&
        endpoint->generations.network_epoch == transport->network_epoch()) {
      AccessLocalCoreReady ready;
      ready.ready = true;
      ready.port = active_port_;
      ready.registration_id = active_registration_id_;
      ready.local_credentials = current_creds;
      ready.transport = aegis_access::RegisteredProxyTransport::kHttp;
      std::move(completion).Run(std::move(ready));
      return;
    }
    if (RegisterPreparedEndpoint(
            owner, transport->network_epoch(),
            {.ready = true,
             .port = active_port_,
             .registration_id = active_registration_id_,
             .local_credentials = current_creds,
             .transport = aegis_access::RegisteredProxyTransport::kHttp})) {
      std::move(completion)
          .Run({.ready = true,
                .port = active_port_,
                .registration_id = active_registration_id_,
                .local_credentials = current_creds,
                .transport = aegis_access::RegisteredProxyTransport::kHttp});
      return;
    }
#else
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
      ready.local_credentials = current_creds;
      ready.transport = aegis_access::RegisteredProxyTransport::kHttp;
      std::move(completion).Run(std::move(ready));
      return;
    }
    if (RegisterPreparedEndpoint(
            owner, transport->network_epoch(),
            {.ready = true,
             .port = active_port_,
             .registration_id = active_registration_id_,
             .local_credentials = current_creds,
             .transport = aegis_access::RegisteredProxyTransport::kHttp})) {
      std::move(completion)
          .Run({.ready = true,
                .port = active_port_,
                .registration_id = active_registration_id_,
                .local_credentials = current_creds,
                .transport = aegis_access::RegisteredProxyTransport::kHttp});
      return;
    }
#endif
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

  ReconcileLeaseAfterSuspendOrClockAdvance();

#if BUILDFLAG(IS_ANDROID)
  if (core_ready_ && !active_registration_id_.empty()) {
    const auto endpoint = transport->PreparedProxyForGroup(
        owner, std::string(aegis_access::kAccountManagedProxyGroupId));
    if (endpoint && endpoint->registration_id == active_registration_id_ &&
        endpoint->generations.network_epoch == transport->network_epoch()) {
      std::move(completion).Run(true);
      return;
    }
  }
#else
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
    if (!active_username_.empty() && !active_password_.empty() &&
        active_port_ != 0 &&
        RegisterPreparedEndpoint(
            owner, transport->network_epoch(),
            {.ready = true,
             .port = active_port_,
             .registration_id = active_registration_id_,
             .local_credentials =
                 net::AuthCredentials(active_username_, active_password_),
             .transport = aegis_access::RegisteredProxyTransport::kHttp})) {
      request_waiters_.push_back(std::move(completion));
      PublishCurrentPolicyIfPresent(
          owner,
          base::BindOnce(&AccessAccountNodeSource::OnRequestPolicyPublished,
                         weak_factory_.GetWeakPtr(),
                         scheduler_.schedule_epoch(), core_attempt_id_, owner));
      return;
    }
  }
#endif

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
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  if (!bound_owner_ && transport) {
    bound_owner_ =
        transport->OwnerForPartition(AccessChannelForCurrentBuild(), {});
  }
  if (!bound_owner_) {
    SettleAllWaiters({.error = "Missing Access partition owner."},
                     /*request_ready=*/false);
    return;
  }
  if (!transport || !transport->OwnsConfiguredPartition(*bound_owner_)) {
    // Wait until ConfigureNetworkContext creates the default StoragePartition.
    rebind_demand_pending_ = true;
    return;
  }
#if BUILDFLAG(IS_ANDROID)
  if (!transport->HasDefaultPartitionClients()) {
    // Wait until the default StoragePartition attaches a live NetworkContext
    // client before allocating or activating a loopback core.
    rebind_demand_pending_ = true;
    return;
  }
#endif
  if (core_ || lease_controller_ || !active_registration_id_.empty()) {
    // Never overwrite a live core without revoking forwarding and waiting for
    // NetworkService removal ACK (Stage 4a/4b).
    FenceAndRetireCurrentCore(/*publish_unavailable=*/true);
  }
  rebind_demand_pending_ = false;
  lease_renewal_timer_.Stop();
  health_timer_.Stop();
  lease_renewal_boottime_deadline_ = base::TimeDelta();
  lease_expiry_boottime_deadline_ = base::TimeDelta();
  core_ready_ = false;
  health_probe_in_flight_ = false;
  preparing_ = true;

  const uint64_t epoch = scheduler_.schedule_epoch();
  const uint64_t attempt_id = ++core_attempt_id_;
#if !BUILDFLAG(IS_ANDROID)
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
                       weak_factory_.GetWeakPtr(), epoch, attempt_id));
    return;
  }
#endif
  LaunchSelectedNodeCore(epoch, attempt_id);
}

void AccessAccountNodeSource::OnCoordinatorRestoredForPrepare(
    uint64_t epoch,
    uint64_t attempt_id,
    bool restored) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (epoch != scheduler_.schedule_epoch() || attempt_id != core_attempt_id_ ||
      !preparing_) {
    return;
  }
  if (!restored || !scheduler_.active_node().has_value()) {
    preparing_ = false;
    SettleAllWaiters({.error = "Access rule startup restoration failed."},
                     /*request_ready=*/false);
    state_observers_.Notify(/*purge_account_state=*/false);
    return;
  }
  LaunchSelectedNodeCore(epoch, attempt_id);
}

void AccessAccountNodeSource::LaunchSelectedNodeCore(uint64_t epoch,
                                                     uint64_t attempt_id) {
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  const uint64_t prep_network_epoch =
      transport ? transport->network_epoch() : 0;
  if (prep_network_epoch == 0) {
    preparing_ = false;
    const auto next = scheduler_.RecordCoreExitOrPrepareFailure(epoch);
    ApplyTransition(next, /*had_active_demand=*/true);
    return;
  }
  const std::string outbound_json = scheduler_.active_node()->outbound_json;
  core_ = core_factory_.Run(log_store_, outbound_json);
  if (!core_) {
    preparing_ = false;
    const auto next = scheduler_.RecordCoreExitOrPrepareFailure(epoch);
    ApplyTransition(next, /*had_active_demand=*/true);
    return;
  }
  if (core_->RequiresPostRegistrationActivation() &&
      (!transport || !transport->HasDefaultPartitionClients())) {
    core_.reset();
    preparing_ = false;
    rebind_demand_pending_ = true;
    return;
  }
  core_->SetStoppedCallback(base::BindRepeating(
      &AccessAccountNodeSource::OnCoreUnexpectedStopped,
      weak_factory_.GetWeakPtr(), epoch, attempt_id));
  core_->Prepare(base::BindOnce(&AccessAccountNodeSource::OnCorePrepared,
                                weak_factory_.GetWeakPtr(), epoch, attempt_id,
                                prep_network_epoch));
}

void AccessAccountNodeSource::OnCorePrepared(uint64_t epoch,
                                             uint64_t attempt_id,
                                             uint64_t prep_network_epoch,
                                             AccessLocalCoreReady result) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (epoch != scheduler_.schedule_epoch() || attempt_id != core_attempt_id_ ||
      !preparing_ || !core_) {
    result.local_credentials.reset();
    return;
  }
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  if (!result.ready || !result.local_credentials.has_value() ||
      result.port == 0 || result.registration_id.empty() || !bound_owner_ ||
      !transport || transport->network_epoch() != prep_network_epoch ||
      !RegisterPreparedEndpoint(*bound_owner_, prep_network_epoch, result)) {
    result.local_credentials.reset();
    FenceAndRetireCurrentCore(/*publish_unavailable=*/true);
    const auto next = scheduler_.RecordCoreExitOrPrepareFailure(epoch);
    ApplyTransition(next, /*had_active_demand=*/true);
    return;
  }

  if (!core_->RequiresPostRegistrationActivation()) {
    preparing_ = false;
    CompleteCoreReady(epoch, attempt_id, std::move(result));
    return;
  }

  auto* identity = AccessIdentityGenerationSource::Get(profile_);
  const uint64_t id_gen = identity ? identity->identity_generation() : 1;
  auto lease = std::make_unique<aegis_access::AndroidLoopbackLeaseController>();
  std::string user = base::UTF16ToUTF8(result.local_credentials->username());
  std::string pass = base::UTF16ToUTF8(result.local_credentials->password());
  const bool reserved = lease->BeginPausedReservation(
      {.registration_id = result.registration_id,
       .port = result.port,
       .schedule_epoch = epoch,
       .identity_generation = id_gen,
       .selection_generation = active_selection_generation_,
       .network_epoch = prep_network_epoch},
      user, pass);
  CleanseSecretString(user);
  CleanseSecretString(pass);
  if (!reserved) {
    result.local_credentials.reset();
    FenceAndRetireCurrentCore(/*publish_unavailable=*/true);
    const auto next = scheduler_.RecordCoreExitOrPrepareFailure(epoch);
    ApplyTransition(next, /*had_active_demand=*/true);
    return;
  }
  lease_controller_ = std::move(lease);
  active_registration_id_ = result.registration_id;
  active_port_ = result.port;
  CleanseSecretU16String(active_username_);
  CleanseSecretU16String(active_password_);
  active_username_ = result.local_credentials->username();
  active_password_ = result.local_credentials->password();

  std::string auth_header =
      FormatAuthorizationHeader(*result.local_credentials);
  const auto gcsa = aegis::link::GetAccountGcsaRulesSnapshot(profile_);
  last_published_gcsa_rules_version_ = gcsa ? gcsa->version : std::string();
  const bool attached = transport->HasDefaultPartitionClients();
  const uint16_t port = result.port;
  transport->PublishAccountLoopbackRegistrationWithAck(
      *bound_owner_, port, auth_header,
      base::BindOnce(
          &AccessAccountNodeSource::OnLoopbackRegisteredWithNetworkService,
          weak_factory_.GetWeakPtr(), epoch, attempt_id, prep_network_epoch,
          std::move(result), attached));
  CleanseSecretString(auth_header);
}

void AccessAccountNodeSource::OnLoopbackRegisteredWithNetworkService(
    uint64_t epoch,
    uint64_t attempt_id,
    uint64_t prep_network_epoch,
    AccessLocalCoreReady result,
    bool network_context_attached,
    bool accepted) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (destroying_ || epoch != scheduler_.schedule_epoch() ||
      attempt_id != core_attempt_id_ || !core_ || !lease_controller_) {
    result.local_credentials.reset();
    return;
  }
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  auto* identity = AccessIdentityGenerationSource::Get(profile_);
  const uint64_t id_gen = identity ? identity->identity_generation() : 1;
  const uint64_t net_epoch = transport ? transport->network_epoch() : 0;
  const bool attached_now =
      network_context_attached &&
      (transport && transport->HasDefaultPartitionClients());
  if (!attached_now) {
    // The local NetworkContext detached before ACKing registration; defer
    // rebind until the replacement context attaches rather than penalizing the
    // upstream proxy node.
    result.local_credentials.reset();
    rebind_demand_pending_ = true;
    FenceAndRetireCurrentCore(/*publish_unavailable=*/true);
    return;
  }
  const bool registered =
      accepted &&
      lease_controller_->RecordNetworkServiceRegistered(
          epoch, id_gen, active_selection_generation_, net_epoch, attached_now);
  if (!registered || net_epoch != prep_network_epoch) {
    result.local_credentials.reset();
    FenceAndRetireCurrentCore(/*publish_unavailable=*/true);
    const auto next = scheduler_.RecordCoreExitOrPrepareFailure(epoch);
    ApplyTransition(next, /*had_active_demand=*/true);
    return;
  }
  // Every live default NetworkContext just ACKed replacing any prior port with
  // this core's port, so any previously parked retiring cores can safely stop.
  DrainRetainedRetiringCores();
  core_->Activate(
      loopback_lease_duration_,
      base::BindOnce(&AccessAccountNodeSource::OnCoreActivated,
                     weak_factory_.GetWeakPtr(), epoch, attempt_id,
                     prep_network_epoch, std::move(result)));
}

void AccessAccountNodeSource::OnCoreActivated(uint64_t epoch,
                                              uint64_t attempt_id,
                                              uint64_t prep_network_epoch,
                                              AccessLocalCoreReady result,
                                              bool activated) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (destroying_ || epoch != scheduler_.schedule_epoch() ||
      attempt_id != core_attempt_id_ || !core_ || !lease_controller_) {
    result.local_credentials.reset();
    return;
  }
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  const int64_t raw_ms = loopback_lease_duration_.InMilliseconds();
  const uint32_t clamped_ms = static_cast<uint32_t>(std::clamp<int64_t>(
      raw_ms, 1, std::numeric_limits<uint32_t>::max()));
  if (!activated || !transport ||
      transport->network_epoch() != prep_network_epoch ||
      !lease_controller_->CompleteActivation(clamped_ms)) {
    result.local_credentials.reset();
    FenceAndRetireCurrentCore(/*publish_unavailable=*/true);
    const auto next = scheduler_.RecordCoreExitOrPrepareFailure(epoch);
    ApplyTransition(next, /*had_active_demand=*/true);
    return;
  }
  preparing_ = false;
  const base::TimeDelta now_boot = CurrentBootTime();
  const base::TimeDelta renewal_delay =
      ComputeLeaseRenewalDelay(loopback_lease_duration_);
  lease_renewal_boottime_deadline_ = now_boot + renewal_delay;
  lease_expiry_boottime_deadline_ = now_boot + loopback_lease_duration_;
  lease_renewal_timer_.Start(
      FROM_HERE, renewal_delay,
      base::BindOnce(&AccessAccountNodeSource::OnLeaseRenewalDue,
                     weak_factory_.GetWeakPtr()));
  CompleteCoreReady(epoch, attempt_id, std::move(result));
}

void AccessAccountNodeSource::CompleteCoreReady(uint64_t epoch,
                                                uint64_t attempt_id,
                                                AccessLocalCoreReady result) {
  const auto weak_self = weak_factory_.GetWeakPtr();
  active_registration_id_ = result.registration_id;
  active_port_ = result.port;
  CleanseSecretU16String(active_username_);
  CleanseSecretU16String(active_password_);
  if (result.local_credentials.has_value()) {
    active_username_ = result.local_credentials->username();
    active_password_ = result.local_credentials->password();
  }
  core_ready_ = scheduler_.RecordProbeSuccess(epoch);
  ScheduleHealthProbe(steady_health_interval_);
  state_observers_.Notify(/*purge_account_state=*/false);
  if (!weak_self || destroying_ || epoch != scheduler_.schedule_epoch() ||
      attempt_id != core_attempt_id_) {
    return;
  }

  auto pub_callbacks = std::move(publication_waiters_);
  publication_waiters_.clear();
  for (auto& callback : pub_callbacks) {
    std::move(callback).Run(result);
  }
  if (!weak_self || destroying_ || epoch != scheduler_.schedule_epoch() ||
      attempt_id != core_attempt_id_) {
    return;
  }

  if (core_ && core_->RequiresPostRegistrationActivation()) {
#if BUILDFLAG(IS_ANDROID)
    if (android_config_republish_pending_) {
      android_config_republish_pending_ = false;
      auto republish_callbacks = std::move(android_republish_waiters_);
      android_republish_waiters_.clear();
      for (auto& cb : request_waiters_) {
        republish_callbacks.push_back(std::move(cb));
      }
      request_waiters_.clear();
      ReconcileAndroidSiteAndModeConfig(
          /*enterprise_proxy_managed=*/false,
          base::BindOnce(
              [](std::vector<base::OnceCallback<void(bool)>> callbacks,
                 bool accepted) {
                for (auto& cb : callbacks) {
                  std::move(cb).Run(accepted);
                }
              },
              std::move(republish_callbacks)));
      return;
    }
#endif
    auto req_callbacks = std::move(request_waiters_);
    request_waiters_.clear();
    for (auto& callback : req_callbacks) {
      std::move(callback).Run(core_ready_);
    }
    return;
  }

  if (!bound_owner_) {
    return;
  }
  if (!request_waiters_.empty()) {
    PublishCurrentPolicyIfPresent(
        *bound_owner_,
        base::BindOnce(&AccessAccountNodeSource::OnRequestPolicyPublished,
                       weak_factory_.GetWeakPtr(), epoch, attempt_id,
                       *bound_owner_));
  } else {
    // Also refresh any already-published private policy referencing the group
    // (for example, after background failover or node rotation).
    PublishCurrentPolicyIfPresent(*bound_owner_, base::DoNothing());
  }
}

void AccessAccountNodeSource::OnLeaseRenewalDue() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!core_ready_ || !core_ || !scheduler_.active_node().has_value()) {
    return;
  }
  const bool hard_expired =
      !lease_expiry_boottime_deadline_.is_zero() &&
      CurrentBootTime() >= lease_expiry_boottime_deadline_;
  if (!hard_expired && core_->RequiresPostRegistrationActivation()) {
    StartSeamlessLeaseRenewal();
    return;
  }
  RenewActiveNodeAfterHardExpiry();
}

void AccessAccountNodeSource::RenewActiveNodeAfterHardExpiry() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (!scheduler_.active_node().has_value()) {
    return;
  }
  FenceAndRetireCurrentCore(/*publish_unavailable=*/true);
  StartPrepareSelectedNode();
}

void AccessAccountNodeSource::StartSeamlessLeaseRenewal() {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (destroying_ || !core_ready_ || !core_ ||
      !core_->RequiresPostRegistrationActivation() ||
      !scheduler_.active_node().has_value() || renewal_core_ || preparing_) {
    return;
  }
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  if (!bound_owner_ || !transport ||
      !transport->OwnsConfiguredPartition(*bound_owner_) ||
      !transport->HasDefaultPartitionClients()) {
    return;
  }
  const uint64_t epoch = scheduler_.schedule_epoch();
  const uint64_t active_attempt_id = core_attempt_id_;
  const uint64_t renewal_id = ++renewal_attempt_id_;
  const uint64_t prep_network_epoch = transport->network_epoch();
  renewal_published_to_network_ = false;
  renewal_core_ =
      core_factory_.Run(log_store_, scheduler_.active_node()->outbound_json);
  if (!renewal_core_ || !renewal_core_->RequiresPostRegistrationActivation()) {
    CancelPendingSeamlessRenewal();
    return;
  }
  // Prepare the standby core in the background while the active core keeps
  // serving traffic without fencing to 127.0.0.1:1.
  renewal_core_->Prepare(base::BindOnce(
      &AccessAccountNodeSource::OnRenewalCorePrepared,
      weak_factory_.GetWeakPtr(), epoch, active_attempt_id, renewal_id,
      prep_network_epoch));
}

void AccessAccountNodeSource::OnRenewalCorePrepared(
    uint64_t epoch,
    uint64_t active_attempt_id,
    uint64_t renewal_id,
    uint64_t prep_network_epoch,
    AccessLocalCoreReady result) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (destroying_ || epoch != scheduler_.schedule_epoch() ||
      active_attempt_id != core_attempt_id_ ||
      renewal_id != renewal_attempt_id_ || !renewal_core_ || !core_ ||
      !core_ready_) {
    result.local_credentials.reset();
    return;
  }
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  uint64_t renewal_selection_generation = 0;
  const bool can_register =
      result.ready && result.local_credentials.has_value() &&
      result.port > 1 && !result.registration_id.empty() && bound_owner_ &&
      transport && transport->network_epoch() == prep_network_epoch &&
      transport->HasDefaultPartitionClients() &&
      RegisterPreparedEndpoint(*bound_owner_, prep_network_epoch, result,
                               &renewal_selection_generation);
  if (!can_register) {
    result.local_credentials.reset();
    CancelPendingSeamlessRenewal();
    if (!lease_expiry_boottime_deadline_.is_zero() &&
        CurrentBootTime() >= lease_expiry_boottime_deadline_) {
      RenewActiveNodeAfterHardExpiry();
    } else if (core_ready_) {
      lease_renewal_timer_.Start(
          FROM_HERE, retry_health_interval_,
          base::BindOnce(&AccessAccountNodeSource::OnLeaseRenewalDue,
                         weak_factory_.GetWeakPtr()));
    }
    return;
  }

  auto* identity = AccessIdentityGenerationSource::Get(profile_);
  const uint64_t id_gen = identity ? identity->identity_generation() : 1;
  auto lease = std::make_unique<aegis_access::AndroidLoopbackLeaseController>();
  std::string user = base::UTF16ToUTF8(result.local_credentials->username());
  std::string pass = base::UTF16ToUTF8(result.local_credentials->password());
  const bool reserved = lease->BeginPausedReservation(
      {.registration_id = result.registration_id,
       .port = result.port,
       .schedule_epoch = epoch,
       .identity_generation = id_gen,
       .selection_generation = renewal_selection_generation,
       .network_epoch = prep_network_epoch},
      user, pass);
  CleanseSecretString(user);
  CleanseSecretString(pass);
  if (!reserved) {
    result.local_credentials.reset();
    CancelPendingSeamlessRenewal();
    if (const auto current = CurrentReadyEndpoint(); current && bound_owner_) {
      RegisterPreparedEndpoint(*bound_owner_, transport->network_epoch(),
                               *current);
    }
    if (!lease_expiry_boottime_deadline_.is_zero() &&
        CurrentBootTime() >= lease_expiry_boottime_deadline_) {
      RenewActiveNodeAfterHardExpiry();
    }
    return;
  }
  renewal_lease_controller_ = std::move(lease);
  renewal_published_to_network_ = true;

  std::string auth_header =
      FormatAuthorizationHeader(*result.local_credentials);
  const auto gcsa = aegis::link::GetAccountGcsaRulesSnapshot(profile_);
  last_published_gcsa_rules_version_ = gcsa ? gcsa->version : std::string();
  const bool attached = transport->HasDefaultPartitionClients();
  const uint16_t port = result.port;
  // Single atomic NetworkService cutover from old port -> standby port.
  transport->PublishAccountLoopbackRegistrationWithAck(
      *bound_owner_, port, auth_header,
      base::BindOnce(&AccessAccountNodeSource::OnRenewalLoopbackRegistered,
                     weak_factory_.GetWeakPtr(), epoch, active_attempt_id,
                     renewal_id, prep_network_epoch,
                     renewal_selection_generation, std::move(result),
                     attached));
  CleanseSecretString(auth_header);
}

void AccessAccountNodeSource::OnRenewalLoopbackRegistered(
    uint64_t epoch,
    uint64_t active_attempt_id,
    uint64_t renewal_id,
    uint64_t prep_network_epoch,
    uint64_t renewal_selection_generation,
    AccessLocalCoreReady result,
    bool network_context_attached,
    bool accepted) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (destroying_ || epoch != scheduler_.schedule_epoch() ||
      active_attempt_id != core_attempt_id_ ||
      renewal_id != renewal_attempt_id_ || !renewal_core_ ||
      !renewal_lease_controller_) {
    result.local_credentials.reset();
    return;
  }
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  auto* identity = AccessIdentityGenerationSource::Get(profile_);
  const uint64_t id_gen = identity ? identity->identity_generation() : 1;
  const uint64_t net_epoch = transport ? transport->network_epoch() : 0;
  const bool attached_now =
      network_context_attached &&
      (transport && transport->HasDefaultPartitionClients());
  if (!attached_now) {
    result.local_credentials.reset();
    rebind_demand_pending_ = true;
    FenceAndRetireCurrentCore(/*publish_unavailable=*/true);
    return;
  }
  const bool registered =
      accepted &&
      renewal_lease_controller_->RecordNetworkServiceRegistered(
          epoch, id_gen, renewal_selection_generation, net_epoch, attached_now);
  if (!registered || net_epoch != prep_network_epoch) {
    result.local_credentials.reset();
    // Cutover did not cleanly ACK; fall back safely to hard fail-closed renewal
    // (which fences NetworkService and parks the standby core until removal).
    RenewActiveNodeAfterHardExpiry();
    return;
  }

  // NetworkService has ACKed switching from the old port to the standby core's
  // port. Promote the standby core, activate it immediately, and retire the
  // old core without any 127.0.0.1:1 fence outage.
  DrainRetainedRetiringCores();
  std::unique_ptr<CoreAdapter> old_core = std::move(core_);
  std::unique_ptr<aegis_access::AndroidLoopbackLeaseController> old_lease =
      std::move(lease_controller_);

  const uint64_t new_attempt_id = ++core_attempt_id_;
  health_timer_.Stop();
  health_probe_in_flight_ = false;
  lease_renewal_timer_.Stop();
  core_ready_ = false;
  preparing_ = true;

  core_ = std::move(renewal_core_);
  lease_controller_ = std::move(renewal_lease_controller_);
  renewal_published_to_network_ = false;
  active_registration_id_ = result.registration_id;
  active_port_ = result.port;
  active_selection_generation_ = renewal_selection_generation;
  CleanseSecretU16String(active_username_);
  CleanseSecretU16String(active_password_);
  if (result.local_credentials.has_value()) {
    active_username_ = result.local_credentials->username();
    active_password_ = result.local_credentials->password();
  }
  core_->SetStoppedCallback(base::BindRepeating(
      &AccessAccountNodeSource::OnCoreUnexpectedStopped,
      weak_factory_.GetWeakPtr(), epoch, new_attempt_id));

  if (old_core) {
    old_core->SetStoppedCallback(base::DoNothing());
    old_core->RevokeForwarding();
    if (old_lease) {
      old_lease->BeginRevocation(/*network_holds_port=*/true);
      old_lease->ConfirmNetworkServicePortRemoved();
      old_lease->MarkDestroyed();
    }
    CoreAdapter* raw_old = old_core.get();
    raw_old->Stop(base::BindOnce([](std::unique_ptr<CoreAdapter>) {},
                                 std::move(old_core)));
  }

  core_->Activate(
      loopback_lease_duration_,
      base::BindOnce(&AccessAccountNodeSource::OnCoreActivated,
                     weak_factory_.GetWeakPtr(), epoch, new_attempt_id,
                     prep_network_epoch, std::move(result)));
}

bool AccessAccountNodeSource::RegisterPreparedEndpoint(
    const aegis_access::OwnershipKey& owner,
    uint64_t prep_network_epoch,
    const AccessLocalCoreReady& result,
    uint64_t* out_selection_generation) {
  CommitAccountIdentityIfNeeded(scheduler_.account_id());
  auto* transport = AccessNetworkContextTransport::Get(profile_);
  auto* selections = AccessProxySelectionGenerationSource::GetOrCreate(profile_);
  if (!transport || !selections || !transport->OwnsConfiguredPartition(owner)) {
    return false;
  }
#if BUILDFLAG(IS_ANDROID)
  auto* identity = AccessIdentityGenerationSource::GetOrCreate(profile_);
  const uint64_t id_gen = identity ? identity->identity_generation() : 0;
  if (id_gen == 0 || prep_network_epoch == 0) {
    return false;
  }
  aegis_access::GenerationTuple common{1, id_gen, 0, prep_network_epoch, 1};
#else
  (void)prep_network_epoch;
  auto* runtime = AccessPublishedRequestRuntime::GetOrCreate(profile_);
  // Ensure AccessServiceCoordinator has initialized the profile policy snapshot
  // if not yet published; if no policy exists yet (before first site commit),
  // CaptureCommonGenerationTupleOnUiThread may still be nullopt only before
  // InitializeForProfile completes.
  const auto common_opt =
      runtime ? runtime->CaptureCommonGenerationTupleOnUiThread(owner)
              : std::nullopt;
  if (!common_opt) {
    return false;
  }
  const auto common = *common_opt;
#endif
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
  auto generations = common;
  generations.selection_generation = selected.generation;
  if (out_selection_generation) {
    *out_selection_generation = selected.generation;
  } else {
    active_selection_generation_ = selected.generation;
  }
  return selected.generation != 0 &&
         result.local_credentials.has_value() &&
         transport->RegisterAccountLoopbackEndpoint(
             {result.registration_id, group, owner, generations,
              aegis_access::RegisteredProxyTransport::kHttp, "127.0.0.1",
              result.port},
             *result.local_credentials);
}

void AccessAccountNodeSource::PublishCurrentPolicyIfPresent(
    const aegis_access::OwnershipKey& owner,
    base::OnceCallback<void(bool)> completion) {
#if BUILDFLAG(IS_ANDROID)
  (void)owner;
  std::move(completion).Run(core_ready_);
#else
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
#endif
}

void AccessAccountNodeSource::OnRequestPolicyPublished(
    uint64_t epoch,
    uint64_t attempt_id,
    aegis_access::OwnershipKey owner,
    bool accepted) {
  if (epoch != scheduler_.schedule_epoch() || attempt_id != core_attempt_id_) {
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
  android_config_republish_pending_ = false;
  auto republish_callbacks = std::move(android_republish_waiters_);
  android_republish_waiters_.clear();
  for (auto& callback : republish_callbacks) {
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
  if (ReconcileLeaseAfterSuspendOrClockAdvance()) {
    return;
  }
  if (!core_ || !core_ready_ || health_probe_in_flight_) {
    return;
  }
  health_timer_.Stop();
  health_probe_in_flight_ = true;
  health_probe_started_at_ = base::TimeTicks::Now();
  const uint64_t epoch = scheduler_.schedule_epoch();
  const uint64_t attempt_id = core_attempt_id_;
  core_->Verify(base::BindOnce(&AccessAccountNodeSource::OnHealthProbeCompleted,
                               weak_factory_.GetWeakPtr(), epoch, attempt_id));
}

void AccessAccountNodeSource::OnHealthProbeCompleted(
    uint64_t epoch,
    uint64_t attempt_id,
    AccessLocalCoreReady result) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (epoch != scheduler_.schedule_epoch() || attempt_id != core_attempt_id_) {
    result.local_credentials.reset();
    return;
  }
  health_probe_in_flight_ = false;

  const auto weak_self = weak_factory_.GetWeakPtr();
  auto waiters = std::move(verify_waiters_);
  verify_waiters_.clear();

  if (result.ready) {
    uint32_t latency_ms = 0;
    if (probe_latency_override_for_testing_.has_value()) {
      latency_ms = *probe_latency_override_for_testing_;
    } else if (!health_probe_started_at_.is_null()) {
      const int64_t elapsed_ms =
          (base::TimeTicks::Now() - health_probe_started_at_).InMilliseconds();
      latency_ms = static_cast<uint32_t>(
          std::clamp<int64_t>(elapsed_ms, 0,
                              std::numeric_limits<uint32_t>::max()));
    }
    const auto next =
        scheduler_.RecordProbeSuccessWithLatency(epoch, latency_ms);
    for (auto& waiter : waiters) {
      std::move(waiter).Run(result);
    }
    if (!weak_self || destroying_ || attempt_id != core_attempt_id_) {
      return;
    }
    if (next.action != aegis_access::AccountNodeScheduleAction::kKeepActive &&
        next.action != aegis_access::AccountNodeScheduleAction::kIgnoreStale) {
      ApplyTransition(next, /*had_active_demand=*/true);
      return;
    }
    if (epoch != scheduler_.schedule_epoch()) {
      return;
    }
    ScheduleHealthProbe(steady_health_interval_);
    return;
  }

  for (auto& waiter : waiters) {
    std::move(waiter).Run(result);
  }
  if (!weak_self || destroying_ || epoch != scheduler_.schedule_epoch() ||
      attempt_id != core_attempt_id_) {
    return;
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
    uint64_t attempt_id,
    std::string registration_id) {
  DCHECK_CURRENTLY_ON(content::BrowserThread::UI);
  if (epoch != scheduler_.schedule_epoch() || attempt_id != core_attempt_id_ ||
      registration_id != active_registration_id_) {
    return;
  }
  if (!lease_renewal_boottime_deadline_.is_zero() &&
      CurrentBootTime() >= lease_renewal_boottime_deadline_) {
    // CLOCK_BOOTTIME lease elapsed (for example across Android Doze/suspend)
    // and the active core already stopped: renew the same selected node with
    // fresh credentials instead of penalizing it as an upstream node failure.
    RenewActiveNodeAfterHardExpiry();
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

void AccessAccountNodeSource::SetLoopbackLeaseForTesting(base::TimeDelta lease) {
  loopback_lease_duration_ = lease;
}

void AccessAccountNodeSource::SetBootTimeClockForTesting(BootTimeClock clock) {
  boot_time_clock_ = std::move(clock);
}

void AccessAccountNodeSource::SetProbeLatencyOverrideForTesting(
    std::optional<uint32_t> latency_ms) {
  probe_latency_override_for_testing_ = latency_ms;
}

aegis_access::AndroidLoopbackLeaseStage
AccessAccountNodeSource::loopback_lease_stage_for_testing() const {
  return lease_controller_ ? lease_controller_->stage()
                           : aegis_access::AndroidLoopbackLeaseStage::kIdle;
}

void AccessAccountNodeSource::ApplyCatalogSnapshotForTesting(
    aegis::link::AccountCatalogSnapshot snapshot) {
  ApplyCatalogSnapshot(std::move(snapshot));
}

void AccessAccountNodeSource::TriggerHealthProbeForTesting() {
  RunHealthProbe();
}

void AccessAccountNodeSource::TriggerSuspendResumeForTesting() {
  OnResume();
}

void AccessAccountNodeSource::TriggerLeaseRenewalForTesting() {
  OnLeaseRenewalDue();
}

size_t AccessAccountNodeSource::retained_retiring_core_count_for_testing()
    const {
  return retained_retiring_cores_.size();
}

}  // namespace aegis::access
