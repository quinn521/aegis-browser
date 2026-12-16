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
#include "chrome/browser/aegis/access/access_site_proxy_bubble_controller.h"
#include "chrome/browser/net/profile_network_context_service.h"
#include "chrome/browser/net/profile_network_context_service_factory.h"
#include "chrome/browser/ui/webui/aegis/link_account_core.h"
#include "chrome/browser/ui/webui/aegis/link_portal_origin.h"
#include "chrome/test/base/testing_profile.h"
#include "components/prefs/pref_service.h"
#include "components/proxy_config/proxy_config_dictionary.h"
#include "components/proxy_config/proxy_config_pref_names.h"
#include "content/public/test/browser_task_environment.h"
#include "crypto/hash.h"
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

  EXPECT_EQ(controller_->EffectiveMode(), WebsiteAccelerationMode::kManual);
  auto initial_cfg = transport_->BuildConfigForTesting({});
  ASSERT_TRUE(initial_cfg);
  EXPECT_EQ(initial_cfg->rules.type, net::ProxyConfig::ProxyRules::Type::EMPTY);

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

  net::ProxyInfo portal_route;
  fenced_cfg->rules.Apply(GURL(AEGIS_LINK_PORTAL_ORIGIN), &portal_route);
  EXPECT_TRUE(portal_route.is_direct());
  net::ProxyInfo lan_route;
  fenced_cfg->rules.Apply(GURL("http://192.168.1.10/"), &lan_route);
  EXPECT_TRUE(lan_route.is_direct());
  net::ProxyInfo public_route;
  fenced_cfg->rules.Apply(GURL("https://wikipedia.org/"), &public_route);
  EXPECT_FALSE(public_route.is_direct());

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

  std::string webui_json;
  ASSERT_TRUE(
      base::JSONWriter::Write(controller_->BuildWebUiState(), &webui_json));
  EXPECT_EQ(webui_json.find("hk01"), std::string::npos);
  EXPECT_EQ(webui_json.find("Hidden Node"), std::string::npos);
  EXPECT_EQ(webui_json.find("global-secret"), std::string::npos);
  EXPECT_EQ(webui_json.find("nodes"), std::string::npos);
}

TEST_F(AccessWebsiteAccelerationControllerTest,
       AutomaticModeRoutesCrossRegionAndMergesGcsaWithSignOutCutoff) {
  using aegis_access::NetworkRegion;
  using aegis_access::NetworkRegionSource;
  using aegis_access::WebsiteAccelerationMode;
  using aegis_access::WebsiteSiteRouteChoice;

  // Bind verified account session + node + GCSA rules.
  aegis::link::SetAccountCoreSession(profile_.get(), "acct-auto");
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-auto",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {MakeNode("hk01", "hk1.example.com")}});
  const std::string gcsa_body =
      "+gcsa-custom.org\n-wikipedia.org\n!direct.gcsa-custom.org\n";
  const std::string gcsa_sha =
      base::HexEncodeLower(crypto::hash::Sha256(gcsa_body));
  auto gcsa_parsed = aegis_access::ParseAndVerifyGcsaPortalRules(
      "v1-" + gcsa_sha, gcsa_body, gcsa_sha, "2026-12-08T01:00:00Z");
  ASSERT_TRUE(gcsa_parsed.has_value());
  aegis::link::SetAccountGcsaRulesForTesting(profile_.get(), *gcsa_parsed);

  // Inject deterministic Mainland China region detection.
  controller_->SetRegionLookupForTesting(base::BindRepeating(
      [](base::OnceCallback<void(aegis_access::NetworkRegionDetection)> cb) {
        std::move(cb).Run({.ok = true,
                           .region = NetworkRegion::kMainlandChina,
                           .country_code = "CN"});
      }));
  ASSERT_TRUE(controller_->SetMode(WebsiteAccelerationMode::kAutomatic));
  environment_.RunUntilIdle();

  auto auto_cn_cfg = transport_->BuildConfigForTesting({});
  ASSERT_TRUE(auto_cn_cfg);
  EXPECT_TRUE(auto_cn_cfg->rules.reverse_bypass);

  auto is_proxied = [&](const char* url) {
    net::ProxyInfo info;
    auto_cn_cfg->rules.Apply(GURL(url), &info);
    return !info.is_direct();
  };

  // Community overseas (github.com) + GCSA proxy (gcsa-custom.org) accelerate.
  EXPECT_TRUE(is_proxied("https://github.com/"));
  EXPECT_TRUE(is_proxied("https://app.gcsa-custom.org/"));
  // GCSA DIRECT (-wikipedia.org, !direct.gcsa-custom.org) overrides Community
  // and GCSA PROXY rules.
  EXPECT_FALSE(is_proxied("https://zh.wikipedia.org/"));
  EXPECT_FALSE(is_proxied("https://direct.gcsa-custom.org/"));
  // Same-region Mainland China site (douban.com), portal, and region probe stay
  // direct.
  EXPECT_FALSE(is_proxied("https://www.douban.com/"));
  EXPECT_FALSE(is_proxied(AEGIS_LINK_PORTAL_ORIGIN));
  EXPECT_FALSE(is_proxied("https://ip.gcsa.com/api/ipasn?include_location=1"));

  // Per-site "使用原有连接" overrides GCSA/Community PROXY in Automatic mode.
  ASSERT_TRUE(controller_->SetSiteChoice(AccessSiteHost{"github.com"},
                                         WebsiteSiteRouteChoice::kUseOriginal));
  environment_.RunUntilIdle();
  auto orig_override_cfg = transport_->BuildConfigForTesting({});
  net::ProxyInfo gh_orig;
  orig_override_cfg->rules.Apply(GURL("https://gist.github.com/"), &gh_orig);
  EXPECT_TRUE(gh_orig.is_direct());

  // Switching Network Environment manually to Outside Mainland China flips
  // Community cross-region direction: Douban accelerates, GitHub stays direct.
  ASSERT_TRUE(controller_->SetSiteChoice(AccessSiteHost{"github.com"},
                                         WebsiteSiteRouteChoice::kFollowMode));
  ASSERT_TRUE(controller_->SetRegionPreference(
      NetworkRegionSource::kManual, NetworkRegion::kOutsideMainlandChina));
  environment_.RunUntilIdle();
  auto auto_outside_cfg = transport_->BuildConfigForTesting({});
  ASSERT_TRUE(auto_outside_cfg);
  net::ProxyInfo douban_outside;
  auto_outside_cfg->rules.Apply(GURL("https://www.douban.com/"),
                                &douban_outside);
  EXPECT_FALSE(douban_outside.is_direct());
  net::ProxyInfo gh_outside;
  auto_outside_cfg->rules.Apply(GURL("https://github.com/"), &gh_outside);
  EXPECT_TRUE(gh_outside.is_direct());

  // Sign-out immediately revokes GCSA rules so gcsa-custom.org stops matching,
  // while Community rules remain available without login (fail-closed until
  // signed back in or switched to Manual).
  aegis::link::SetAccountCoreSession(profile_.get(), "");
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "", .generation = 0, .loading = false, .failed = false});
  environment_.RunUntilIdle();
  auto signed_out_auto_cfg = transport_->BuildConfigForTesting({});
  ASSERT_TRUE(signed_out_auto_cfg);
  net::ProxyInfo gcsa_after_signout;
  signed_out_auto_cfg->rules.Apply(GURL("https://app.gcsa-custom.org/"),
                                   &gcsa_after_signout);
  EXPECT_TRUE(gcsa_after_signout.is_direct());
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

  EXPECT_EQ(otr_controller->EffectiveMode(), WebsiteAccelerationMode::kManual);
  EXPECT_FALSE(otr_controller->SetMode(WebsiteAccelerationMode::kGlobal));
  EXPECT_FALSE(otr_controller->SetMode(WebsiteAccelerationMode::kAutomatic));
  EXPECT_TRUE(otr_controller->OriginalConnectionSites().empty());
  ASSERT_TRUE(otr_controller->SetSiteChoice(AccessSiteHost{"otr-only.example"},
                                            WebsiteSiteRouteChoice::kUseOriginal));
  EXPECT_FALSE(controller_->IsOriginalConnectionSite(
      AccessSiteHost{"otr-only.example"}));

  controller_->SetEnterpriseProxyManagedForTesting(true);
  const auto managed_snap =
      controller_->SnapshotForCommittedUrl(GURL("https://example.com/"));
  EXPECT_EQ(managed_snap.global_evaluation.availability,
            GlobalModeAvailability::kManagedByEnterprisePolicy);
  auto managed_cfg = transport_->BuildConfigForTesting({});
  ASSERT_TRUE(managed_cfg);
  EXPECT_EQ(managed_cfg->rules.type, net::ProxyConfig::ProxyRules::Type::EMPTY);
}

TEST_F(
    AccessWebsiteAccelerationControllerTest,
    DevAlphaCategoriesAndCustomImportEnforceTenLayerPrecedenceAndBetaFailsClosed) {
  using aegis_access::CommunityRuleScope;
  using aegis_access::NetworkRegion;
  using aegis_access::NetworkRegionSource;
  using aegis_access::OverseasCategory;
  using aegis_access::WebsiteAccelerationMode;
  using aegis_access::WebsiteSiteRouteChoice;

  controller_->SetDevAlphaExtensionsAllowedForTesting(true);
  aegis::link::SetAccountCoreSession(profile_.get(), "acct-dev");
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-dev",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {MakeNode("hk01", "hk1.example.com")}});

  // GCSA rules have -wikipedia.org (Layer 8 DIRECT) and +gcsa-custom.org (Layer 9 PROXY).
  const std::string gcsa_body = "+gcsa-custom.org\n-wikipedia.org\n";
  const std::string gcsa_sha =
      base::HexEncodeLower(crypto::hash::Sha256(gcsa_body));
  auto gcsa_parsed = aegis_access::ParseAndVerifyGcsaPortalRules(
      "v1-" + gcsa_sha, gcsa_body, gcsa_sha, "2026-12-08T01:00:00Z");
  ASSERT_TRUE(gcsa_parsed.has_value());
  aegis::link::SetAccountGcsaRulesForTesting(profile_.get(), *gcsa_parsed);

  ASSERT_TRUE(controller_->SetRegionPreference(NetworkRegionSource::kManual,
                                               NetworkRegion::kMainlandChina));
  ASSERT_TRUE(controller_->SetMode(WebsiteAccelerationMode::kAutomatic));

  // Narrow Community scope to AI + DEV only on DEV/Alpha.
  ASSERT_TRUE(controller_->SetCommunityScope(CommunityRuleScope::kCategories));
  ASSERT_TRUE(controller_->SetSelectedOverseasCategories(
      {OverseasCategory::kAi, OverseasCategory::kDevelopment}));

  // Valid custom .txt import:
  // +wikipedia.org & =dl.google.com (Layer 7 PROXY overriding Layer 8 DIRECT)
  // -github.com (Layer 7 DIRECT overriding Community DEV category PROXY)
  const auto imported = controller_->ImportCustomLocalRules(
      "# Custom DEV/Alpha rules\n"
      "+wikipedia.org\n"
      "=dl.google.com\n"
      "-github.com\n",
      "/tmp/private/dev-rules.txt");
  ASSERT_TRUE(imported.ok);

  // Subsequent malformed batch must be rejected whole-batch without corrupting
  // the active imported snapshot.
  const auto bad_import = controller_->ImportCustomLocalRules(
      "+valid-line.org\nmissing-prefix.org\n", "broken.txt");
  EXPECT_FALSE(bad_import.ok);
  EXPECT_EQ(bad_import.error_line, 2u);
  ASSERT_TRUE(controller_->ActiveCustomRulesSnapshot().has_value());
  EXPECT_EQ(controller_->ActiveCustomRulesSnapshot()->file_name,
            "dev-rules.txt");

  // Per-site "使用原有连接" (Layer 3) on en.wikipedia.org.
  ASSERT_TRUE(controller_->SetSiteChoice(AccessSiteHost{"en.wikipedia.org"},
                                         WebsiteSiteRouteChoice::kUseOriginal));
  environment_.RunUntilIdle();

  auto dev_cfg = transport_->BuildConfigForTesting({});
  ASSERT_TRUE(dev_cfg);
  auto is_proxied = [](const network::mojom::CustomProxyConfigPtr& cfg,
                       const char* url) {
    net::ProxyInfo info;
    cfg->rules.Apply(GURL(url), &info);
    return !info.is_direct();
  };

  // Selected AI category (chatgpt.com) accelerates; unselected NEWS
  // (www.nytimes.com) stays direct.
  EXPECT_TRUE(is_proxied(dev_cfg, "https://chatgpt.com/"));
  EXPECT_FALSE(is_proxied(dev_cfg, "https://www.nytimes.com/"));
  // Layer 7 Custom DIRECT (-github.com) overrides selected DEV category.
  EXPECT_FALSE(is_proxied(dev_cfg, "https://github.com/"));
  // Layer 7 Custom PROXY (+wikipedia.org, =dl.google.com) overrides Layer 8
  // GCSA DIRECT (-wikipedia.org) and Community exclusion (-dl.google.com)!
  EXPECT_TRUE(is_proxied(dev_cfg, "https://zh.wikipedia.org/"));
  EXPECT_TRUE(is_proxied(dev_cfg, "https://dl.google.com/"));
  // Layer 3 Per-site original (en.wikipedia.org) and Layer 4 mandatory bypasses
  // override Layer 7 Custom PROXY!
  EXPECT_FALSE(is_proxied(dev_cfg, "https://en.wikipedia.org/"));
  EXPECT_FALSE(is_proxied(dev_cfg, AEGIS_LINK_PORTAL_ORIGIN));
  EXPECT_FALSE(
      is_proxied(dev_cfg, "https://ip.erjinyi.com/api/ipasn?include_location=1"));

  // Simulate Beta channel (dev_alpha_extensions = false):
  // - WebUI state hides devAlphaExtensions, customRules, and category scope
  // - WebUI mutations to categories/import are ignored
  // - Routing ignores persisted category narrowing & custom rules (whole-set
  //   Community accelerates www.nytimes.com, and GCSA -wikipedia.org wins!).
  controller_->SetDevAlphaExtensionsAllowedForTesting(false);
  environment_.RunUntilIdle();

  const auto beta_webui = controller_->BuildWebUiState();
  EXPECT_FALSE(beta_webui.FindBool("devAlphaExtensions").value_or(true));
  EXPECT_FALSE(beta_webui.FindBool("globalModeAdmitted").value_or(true));
  EXPECT_EQ(beta_webui.FindDict("customRules"), nullptr);
  const auto* beta_comm = beta_webui.FindDict("communityRules");
  ASSERT_NE(beta_comm, nullptr);
  EXPECT_EQ(beta_comm->FindString("scope"), nullptr);

  EXPECT_FALSE(controller_->SetCommunityScope(CommunityRuleScope::kCategories));
  EXPECT_FALSE(
      controller_->ImportCustomLocalRules("+beta-blocked.org\n", "b.txt").ok);
  EXPECT_FALSE(controller_->SetMode(WebsiteAccelerationMode::kGlobal));
  EXPECT_NE(controller_->EffectiveMode(), WebsiteAccelerationMode::kGlobal);

  auto beta_cfg = transport_->BuildConfigForTesting({});
  ASSERT_TRUE(beta_cfg);
  EXPECT_TRUE(is_proxied(beta_cfg, "https://www.nytimes.com/"));
  EXPECT_TRUE(is_proxied(beta_cfg, "https://github.com/"));
  EXPECT_FALSE(is_proxied(beta_cfg, "https://zh.wikipedia.org/"));
  EXPECT_FALSE(is_proxied(beta_cfg, "https://dl.google.com/"));
}

TEST_F(AccessWebsiteAccelerationControllerTest,
       Layer4MandatoryDirectBypassBlocksBubbleAndFailedRetry) {
  aegis::link::SetAccountSessionForTesting(
      profile_.get(), "acct_layer4",
      {MakeNode("node-1", "198.51.100.11")});
  environment_.RunUntilIdle();

  auto* bubble = AccessSiteProxyBubbleController::GetOrCreate(profile_.get());
  ASSERT_NE(bubble, nullptr);

  const GURL portal(AEGIS_LINK_PORTAL_ORIGIN);
  ASSERT_TRUE(portal.is_valid() && portal.has_host());
  const std::string portal_host = std::string(portal.host());
  const std::vector<std::string> bypass_hosts = {
      portal_host,
      "sub." + portal_host,
      "ip.gcsa.com",
      "ip.erjinyi.com",
  };
  for (const std::string& raw_host : bypass_hosts) {
    const auto parsed = MakeAccessSiteHost(raw_host);
    ASSERT_TRUE(parsed.host.has_value()) << raw_host;
    EXPECT_FALSE(bubble->RequestHostProxySession(*parsed.host, /*enabled=*/true))
        << raw_host;

    base::test::TestFuture<bool> retry_done;
    bubble->RequestFailedNavigationProxy(
        GURL("https://" + raw_host + "/"), retry_done.GetCallback());
    EXPECT_FALSE(retry_done.Get()) << raw_host;
  }
}

}  // namespace
}  // namespace aegis::access
