// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_account_node_source.h"

#include <deque>
#include <memory>
#include <string>
#include <utility>
#include <vector>

#include "base/files/scoped_temp_dir.h"
#include "base/functional/bind.h"
#include "base/strings/string_number_conversions.h"
#include "base/strings/utf_string_conversions.h"
#include "base/test/test_future.h"
#include "base/types/expected.h"
#include "build/build_config.h"
#include "chrome/browser/aegis/access/access_build_channel.h"
#include "chrome/browser/aegis/access/access_identity_generation_source.h"
#include "chrome/browser/aegis/access/access_network_context_transport.h"
#include "chrome/browser/aegis/access/access_proxy_selection_generation_source.h"
#if !BUILDFLAG(IS_ANDROID)
#include "chrome/browser/aegis/access/access_published_request_runtime.h"
#include "chrome/browser/aegis/access/access_service_coordinator.h"
#endif
#include "chrome/browser/net/profile_network_context_service.h"
#include "chrome/browser/net/profile_network_context_service_factory.h"
#include "chrome/browser/ui/webui/aegis/link_portal_origin.h"
#include "chrome/common/aegis/link_account.h"
#include "chrome/common/aegis/pref_names.h"
#include "chrome/test/base/testing_profile.h"
#include "components/prefs/pref_service.h"
#include "components/proxy_config/proxy_config_dictionary.h"
#include "components/proxy_config/proxy_config_pref_names.h"
#include "components/sync_preferences/testing_pref_service_syncable.h"
#include "content/public/test/browser_task_environment.h"
#include "mojo/public/cpp/bindings/pending_remote.h"
#include "mojo/public/cpp/bindings/receiver.h"
#include "net/base/auth.h"
#include "net/base/net_errors.h"
#include "net/base/network_anonymization_key.h"
#include "net/base/network_change_notifier.h"
#include "net/base/proxy_chain.h"
#include "net/http/http_request_headers.h"
#include "net/proxy_resolution/proxy_info.h"
#include "net/proxy_resolution/proxy_retry_info.h"
#include "services/network/network_service_proxy_delegate.h"
#include "services/network/public/mojom/network_context.mojom.h"
#include "testing/gtest/include/gtest/gtest.h"
#include "url/gurl.h"

namespace aegis::access {
namespace {

aegis_access::ValidatedPortalProxyNode MakeValidatedNode(
    const std::string& id,
    const std::string& host,
    char key_fill = 'A') {
  aegis_access::PortalProxyNodeInput raw;
  raw.id = id;
  raw.name = "Region " + id + " · VLESS + REALITY + Vision";
  raw.host = host;
  raw.port = 443;
  raw.server_name = "sni.example.com";
  raw.public_key = std::string(43, key_fill);
  raw.has_short_id = true;
  raw.short_id = "0123abcd";
  raw.uuid = "550e8400-e29b-41d4-a716-446655440000";
  auto parsed = aegis_access::ValidatePortalProxyNode(raw);
  CHECK(parsed.has_value());
  return *parsed;
}

class FakeAccountCoreAdapter final
    : public AccessAccountNodeSource::CoreAdapter {
 public:
  struct SharedRecord {
    std::string outbound_json;
    std::string registration_id;
    uint16_t port = 0;
    bool prepare_should_succeed = true;
    std::deque<bool> verify_outcomes;
    bool stopped = false;
    base::RepeatingCallback<void(std::string)> stopped_callback;
  };

  explicit FakeAccountCoreAdapter(std::shared_ptr<SharedRecord> record)
      : record_(std::move(record)) {}
  ~FakeAccountCoreAdapter() override { record_->stopped = true; }

  void Prepare(
      base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
    if (!record_->prepare_should_succeed) {
      std::move(completion)
          .Run({.ready = false, .error = "Simulated prepare failure."});
      return;
    }
    std::move(completion)
        .Run({.ready = true,
              .port = record_->port,
              .registration_id = record_->registration_id,
              .local_credentials =
                  net::AuthCredentials(u"loopback-user", u"loopback-pass"),
              .transport = aegis_access::RegisteredProxyTransport::kHttp});
  }

  void Verify(
      base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
    bool ok = true;
    if (!record_->verify_outcomes.empty()) {
      ok = record_->verify_outcomes.front();
      record_->verify_outcomes.pop_front();
    }
    if (!ok) {
      std::move(completion)
          .Run({.ready = false, .error = "Simulated 204 probe failure."});
      return;
    }
    std::move(completion)
        .Run({.ready = true,
              .port = record_->port,
              .registration_id = record_->registration_id,
              .local_credentials =
                  net::AuthCredentials(u"loopback-user", u"loopback-pass"),
              .transport = aegis_access::RegisteredProxyTransport::kHttp});
  }

  void Stop(base::OnceClosure completion) override {
    record_->stopped = true;
    std::move(completion).Run();
  }

  void SetStoppedCallback(
      base::RepeatingCallback<void(std::string)> callback) override {
    record_->stopped_callback = std::move(callback);
  }

 private:
  std::shared_ptr<SharedRecord> record_;
};

class AccessAccountNodeSourceTest : public testing::Test {
 protected:
  struct StagedRecord {
    std::string outbound_json;
    std::string registration_id;
    uint16_t port = 0;
    std::string username;
    std::string password;
    bool pause_prepare = false;
    base::OnceCallback<void(AccessLocalCoreReady)> pending_prepare;
    bool prepared = false;
    bool activated = false;
    bool revoked_forwarding = false;
    bool stopped = false;
    int verify_calls = 0;
  };

  class FakeStagedAndroidCoreAdapter final
      : public AccessAccountNodeSource::CoreAdapter {
   public:
    explicit FakeStagedAndroidCoreAdapter(std::shared_ptr<StagedRecord> record)
        : record_(std::move(record)) {}
    ~FakeStagedAndroidCoreAdapter() override { record_->stopped = true; }

    bool RequiresPostRegistrationActivation() const override { return true; }

    void Prepare(
        base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
      record_->prepared = true;
      if (record_->pause_prepare) {
        record_->pending_prepare = std::move(completion);
        return;
      }
      RunReady(std::move(completion));
    }

    void RunReady(base::OnceCallback<void(AccessLocalCoreReady)> completion) {
      std::move(completion).Run(
          {.ready = true,
           .port = record_->port,
           .registration_id = record_->registration_id,
           .local_credentials = net::AuthCredentials(
               base::ASCIIToUTF16(record_->username),
               base::ASCIIToUTF16(record_->password)),
           .transport = aegis_access::RegisteredProxyTransport::kHttp});
    }

    void Activate(base::TimeDelta,
                  base::OnceCallback<void(bool)> completion) override {
      record_->activated = true;
      std::move(completion).Run(true);
    }

    void Verify(
        base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
      ++record_->verify_calls;
      RunReady(std::move(completion));
    }

    void RevokeForwarding() override { record_->revoked_forwarding = true; }

    void Stop(base::OnceClosure completion) override {
      record_->stopped = true;
      std::move(completion).Run();
    }

    void SetStoppedCallback(
        base::RepeatingCallback<void(std::string)>) override {}

   private:
    std::shared_ptr<StagedRecord> record_;
  };

  class ManualAckCustomProxyConfigClient final
      : public network::mojom::CustomProxyConfigClient {
   public:
    struct PendingUpdate {
      network::mojom::CustomProxyConfigPtr config;
      OnCustomProxyConfigUpdatedCallback callback;
    };

    explicit ManualAckCustomProxyConfigClient(
        mojo::PendingReceiver<network::mojom::CustomProxyConfigClient>
            receiver)
        : receiver_(this, std::move(receiver)) {}

    void OnCustomProxyConfigUpdated(
        network::mojom::CustomProxyConfigPtr proxy_config,
        OnCustomProxyConfigUpdatedCallback callback) override {
      updates.push_back(
          PendingUpdate{std::move(proxy_config), std::move(callback)});
    }

    void OnAegisAccessPolicyPublished(
        network::mojom::AegisAccessPolicyPublicationMetadataPtr,
        OnAegisAccessPolicyPublishedCallback callback) override {
      std::move(callback).Run(true);
    }

    void FlushNextAck() {
      ASSERT_FALSE(updates.empty());
      auto next = std::move(updates.front());
      updates.pop_front();
      std::move(next.callback).Run();
    }

    std::deque<PendingUpdate> updates;
    mojo::Receiver<network::mojom::CustomProxyConfigClient> receiver_;
  };

 public:
  std::unique_ptr<AccessAccountNodeSource::CoreAdapter> CreateCore(
      scoped_refptr<AccessCoreLogStore>,
      const std::string& outbound_json) {
    const uint16_t port = static_cast<uint16_t>(21000 + launched_.size() + 1);
    auto record = std::make_shared<FakeAccountCoreAdapter::SharedRecord>();
    record->outbound_json = outbound_json;
    record->port = port;
    record->registration_id = "reg-" + base::NumberToString(port);
    if (!next_prepare_outcomes_.empty()) {
      record->prepare_should_succeed = next_prepare_outcomes_.front();
      next_prepare_outcomes_.pop_front();
    }
    launched_.push_back(record);
    return std::make_unique<FakeAccountCoreAdapter>(std::move(record));
  }

  std::unique_ptr<AccessAccountNodeSource::CoreAdapter> CreateStagedCore(
      scoped_refptr<AccessCoreLogStore>,
      const std::string& outbound_json) {
    const size_t index = staged_launched_.size() + 1;
    const uint16_t port = static_cast<uint16_t>(22000 + index);
    auto record = std::make_shared<StagedRecord>();
    record->outbound_json = outbound_json;
    record->port = port;
    record->registration_id = "android-reg-" + base::NumberToString(port);
    record->username = "user-" + base::NumberToString(index);
    record->password = "pass-" + base::NumberToString(index);
    record->pause_prepare = pause_next_staged_prepare_;
    pause_next_staged_prepare_ = false;
    staged_launched_.push_back(record);
    return std::make_unique<FakeStagedAndroidCoreAdapter>(std::move(record));
  }

 protected:

  void SetUp() override {
    if (!CanUseAccountAccelerationForCurrentBuild()) {
      GTEST_SKIP() << "Account acceleration is disabled on Release/Stable.";
    }
    network_change_notifier_ =
        net::NetworkChangeNotifier::CreateMockIfNeeded();
    ASSERT_TRUE(temp_dir_.CreateUniqueTempDir());
    profile_ =
        TestingProfile::Builder()
            .SetPath(temp_dir_.GetPath())
            .AddTestingFactory(
                ProfileNetworkContextServiceFactory::GetInstance(),
                base::BindRepeating([](content::BrowserContext* context)
                                        -> std::unique_ptr<KeyedService> {
                  return std::make_unique<ProfileNetworkContextService>(
                      Profile::FromBrowserContext(context));
                }))
            .Build();
    ASSERT_TRUE(
        ProfileNetworkContextServiceFactory::GetForContext(profile_.get()));
    profile_->GetPrefs()->SetDict(proxy_config::prefs::kProxy,
                                  ProxyConfigDictionary::CreateDirect());
    environment_.RunUntilIdle();

    ASSERT_TRUE(AccessNetworkContextTransport::ConfigureNetworkContext(
        profile_.get(), {}, &context_params_));
    transport_ = AccessNetworkContextTransport::Get(profile_.get());
    ASSERT_TRUE(transport_);
    const auto owner =
        transport_->OwnerForPartition(AccessChannelForCurrentBuild(), {});
    ASSERT_TRUE(owner.has_value());
    owner_ = *owner;

#if !BUILDFLAG(IS_ANDROID)
    auto* coordinator = AccessServiceCoordinator::GetOrCreate(profile_.get());
    ASSERT_TRUE(coordinator);
    base::test::TestFuture<bool> restored;
    coordinator->InitializeForProfile(owner_, restored.GetCallback());
    ASSERT_TRUE(restored.Get());
#endif

    source_ = AccessAccountNodeSource::GetOrCreate(profile_.get());
    ASSERT_TRUE(source_);
    source_->SetHealthIntervalsForTesting(base::Hours(1), base::Hours(1));
    source_->SetCoreFactoryForTesting(base::BindRepeating(
        &AccessAccountNodeSourceTest::CreateCore, base::Unretained(this)));
  }

  content::BrowserTaskEnvironment environment_;
  std::unique_ptr<net::NetworkChangeNotifier> network_change_notifier_;
  base::ScopedTempDir temp_dir_;
  std::unique_ptr<TestingProfile> profile_;
  network::mojom::NetworkContextParams context_params_;
  raw_ptr<AccessNetworkContextTransport> transport_ = nullptr;
  raw_ptr<AccessAccountNodeSource> source_ = nullptr;
  aegis_access::OwnershipKey owner_;
  std::deque<bool> next_prepare_outcomes_;
  std::vector<std::shared_ptr<FakeAccountCoreAdapter::SharedRecord>> launched_;
  bool pause_next_staged_prepare_ = false;
  std::vector<std::shared_ptr<StagedRecord>> staged_launched_;
};

#if BUILDFLAG(IS_ANDROID)
void SelectManualTestSite(Profile* profile) {
  base::ListValue sites;
  sites.Append("target.example");
  profile->GetPrefs()->SetList(aegis::prefs::kWebsiteAcceleratedSites,
                               std::move(sites));
}
#endif

TEST_F(AccessAccountNodeSourceTest,
       FailsOverAfterTwoProbeFailuresOrCoreExitAndRevokesOnSignOut) {
  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  const auto n2 = MakeValidatedNode("sg02", "sg2.example.com", 'B');
  const auto n3 = MakeValidatedNode("jp03", "jp3.example.com", 'C');

  int purge_notifications = 0;
  auto sub = source_->AddStateObserver(base::BindRepeating(
      [](int* purges, bool purge) {
        if (purge) {
          ++*purges;
        }
      },
      &purge_notifications));

  // Lazy upon catalog arrival: zero Xray processes launched before demand.
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-alpha",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1, n2, n3}});
  EXPECT_TRUE(launched_.empty());

  // First demand launches server-ordered first node (hk01) and registers
  // kAccountManagedProxyGroupId.
  base::test::TestFuture<AccessLocalCoreReady> first_ready;
  source_->EnsureReadyForPublication(owner_, first_ready.GetCallback());
  ASSERT_TRUE(first_ready.Get().ready);
  ASSERT_EQ(launched_.size(), 1u);
  EXPECT_EQ(launched_[0]->outbound_json, n1.outbound_json);
  const auto ep1 = transport_->PreparedProxyForGroup(
      owner_, std::string(aegis_access::kAccountManagedProxyGroupId));
  ASSERT_TRUE(ep1.has_value());
  EXPECT_EQ(ep1->registration_id, launched_[0]->registration_id);

  // 1st probe failure retries current node without restarting core.
  launched_[0]->verify_outcomes.push_back(false);
  source_->TriggerHealthProbeForTesting();
  EXPECT_EQ(launched_.size(), 1u);
  EXPECT_FALSE(launched_[0]->stopped);
  EXPECT_EQ(source_->consecutive_probe_failures(), 1u);

  // 2nd consecutive probe failure fences hk01, retires its core, and launches
  // sg02 in server order with an advanced selection_generation (RB14).
  launched_[0]->verify_outcomes.push_back(false);
  source_->TriggerHealthProbeForTesting();
  ASSERT_EQ(launched_.size(), 2u);
  EXPECT_TRUE(launched_[0]->stopped);
  EXPECT_EQ(launched_[1]->outbound_json, n2.outbound_json);
  const auto ep2 = transport_->PreparedProxyForGroup(
      owner_, std::string(aegis_access::kAccountManagedProxyGroupId));
  ASSERT_TRUE(ep2.has_value());
  EXPECT_EQ(ep2->registration_id, launched_[1]->registration_id);
  EXPECT_GT(ep2->generations.selection_generation,
            ep1->generations.selection_generation);

  // Unexpected core exit on sg02 immediately fails over to jp03 (RB14).
  launched_[1]->stopped_callback.Run(launched_[1]->registration_id);
  ASSERT_EQ(launched_.size(), 3u);
  EXPECT_TRUE(launched_[1]->stopped);
  EXPECT_EQ(launched_[2]->outbound_json, n3.outbound_json);

  // Parameter rotation on jp03 immediately retires old core and launches new
  // configuration (RB15).
  const auto n3_rotated = MakeValidatedNode("jp03", "jp3.example.com", 'Z');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-alpha",
       .generation = 2,
       .loading = false,
       .failed = false,
       .nodes = {n1, n2, n3_rotated}});
  ASSERT_EQ(launched_.size(), 4u);
  EXPECT_TRUE(launched_[2]->stopped);
  EXPECT_EQ(launched_[3]->outbound_json, n3_rotated.outbound_json);

  // Sign-out / 401 / 403 / cookie deletion immediately revokes endpoint,
  // advances identity_generation, stops core, and notifies purge (RB04).
  const uint64_t identity_before =
      AccessIdentityGenerationSource::Get(profile_.get())->identity_generation();
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "", .generation = 0, .loading = false, .failed = false});
  EXPECT_TRUE(launched_[3]->stopped);
  EXPECT_FALSE(source_->is_ready());
  EXPECT_FALSE(transport_
                   ->PreparedProxyForGroup(
                       owner_,
                       std::string(aegis_access::kAccountManagedProxyGroupId))
                   .has_value());
  EXPECT_GT(
      AccessIdentityGenerationSource::Get(profile_.get())->identity_generation(),
      identity_before);
  EXPECT_EQ(purge_notifications, 1);
}

TEST_F(AccessAccountNodeSourceTest,
       PrepareFailureAdvancesThroughCatalogAndFailsClosedWhenAllUnavailable) {
  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  const auto n2 = MakeValidatedNode("sg02", "sg2.example.com", 'B');
  next_prepare_outcomes_ = {false, false};

  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-beta",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1, n2}});

  base::test::TestFuture<bool> ready;
  source_->EnsureReadyForRequest(owner_, ready.GetCallback());
  EXPECT_FALSE(ready.Get());
  EXPECT_EQ(launched_.size(), 2u);
  EXPECT_EQ(source_->scheduler_state(),
            aegis_access::AccountNodeSchedulerState::kAllNodesUnavailable);
  EXPECT_FALSE(transport_
                   ->PreparedProxyForGroup(
                       owner_,
                       std::string(aegis_access::kAccountManagedProxyGroupId))
                   .has_value());
}

TEST_F(AccessAccountNodeSourceTest,
       AndroidFourStageLoopbackActivatesOnlyAfterNetworkAckAndHoldsPortUntilRemovalAck) {
  SelectManualTestSite(profile_.get());
  source_->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));
  ManualAckCustomProxyConfigClient client(
      std::move(context_params_.custom_proxy_config_client_receiver));

  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-android",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1}});

  base::test::TestFuture<bool> ready;
  source_->EnsureReadyForRequest(owner_, ready.GetCallback());
  environment_.RunUntilIdle();

  ASSERT_EQ(staged_launched_.size(), 1u);
  EXPECT_TRUE(staged_launched_[0]->prepared);
  EXPECT_FALSE(staged_launched_[0]->activated);
  EXPECT_FALSE(source_->is_ready());
  EXPECT_EQ(source_->loopback_lease_stage_for_testing(),
            aegis_access::AndroidLoopbackLeaseStage::kPausedReservation);
  ASSERT_EQ(client.updates.size(), 1u);
  const auto auth_header =
      client.updates.front().config->connect_tunnel_headers.GetHeader(
          net::HttpRequestHeaders::kProxyAuthorization);
  ASSERT_TRUE(auth_header.has_value());
  EXPECT_FALSE(auth_header->empty());
  ASSERT_EQ(client.updates.front()
                .config->rules.single_proxies.AllChains()
                .size(),
            1u);
  EXPECT_EQ(client.updates.front()
                .config->rules.single_proxies.AllChains()[0]
                .First()
                .GetPort(),
            staged_launched_[0]->port);

  // Stage 3: Activate opens only after NetworkService ACKs the config update.
  client.FlushNextAck();
  environment_.RunUntilIdle();
  EXPECT_TRUE(staged_launched_[0]->activated);
  EXPECT_TRUE(source_->is_ready());
  EXPECT_EQ(source_->loopback_lease_stage_for_testing(),
            aegis_access::AndroidLoopbackLeaseStage::kActive);
  EXPECT_TRUE(ready.Get());

  // Stage 4a/4b: Sign-out revokes forwarding immediately while holding the
  // bound port until NetworkService ACKs removal of the loopback config.
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "", .generation = 0, .loading = false, .failed = false});
  environment_.RunUntilIdle();
  EXPECT_TRUE(staged_launched_[0]->revoked_forwarding);
  EXPECT_FALSE(staged_launched_[0]->stopped);
  ASSERT_EQ(client.updates.size(), 1u);

  client.FlushNextAck();
  environment_.RunUntilIdle();
  EXPECT_TRUE(staged_launched_[0]->stopped);
}

TEST_F(AccessAccountNodeSourceTest,
       NetworkServiceCrashScrubsOldCredentialsFailsClosedAndRotatesFreshLoopback) {
  SelectManualTestSite(profile_.get());
  source_->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));

  auto delegate1 = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(context_params_.initial_custom_proxy_config),
      std::move(context_params_.custom_proxy_config_client_receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());

  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-crash",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1}});

  base::test::TestFuture<bool> ready1;
  source_->EnsureReadyForRequest(owner_, ready1.GetCallback());
  EXPECT_TRUE(ready1.Get());
  ASSERT_EQ(staged_launched_.size(), 1u);
  const auto old_header = aegis_access::FormatLoopbackBasicAuthorizationHeader(
      staged_launched_[0]->username, staged_launched_[0]->password);
  ASSERT_TRUE(old_header.has_value());

  net::ProxyInfo resolved1;
  resolved1.UseDirect();
  delegate1->OnResolveProxy(GURL("https://target.example/"),
                            net::NetworkAnonymizationKey(), "GET",
                            net::ProxyRetryInfoMap(), &resolved1);
  ASSERT_FALSE(resolved1.is_direct());
  EXPECT_EQ(resolved1.proxy_chain().First().GetPort(),
            staged_launched_[0]->port);
  const auto tunnel1 = delegate1->OnBeforeTunnelRequest(
      resolved1.proxy_chain(), 0,
      base::BindOnce(
          [](base::expected<net::HttpRequestHeaders, net::Error>) {}));
  ASSERT_TRUE(tunnel1.has_value());
  EXPECT_EQ(tunnel1->GetHeader(net::HttpRequestHeaders::kProxyAuthorization),
            *old_header);

  // Simulate NetworkService crash: destroy delegate1 and disconnect its pipe.
  delegate1.reset();
  environment_.RunUntilIdle();
  EXPECT_TRUE(staged_launched_[0]->revoked_forwarding);
  EXPECT_TRUE(staged_launched_[0]->stopped);
  EXPECT_FALSE(source_->is_ready());

  // Rebind replacement NetworkContext while core #2 Prepare is still in flight.
  pause_next_staged_prepare_ = true;
  network::mojom::NetworkContextParams replacement_params;
  ASSERT_TRUE(AccessNetworkContextTransport::ConfigureNetworkContext(
      profile_.get(), {}, &replacement_params));
  auto delegate2 = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(replacement_params.initial_custom_proxy_config),
      std::move(replacement_params.custom_proxy_config_client_receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());

  auto check_fenced_replacement = [&]() {
    net::ProxyInfo target_route;
    target_route.UseDirect();
    delegate2->OnResolveProxy(GURL("https://target.example/"),
                              net::NetworkAnonymizationKey(), "GET",
                              net::ProxyRetryInfoMap(), &target_route);
    ASSERT_FALSE(target_route.is_direct());
    EXPECT_EQ(target_route.proxy_chain().First().GetHost(), "127.0.0.1");
    EXPECT_EQ(target_route.proxy_chain().First().GetPort(), 1u);
    const auto tunnel = delegate2->OnBeforeTunnelRequest(
        target_route.proxy_chain(), 0,
        base::BindOnce(
            [](base::expected<net::HttpRequestHeaders, net::Error>) {}));
    ASSERT_FALSE(tunnel.has_value());
    EXPECT_EQ(tunnel.error(), net::ERR_PROXY_CONNECTION_FAILED);

    net::ProxyInfo portal_route;
    portal_route.UseDirect();
    delegate2->OnResolveProxy(GURL(AEGIS_LINK_PORTAL_ORIGIN),
                              net::NetworkAnonymizationKey(), "GET",
                              net::ProxyRetryInfoMap(), &portal_route);
    EXPECT_TRUE(portal_route.is_direct());

    net::ProxyInfo enterprise_route;
    enterprise_route.UseNamedProxy("http://enterprise.example:3128");
    delegate2->OnResolveProxy(GURL("https://target.example/"),
                              net::NetworkAnonymizationKey(), "GET",
                              net::ProxyRetryInfoMap(), &enterprise_route);
    ASSERT_FALSE(enterprise_route.is_direct());
    EXPECT_EQ(enterprise_route.proxy_chain().First().GetHost(),
              "enterprise.example");
  };

  check_fenced_replacement();
  environment_.RunUntilIdle();
  ASSERT_EQ(staged_launched_.size(), 2u);
  ASSERT_TRUE(staged_launched_[1]->pending_prepare);
  check_fenced_replacement();

  // Finish core #2 prepare -> replacement delegate receives rotated credentials.
  std::move(staged_launched_[1]->pending_prepare)
      .Run({.ready = true,
            .port = staged_launched_[1]->port,
            .registration_id = staged_launched_[1]->registration_id,
            .local_credentials = net::AuthCredentials(
                base::ASCIIToUTF16(staged_launched_[1]->username),
                base::ASCIIToUTF16(staged_launched_[1]->password)),
            .transport = aegis_access::RegisteredProxyTransport::kHttp});
  environment_.RunUntilIdle();
  EXPECT_TRUE(source_->is_ready());

  const auto new_header = aegis_access::FormatLoopbackBasicAuthorizationHeader(
      staged_launched_[1]->username, staged_launched_[1]->password);
  ASSERT_TRUE(new_header.has_value());
  EXPECT_NE(*new_header, *old_header);

  net::ProxyInfo resolved2;
  resolved2.UseDirect();
  delegate2->OnResolveProxy(GURL("https://target.example/"),
                            net::NetworkAnonymizationKey(), "GET",
                            net::ProxyRetryInfoMap(), &resolved2);
  ASSERT_FALSE(resolved2.is_direct());
  EXPECT_EQ(resolved2.proxy_chain().First().GetPort(),
            staged_launched_[1]->port);
  const auto tunnel2 = delegate2->OnBeforeTunnelRequest(
      resolved2.proxy_chain(), 0,
      base::BindOnce(
          [](base::expected<net::HttpRequestHeaders, net::Error>) {}));
  ASSERT_TRUE(tunnel2.has_value());
  EXPECT_EQ(tunnel2->GetHeader(net::HttpRequestHeaders::kProxyAuthorization),
            *new_header);
}

TEST_F(AccessAccountNodeSourceTest,
       ColdStartProcessRecycleFencesFirstPacketUntilCatalogAndLoopbackActivate) {
  base::ScopedTempDir cold_dir;
  ASSERT_TRUE(cold_dir.CreateUniqueTempDir());
  auto cold_profile =
      TestingProfile::Builder()
          .SetPath(cold_dir.GetPath())
          .AddTestingFactory(
              ProfileNetworkContextServiceFactory::GetInstance(),
              base::BindRepeating([](content::BrowserContext* context)
                                      -> std::unique_ptr<KeyedService> {
                return std::make_unique<ProfileNetworkContextService>(
                    Profile::FromBrowserContext(context));
              }))
          .Build();
  SelectManualTestSite(cold_profile.get());

  auto* cold_transport =
      AccessNetworkContextTransport::GetOrCreate(cold_profile.get());
  ASSERT_TRUE(cold_transport);
  cold_transport->EnsureAndroidAccountFenceIfNeeded();

  network::mojom::NetworkContextParams cold_params;
  ASSERT_TRUE(AccessNetworkContextTransport::ConfigureNetworkContext(
      cold_profile.get(), {}, &cold_params));
  auto cold_delegate = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(cold_params.initial_custom_proxy_config),
      std::move(cold_params.custom_proxy_config_client_receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());

  auto* cold_source = AccessAccountNodeSource::GetOrCreate(cold_profile.get());
  ASSERT_TRUE(cold_source);
  cold_source->SetHealthIntervalsForTesting(base::Hours(1), base::Hours(1));
  cold_source->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));
  cold_source->SetContinuousDemand(true);

  // First packet after cold start (before catalog/session refresh completes)
  // fails closed to 127.0.0.1:1 while portal URL resolves DIRECT.
  net::ProxyInfo blocked_route;
  blocked_route.UseDirect();
  cold_delegate->OnResolveProxy(GURL("https://target.example/"),
                                net::NetworkAnonymizationKey(), "GET",
                                net::ProxyRetryInfoMap(), &blocked_route);
  ASSERT_FALSE(blocked_route.is_direct());
  EXPECT_EQ(blocked_route.proxy_chain().First().GetHost(), "127.0.0.1");
  EXPECT_EQ(blocked_route.proxy_chain().First().GetPort(), 1u);
  const auto blocked_tunnel = cold_delegate->OnBeforeTunnelRequest(
      blocked_route.proxy_chain(), 0,
      base::BindOnce(
          [](base::expected<net::HttpRequestHeaders, net::Error>) {}));
  ASSERT_FALSE(blocked_tunnel.has_value());
  EXPECT_EQ(blocked_tunnel.error(), net::ERR_PROXY_CONNECTION_FAILED);

  net::ProxyInfo portal_route;
  portal_route.UseDirect();
  cold_delegate->OnResolveProxy(GURL(AEGIS_LINK_PORTAL_ORIGIN),
                                net::NetworkAnonymizationKey(), "GET",
                                net::ProxyRetryInfoMap(), &portal_route);
  EXPECT_TRUE(portal_route.is_direct());

  net::ProxyInfo enterprise_route;
  enterprise_route.UseNamedProxy("http://enterprise.example:3128");
  cold_delegate->OnResolveProxy(GURL("https://target.example/"),
                                net::NetworkAnonymizationKey(), "GET",
                                net::ProxyRetryInfoMap(), &enterprise_route);
  ASSERT_FALSE(enterprise_route.is_direct());
  EXPECT_EQ(enterprise_route.proxy_chain().First().GetHost(),
            "enterprise.example");

  // Catalog recovery lifts the fence into an active authenticated loopback.
  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  cold_source->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-cold",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1}});
  environment_.RunUntilIdle();

  ASSERT_EQ(staged_launched_.size(), 1u);
  EXPECT_TRUE(cold_source->is_ready());
  net::ProxyInfo live_route;
  live_route.UseDirect();
  cold_delegate->OnResolveProxy(GURL("https://target.example/"),
                                net::NetworkAnonymizationKey(), "GET",
                                net::ProxyRetryInfoMap(), &live_route);
  ASSERT_FALSE(live_route.is_direct());
  EXPECT_EQ(live_route.proxy_chain().First().GetPort(),
            staged_launched_[0]->port);
  const auto live_tunnel = cold_delegate->OnBeforeTunnelRequest(
      live_route.proxy_chain(), 0,
      base::BindOnce(
          [](base::expected<net::HttpRequestHeaders, net::Error>) {}));
  ASSERT_TRUE(live_tunnel.has_value());
  EXPECT_TRUE(
      live_tunnel->HasHeader(net::HttpRequestHeaders::kProxyAuthorization));
}

TEST_F(AccessAccountNodeSourceTest,
       NetworkChangeAdvancesEpochAndReverifiesActiveCoreWithoutDirectLeak) {
  SelectManualTestSite(profile_.get());
  source_->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));
  auto delegate = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(context_params_.initial_custom_proxy_config),
      std::move(context_params_.custom_proxy_config_client_receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());

  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-net",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1}});
  base::test::TestFuture<bool> ready;
  source_->EnsureReadyForRequest(owner_, ready.GetCallback());
  EXPECT_TRUE(ready.Get());
  ASSERT_EQ(staged_launched_.size(), 1u);

  const uint64_t epoch_before = transport_->network_epoch();
  const int verify_before = staged_launched_[0]->verify_calls;
  net::NetworkChangeNotifier::NotifyObserversOfNetworkChangeForTests(
      net::NetworkChangeNotifier::CONNECTION_WIFI);
  environment_.RunUntilIdle();

  EXPECT_EQ(transport_->network_epoch(), epoch_before + 1);
  EXPECT_EQ(staged_launched_[0]->verify_calls, verify_before + 1);
  const auto endpoint = transport_->PreparedProxyForGroup(
      owner_, std::string(aegis_access::kAccountManagedProxyGroupId));
  ASSERT_TRUE(endpoint.has_value());
  EXPECT_EQ(endpoint->generations.network_epoch, epoch_before + 1);

  net::ProxyInfo route;
  route.UseDirect();
  delegate->OnResolveProxy(GURL("https://target.example/"),
                           net::NetworkAnonymizationKey(), "GET",
                           net::ProxyRetryInfoMap(), &route);
  ASSERT_FALSE(route.is_direct());
  EXPECT_EQ(route.proxy_chain().First().GetPort(), staged_launched_[0]->port);
}

TEST_F(AccessAccountNodeSourceTest,
       StaleNetworkAckAcrossSameEpochRestartDoesNotPrematurelyActivateNewCore) {
  SelectManualTestSite(profile_.get());
  source_->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));
  ManualAckCustomProxyConfigClient client(
      std::move(context_params_.custom_proxy_config_client_receiver));

  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  const auto n2 = MakeValidatedNode("sg02", "sg2.example.com", 'B');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-race",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1, n2}});

  base::test::TestFuture<bool> ready;
  source_->EnsureReadyForRequest(owner_, ready.GetCallback());
  environment_.RunUntilIdle();

  // Core #1 prepared and sent registration config update #1, awaiting ACK.
  ASSERT_EQ(staged_launched_.size(), 1u);
  const uint64_t epoch_before = source_->schedule_epoch();
  ASSERT_EQ(client.updates.size(), 1u);
  EXPECT_FALSE(staged_launched_[0]->activated);

  // Trigger a network change while preparing_ is true: retires core #1 (update
  // #2 fail-closed fence) and starts core #2 for the SAME node under the SAME
  // schedule_epoch (update #3 registration for core #2).
  net::NetworkChangeNotifier::NotifyObserversOfNetworkChangeForTests(
      net::NetworkChangeNotifier::CONNECTION_4G);
  environment_.RunUntilIdle();

  EXPECT_EQ(source_->schedule_epoch(), epoch_before);
  ASSERT_EQ(staged_launched_.size(), 2u);
  EXPECT_TRUE(staged_launched_[0]->revoked_forwarding);
  EXPECT_FALSE(staged_launched_[1]->activated);
  ASSERT_EQ(client.updates.size(), 3u);

  // Stale ACK #1 (core #1's registration) arrives while core #2 is paused!
  // Core #2 MUST NOT activate early or inherit core #1's port/credentials.
  client.FlushNextAck();
  environment_.RunUntilIdle();
  EXPECT_FALSE(staged_launched_[1]->activated);
  EXPECT_FALSE(source_->is_ready());
  EXPECT_EQ(source_->active_port(), staged_launched_[1]->port);

  // ACK #2 (core #1's fence/removal) destroys retiring core #1 without touching
  // core #2.
  client.FlushNextAck();
  environment_.RunUntilIdle();
  EXPECT_TRUE(staged_launched_[0]->stopped);
  EXPECT_FALSE(staged_launched_[1]->activated);
  EXPECT_FALSE(source_->is_ready());

  // ACK #3 (core #2's own registration) finally activates core #2.
  client.FlushNextAck();
  environment_.RunUntilIdle();
  EXPECT_TRUE(staged_launched_[1]->activated);
  EXPECT_TRUE(source_->is_ready());
  EXPECT_EQ(source_->active_port(), staged_launched_[1]->port);
  EXPECT_TRUE(ready.Get());
}

TEST_F(AccessAccountNodeSourceTest,
       SuspendBootTimeAdvancePastLeaseRenewsSameNodeOnResumeWithoutFailover) {
  SelectManualTestSite(profile_.get());
  base::TimeDelta simulated_boottime = base::Hours(1);
  source_->SetBootTimeClockForTesting(base::BindRepeating(
      [](base::TimeDelta* now) { return *now; }, &simulated_boottime));
  source_->SetLoopbackLeaseForTesting(base::Hours(6));
  source_->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));

  auto delegate = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(context_params_.initial_custom_proxy_config),
      std::move(context_params_.custom_proxy_config_client_receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());

  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  const auto n2 = MakeValidatedNode("sg02", "sg2.example.com", 'B');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-doze",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1, n2}});

  base::test::TestFuture<bool> ready;
  source_->EnsureReadyForRequest(owner_, ready.GetCallback());
  EXPECT_TRUE(ready.Get());
  ASSERT_EQ(staged_launched_.size(), 1u);
  const uint16_t old_port = staged_launched_[0]->port;

  // Simulate 7h of Android Doze/suspend where CLOCK_BOOTTIME advanced past the
  // 6h Go loopback deadline while CLOCK_MONOTONIC (OneShotTimer) stood still.
  simulated_boottime += base::Hours(7);
  EXPECT_FALSE(source_->CurrentReadyEndpoint().has_value());

  source_->TriggerSuspendResumeForTesting();
  environment_.RunUntilIdle();

  ASSERT_EQ(staged_launched_.size(), 2u);
  EXPECT_TRUE(staged_launched_[0]->revoked_forwarding);
  EXPECT_TRUE(staged_launched_[0]->stopped);
  // Renewed the same server-ordered node (hk01) rather than failing over to n2.
  EXPECT_EQ(staged_launched_[1]->outbound_json, n1.outbound_json);
  EXPECT_TRUE(staged_launched_[1]->activated);
  EXPECT_TRUE(source_->is_ready());
  EXPECT_NE(source_->active_port(), old_port);

  net::ProxyInfo route;
  route.UseDirect();
  delegate->OnResolveProxy(GURL("https://target.example/"),
                           net::NetworkAnonymizationKey(), "GET",
                           net::ProxyRetryInfoMap(), &route);
  ASSERT_FALSE(route.is_direct());
  EXPECT_EQ(route.proxy_chain().First().GetPort(), staged_launched_[1]->port);
}

TEST_F(
    AccessAccountNodeSourceTest,
    PreConfigureFenceDoesNotPrematurelyOwnPartitionOrActivateBeforeContextAttaches) {
  base::ScopedTempDir early_dir;
  ASSERT_TRUE(early_dir.CreateUniqueTempDir());
  auto early_profile =
      TestingProfile::Builder()
          .SetPath(early_dir.GetPath())
          .AddTestingFactory(
              ProfileNetworkContextServiceFactory::GetInstance(),
              base::BindRepeating([](content::BrowserContext* context)
                                      -> std::unique_ptr<KeyedService> {
                return std::make_unique<ProfileNetworkContextService>(
                    Profile::FromBrowserContext(context));
              }))
          .Build();
  SelectManualTestSite(early_profile.get());

  auto* early_transport =
      AccessNetworkContextTransport::GetOrCreate(early_profile.get());
  ASSERT_TRUE(early_transport);
  early_transport->EnsureAndroidAccountFenceIfNeeded();

  const auto early_owner =
      early_transport->OwnerForPartition(AccessChannelForCurrentBuild(), {});
  ASSERT_TRUE(early_owner.has_value());
  EXPECT_FALSE(early_transport->OwnsConfiguredPartition(*early_owner));
  EXPECT_FALSE(early_transport->HasDefaultPartitionClients());

  auto* early_source = AccessAccountNodeSource::GetOrCreate(early_profile.get());
  ASSERT_TRUE(early_source);
  early_source->SetHealthIntervalsForTesting(base::Hours(1), base::Hours(1));
  early_source->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));
  early_source->SetContinuousDemand(true);

  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  early_source->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-early",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1}});
  environment_.RunUntilIdle();

  // Must NOT launch or activate before ConfigureNetworkContext attaches a
  // NetworkContext client, and must NOT burn n1 into kAllNodesUnavailable.
  EXPECT_TRUE(staged_launched_.empty());
  EXPECT_FALSE(early_source->is_ready());
  EXPECT_NE(early_source->scheduler_state(),
            aegis_access::AccountNodeSchedulerState::kAllNodesUnavailable);

  network::mojom::NetworkContextParams early_params;
  ASSERT_TRUE(AccessNetworkContextTransport::ConfigureNetworkContext(
      early_profile.get(), {}, &early_params));
  EXPECT_TRUE(early_transport->OwnsConfiguredPartition(*early_owner));
  auto early_delegate = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(early_params.initial_custom_proxy_config),
      std::move(early_params.custom_proxy_config_client_receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());
  environment_.RunUntilIdle();

  ASSERT_EQ(staged_launched_.size(), 1u);
  EXPECT_TRUE(staged_launched_[0]->activated);
  EXPECT_TRUE(early_source->is_ready());
}

TEST_F(
    AccessAccountNodeSourceTest,
    ColdStartRevocationPurgesSitesAndLegacyGlobalCannotInstallAnAccountProxy) {
  base::ScopedTempDir cold_dir;
  ASSERT_TRUE(cold_dir.CreateUniqueTempDir());
  auto cold_profile =
      TestingProfile::Builder()
          .SetPath(cold_dir.GetPath())
          .AddTestingFactory(
              ProfileNetworkContextServiceFactory::GetInstance(),
              base::BindRepeating([](content::BrowserContext* context)
                                      -> std::unique_ptr<KeyedService> {
                return std::make_unique<ProfileNetworkContextService>(
                    Profile::FromBrowserContext(context));
              }))
          .Build();
  auto* prefs = cold_profile->GetPrefs();
  prefs->SetString(aegis::link::kEmail, "stale@example.com");
  prefs->SetString(aegis::link::kDisplayName, "Stale User");
  prefs->SetString(aegis::prefs::kWebsiteAccelerationMode, "manual");
  {
    base::ListValue sites;
    sites.Append("target.example");
    prefs->SetList(aegis::prefs::kWebsiteAcceleratedSites, std::move(sites));
  }

  auto* cold_transport =
      AccessNetworkContextTransport::GetOrCreate(cold_profile.get());
  ASSERT_TRUE(cold_transport);
  cold_transport->EnsureAndroidAccountFenceIfNeeded();

  network::mojom::NetworkContextParams cold_params;
  ASSERT_TRUE(AccessNetworkContextTransport::ConfigureNetworkContext(
      cold_profile.get(), {}, &cold_params));
  auto cold_delegate = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(cold_params.initial_custom_proxy_config),
      std::move(cold_params.custom_proxy_config_client_receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());

  auto* cold_source = AccessAccountNodeSource::GetOrCreate(cold_profile.get());
  ASSERT_TRUE(cold_source);
  cold_source->SetContinuousDemand(true);
  environment_.RunUntilIdle();

  // While startup session check is still unresolved, manual accelerated site
  // remains fenced to 127.0.0.1:1.
  net::ProxyInfo initial_route;
  initial_route.UseDirect();
  cold_delegate->OnResolveProxy(GURL("https://target.example/"),
                                net::NetworkAnonymizationKey(), "GET",
                                net::ProxyRetryInfoMap(), &initial_route);
  ASSERT_FALSE(initial_route.is_direct());
  EXPECT_EQ(initial_route.proxy_chain().First().GetPort(), 1u);

  // Cold-start 401/403 session revocation (while account_id was never bound):
  // clears stale kEmail/kDisplayName, purges single-site list, and lifts the
  // manual-mode fence back to native DIRECT.
  aegis::link::SetAccountCoreSession(cold_profile.get(), std::string());
  environment_.RunUntilIdle();

  EXPECT_TRUE(prefs->GetString(aegis::link::kEmail).empty());
  EXPECT_TRUE(prefs->GetString(aegis::link::kDisplayName).empty());
  EXPECT_TRUE(
      aegis::link::GetAccountCatalogSnapshot(cold_profile.get()).session_revoked);
  EXPECT_TRUE(
      prefs->GetList(aegis::prefs::kWebsiteAcceleratedSites).empty());
  net::ProxyInfo lifted_route;
  lifted_route.UseDirect();
  cold_delegate->OnResolveProxy(GURL("https://target.example/"),
                                net::NetworkAnonymizationKey(), "GET",
                                net::ProxyRetryInfoMap(), &lifted_route);
  EXPECT_TRUE(lifted_route.is_direct());

  // A legacy Global preference must not restore partition-wide proxying.
  prefs->SetString(aegis::prefs::kWebsiteAccelerationMode, "global");
  cold_source->ApplyCatalogSnapshotForTesting(
      {.account_id = "",
       .generation = 2,
       .loading = false,
       .failed = false,
       .session_revoked = true});
  environment_.RunUntilIdle();

  EXPECT_EQ(prefs->GetString(aegis::prefs::kWebsiteAccelerationMode), "global");
  EXPECT_FALSE(
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          cold_profile.get()));
  net::ProxyInfo legacy_global;
  legacy_global.UseDirect();
  cold_delegate->OnResolveProxy(GURL("https://target.example/"),
                                net::NetworkAnonymizationKey(), "GET",
                                net::ProxyRetryInfoMap(), &legacy_global);
  EXPECT_TRUE(legacy_global.is_direct());
}

TEST_F(AccessAccountNodeSourceTest,
       AutomaticModeUsesLinkRulesAndNeverFallsBackToGlobalProxy) {
  auto* prefs = profile_->GetPrefs();
  prefs->SetString(aegis::prefs::kWebsiteAccelerationMode, "auto");
  prefs->SetString(aegis::prefs::kWebsiteAccelerationRegionSource, "auto");

  // Unknown region + no GCSA rules: zero active proxy rules -> DIRECT (Layer 10),
  // never falling through to Global proxy.
  EXPECT_FALSE(
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile_.get()));
  EXPECT_FALSE(AccessNetworkContextTransport::BuildAndroidAccountProxyConfig(
      profile_.get(), 24001, "Basic dXNlcjpwYXNz"));

  // Manual Mainland China region ("cn") activates Community overseas proxy
  // rules while keeping domestic / unmatched domains on DIRECT.
  prefs->SetString(aegis::prefs::kWebsiteAccelerationRegionSource, "manual");
  prefs->SetString(aegis::prefs::kWebsiteAccelerationManualRegion, "cn");
  EXPECT_TRUE(
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile_.get()));
  auto config = AccessNetworkContextTransport::BuildAndroidAccountProxyConfig(
      profile_.get(), 24001, "Basic dXNlcjpwYXNz");
  ASSERT_TRUE(config);
  EXPECT_TRUE(config->rules.reverse_bypass);

  mojo::PendingRemote<network::mojom::CustomProxyConfigClient> unused_client;
  auto receiver = unused_client.InitWithNewPipeAndPassReceiver();
  auto delegate = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(config), std::move(receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());

  net::ProxyInfo domestic_route;
  domestic_route.UseDirect();
  delegate->OnResolveProxy(GURL("https://unmatched-domestic.example.cn/"),
                           net::NetworkAnonymizationKey(), "GET",
                           net::ProxyRetryInfoMap(), &domestic_route);
  EXPECT_TRUE(domestic_route.is_direct());

  net::ProxyInfo overseas_route;
  overseas_route.UseDirect();
  delegate->OnResolveProxy(GURL("https://www.google.com/"),
                           net::NetworkAnonymizationKey(), "GET",
                           net::ProxyRetryInfoMap(), &overseas_route);
  ASSERT_FALSE(overseas_route.is_direct());
  EXPECT_EQ(overseas_route.proxy_chain().First().GetPort(), 24001u);
}

TEST_F(AccessAccountNodeSourceTest,
       ReplacementNetworkContextBeforeOldDisconnectScrubsCredentialsAndRotatesCleanly) {
  SelectManualTestSite(profile_.get());
  source_->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));

  auto delegate1 = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(context_params_.initial_custom_proxy_config),
      std::move(context_params_.custom_proxy_config_client_receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());

  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-race-rebind",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1}});

  base::test::TestFuture<bool> ready1;
  source_->EnsureReadyForRequest(owner_, ready1.GetCallback());
  EXPECT_TRUE(ready1.Get());
  ASSERT_EQ(staged_launched_.size(), 1u);
  const auto old_header = aegis_access::FormatLoopbackBasicAuthorizationHeader(
      staged_launched_[0]->username, staged_launched_[0]->password);
  ASSERT_TRUE(old_header.has_value());

  // Race: ConfigureNetworkContext creates the replacement NetworkContext BEFORE
  // the old NetworkContext's Mojo disconnect handler has fired.
  network::mojom::NetworkContextParams replacement_params;
  ASSERT_TRUE(AccessNetworkContextTransport::ConfigureNetworkContext(
      profile_.get(), {}, &replacement_params));
  ASSERT_TRUE(replacement_params.initial_custom_proxy_config);
  ASSERT_EQ(replacement_params.initial_custom_proxy_config->rules.single_proxies
                .AllChains()
                .size(),
            1u);
  EXPECT_EQ(replacement_params.initial_custom_proxy_config->rules.single_proxies
                .AllChains()[0]
                .First()
                .GetHost(),
            "127.0.0.1");
  EXPECT_EQ(replacement_params.initial_custom_proxy_config->rules.single_proxies
                .AllChains()[0]
                .First()
                .GetPort(),
            1u);
  // Fail-closed placeholder sets an empty Proxy-Authorization header so
  // NetworkServiceProxyDelegate marks the chain as an Aegis account node and
  // rejects tunnels with ERR_PROXY_CONNECTION_FAILED without leaking old creds.
  EXPECT_EQ(replacement_params.initial_custom_proxy_config
                ->connect_tunnel_headers.GetHeader(
                    net::HttpRequestHeaders::kProxyAuthorization),
            std::optional<std::string>(""));
  // Stage 4a/4b: Forwarding is revoked immediately, while the bound loopback
  // port stays held until the superseded NetworkContext ACKs or disconnects.
  EXPECT_TRUE(staged_launched_[0]->revoked_forwarding);
  EXPECT_FALSE(staged_launched_[0]->stopped);

  auto delegate2 = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(replacement_params.initial_custom_proxy_config),
      std::move(replacement_params.custom_proxy_config_client_receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());
  {
    net::ProxyInfo fenced_route;
    fenced_route.UseDirect();
    delegate2->OnResolveProxy(GURL("https://target.example/"),
                              net::NetworkAnonymizationKey(), "GET",
                              net::ProxyRetryInfoMap(), &fenced_route);
    ASSERT_FALSE(fenced_route.is_direct());
    EXPECT_EQ(fenced_route.proxy_chain().First().GetPort(), 1u);
    const auto fenced_tunnel = delegate2->OnBeforeTunnelRequest(
        fenced_route.proxy_chain(), 0,
        base::BindOnce(
            [](base::expected<net::HttpRequestHeaders, net::Error>) {}));
    ASSERT_FALSE(fenced_tunnel.has_value());
    EXPECT_EQ(fenced_tunnel.error(), net::ERR_PROXY_CONNECTION_FAILED);
  }
  // Late teardown of the crashed NetworkContext releases core #1's held port
  // and must not abort or kill core #2.
  delegate1.reset();
  environment_.RunUntilIdle();

  EXPECT_TRUE(staged_launched_[0]->stopped);
  ASSERT_EQ(staged_launched_.size(), 2u);
  EXPECT_EQ(staged_launched_[1]->outbound_json, n1.outbound_json);
  EXPECT_TRUE(staged_launched_[1]->activated);
  EXPECT_TRUE(source_->is_ready());
  EXPECT_NE(staged_launched_[1]->port, staged_launched_[0]->port);

  const auto new_header = aegis_access::FormatLoopbackBasicAuthorizationHeader(
      staged_launched_[1]->username, staged_launched_[1]->password);
  ASSERT_TRUE(new_header.has_value());
  EXPECT_NE(*new_header, *old_header);

  net::ProxyInfo resolved2;
  resolved2.UseDirect();
  delegate2->OnResolveProxy(GURL("https://target.example/"),
                            net::NetworkAnonymizationKey(), "GET",
                            net::ProxyRetryInfoMap(), &resolved2);
  ASSERT_FALSE(resolved2.is_direct());
  EXPECT_EQ(resolved2.proxy_chain().First().GetPort(),
            staged_launched_[1]->port);
  const auto tunnel2 = delegate2->OnBeforeTunnelRequest(
      resolved2.proxy_chain(), 0,
      base::BindOnce(
          [](base::expected<net::HttpRequestHeaders, net::Error>) {}));
  ASSERT_TRUE(tunnel2.has_value());
  EXPECT_EQ(tunnel2->GetHeader(net::HttpRequestHeaders::kProxyAuthorization),
            *new_header);
}

TEST_F(AccessAccountNodeSourceTest,
       StartupRestoreAdmitsAutomaticDefaultRegionAndPersistedEmailWithoutEarlyFence) {
  auto* prefs = profile_->GetPrefs();
  prefs->SetString(aegis::prefs::kWebsiteAccelerationMode, "auto");
  prefs->SetString(aegis::prefs::kWebsiteAccelerationRegionSource, "auto");
  prefs->ClearPref(aegis::link::kEmail);

  // Automatic mode ("auto") under default region_source=="auto" must trigger
  // cold-start session restore without engaging a premature fail-closed fence.
  EXPECT_FALSE(
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile_.get()));
  EXPECT_TRUE(
      AccessNetworkContextTransport::ProfileNeedsStartupAccountSessionRestore(
          profile_.get()));

  // Manual mode with zero sites and no persisted email needs neither.
  prefs->SetString(aegis::prefs::kWebsiteAccelerationMode, "manual");
  prefs->ClearPref(aegis::prefs::kWebsiteAcceleratedSites);
  EXPECT_FALSE(
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile_.get()));
  EXPECT_FALSE(
      AccessNetworkContextTransport::ProfileNeedsStartupAccountSessionRestore(
          profile_.get()));

  // Persisted signed-in email in manual mode still restores/revalidates on
  // cold start without engaging a premature fence.
  prefs->SetString(aegis::link::kEmail, "member@example.com");
  EXPECT_FALSE(
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile_.get()));
  EXPECT_TRUE(
      AccessNetworkContextTransport::ProfileNeedsStartupAccountSessionRestore(
          profile_.get()));
}

TEST_F(AccessAccountNodeSourceTest,
       ManualModeOriginalConnectionSitesExcludeSubdomainsAndCanonicalizeHosts) {
  auto* prefs = profile_->GetPrefs();
  prefs->SetString(aegis::prefs::kWebsiteAccelerationMode, "manual");
  {
    base::ListValue accelerated;
    accelerated.Append("sub.example.com");
    accelerated.Append("deep.sub.example.com");
    accelerated.Append("OTHER.EXAMPLE.ORG.");
    prefs->SetList(aegis::prefs::kWebsiteAcceleratedSites,
                   std::move(accelerated));
  }
  {
    base::ListValue original;
    original.Append("EXAMPLE.COM.");
    prefs->SetList(aegis::prefs::kWebsiteOriginalConnectionSites,
                   std::move(original));
  }

  auto config = AccessNetworkContextTransport::BuildAndroidAccountProxyConfig(
      profile_.get(), 24001, "Basic dXNlcjpwYXNz");
  ASSERT_TRUE(config);

  mojo::PendingRemote<network::mojom::CustomProxyConfigClient> unused_client;
  auto receiver = unused_client.InitWithNewPipeAndPassReceiver();
  auto delegate = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(config), std::move(receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());

  for (const char* direct_url :
       {"https://sub.example.com/", "https://deep.sub.example.com/"}) {
    net::ProxyInfo route;
    route.UseDirect();
    delegate->OnResolveProxy(GURL(direct_url), net::NetworkAnonymizationKey(),
                             "GET", net::ProxyRetryInfoMap(), &route);
    EXPECT_TRUE(route.is_direct()) << direct_url;
  }

  net::ProxyInfo proxied;
  proxied.UseDirect();
  delegate->OnResolveProxy(GURL("https://other.example.org/"),
                           net::NetworkAnonymizationKey(), "GET",
                           net::ProxyRetryInfoMap(), &proxied);
  ASSERT_FALSE(proxied.is_direct());
  EXPECT_EQ(proxied.proxy_chain().First().GetPort(), 24001u);
}

TEST_F(AccessAccountNodeSourceTest,
       EnterpriseManagedDirectPolicySuppressesAndroidAccountProxyConfigAndFence) {
  auto* prefs = profile_->GetPrefs();
  SelectManualTestSite(profile_.get());
  EXPECT_TRUE(
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile_.get()));

  // Rule Layer 1: Managed enterprise ProxyMode=direct must disable all Aegis
  // account proxy configs and fail-closed fences.
  profile_->GetTestingPrefService()->SetManagedPref(
      proxy_config::prefs::kProxy,
      base::Value(ProxyConfigDictionary::CreateDirect()));
  EXPECT_FALSE(
      AccessNetworkContextTransport::ProfileHasPersistedAccountProtectionIntent(
          profile_.get()));
  EXPECT_FALSE(AccessNetworkContextTransport::BuildAndroidAccountProxyConfig(
      profile_.get(), 24001, "Basic dXNlcjpwYXNz"));
}

TEST_F(AccessAccountNodeSourceTest,
       AutomaticModeGcsaRulesArrivingAfterCatalogStartsCoreAndUpdatesLiveConfig) {
  auto* prefs = profile_->GetPrefs();
  prefs->SetString(aegis::prefs::kWebsiteAccelerationMode, "auto");
  prefs->SetString(aegis::prefs::kWebsiteAccelerationRegionSource, "auto");
  transport_->EnsureAndroidAccountFenceIfNeeded();
  source_->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));

  auto delegate = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(context_params_.initial_custom_proxy_config),
      std::move(context_params_.custom_proxy_config_client_receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());

  aegis::link::SetAccountCoreSession(profile_.get(), "acct-auto-gcsa");
  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-auto-gcsa",
       .generation = 2,
       .loading = false,
       .failed = false,
       .nodes = {n1}});
  environment_.RunUntilIdle();

  // Before GCSA rules arrive, unknown region has zero active proxy rules.
  EXPECT_TRUE(staged_launched_.empty());

  // When GCSA rules arrive after the catalog, AccountCore notifies observers
  // and AccessAccountNodeSource must activate continuous demand & launch core.
  aegis_access::GcsaPortalRuleSnapshot rules_v1;
  rules_v1.version = "v1-" + std::string(64, 'a');
  rules_v1.rules.proxy_domains = {"only-v1.example.com"};
  aegis::link::SetAccountGcsaRulesForTesting(profile_.get(), rules_v1);
  environment_.RunUntilIdle();

  ASSERT_EQ(staged_launched_.size(), 1u);
  EXPECT_TRUE(staged_launched_[0]->activated);
  EXPECT_TRUE(source_->is_ready());

  net::ProxyInfo v1_route;
  v1_route.UseDirect();
  delegate->OnResolveProxy(GURL("https://only-v1.example.com/"),
                           net::NetworkAnonymizationKey(), "GET",
                           net::ProxyRetryInfoMap(), &v1_route);
  ASSERT_FALSE(v1_route.is_direct());
  EXPECT_EQ(v1_route.proxy_chain().First().GetPort(), staged_launched_[0]->port);

  // Live GCSA rule update must republish CustomProxyConfig in place without
  // restarting the active core.
  aegis_access::GcsaPortalRuleSnapshot rules_v2;
  rules_v2.version = "v1-" + std::string(64, 'b');
  rules_v2.rules.proxy_domains = {"only-v2.example.org"};
  aegis::link::SetAccountGcsaRulesForTesting(profile_.get(), rules_v2);
  environment_.RunUntilIdle();

  EXPECT_EQ(staged_launched_.size(), 1u);
  net::ProxyInfo old_route;
  old_route.UseDirect();
  delegate->OnResolveProxy(GURL("https://only-v1.example.com/"),
                           net::NetworkAnonymizationKey(), "GET",
                           net::ProxyRetryInfoMap(), &old_route);
  EXPECT_TRUE(old_route.is_direct());

  net::ProxyInfo v2_route;
  v2_route.UseDirect();
  delegate->OnResolveProxy(GURL("https://only-v2.example.org/"),
                           net::NetworkAnonymizationKey(), "GET",
                           net::ProxyRetryInfoMap(), &v2_route);
  ASSERT_FALSE(v2_route.is_direct());
  EXPECT_EQ(v2_route.proxy_chain().First().GetPort(), staged_launched_[0]->port);
}

TEST_F(AccessAccountNodeSourceTest,
       PublishLoopbackWhenIntentClearedReplacesStaleRulesWithEmptyReverseBypass) {
  auto* prefs = profile_->GetPrefs();
  SelectManualTestSite(profile_.get());
  auto delegate = std::make_unique<network::NetworkServiceProxyDelegate>(
      std::move(context_params_.initial_custom_proxy_config),
      std::move(context_params_.custom_proxy_config_client_receiver),
      mojo::PendingRemote<network::mojom::CustomProxyConnectionObserver>());

  base::test::TestFuture<bool> pub1;
  transport_->PublishAccountLoopbackRegistrationWithAck(
      owner_, 24001, "Basic dXNlcjpwYXNz", pub1.GetCallback());
  EXPECT_TRUE(pub1.Get());

  net::ProxyInfo selected_route;
  selected_route.UseDirect();
  delegate->OnResolveProxy(GURL("https://target.example/"),
                           net::NetworkAnonymizationKey(), "GET",
                           net::ProxyRetryInfoMap(), &selected_route);
  ASSERT_FALSE(selected_route.is_direct());
  EXPECT_EQ(selected_route.proxy_chain().First().GetPort(), 24001u);

  // Switch back to manual with zero sites: re-publishing loopback registration
  // must replace the stale site rules with an empty reverse_bypass config so
  // unmatched URLs resolve DIRECT instead of resurrecting deleted site rules.
  prefs->SetString(aegis::prefs::kWebsiteAccelerationMode, "manual");
  prefs->ClearPref(aegis::prefs::kWebsiteAcceleratedSites);
  base::test::TestFuture<bool> pub2;
  transport_->PublishAccountLoopbackRegistrationWithAck(
      owner_, 24002, "Basic dXNlcjpwYXNz", pub2.GetCallback());
  EXPECT_TRUE(pub2.Get());

  net::ProxyInfo cleared_route;
  cleared_route.UseDirect();
  delegate->OnResolveProxy(GURL("https://target.example/"),
                           net::NetworkAnonymizationKey(), "GET",
                           net::ProxyRetryInfoMap(), &cleared_route);
  EXPECT_TRUE(cleared_route.is_direct());
}

TEST_F(AccessAccountNodeSourceTest,
       SeamlessPreExpiryLeaseRenewalPreparesStandbyAndCutsOverWithoutFence) {
  SelectManualTestSite(profile_.get());
  base::TimeDelta simulated_boottime = base::Hours(1);
  source_->SetBootTimeClockForTesting(base::BindRepeating(
      [](base::TimeDelta* now) { return *now; }, &simulated_boottime));
  source_->SetLoopbackLeaseForTesting(base::Hours(6));
  source_->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));
  ManualAckCustomProxyConfigClient client(
      std::move(context_params_.custom_proxy_config_client_receiver));

  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-seamless-renew",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1}});

  base::test::TestFuture<bool> ready;
  source_->EnsureReadyForRequest(owner_, ready.GetCallback());
  environment_.RunUntilIdle();
  ASSERT_EQ(staged_launched_.size(), 1u);
  ASSERT_EQ(client.updates.size(), 1u);
  client.FlushNextAck();
  environment_.RunUntilIdle();
  EXPECT_TRUE(ready.Get());
  EXPECT_TRUE(staged_launched_[0]->activated);
  EXPECT_TRUE(client.updates.empty());

  // Advance to 5h35m (past proactive 5h30m renewal, before 6h hard expiry) and
  // pause standby Prepare so we verify zero 127.0.0.1:1 fence during Prepare.
  simulated_boottime += base::Hours(5) + base::Minutes(35);
  pause_next_staged_prepare_ = true;
  source_->TriggerLeaseRenewalForTesting();
  environment_.RunUntilIdle();

  ASSERT_EQ(staged_launched_.size(), 2u);
  ASSERT_TRUE(staged_launched_[1]->pending_prepare);
  EXPECT_FALSE(staged_launched_[0]->revoked_forwarding);
  EXPECT_FALSE(staged_launched_[0]->stopped);
  EXPECT_TRUE(source_->is_ready());
  EXPECT_EQ(source_->active_port(), staged_launched_[0]->port);
  EXPECT_TRUE(client.updates.empty());

  // Finish standby Prepare -> NetworkService receives one atomic cutover update
  // pointing directly to core #2's port with rotated credentials (no fence).
  std::move(staged_launched_[1]->pending_prepare)
      .Run({.ready = true,
            .port = staged_launched_[1]->port,
            .registration_id = staged_launched_[1]->registration_id,
            .local_credentials = net::AuthCredentials(
                base::ASCIIToUTF16(staged_launched_[1]->username),
                base::ASCIIToUTF16(staged_launched_[1]->password)),
            .transport = aegis_access::RegisteredProxyTransport::kHttp});
  environment_.RunUntilIdle();

  ASSERT_EQ(client.updates.size(), 1u);
  ASSERT_EQ(client.updates.front()
                .config->rules.single_proxies.AllChains()
                .size(),
            1u);
  EXPECT_EQ(client.updates.front()
                .config->rules.single_proxies.AllChains()[0]
                .First()
                .GetPort(),
            staged_launched_[1]->port);
  EXPECT_FALSE(staged_launched_[1]->activated);
  EXPECT_FALSE(staged_launched_[0]->stopped);

  // A site choice made during cutover must wait for the standby core instead
  // of republishing the port that the upcoming ACK will retire.
  base::ListValue changed_sites;
  changed_sites.Append("second.org");
  prefs->SetList(aegis::prefs::kWebsiteAcceleratedSites,
                 std::move(changed_sites));
  base::test::TestFuture<bool> reconcile_done;
  source_->ReconcileAndroidSiteAndModeConfig(
      /*enterprise_proxy_managed=*/false, reconcile_done.GetCallback());
  environment_.RunUntilIdle();
  ASSERT_EQ(client.updates.size(), 1u);
  EXPECT_FALSE(reconcile_done.IsReady());

  // Single cutover ACK retires old core #1 and immediately activates core #2.
  client.FlushNextAck();
  environment_.RunUntilIdle();
  EXPECT_TRUE(staged_launched_[0]->revoked_forwarding);
  EXPECT_TRUE(staged_launched_[0]->stopped);
  EXPECT_TRUE(staged_launched_[1]->activated);
  EXPECT_TRUE(source_->is_ready());
  EXPECT_EQ(source_->active_port(), staged_launched_[1]->port);
  ASSERT_EQ(client.updates.size(), 1u);
  net::ProxyInfo new_site;
  client.updates.front().config->rules.Apply(GURL("https://second.org/"),
                                             &new_site);
  EXPECT_EQ(new_site.proxy_chain().First().GetPort(), staged_launched_[1]->port);
  EXPECT_FALSE(reconcile_done.IsReady());
  client.FlushNextAck();
  EXPECT_TRUE(reconcile_done.Get());
}

TEST_F(
    AccessAccountNodeSourceTest,
    FalseRemovalAckWithLiveContextRetainsPortUntilRemainingContextAcksOrDisconnects) {
  auto* prefs = profile_->GetPrefs();
  prefs->SetString(aegis::prefs::kWebsiteAccelerationMode, "manual");
  {
    base::ListValue sites;
    sites.Append("target.example");
    prefs->SetList(aegis::prefs::kWebsiteAcceleratedSites, std::move(sites));
  }
  source_->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));

  auto client1 = std::make_unique<ManualAckCustomProxyConfigClient>(
      std::move(context_params_.custom_proxy_config_client_receiver));
  network::mojom::NetworkContextParams second_params;
  ASSERT_TRUE(AccessNetworkContextTransport::ConfigureNetworkContext(
      profile_.get(), {}, &second_params));
  auto client2 = std::make_unique<ManualAckCustomProxyConfigClient>(
      std::move(second_params.custom_proxy_config_client_receiver));

  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-false-ack",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1}});

  base::test::TestFuture<bool> ready;
  source_->EnsureReadyForRequest(owner_, ready.GetCallback());
  environment_.RunUntilIdle();
  ASSERT_EQ(staged_launched_.size(), 1u);
  ASSERT_EQ(client1->updates.size(), 1u);
  ASSERT_EQ(client2->updates.size(), 1u);
  client1->FlushNextAck();
  client2->FlushNextAck();
  environment_.RunUntilIdle();
  EXPECT_TRUE(ready.Get());
  EXPECT_TRUE(staged_launched_[0]->activated);

  // Sign-out sends removal updates to both attached clients.
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "",
       .generation = 2,
       .loading = false,
       .failed = false,
       .session_revoked = true});
  environment_.RunUntilIdle();
  EXPECT_TRUE(staged_launched_[0]->revoked_forwarding);
  EXPECT_FALSE(staged_launched_[0]->stopped);
  ASSERT_EQ(client1->updates.size(), 1u);
  ASSERT_EQ(client2->updates.size(), 1u);

  // Drop client1 without ACKing, then flush client2 -> removal barrier settles
  // with acked==false while client2 is still live. Core #1 MUST NOT Stop() yet;
  // it stays parked until client2 ACKs the follow-up removal update.
  client1.reset();
  environment_.RunUntilIdle();
  client2->FlushNextAck();
  environment_.RunUntilIdle();

  EXPECT_FALSE(staged_launched_[0]->stopped);
  EXPECT_EQ(source_->retained_retiring_core_count_for_testing(), 1u);
  ASSERT_EQ(client2->updates.size(), 1u);

  // Once the remaining live context ACKs removal, parked core #1 stops cleanly.
  client2->FlushNextAck();
  environment_.RunUntilIdle();
  EXPECT_TRUE(staged_launched_[0]->stopped);
  EXPECT_EQ(source_->retained_retiring_core_count_for_testing(), 0u);
}

TEST_F(AccessAccountNodeSourceTest,
       StagedLoopbackPublishesEmptyReverseBypassConfigWhenNoSitesConfigured) {
  auto* prefs = profile_->GetPrefs();
  prefs->SetString(aegis::prefs::kWebsiteAccelerationMode, "manual");
  prefs->ClearPref(aegis::prefs::kWebsiteAcceleratedSites);
  source_->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));
  ManualAckCustomProxyConfigClient client(
      std::move(context_params_.custom_proxy_config_client_receiver));

  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-empty-manual",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1}});

  base::test::TestFuture<bool> ready;
  source_->EnsureReadyForRequest(owner_, ready.GetCallback());
  environment_.RunUntilIdle();

  ASSERT_EQ(staged_launched_.size(), 1u);
  ASSERT_EQ(client.updates.size(), 1u);
  EXPECT_FALSE(staged_launched_[0]->activated);
  ASSERT_TRUE(client.updates.front().config);
  EXPECT_TRUE(client.updates.front().config->rules.reverse_bypass);
  EXPECT_TRUE(client.updates.front().config->rules.bypass_rules.rules().empty());
  ASSERT_EQ(client.updates.front()
                .config->rules.single_proxies.AllChains()
                .size(),
            1u);
  EXPECT_EQ(client.updates.front()
                .config->rules.single_proxies.AllChains()[0]
                .First()
                .GetPort(),
            staged_launched_[0]->port);
  EXPECT_TRUE(client.updates.front()
                  .config->connect_tunnel_headers.HasHeader(
                      net::HttpRequestHeaders::kProxyAuthorization));

  client.FlushNextAck();
  environment_.RunUntilIdle();
  EXPECT_TRUE(staged_launched_[0]->activated);
  EXPECT_TRUE(ready.Get());
}

#if !BUILDFLAG(IS_ANDROID)
TEST_F(AccessAccountNodeSourceTest,
       DesktopNonStagedCoreLaunchesWithoutLiveDefaultClientAndPreservesDesktopPrefs) {
  // Simulate desktop unit tests (e.g. AccessWebsiteAccelerationControllerTest)
  // where the local NetworkContextParams receiver is dropped after SetUp().
  context_params_.custom_proxy_config_client_receiver.reset();
  environment_.RunUntilIdle();
  EXPECT_FALSE(transport_->HasDefaultPartitionClients());
  EXPECT_TRUE(transport_->OwnsConfiguredPartition(owner_));
  EXPECT_FALSE(transport_->IsAndroidAccountConfigManaged());

  auto* prefs = profile_->GetPrefs();
  {
    base::ListValue sites;
    sites.Append("keep.example");
    prefs->SetList(aegis::prefs::kWebsiteAcceleratedSites, std::move(sites));
  }

  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-desktop",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1}});

  base::test::TestFuture<AccessLocalCoreReady> ready;
  source_->EnsureReadyForPublication(owner_, ready.GetCallback());
  EXPECT_TRUE(ready.Get().ready);
  ASSERT_EQ(launched_.size(), 1u);

  // Explicit sign-out on desktop must not wipe desktop-managed prefs owned by
  // AccessWebsiteAccelerationController.
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "",
       .generation = 2,
       .loading = false,
       .failed = false,
       .session_revoked = true});
  EXPECT_EQ(prefs->GetList(aegis::prefs::kWebsiteAcceleratedSites).size(), 1u);
}
#else  // BUILDFLAG(IS_ANDROID)

TEST_F(AccessAccountNodeSourceTest,
       AndroidReconcileMatchesSubdomainsAndRepublishesAfterStage3bActivation) {
  auto* prefs = profile_->GetPrefs();
  prefs->SetString(aegis::prefs::kWebsiteAccelerationMode, "manual");
  {
    base::ListValue sites;
    sites.Append("example.com");
    prefs->SetList(aegis::prefs::kWebsiteAcceleratedSites, std::move(sites));
  }

  source_->SetCoreFactoryForTesting(base::BindRepeating(
      &AccessAccountNodeSourceTest::CreateStagedCore, base::Unretained(this)));
  ManualAckCustomProxyConfigClient client(
      std::move(context_params_.custom_proxy_config_client_receiver));

  const auto n1 = MakeValidatedNode("hk01", "hk1.example.com", 'A');
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-android-reconcile",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {n1}});

  base::test::TestFuture<bool> ready;
  source_->EnsureAndroidAccountRouteReady(ready.GetCallback());
  environment_.RunUntilIdle();

  // Stage 3a published the activating port; core is awaiting registration ACK.
  ASSERT_EQ(staged_launched_.size(), 1u);
  ASSERT_EQ(client.updates.size(), 1u);
  EXPECT_FALSE(staged_launched_[0]->activated);

  // Verify subdomain matching on the published manual reverse-bypass config.
  net::ProxyInfo sub_route;
  client.updates.front().config->rules.Apply(GURL("https://www.example.com/"),
                                             &sub_route);
  EXPECT_FALSE(sub_route.is_direct());
  net::ProxyInfo other_route;
  client.updates.front().config->rules.Apply(GURL("https://other.org/"),
                                             &other_route);
  EXPECT_TRUE(other_route.is_direct());

  // While Stage 3b is still in flight, add a second site and trigger reconcile.
  // Must defer republish without fencing over the activating port.
  {
    base::ListValue sites;
    sites.Append("example.com");
    sites.Append("second.org");
    prefs->SetList(aegis::prefs::kWebsiteAcceleratedSites, std::move(sites));
  }
  base::test::TestFuture<bool> reconcile_done;
  source_->ReconcileAndroidSiteAndModeConfig(
      /*enterprise_proxy_managed=*/false, reconcile_done.GetCallback());
  environment_.RunUntilIdle();
  EXPECT_EQ(client.updates.size(), 1u);
  EXPECT_FALSE(reconcile_done.IsReady());

  // Flushing Stage 3a ACK activates the core and immediately triggers a single
  // deferred republish containing both sites, keeping both `ready` and
  // `reconcile_done` waiting until that merged republish is ACKed.
  client.FlushNextAck();
  environment_.RunUntilIdle();
  EXPECT_TRUE(staged_launched_[0]->activated);
  EXPECT_FALSE(ready.IsReady());
  EXPECT_FALSE(reconcile_done.IsReady());
  ASSERT_EQ(client.updates.size(), 1u);

  net::ProxyInfo second_route;
  client.updates.front().config->rules.Apply(GURL("https://app.second.org/"),
                                             &second_route);
  EXPECT_FALSE(second_route.is_direct());

  client.FlushNextAck();
  environment_.RunUntilIdle();
  EXPECT_TRUE(ready.Get());
  EXPECT_TRUE(reconcile_done.Get());
}
#endif

TEST_F(AccessAccountNodeSourceTest,
       TieredSchedulerPromotesHysteria2DetectsUdpThrottleAndFallsBackToCdn) {
  aegis_access::PortalProxyNodeInput hy2_raw;
  hy2_raw.id = "hy01";
  hy2_raw.name = "US HY2 · Hysteria2";
  hy2_raw.host = "hy2.example.com";
  hy2_raw.port = 8443;
  hy2_raw.server_name = "hy2.example.com";
  hy2_raw.protocol = "hysteria2";
  hy2_raw.auth = "hy2-pass";
  const auto hy2 = aegis_access::ValidatePortalProxyNode(hy2_raw);
  ASSERT_TRUE(hy2.has_value());

  aegis_access::PortalProxyNodeInput cf_raw;
  cf_raw.id = "us-xhttp-cf";
  cf_raw.name = "US-XHTTP-CF · VLESS + XHTTP";
  cf_raw.host = "cf.example.com";
  cf_raw.port = 443;
  cf_raw.server_name = "cf.example.com";
  cf_raw.uuid = "550e8400-e29b-41d4-a716-446655440000";
  cf_raw.protocol = "vless";
  cf_raw.transport = "xhttp";
  cf_raw.security = "tls";
  cf_raw.path = "/xhttp";
  const auto cf = aegis_access::ValidatePortalProxyNode(cf_raw);
  ASSERT_TRUE(cf.has_value());

  const auto v1 = MakeValidatedNode("vless01", "v1.example.com", 'A');

  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-tiered",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {*hy2, *cf, v1}});

  base::test::TestFuture<AccessLocalCoreReady> ready;
  source_->EnsureReadyForPublication(owner_, ready.GetCallback());
  EXPECT_TRUE(ready.Get().ready);
  EXPECT_EQ(source_->active_tier_for_testing(),
            aegis_access::PortalNodeTier::kPrimaryDirect);

  // HD video + slow probe promotes to Tier 2 Hysteria2.
  source_->NotifyHighBandwidthVideoDemand();
  source_->SetProbeLatencyOverrideForTesting(320u);
  source_->TriggerHealthProbeForTesting();
  environment_.RunUntilIdle();
  EXPECT_EQ(source_->active_tier_for_testing(),
            aegis_access::PortalNodeTier::kUdpBoost);

  // Slower probe on Hysteria2 detects local UDP throttling and returns to Tier 1.
  source_->SetProbeLatencyOverrideForTesting(600u);
  source_->TriggerHealthProbeForTesting();
  environment_.RunUntilIdle();
  EXPECT_TRUE(source_->udp_throttled_in_current_network_for_testing());
  EXPECT_EQ(source_->active_tier_for_testing(),
            aegis_access::PortalNodeTier::kPrimaryDirect);

  // Hard failure of Tier 1 while UDP is throttled immediately falls back to Tier 3 CDN.
  ASSERT_FALSE(launched_.empty());
  launched_.back()->stopped_callback.Run(launched_.back()->registration_id);
  environment_.RunUntilIdle();
  EXPECT_EQ(source_->active_tier_for_testing(),
            aegis_access::PortalNodeTier::kCdnFallback);
}

}  // namespace
}  // namespace aegis::access
