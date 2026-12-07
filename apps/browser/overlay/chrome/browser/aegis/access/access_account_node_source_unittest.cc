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
#include "base/test/test_future.h"
#include "chrome/browser/aegis/access/access_build_channel.h"
#include "chrome/browser/aegis/access/access_identity_generation_source.h"
#include "chrome/browser/aegis/access/access_network_context_transport.h"
#include "chrome/browser/aegis/access/access_proxy_selection_generation_source.h"
#include "chrome/browser/aegis/access/access_published_request_runtime.h"
#include "chrome/browser/aegis/access/access_service_coordinator.h"
#include "chrome/browser/net/profile_network_context_service.h"
#include "chrome/browser/net/profile_network_context_service_factory.h"
#include "chrome/test/base/testing_profile.h"
#include "components/prefs/pref_service.h"
#include "components/proxy_config/proxy_config_dictionary.h"
#include "components/proxy_config/proxy_config_pref_names.h"
#include "content/public/test/browser_task_environment.h"
#include "net/base/auth.h"
#include "testing/gtest/include/gtest/gtest.h"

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
  void SetUp() override {
    if (!CanUseAccountAccelerationForCurrentBuild()) {
      GTEST_SKIP() << "Account acceleration is disabled on Release/Stable.";
    }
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

    network::mojom::NetworkContextParams params;
    ASSERT_TRUE(AccessNetworkContextTransport::ConfigureNetworkContext(
        profile_.get(), {}, &params));
    transport_ = AccessNetworkContextTransport::Get(profile_.get());
    ASSERT_TRUE(transport_);
    const auto owner =
        transport_->OwnerForPartition(AccessChannelForCurrentBuild(), {});
    ASSERT_TRUE(owner.has_value());
    owner_ = *owner;

    auto* coordinator = AccessServiceCoordinator::GetOrCreate(profile_.get());
    ASSERT_TRUE(coordinator);
    base::test::TestFuture<bool> restored;
    coordinator->InitializeForProfile(owner_, restored.GetCallback());
    ASSERT_TRUE(restored.Get());

    source_ = AccessAccountNodeSource::GetOrCreate(profile_.get());
    ASSERT_TRUE(source_);
    source_->SetHealthIntervalsForTesting(base::Hours(1), base::Hours(1));
    source_->SetCoreFactoryForTesting(base::BindRepeating(
        &AccessAccountNodeSourceTest::CreateCore, base::Unretained(this)));
  }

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

  content::BrowserTaskEnvironment environment_;
  base::ScopedTempDir temp_dir_;
  std::unique_ptr<TestingProfile> profile_;
  raw_ptr<AccessNetworkContextTransport> transport_ = nullptr;
  raw_ptr<AccessAccountNodeSource> source_ = nullptr;
  aegis_access::OwnershipKey owner_;
  std::deque<bool> next_prepare_outcomes_;
  std::vector<std::shared_ptr<FakeAccountCoreAdapter::SharedRecord>> launched_;
};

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

}  // namespace
}  // namespace aegis::access
