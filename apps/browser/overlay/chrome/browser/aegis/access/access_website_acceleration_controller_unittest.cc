// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_website_acceleration_controller.h"

#include <memory>
#include <string>
#include <utility>
#include <vector>

#include "base/files/scoped_temp_dir.h"
#include "base/functional/bind.h"
#include "base/json/json_writer.h"
#include "base/strings/string_number_conversions.h"
#include "base/test/test_future.h"
#include "chrome/browser/aegis/access/access_account_node_source.h"
#include "chrome/browser/aegis/access/access_build_channel.h"
#include "chrome/browser/aegis/access/access_network_context_transport.h"
#include "chrome/browser/aegis/access/access_service_coordinator.h"
#include "chrome/browser/net/profile_network_context_service.h"
#include "chrome/browser/net/profile_network_context_service_factory.h"
#include "chrome/browser/ui/webui/aegis/link_portal_origin.h"
#include "chrome/test/base/testing_profile.h"
#include "components/prefs/pref_service.h"
#include "components/proxy_config/proxy_config_dictionary.h"
#include "components/proxy_config/proxy_config_pref_names.h"
#include "content/public/test/browser_task_environment.h"
#include "net/base/auth.h"
#include "net/http/http_request_headers.h"
#include "net/proxy_resolution/proxy_info.h"
#include "services/network/public/mojom/network_context.mojom.h"
#include "testing/gtest/include/gtest/gtest.h"
#include "url/gurl.h"

namespace aegis::access {
namespace {

aegis_access::ValidatedPortalProxyNode MakeNode(const std::string& id,
                                                const std::string& host,
                                                char key_fill = 'A') {
  aegis_access::PortalProxyNodeInput raw;
  raw.id = id;
  raw.name = "Hidden Node " + id;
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

class FakeGlobalCoreAdapter final
    : public AccessAccountNodeSource::CoreAdapter {
 public:
  explicit FakeGlobalCoreAdapter(uint16_t port) : port_(port) {}
  ~FakeGlobalCoreAdapter() override = default;

  void Prepare(
      base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
    std::move(completion)
        .Run({.ready = true,
              .port = port_,
              .registration_id = "reg-" + base::NumberToString(port_),
              .local_credentials =
                  net::AuthCredentials(u"global-user", u"global-secret"),
              .transport = aegis_access::RegisteredProxyTransport::kHttp});
  }

  void Verify(
      base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
    Prepare(std::move(completion));
  }

  void Stop(base::OnceClosure completion) override {
    std::move(completion).Run();
  }

  void SetStoppedCallback(
      base::RepeatingCallback<void(std::string)> callback) override {
    stopped_ = std::move(callback);
  }

 private:
  uint16_t port_ = 0;
  base::RepeatingCallback<void(std::string)> stopped_;
};

class AccessWebsiteAccelerationControllerTest : public testing::Test {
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
    // Bind a dummy pipe or keep default partition configured; in unit tests
    // without live NetworkContext consumers we inspect BuildConfigForTesting.
    transport_ = AccessNetworkContextTransport::Get(profile_.get());
    ASSERT_TRUE(transport_);

    source_ = AccessAccountNodeSource::GetOrCreate(profile_.get());
    ASSERT_TRUE(source_);
    source_->SetHealthIntervalsForTesting(base::Hours(1), base::Hours(1));
    source_->SetCoreFactoryForTesting(base::BindRepeating(
        [](uint16_t* counter, scoped_refptr<AccessCoreLogStore>,
           const std::string&)
            -> std::unique_ptr<AccessAccountNodeSource::CoreAdapter> {
          const uint16_t port = ++(*counter);
          return std::make_unique<FakeGlobalCoreAdapter>(port);
        },
        &next_port_));

    controller_ =
        AccessWebsiteAccelerationController::GetOrCreate(profile_.get());
    ASSERT_TRUE(controller_);
  }

  content::BrowserTaskEnvironment environment_;
  base::ScopedTempDir temp_dir_;
  std::unique_ptr<TestingProfile> profile_;
  raw_ptr<AccessNetworkContextTransport> transport_ = nullptr;
  raw_ptr<AccessAccountNodeSource> source_ = nullptr;
  raw_ptr<AccessWebsiteAccelerationController> controller_ = nullptr;
  uint16_t next_port_ = 23000;
};

TEST_F(AccessWebsiteAccelerationControllerTest,
       GlobalModeFailsClosedWhileSignedOutAndActivatesWithBypassesOnSignIn) {
  using aegis_access::GlobalModeAvailability;
  using aegis_access::WebsiteAccelerationMode;
  using aegis_access::WebsiteSiteRouteChoice;

  // Fresh install defaults to Manual mode with empty partition proxy config.
  EXPECT_EQ(controller_->EffectiveMode(), WebsiteAccelerationMode::kManual);
  auto initial_cfg = transport_->BuildConfigForTesting({});
  ASSERT_TRUE(initial_cfg);
  EXPECT_EQ(initial_cfg->rules.type, net::ProxyConfig::ProxyRules::Type::EMPTY);

  // Switching to Global while signed out installs fail-closed 127.0.0.1:1 with
  // empty Proxy-Authorization and offers explicit "切回手动".
  base::test::TestFuture<bool> set_global;
  ASSERT_TRUE(controller_->SetMode(WebsiteAccelerationMode::kGlobal,
                                   set_global.GetCallback()));
  EXPECT_TRUE(set_global.Get());
  auto signed_out_snap =
      controller_->SnapshotForCommittedUrl(GURL("https://wikipedia.org/"));
  EXPECT_EQ(signed_out_snap.global_evaluation.availability,
            GlobalModeAvailability::kSignedOut);
  EXPECT_TRUE(signed_out_snap.global_evaluation.fail_closed);
  EXPECT_TRUE(signed_out_snap.global_evaluation.offer_switch_to_manual);

  auto fenced_cfg = transport_->BuildConfigForTesting({});
  ASSERT_TRUE(fenced_cfg);
  EXPECT_EQ(fenced_cfg->connect_tunnel_headers
                .GetHeader(net::HttpRequestHeaders::kProxyAuthorization)
                .value_or("missing"),
            "");

  // Portal and LAN still bypass the fail-closed Global gate so login works.
  net::ProxyInfo portal_route;
  fenced_cfg->rules.Apply(GURL(AEGIS_LINK_PORTAL_ORIGIN), &portal_route);
  EXPECT_TRUE(portal_route.is_direct());
  net::ProxyInfo lan_route;
  fenced_cfg->rules.Apply(GURL("http://192.168.1.10/"), &lan_route);
  EXPECT_TRUE(lan_route.is_direct());
  net::ProxyInfo public_route;
  fenced_cfg->rules.Apply(GURL("https://wikipedia.org/"), &public_route);
  EXPECT_FALSE(public_route.is_direct());

  // Portal session + node catalog arrival automatically prepares hidden node
  // and upgrades <default> partition to authenticated loopback tunnel.
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-1",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {MakeNode("hk01", "hk1.example.com")}});
  environment_.RunUntilIdle();

  auto ready_snap =
      controller_->SnapshotForCommittedUrl(GURL("https://wikipedia.org/"));
  EXPECT_EQ(ready_snap.global_evaluation.availability,
            GlobalModeAvailability::kReady);
  EXPECT_FALSE(ready_snap.global_evaluation.fail_closed);

  auto live_cfg = transport_->BuildConfigForTesting({});
  ASSERT_TRUE(live_cfg);
  const auto auth = live_cfg->connect_tunnel_headers.GetHeader(
      net::HttpRequestHeaders::kProxyAuthorization);
  ASSERT_TRUE(auth.has_value());
  EXPECT_TRUE(auth->starts_with("Basic "));

  // Per-site "使用原有连接" bypasses Global proxy for that site and subdomains,
  // and "清除站点选择" restores Global proxying.
  base::test::TestFuture<void> set_orig;
  ASSERT_TRUE(controller_->SetSiteChoice(
      AccessSiteHost{"wikipedia.org"}, WebsiteSiteRouteChoice::kUseOriginal,
      set_orig.GetCallback()));
  ASSERT_TRUE(set_orig.Wait());
  auto orig_cfg = transport_->BuildConfigForTesting({});
  net::ProxyInfo wiki_orig;
  orig_cfg->rules.Apply(GURL("https://zh.wikipedia.org/wiki/Test"), &wiki_orig);
  EXPECT_TRUE(wiki_orig.is_direct());

  base::test::TestFuture<void> clear_orig;
  ASSERT_TRUE(controller_->SetSiteChoice(
      AccessSiteHost{"wikipedia.org"}, WebsiteSiteRouteChoice::kFollowMode,
      clear_orig.GetCallback()));
  ASSERT_TRUE(clear_orig.Wait());
  auto restored_cfg = transport_->BuildConfigForTesting({});
  net::ProxyInfo wiki_proxied;
  restored_cfg->rules.Apply(GURL("https://zh.wikipedia.org/wiki/Test"),
                            &wiki_proxied);
  EXPECT_FALSE(wiki_proxied.is_direct());

  // Sanitized WebUI payload never exposes node IDs, names, or credentials.
  std::string webui_json;
  ASSERT_TRUE(
      base::JSONWriter::Write(controller_->BuildWebUiState(), &webui_json));
  EXPECT_EQ(webui_json.find("hk01"), std::string::npos);
  EXPECT_EQ(webui_json.find("Hidden Node"), std::string::npos);
  EXPECT_EQ(webui_json.find("global-secret"), std::string::npos);
  EXPECT_EQ(webui_json.find("nodes"), std::string::npos);
}

TEST_F(AccessWebsiteAccelerationControllerTest,
       PrivateProfileStaysIndependentManualAndEnterprisePolicyOverridesGlobal) {
  using aegis_access::GlobalModeAvailability;
  using aegis_access::WebsiteAccelerationMode;
  using aegis_access::WebsiteSiteRouteChoice;

  ASSERT_TRUE(controller_->SetMode(WebsiteAccelerationMode::kGlobal));
  ASSERT_TRUE(controller_->SetSiteChoice(AccessSiteHost{"regular-only.example"},
                                         WebsiteSiteRouteChoice::kUseOriginal));

  Profile* otr = profile_->GetPrimaryOTRProfile(/*create_if_needed=*/true);
  ASSERT_TRUE(otr);
  auto* otr_controller =
      AccessWebsiteAccelerationController::GetOrCreate(otr);
  ASSERT_TRUE(otr_controller);

  // Private/OTR window never inherits regular-profile Global mode or site list.
  EXPECT_EQ(otr_controller->EffectiveMode(), WebsiteAccelerationMode::kManual);
  EXPECT_FALSE(otr_controller->SetMode(WebsiteAccelerationMode::kGlobal));
  EXPECT_TRUE(otr_controller->OriginalConnectionSites().empty());
  ASSERT_TRUE(otr_controller->SetSiteChoice(AccessSiteHost{"otr-only.example"},
                                            WebsiteSiteRouteChoice::kUseOriginal));
  EXPECT_FALSE(controller_->IsOriginalConnectionSite(
      AccessSiteHost{"otr-only.example"}));

  // Enterprise proxy policy takes precedence over regular-profile Global mode.
  controller_->SetEnterpriseProxyManagedForTesting(true);
  const auto managed_snap =
      controller_->SnapshotForCommittedUrl(GURL("https://example.com/"));
  EXPECT_EQ(managed_snap.global_evaluation.availability,
            GlobalModeAvailability::kManagedByEnterprisePolicy);
  auto managed_cfg = transport_->BuildConfigForTesting({});
  ASSERT_TRUE(managed_cfg);
  EXPECT_EQ(managed_cfg->rules.type, net::ProxyConfig::ProxyRules::Type::EMPTY);

  // Sign-out purges regular-profile per-site overrides and "切回手动" recovers.
  controller_->SetEnterpriseProxyManagedForTesting(std::nullopt);
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-1",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {MakeNode("hk01", "hk1.example.com")}});
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "", .generation = 0, .loading = false, .failed = false});
  EXPECT_TRUE(controller_->OriginalConnectionSites().empty());
  EXPECT_TRUE(
      controller_->SnapshotForCommittedUrl(GURL("https://example.com/"))
          .global_evaluation.offer_switch_to_manual);

  controller_->SwitchToManualMode();
  EXPECT_EQ(controller_->EffectiveMode(), WebsiteAccelerationMode::kManual);
  EXPECT_EQ(transport_->BuildConfigForTesting({})->rules.type,
            net::ProxyConfig::ProxyRules::Type::EMPTY);
}

}  // namespace
}  // namespace aegis::access
