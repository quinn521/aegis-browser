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
#include "build/build_config.h"
#include "chrome/browser/aegis/access/access_account_node_source.h"
#include "chrome/browser/aegis/access/access_build_channel.h"
#include "chrome/browser/aegis/access/access_network_context_transport.h"
#include "chrome/browser/aegis/access/access_service_coordinator.h"
#if !BUILDFLAG(IS_ANDROID)
#include "chrome/browser/aegis/access/access_site_proxy_bubble_controller.h"
#endif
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
#include "mojo/public/cpp/bindings/receiver.h"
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

#if BUILDFLAG(IS_ANDROID)
  bool RequiresPostRegistrationActivation() const override { return true; }

  void Activate(base::TimeDelta remaining_lease,
                base::OnceCallback<void(bool)> completion) override {
    std::move(completion).Run(true);
  }
#endif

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

#if BUILDFLAG(IS_ANDROID)
class AutoAckCustomProxyConfigClient final
    : public network::mojom::CustomProxyConfigClient {
 public:
  explicit AutoAckCustomProxyConfigClient(
      mojo::PendingReceiver<network::mojom::CustomProxyConfigClient> receiver)
      : receiver_(this, std::move(receiver)) {}

  void OnCustomProxyConfigUpdated(
      network::mojom::CustomProxyConfigPtr proxy_config,
      OnCustomProxyConfigUpdatedCallback callback) override {
    last_config_ = std::move(proxy_config);
    ++update_count_;
    std::move(callback).Run();
  }

  void OnAegisAccessPolicyPublished(
      network::mojom::AegisAccessPolicyPublicationMetadataPtr,
      OnAegisAccessPolicyPublishedCallback callback) override {
    std::move(callback).Run(true);
  }

  const network::mojom::CustomProxyConfigPtr& last_config() const {
    return last_config_;
  }
  size_t update_count() const { return update_count_; }

 private:
  mojo::Receiver<network::mojom::CustomProxyConfigClient> receiver_;
  network::mojom::CustomProxyConfigPtr last_config_;
  size_t update_count_ = 0;
};
#endif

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
#if BUILDFLAG(IS_ANDROID)
    if (params.custom_proxy_config_client_receiver.is_valid()) {
      proxy_config_client_ = std::make_unique<AutoAckCustomProxyConfigClient>(
          std::move(params.custom_proxy_config_client_receiver));
    }
#endif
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
#if BUILDFLAG(IS_ANDROID)
  std::unique_ptr<AutoAckCustomProxyConfigClient> proxy_config_client_;
#endif
  uint16_t next_port_ = 23000;
};

#if !BUILDFLAG(IS_ANDROID)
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
  aegis::link::SetAccountCoreSession(profile_.get(), "acct_layer4");
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct_layer4",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {MakeNode("node-1", "198.51.100.11")}});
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
#else  // BUILDFLAG(IS_ANDROID)

TEST_F(AccessWebsiteAccelerationControllerTest,
       AndroidManualAndGlobalModeWithPerSiteOverridesAndSubdomainMatching) {
  using aegis_access::WebsiteAccelerationMode;
  using aegis_access::WebsiteSiteRouteChoice;

  EXPECT_FALSE(controller_->IsAutomaticModeSupported());
  EXPECT_EQ(controller_->EffectiveMode(), WebsiteAccelerationMode::kManual);
  EXPECT_FALSE(controller_->SetMode(WebsiteAccelerationMode::kAutomatic));

  // Signed-out per-site acceleration must be rejected.
  EXPECT_FALSE(controller_->SetSiteChoice(AccessSiteHost{"example.com"},
                                          WebsiteSiteRouteChoice::kUseService));
  EXPECT_TRUE(controller_->AcceleratedSites().empty());

  // Bind signed-in account session and ready node catalog.
  aegis::link::SetAccountCoreSession(profile_.get(), "acct-android-1");
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-android-1",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {MakeNode("hk01", "hk1.example.com")}});
  environment_.RunUntilIdle();

  // Manual mode: selecting "www.example.com" persists canonical "example.com"
  // and accelerates both root and subdomains via <aegis-link-v1:...> while
  // keeping unrelated hosts direct.
  base::test::TestFuture<void> set_service;
  ASSERT_TRUE(controller_->SetSiteChoice(AccessSiteHost{"www.example.com"},
                                         WebsiteSiteRouteChoice::kUseService,
                                         set_service.GetCallback()));
  ASSERT_TRUE(set_service.Wait());
  EXPECT_EQ(controller_->GetSiteChoice(AccessSiteHost{"example.com"}),
            WebsiteSiteRouteChoice::kUseService);
  EXPECT_TRUE(controller_->IsAcceleratedSite(AccessSiteHost{"example.com"}));
  ASSERT_TRUE(proxy_config_client_ && proxy_config_client_->last_config());
  EXPECT_TRUE(proxy_config_client_->last_config()->rules.reverse_bypass);
  EXPECT_NE(proxy_config_client_->last_config()
                ->rules.bypass_rules.ToString()
                .find("<aegis-link-v1:"),
            std::string::npos);

  auto is_proxied = [&](const char* url) {
    net::ProxyInfo info;
    proxy_config_client_->last_config()->rules.Apply(GURL(url), &info);
    return !info.is_direct();
  };
  EXPECT_TRUE(is_proxied("https://example.com/"));
  EXPECT_TRUE(is_proxied("https://api.example.com/v1"));
  EXPECT_FALSE(is_proxied("https://other.org/"));

  const auto accel_snap =
      controller_->SnapshotForCommittedUrl(GURL("https://api.example.com/"));
  EXPECT_TRUE(accel_snap.site_accelerated_effectively);
  EXPECT_EQ(accel_snap.site_choice, WebsiteSiteRouteChoice::kUseService);

  // Switch to Global mode (DEV/Alpha admitted): unrelated host accelerates,
  // while per-site "使用原有连接" and mandatory bypasses remain direct.
  controller_->SetDevAlphaExtensionsAllowedForTesting(true);
  base::test::TestFuture<bool> set_global;
  ASSERT_TRUE(controller_->SetMode(WebsiteAccelerationMode::kGlobal,
                                   set_global.GetCallback()));
  EXPECT_TRUE(set_global.Get());
  EXPECT_EQ(controller_->EffectiveMode(), WebsiteAccelerationMode::kGlobal);
  EXPECT_TRUE(is_proxied("https://other.org/"));
  EXPECT_FALSE(is_proxied(AEGIS_LINK_PORTAL_ORIGIN));
  EXPECT_FALSE(is_proxied("http://192.168.1.10/"));

  base::test::TestFuture<void> set_orig;
  ASSERT_TRUE(controller_->SetSiteChoice(AccessSiteHost{"example.com"},
                                         WebsiteSiteRouteChoice::kUseOriginal,
                                         set_orig.GetCallback()));
  ASSERT_TRUE(set_orig.Wait());
  EXPECT_FALSE(is_proxied("https://example.com/"));
  EXPECT_FALSE(is_proxied("https://api.example.com/"));
  EXPECT_TRUE(is_proxied("https://other.org/"));

  // WebUI payload must stay strictly sanitized without node IDs/names/secrets.
  std::string webui_json;
  ASSERT_TRUE(
      base::JSONWriter::Write(controller_->BuildWebUiState(), &webui_json));
  EXPECT_EQ(webui_json.find("hk01"), std::string::npos);
  EXPECT_EQ(webui_json.find("Hidden Node"), std::string::npos);
  EXPECT_EQ(webui_json.find("global-secret"), std::string::npos);
  EXPECT_EQ(webui_json.find("nodes"), std::string::npos);
}

TEST_F(AccessWebsiteAccelerationControllerTest,
       AndroidGlobalFailClosedBlocksAndSwitchToManualRecovers) {
  using aegis_access::GlobalModeAvailability;
  using aegis_access::WebsiteAccelerationMode;

  controller_->SetDevAlphaExtensionsAllowedForTesting(true);
  base::test::TestFuture<bool> set_global;
  ASSERT_TRUE(controller_->SetMode(WebsiteAccelerationMode::kGlobal,
                                   set_global.GetCallback()));
  EXPECT_TRUE(set_global.Get());

  const auto blocked_snap =
      controller_->SnapshotForCommittedUrl(GURL("https://wikipedia.org/"));
  EXPECT_EQ(blocked_snap.global_evaluation.availability,
            GlobalModeAvailability::kSignedOut);
  EXPECT_TRUE(blocked_snap.global_evaluation.fail_closed);
  EXPECT_TRUE(blocked_snap.offer_switch_to_manual);
  ASSERT_TRUE(proxy_config_client_ && proxy_config_client_->last_config());
  EXPECT_FALSE(proxy_config_client_->last_config()->rules.reverse_bypass);

  net::ProxyInfo public_route;
  proxy_config_client_->last_config()->rules.Apply(GURL("https://wikipedia.org/"),
                                                   &public_route);
  EXPECT_FALSE(public_route.is_direct());
  net::ProxyInfo portal_route;
  proxy_config_client_->last_config()->rules.Apply(GURL(AEGIS_LINK_PORTAL_ORIGIN),
                                                   &portal_route);
  EXPECT_TRUE(portal_route.is_direct());

  // Explicit "切回手动" via WebUI action lifts the Global fence.
  base::DictValue switch_req;
  switch_req.Set("switchToManual", true);
  const base::DictValue result = controller_->HandleWebUiAction(switch_req);
  environment_.RunUntilIdle();
  EXPECT_EQ(controller_->EffectiveMode(), WebsiteAccelerationMode::kManual);
  EXPECT_EQ(result.FindString("mode") ? *result.FindString("mode") : "",
            "manual");
  EXPECT_FALSE(
      controller_->SnapshotForCommittedUrl(GURL("https://wikipedia.org/"))
          .global_evaluation.fail_closed);
  EXPECT_EQ(proxy_config_client_->last_config()->rules.type,
            net::ProxyConfig::ProxyRules::Type::EMPTY);
}

TEST_F(AccessWebsiteAccelerationControllerTest,
       AndroidBetaHidesRejectsAndDowngradesPersistedGlobalToManual) {
  using aegis_access::WebsiteAccelerationMode;
  using aegis_access::WebsiteSiteRouteChoice;

  aegis::link::SetAccountCoreSession(profile_.get(), "acct-android-beta");
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-android-beta",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {MakeNode("hk01", "hk1.example.com")}});
  environment_.RunUntilIdle();

  // Persist "global" while on DEV/Alpha, then transition to Beta channel.
  controller_->SetDevAlphaExtensionsAllowedForTesting(true);
  ASSERT_TRUE(controller_->SetMode(WebsiteAccelerationMode::kGlobal));
  environment_.RunUntilIdle();
  EXPECT_EQ(controller_->EffectiveMode(), WebsiteAccelerationMode::kGlobal);

  controller_->SetDevAlphaExtensionsAllowedForTesting(false);
  environment_.RunUntilIdle();
  EXPECT_EQ(controller_->EffectiveMode(), WebsiteAccelerationMode::kManual);
  const auto beta_state = controller_->BuildWebUiState();
  EXPECT_FALSE(beta_state.FindBool("globalModeAdmitted").value_or(true));
  EXPECT_EQ(
      beta_state.FindString("mode") ? *beta_state.FindString("mode") : "",
      "manual");

  // Beta rejects explicit writes to "global" via both C++ API and WebUI.
  profile_->GetPrefs()->SetString(aegis::prefs::kWebsiteAccelerationMode,
                                  "manual");
  EXPECT_FALSE(controller_->SetMode(WebsiteAccelerationMode::kGlobal));
  base::DictValue write_global;
  write_global.Set("mode", "global");
  controller_->HandleWebUiAction(write_global);
  EXPECT_EQ(profile_->GetPrefs()->GetString(
                aegis::prefs::kWebsiteAccelerationMode),
            "manual");

  // Per-site manual control still works while persisted "global" is
  // downgraded on Beta.
  profile_->GetPrefs()->SetString(aegis::prefs::kWebsiteAccelerationMode,
                                  "global");
  base::test::TestFuture<void> set_site;
  ASSERT_TRUE(controller_->SetSiteChoice(AccessSiteHost{"manual-only.org"},
                                         WebsiteSiteRouteChoice::kUseService,
                                         set_site.GetCallback()));
  ASSERT_TRUE(set_site.Wait());
  ASSERT_TRUE(proxy_config_client_ && proxy_config_client_->last_config());
  EXPECT_TRUE(proxy_config_client_->last_config()->rules.reverse_bypass);

  net::ProxyInfo selected;
  proxy_config_client_->last_config()->rules.Apply(
      GURL("https://manual-only.org/"), &selected);
  EXPECT_FALSE(selected.is_direct());
  net::ProxyInfo unrelated;
  proxy_config_client_->last_config()->rules.Apply(GURL("https://other.org/"),
                                                   &unrelated);
  EXPECT_TRUE(unrelated.is_direct());
}

TEST_F(AccessWebsiteAccelerationControllerTest,
       AndroidIncognitoIsStrictlyIsolatedAndCannotMutateRegularProfile) {
  using aegis_access::WebsiteAccelerationMode;
  using aegis_access::WebsiteSiteRouteChoice;

  controller_->SetDevAlphaExtensionsAllowedForTesting(true);
  aegis::link::SetAccountCoreSession(profile_.get(), "acct-android-otr");
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-android-otr",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {MakeNode("hk01", "hk1.example.com")}});
  environment_.RunUntilIdle();

  ASSERT_TRUE(controller_->SetMode(WebsiteAccelerationMode::kGlobal));
  ASSERT_TRUE(controller_->SetSiteChoice(AccessSiteHost{"regular.example"},
                                         WebsiteSiteRouteChoice::kUseOriginal));
  environment_.RunUntilIdle();

  Profile* otr = profile_->GetPrimaryOTRProfile(/*create_if_needed=*/true);
  ASSERT_TRUE(otr);
  auto* otr_controller = AccessWebsiteAccelerationController::GetOrCreate(otr);
  ASSERT_TRUE(otr_controller);

  EXPECT_EQ(otr_controller->EffectiveMode(), WebsiteAccelerationMode::kManual);
  EXPECT_FALSE(otr_controller->SetMode(WebsiteAccelerationMode::kGlobal));
  EXPECT_FALSE(otr_controller->SetMode(WebsiteAccelerationMode::kAutomatic));
  EXPECT_EQ(otr_controller->GetSiteChoice(AccessSiteHost{"regular.example"}),
            WebsiteSiteRouteChoice::kFollowMode);
  EXPECT_FALSE(otr_controller->SetSiteChoice(
      AccessSiteHost{"otr-site.example"}, WebsiteSiteRouteChoice::kUseService));
  EXPECT_FALSE(otr_controller->SetSiteChoice(
      AccessSiteHost{"otr-site.example"}, WebsiteSiteRouteChoice::kUseOriginal));
  EXPECT_FALSE(otr_controller->SetSiteChoice(
      AccessSiteHost{"regular.example"}, WebsiteSiteRouteChoice::kFollowMode));

  base::test::TestFuture<bool> otr_retry;
  otr_controller->RequestFailedNavigationProxy(GURL("https://otr-site.example/"),
                                               otr_retry.GetCallback());
  EXPECT_FALSE(otr_retry.Get());

  const auto otr_snap =
      otr_controller->SnapshotForCommittedUrl(GURL("https://regular.example/"));
  EXPECT_TRUE(otr_snap.is_off_the_record);
  EXPECT_EQ(otr_snap.account_service_status, "incognito_isolated");
  EXPECT_FALSE(otr_snap.site_accelerated_effectively);
  EXPECT_FALSE(otr_snap.global_evaluation.fail_closed);

  // Regular profile prefs must be completely unchanged.
  EXPECT_EQ(controller_->EffectiveMode(), WebsiteAccelerationMode::kGlobal);
  EXPECT_TRUE(
      controller_->IsOriginalConnectionSite(AccessSiteHost{"regular.example"}));
  EXPECT_FALSE(
      controller_->IsAcceleratedSite(AccessSiteHost{"otr-site.example"}));
  EXPECT_FALSE(
      controller_->IsOriginalConnectionSite(AccessSiteHost{"otr-site.example"}));
}

TEST_F(AccessWebsiteAccelerationControllerTest,
       AndroidFailedNavigationRetryPromotesRollsBackAndRespectsEnterprise) {
  using aegis_access::WebsiteSiteRouteChoice;

  aegis::link::SetAccountCoreSession(profile_.get(), "acct-retry");
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-retry",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {MakeNode("hk01", "hk1.example.com")}});
  environment_.RunUntilIdle();

  // Successful failed-navigation retry persists canonical site into
  // kWebsiteAcceleratedSites.
  base::test::TestFuture<bool> retry_ok;
  controller_->RequestFailedNavigationProxy(
      GURL("https://sub.retry-site.org/article"), retry_ok.GetCallback());
  EXPECT_TRUE(retry_ok.Get());
  EXPECT_TRUE(controller_->IsAcceleratedSite(AccessSiteHost{"retry-site.org"}));

  // Mandatory bypass hosts must be rejected without mutating prefs.
  for (const std::string& url : {std::string(AEGIS_LINK_PORTAL_ORIGIN),
                                 std::string("https://ip.gcsa.com/"),
                                 std::string("http://127.0.0.1:8080/")}) {
    base::test::TestFuture<bool> bypass_retry;
    controller_->RequestFailedNavigationProxy(GURL(url),
                                              bypass_retry.GetCallback());
    EXPECT_FALSE(bypass_retry.Get()) << url;
  }

  // Enterprise proxy policy precedence disables per-site mutations & retry.
  controller_->SetEnterpriseProxyManagedForTesting(true);
  EXPECT_FALSE(controller_->SetSiteChoice(AccessSiteHost{"blocked.org"},
                                          WebsiteSiteRouteChoice::kUseService));
  base::test::TestFuture<bool> ent_retry;
  controller_->RequestFailedNavigationProxy(GURL("https://blocked.org/"),
                                            ent_retry.GetCallback());
  EXPECT_FALSE(ent_retry.Get());
  controller_->SetEnterpriseProxyManagedForTesting(std::nullopt);

  // When no nodes are available, retry fails and rolls back kWebsiteAcceleratedSites.
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-retry",
       .generation = 2,
       .loading = false,
       .failed = false,
       .nodes = {}});
  environment_.RunUntilIdle();

  base::test::TestFuture<bool> retry_fail;
  controller_->RequestFailedNavigationProxy(GURL("https://rollback-site.org/"),
                                            retry_fail.GetCallback());
  EXPECT_FALSE(retry_fail.Get());
  EXPECT_FALSE(
      controller_->IsAcceleratedSite(AccessSiteHost{"rollback-site.org"}));
}

TEST_F(AccessWebsiteAccelerationControllerTest,
       AndroidSetSiteChoiceWaitsForLiveActivationBeforeReloadCallback) {
  using aegis_access::WebsiteSiteRouteChoice;

  class DeferredActivationCore final
      : public AccessAccountNodeSource::CoreAdapter {
   public:
    explicit DeferredActivationCore(
        base::OnceCallback<void(bool)>* activate_cb_out)
        : activate_cb_out_(activate_cb_out) {}
    ~DeferredActivationCore() override = default;

    bool RequiresPostRegistrationActivation() const override { return true; }

    void Prepare(
        base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
      std::move(completion)
          .Run({.ready = true,
                .port = 23999,
                .registration_id = "reg-deferred-23999",
                .local_credentials =
                    net::AuthCredentials(u"deferred-user", u"deferred-secret"),
                .transport = aegis_access::RegisteredProxyTransport::kHttp});
    }

    void Activate(base::TimeDelta,
                  base::OnceCallback<void(bool)> completion) override {
      *activate_cb_out_ = std::move(completion);
    }

    void Verify(
        base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
      Prepare(std::move(completion));
    }

    void Stop(base::OnceClosure completion) override {
      std::move(completion).Run();
    }

    void SetStoppedCallback(
        base::RepeatingCallback<void(std::string)>) override {}

   private:
    raw_ptr<base::OnceCallback<void(bool)>> activate_cb_out_;
  };

  base::OnceCallback<void(bool)> pending_activate;
  source_->SetCoreFactoryForTesting(base::BindRepeating(
      [](base::OnceCallback<void(bool)>* out, scoped_refptr<AccessCoreLogStore>,
         const std::string&)
          -> std::unique_ptr<AccessAccountNodeSource::CoreAdapter> {
        return std::make_unique<DeferredActivationCore>(out);
      },
      &pending_activate));

  aegis::link::SetAccountCoreSession(profile_.get(), "acct-deferred");
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-deferred",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {MakeNode("hk01", "hk1.example.com")}});
  environment_.RunUntilIdle();

  // First per-site acceleration must NOT invoke reload callback on the
  // 127.0.0.1:1 fail-closed fence ACK while core activation is still pending.
  bool reloaded = false;
  ASSERT_TRUE(controller_->SetSiteChoice(
      AccessSiteHost{"first-site.example"},
      WebsiteSiteRouteChoice::kUseService,
      base::BindOnce([](bool* flag) { *flag = true; }, &reloaded)));
  environment_.RunUntilIdle();
  EXPECT_FALSE(reloaded);
  ASSERT_TRUE(pending_activate);

  // Once Stage 3b activation finishes, reload callback fires and status is ready.
  std::move(pending_activate).Run(true);
  environment_.RunUntilIdle();
  EXPECT_TRUE(reloaded);
  const auto snap =
      controller_->SnapshotForCommittedUrl(GURL("https://first-site.example/"));
  EXPECT_EQ(snap.account_service_status, "ready");
}

TEST_F(AccessWebsiteAccelerationControllerTest,
       AndroidOverlappingFailedRetriesRollbackToOriginalChoice) {
  using aegis_access::WebsiteSiteRouteChoice;

  class DeferredFailCore final : public AccessAccountNodeSource::CoreAdapter {
   public:
    explicit DeferredFailCore(
        base::OnceCallback<void(AccessLocalCoreReady)>* prepare_cb_out)
        : prepare_cb_out_(prepare_cb_out) {}
    ~DeferredFailCore() override = default;

    void Prepare(
        base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
      *prepare_cb_out_ = std::move(completion);
    }

    void Verify(
        base::OnceCallback<void(AccessLocalCoreReady)> completion) override {
      std::move(completion).Run({});
    }

    void Stop(base::OnceClosure completion) override {
      std::move(completion).Run();
    }

    void SetStoppedCallback(
        base::RepeatingCallback<void(std::string)>) override {}

   private:
    raw_ptr<base::OnceCallback<void(AccessLocalCoreReady)>> prepare_cb_out_;
  };

  base::OnceCallback<void(AccessLocalCoreReady)> pending_prepare;
  source_->SetCoreFactoryForTesting(base::BindRepeating(
      [](base::OnceCallback<void(AccessLocalCoreReady)>* out,
         scoped_refptr<AccessCoreLogStore>, const std::string&)
          -> std::unique_ptr<AccessAccountNodeSource::CoreAdapter> {
        return std::make_unique<DeferredFailCore>(out);
      },
      &pending_prepare));

  aegis::link::SetAccountCoreSession(profile_.get(), "acct-overlap");
  source_->ApplyCatalogSnapshotForTesting(
      {.account_id = "acct-overlap",
       .generation = 1,
       .loading = false,
       .failed = false,
       .nodes = {MakeNode("hk01", "hk1.example.com")}});
  environment_.RunUntilIdle();

  const AccessSiteHost overlap_host{"overlap-site.org"};
  EXPECT_EQ(controller_->GetSiteChoice(overlap_host),
            WebsiteSiteRouteChoice::kFollowMode);

  base::test::TestFuture<bool> retry_one;
  base::test::TestFuture<bool> retry_two;
  controller_->RequestFailedNavigationProxy(GURL("https://overlap-site.org/a"),
                                            retry_one.GetCallback());
  controller_->RequestFailedNavigationProxy(GURL("https://overlap-site.org/b"),
                                            retry_two.GetCallback());
  EXPECT_TRUE(controller_->IsAcceleratedSite(overlap_host));
  ASSERT_TRUE(pending_prepare);

  // Fail core preparation so both overlapping waiters settle cleanly.
  std::move(pending_prepare).Run({});
  EXPECT_FALSE(retry_one.Get());
  EXPECT_FALSE(retry_two.Get());
  EXPECT_EQ(controller_->GetSiteChoice(overlap_host),
            WebsiteSiteRouteChoice::kFollowMode);
  EXPECT_FALSE(controller_->IsAcceleratedSite(overlap_host));
}
#endif  // !BUILDFLAG(IS_ANDROID)

}  // namespace
}  // namespace aegis::access
