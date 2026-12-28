// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_core_log.h"

#include "base/values.h"
#include "chrome/browser/aegis/access/access_build_channel.h"
#include "chrome/browser/aegis/access/access_buildflags.h"
#include "testing/gtest/include/gtest/gtest.h"

namespace aegis::access {
namespace {
constexpr char kTime[] = "2026/11/11 13:14:15.123456 ";

bool HasDestinationRedactor(const std::vector<std::string>& values,
                            std::string_view target) {
  return std::ranges::find(values, '\0' + std::string(target)) != values.end();
}
// Run with each unbranded Aegis build variant, using the actual compiled
// channel resolver instead of substituting a Chromium DEV enum value.
TEST(AccessCoreLogTest, CurrentUnbrandedBuildChoosesDiagnosticDefault) {
  const auto identity = AccessBuildIdentityForCurrentBuild();
  if (identity.conflict) {
    EXPECT_EQ(DefaultCoreLogLevelForCurrentBuild(), "warning");
    return;
  }
  if (identity.product != aegis_access::AccessProductChannel::kUnknown) {
    std::string_view expected = "warning";
    if (identity.channel == aegis_access::ChannelNamespace::kDev)
      expected = "debug";
    if (identity.channel == aegis_access::ChannelNamespace::kAlpha)
      expected = "info";
    EXPECT_EQ(DefaultCoreLogLevelForCurrentBuild(), expected);
    return;
  }
#if BUILDFLAG(AEGIS_PRIVATE_TEST_NODE_ENABLED)
#if BUILDFLAG(AEGIS_BETA_TEST_NODE_ENABLED)
  EXPECT_EQ(DefaultCoreLogLevelForCurrentBuild(), "warning");
#else
  EXPECT_EQ(DefaultCoreLogLevelForCurrentBuild(), "info");
#endif
#elif BUILDFLAG(AEGIS_DEV_LOCAL_NODE_ALLOWED)
  EXPECT_EQ(DefaultCoreLogLevelForCurrentBuild(), "debug");
#else
  EXPECT_EQ(DefaultCoreLogLevelForCurrentBuild(), "warning");
#endif
}

TEST(AccessCoreLogTest, BuildChannelsChooseDiagnosticDefaults) {
  using Channel = aegis_access::BrowserReleaseChannel;
  using Bundled = aegis_access::ChannelNamespace;
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kDev, Bundled::kInvalid), "debug");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kCanary, Bundled::kInvalid), "info");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kBeta, Bundled::kInvalid), "warning");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kStable, Bundled::kInvalid), "warning");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kUnknown, Bundled::kInvalid), "warning");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kInvalid, Bundled::kInvalid), "warning");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kUnknown, Bundled::kAlpha), "info");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kUnknown, Bundled::kBeta), "warning");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kDev, Bundled::kAlpha), "debug");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kStable, Bundled::kAlpha), "warning");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kInvalid, Bundled::kAlpha), "warning");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kUnknown, Bundled::kInvalid, true), "debug");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kUnknown, Bundled::kAlpha, true), "info");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kUnknown, Bundled::kBeta, true), "warning");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kUnknown, Bundled::kRelease, true), "warning");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kInvalid, Bundled::kInvalid, true), "warning");
  EXPECT_EQ(DefaultCoreLogLevelForBuild(Channel::kStable, Bundled::kInvalid, true), "warning");
}

TEST(AccessCoreLogTest, ChannelDefaultsRetainThresholdRedactionAndManualOff) {
  using Channel = aegis_access::BrowserReleaseChannel;
  for (const auto channel : {Channel::kDev, Channel::kCanary, Channel::kBeta,
                            Channel::kStable, Channel::kUnknown}) {
    AccessCoreLog log;
    const auto level = DefaultCoreLogLevelForBuild(
        channel, aegis_access::ChannelNamespace::kInvalid);
    log.SetLevel(level);
    EXPECT_EQ(log.Add(std::string(kTime) + "[Info] untrusted/node: SECRET"),
              channel == Channel::kDev || channel == Channel::kCanary);
    EXPECT_TRUE(log.Add(std::string(kTime) + "[Warning] untrusted/node: SECRET"));
    EXPECT_EQ(log.Snapshot().find("SECRET"), std::string::npos);
    log.SetLevel("none");
    EXPECT_TRUE(log.Snapshot().empty());
    EXPECT_FALSE(log.Add(std::string(kTime) + "[Error] core: SECRET"));
  }
}

TEST(AccessCoreLogTest, ThresholdAndRealLineGrammar) {
  AccessCoreLog log;
  ASSERT_EQ(log.level(), "warning");
  log.Add(std::string(kTime) +
          "[Info] proxy/http: request to Method [GET] Host [site] with URL "
          "[secret]");
  log.Add(std::string(kTime) + "[Warning] core: Xray 26.1.18 started");
  EXPECT_EQ(log.Snapshot(),
            std::string(kTime) + "[Warning] core: Xray 26.1.18 started");
  log.SetLevel("error");
  EXPECT_TRUE(log.Snapshot().empty());
  log.Add(std::string(kTime) +
          "[Error] [307] app/dispatcher: failed to pick route for token");
  EXPECT_EQ(
      log.Snapshot(),
      std::string(kTime) +
          "[Error] [307] app/dispatcher: failed to pick route for [redacted]");
  log.SetLevel("none");
  log.Add(std::string(kTime) + "[Error] token");
  EXPECT_TRUE(log.Snapshot().empty());
  log.SetLevel("invalid");
  EXPECT_EQ(log.level(), "warning");
}
TEST(AccessCoreLogTest, StripAccessSecretsKeepOnlyDestination) {
  AccessCoreLog log;
  log.SetLevel("debug");
  auto line = [](std::string target) {
    return std::string(kTime) + "from SECRET_LOCAL accepted " + target +
           " [SECRET_NODE] email: SECRET_EMAIL";
  };
  log.Add(line("tcp:private.example.test:443"));
  EXPECT_EQ(log.Snapshot(),
            std::string(kTime) +
                "from [redacted] accepted tcp:private.example.test:443");
  log.Clear();
  log.Add(line("https://private.example.test/path?api_key=SECRET"));
  EXPECT_EQ(
      log.Snapshot(),
      std::string(kTime) + "from [redacted] accepted private.example.test:443");
  for (std::string target : {"tcp:user:SECRET@host:443", "tcp:host/SECRET:443",
                             "tcp:DANGEROUS.example:443", "tcp:host:99999"}) {
    log.Clear();
    log.Add(line(target), {"dangerous"});
    EXPECT_EQ(log.Snapshot(),
              std::string(kTime) + "from [redacted] accepted [redacted]");
  }
  log.Clear();
  log.Add(std::string(kTime) + "[Debug] untrusted/node: secret-token");
  EXPECT_EQ(log.Snapshot(), std::string(kTime) + "[Debug] [redacted]");
}
TEST(AccessCoreLogTest, ProtectsNumericFieldsAndWholeRecord) {
  AccessCoreLog log;
  EXPECT_FALSE(log.Add(std::string(kTime) + "[Warning] core: Xray 12345678.1 started",
                       {"12345678"}));
  EXPECT_FALSE(log.Add(std::string(kTime) + "[Error] [307] core: unknown", {"307"}));
  EXPECT_FALSE(log.Add(std::string(kTime) + "[Error] core: unknown", {"2026"}));
  EXPECT_TRUE(log.Snapshot().empty());
  EXPECT_TRUE(log.Add(std::string(kTime) + "[Warning] core: Xray 26.1.18 started",
                      {"12345678"}));
}

TEST(AccessCoreLogTest, ProtectsOutboundCredentialsAndDecodedQueryValues) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "ws");
  outbound.SetByDottedPath("streamSettings.security", "tls");
  outbound.SetByDottedPath("streamSettings.wsSettings.path",
                           "/ws?token=%73ecret-host&opaque=%E9&phrase=one+two");
  outbound.SetByDottedPath(
      "settings.vnext",
      base::ListValue().Append(base::DictValue().Set(
          "users", base::ListValue().Append(
                       base::DictValue().Set("id", "synthetic-user-id")))));
  std::vector<std::string> values{"local-password"};
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));

  base::DictValue reality;
  reality.SetByDottedPath("streamSettings.network", "raw");
  reality.SetByDottedPath("streamSettings.security", "reality");
  reality.SetByDottedPath("streamSettings.realitySettings.shortId", "abcd1234");
  reality.SetByDottedPath(
      "streamSettings.realitySettings.\xC5\xBF"
      "piderX",
      "/spider?token=hidden-host"
      "&next=%20https://callback.example/path"
      "&socket=wss%3A%2F%2Fsocket-secret.example%2Fpath"
      "&plain=Ws://plain-secret.example:80/path"
      "&custom=custom://custom-secret.example./path"
      "&userinfo=user@userinfo-secret.example:8443"
      "&escaped-userinfo=https://account%20team@encoded-userinfo.example/path"
      "&encoded-url=https%3A%2F%2Faccount%20team%40encoded-url.example%2Fpath"
      "&url-note=https%3A%2F%2Furl-note.example%20note"
      "&spaced=%C2%A0trimmed-secret.example%C2%A0"
      "&bracket=[bracketed-secret.example]:8443"
      "&padded=[%20padded-secret.example%20]:8443"
      "&padded-authority=account%40group@[%20bracketed-userinfo.example%20]:8443"
      "&padded-slash=account%2Fgroup@[%20escaped-slash.example%20]:8443"
      "&padded-note=[%20bracket-note.example%20]:443%20notes/path"
      "&padded-name=account%5Bgroup@[%20escaped-bracket.example%20]:8443"
      "&zone=[fe80::1%25en0]:8443"
      "&next6=https://[2001:0db8:0:0:0:0:0:1]:65536/path"
      "&peer=[2001:0db8:0:0:0:0:0:2]"
      "&bare=2001:0db8:0:0:0:0:0:7"
      "&root=https://private.example./path"
      "&mapped=https://[::ffff:c000:201]/&ipv4=192.0.2.2"
      "&target=tcp:target-secret.example:8443&authority=https:8443");
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(reality, values));
  EXPECT_FALSE(HasDestinationRedactor(values, "account"));
  for (std::string_view secret :
       {"synthetic-user-id", "abcd1234", "local-password"}) {
    EXPECT_NE(std::ranges::find(values, secret), values.end());
  }
  for (std::string_view secret :
       {"%73ecret-host", "secret-host", "%e9", "one+two", "one two",
        "hidden-host", "[2001:db8::1]", "[2001:db8::2]"}) {
    EXPECT_TRUE(HasDestinationRedactor(values, secret));
  }
  AccessCoreLog log;
  log.SetLevel("info");
  for (const auto* target :
       {"SYNTHETIC-USER-ID.example:443", "hidden-host:443",
        "callback.example:443", "socket-secret.example:443",
        "plain-secret.example:80", "custom-secret.example:443",
        "userinfo-secret.example:8443", "encoded-userinfo.example:443",
        "encoded-url.example:443", "url-note.example:443",
        "trimmed-secret.example:443",
        "bracketed-secret.example:8443", "padded-secret.example:8443",
        "bracketed-userinfo.example:8443", "escaped-slash.example:8443",
        "bracket-note.example:443", "escaped-bracket.example:8443",
        "[fe80::1]:443", "tcp:[2001:0db8::1]:443", "tcp:[2001:db8::2]:443",
        "tcp:[2001:db8::7]:443", "private.example:443", "tcp:192.0.2.1:443",
        "tcp:[::ffff:c000:202]:443", "target-secret.example:443",
        "https:443"}) {
    SCOPED_TRACE(target);
    const std::string line =
        std::string(kTime) + "from [redacted] accepted " + target;
    ASSERT_TRUE(log.Add(line, values));
    ASSERT_TRUE(log.Add(line, {}, values));
    EXPECT_EQ(log.Snapshot().find(target), std::string::npos);
  }
  EXPECT_TRUE(log.Add(
      std::string(kTime) + "from source accepted safe-account.example:443",
      values));
  EXPECT_NE(log.Snapshot().find("safe-account.example:443"), std::string::npos);
}

TEST(AccessCoreLogTest, DecodesActiveTcpRequestTargets) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "tcp");
  outbound.SetByDottedPath("streamSettings.rawSettings.header.type", "HTTP");
  constexpr std::string_view kRequestPath =
      "streamSettings.rawSettings.header.reque\xC5\xBF"
      "t.path";
  outbound.SetByDottedPath(kRequestPath, "/header?peer=known.example");
  outbound.SetByDottedPath(
      "streamSettings.rawSettings.header.reque\xC5\xBF"
      "t.headers.Path",
      base::ListValue().Append("literal?text=%0A"));
  std::vector<std::string> values;
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "known.example"));
  EXPECT_NE(std::ranges::find(values, "literal?text=%0a"), values.end());
  EXPECT_EQ(std::ranges::find(values, ""), values.end());

  outbound.SetByDottedPath(
      kRequestPath,
      "/a#version?peer=first-list.example,/b?peer=second-list.example");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "first-list.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "second-list.example"));
  outbound.SetByDottedPath(kRequestPath,
                           base::ListValue()
                               .Append("/connect?peer=array-secret.example")
                               .Append("/connect?pair=left,right"));
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "array-secret.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "left,right"));
  EXPECT_FALSE(HasDestinationRedactor(values, "left"));
}

TEST(AccessCoreLogTest, IgnoresUnusedAndDiscardedQueryValues) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "tcp");
  outbound.SetByDottedPath("streamSettings.security", "reality");
  outbound.SetByDottedPath("streamSettings.tcpSettings.header.type", "none");
  outbound.SetByDottedPath("streamSettings.tcpSettings.header.request.path",
                           "/unused?raw=%0A");
  outbound.SetByDottedPath("streamSettings.wsSettings.path", "/unused?key=%0A");
  outbound.SetByDottedPath("streamSettings.tlsSettings.echConfigList",
                           "https://dns.example/resolve?unused=%0A");
  outbound.SetByDottedPath(
      "streamSettings.realitySettings.spiderX",
      "/entry?wrong%zz=%0A&separator=discard;%0D&peer=active-secret.example");
  std::vector<std::string> values;
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "active-secret.example"));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());
  AccessCoreLog log;
  log.SetLevel("info");
  ASSERT_TRUE(
      log.Add(std::string(kTime) + "from source accepted safe.example:443", {},
              values));
  EXPECT_NE(log.Snapshot().find("safe.example:443"), std::string::npos);
}

TEST(AccessCoreLogTest, QueryValuesAffectOnlyDestinationFields) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.security", "reality");
  outbound.SetByDottedPath("streamSettings.realitySettings.spiderX",
                           "/probe?v=2");
  std::vector<std::string> values;
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  AccessCoreLog log;
  log.SetLevel("info");
  const auto warning =
      std::string(kTime) + "[Warning] core: Xray 26.11.9 started";
  const auto match = std::string(kTime) + "from source accepted 2.example:443";
  const auto unrelated =
      std::string(kTime) + "from source accepted safe.example:443";
  ASSERT_TRUE(log.Add(warning, values));
  ASSERT_TRUE(log.Add(warning, {}, values));
  ASSERT_TRUE(log.Add(match, values));
  ASSERT_TRUE(log.Add(match, {}, values));
  ASSERT_TRUE(log.Add(unrelated, values));
  ASSERT_TRUE(log.Add(unrelated, {}, values));
  EXPECT_NE(log.Snapshot().find("Xray 26.11.9 started"), std::string::npos);
  EXPECT_EQ(log.Snapshot().find("2.example"), std::string::npos);
  EXPECT_NE(log.Snapshot().find("safe.example:443"), std::string::npos);
}

TEST(AccessCoreLogTest, QueryValuesDoNotMatchTransportPrefix) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "ws");
  outbound.SetByDottedPath("streamSettings.wsSettings.path", "/ws?mode=tcp");
  std::vector<std::string> values;
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));

  AccessCoreLog log;
  log.SetLevel("info");
  for (bool historical : {false, true}) {
    log.Clear();
    const auto add = [&](std::string_view target) {
      return log.Add(std::string(kTime) + "from source accepted " +
                         std::string(target),
                     historical ? std::vector<std::string>() : values,
                     historical ? values : std::vector<std::string>());
    };
    ASSERT_TRUE(add("tcp:public.example:443"));
    ASSERT_TRUE(add("tcp:tcp:443"));
    ASSERT_TRUE(add("TCP:443"));
    EXPECT_NE(log.Snapshot().find("tcp:public.example:443"), std::string::npos);
    EXPECT_EQ(log.Snapshot().find("tcp:tcp:443"), std::string::npos);
    EXPECT_EQ(log.Snapshot().find("TCP:443"), std::string::npos);
  }
}

TEST(AccessCoreLogTest, OpaqueQueryValuesDoNotSupplyDestinationHosts) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "ws");
  outbound.SetByDottedPath(
      "streamSettings.wsSettings.path",
      "/ws?key=urn:uuid:1234&mail=mailto:test@return.example"
      "&payload=urn:example:contact@public.example:443"
      "&escaped=%20urn%3Aexample%3Acontact@visible.example:443"
      "&endpoint=protected.example:8443&userinfo=123:pass@private.example"
      "&dial=tcp:fixture:fixture-pass@dial.example:8443"
      "&url=https://account%2Fteam@url.example/path"
      "&encoded-path=https://account@encoded-path.example%2Fpath"
      "&userinfo-path=https://account@userinfo-path.example"
      "%2Fcontact@path-note.example"
      "&userinfo-note=https://account@userinfo-note.example"
      "%20contact@space-note.example"
      "&encoded-note=https://account%40encoded-note.example"
      "%20contact%40encoded-note-suffix.example"
      "&encoded-path-note=https%3A%2F%2Faccount%40encoded-path-note.example"
      "%2Fcontact@encoded-path-suffix.example"
      "&encoded-prefix=https%3A%2F%2Faccount%2Fteam@encoded-prefix.example"
      "&empty-bracket-userinfo=https://%5B%5D%2Faccount@"
      "empty-bracket-userinfo.example/path"
      "&blank-bracket-userinfo=https://%5B%20%5D%2Faccount@"
      "blank-bracket-userinfo.example/path"
      "&label-bracket-userinfo=https://%5Bteam%3Arole%5D%2Faccount@"
      "label-bracket-userinfo.example/path"
      "&escaped-delimiter-userinfo=https://team%40%2Faccount@"
      "escaped-delimiter-userinfo.example/path"
      "&form-url=https://form-url.example+trailing"
      "&form-url-note=https://account@form-url-note.example"
      "+contact@form-note.example"
      "&form-url-bracket=https://%5B+form-url-bracket.example+%5D:443"
      "&ipv6-note=https://[2001:db8::23]:443%20contact@ipv6-note.example"
      "&ipv6-path=https://[2001:db8::24]:443%2Fcontact@ipv6-path.example"
      "&padded-url-authority=https://account%40group@"
      "[%20padded-url-authority.example%20]:443"
      "&bare=account%2Fteam@bare.example:8443"
      "&escaped-dial=tcp%3Aaccount%2Fteam@escaped-dial.example:8443"
      "&encoded-username=account%253Ateam%40account.example%3A8443"
      "&network-path=%2F%2Fservice.example%2Fcontact@path-only.example:443"
      "&padded-path=relative/path@[%20padded-path.example%20]:443"
      "&encoded-relative=relative%2Fpath%40%5Bencoded-relative.example%5D%3A443"
      "&mixed-relative=team@work%2Fcontact%40%5Bmixed-relative.example%5D"
      "&bracketed-path=[docs/file]"
      "&plus-padded=[+plus-padded.example+]:443"
      "&escaped-plus=%5B+escaped-plus.example+%5D%3A443"
      "&first-token=first.example:8443%20contact@trailing.example"
      "&portless=portless.example%20contact@after-portless.example"
      "&mixed=first.example:8443%20contact@mixed-space.example extra"
      "&mapped=[::ffff:192.0.2.1]:");
  std::vector<std::string> values;
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "urn:uuid:1234"));
  EXPECT_FALSE(HasDestinationRedactor(values, "urn"));
  EXPECT_FALSE(HasDestinationRedactor(values, "return.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "public.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "visible.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "path-only.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "padded-path.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "encoded-relative.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "mixed-relative.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "path-note.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "space-note.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "encoded-note-suffix.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "encoded-path-suffix.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "form-note.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "ipv6-note.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "ipv6-path.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "["));
  EXPECT_FALSE(HasDestinationRedactor(values, "docs"));
  EXPECT_FALSE(HasDestinationRedactor(values, "account"));
  EXPECT_TRUE(HasDestinationRedactor(values, "protected.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "private.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "dial.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "url.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "encoded-path.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "userinfo-path.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "userinfo-note.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "encoded-note.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "encoded-path-note.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "encoded-prefix.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "empty-bracket-userinfo.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "blank-bracket-userinfo.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "label-bracket-userinfo.example"));
  EXPECT_TRUE(
      HasDestinationRedactor(values, "escaped-delimiter-userinfo.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "form-url.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "form-url-note.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "form-url-bracket.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "[2001:db8::23]"));
  EXPECT_TRUE(HasDestinationRedactor(values, "[2001:db8::24]"));
  EXPECT_TRUE(HasDestinationRedactor(values, "padded-url-authority.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "plus-padded.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "escaped-plus.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "bare.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "escaped-dial.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "account.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "service.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "first.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "portless.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "trailing.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "after-portless.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "mixed-space.example"));
  EXPECT_TRUE(HasDestinationRedactor(values, "192.0.2.1"));

  AccessCoreLog log;
  log.SetLevel("info");
  ASSERT_TRUE(log.Add(std::string(kTime) +
                          "from source accepted tcp:return.example:443",
                      values));
  ASSERT_TRUE(log.Add(std::string(kTime) +
                          "from source accepted tcp:protected.example:443",
                      {}, values));
  ASSERT_TRUE(log.Add(std::string(kTime) +
                          "from source accepted tcp:public.example:443",
                      {}, values));
  ASSERT_TRUE(log.Add(std::string(kTime) +
                          "from source accepted tcp:private.example:443",
                      values));
  ASSERT_TRUE(log.Add(std::string(kTime) +
                          "from source accepted tcp:visible.example:443",
                      values));
  ASSERT_TRUE(log.Add(std::string(kTime) +
                          "from source accepted tcp:dial.example:443",
                      values));
  ASSERT_TRUE(log.Add(std::string(kTime) +
                          "from source accepted tcp:dial.example:443",
                      {}, values));
  ASSERT_TRUE(log.Add(
      std::string(kTime) + "from source accepted tcp:url.example:443",
      values));
  ASSERT_TRUE(log.Add(
      std::string(kTime) + "from source accepted tcp:bare.example:443",
      {}, values));
  ASSERT_TRUE(log.Add(
      std::string(kTime) + "from source accepted tcp:account.example:443",
      {}, values));
  ASSERT_TRUE(log.Add(
      std::string(kTime) + "from source accepted tcp:path-only.example:443",
      values));
  ASSERT_TRUE(log.Add(
      std::string(kTime) + "from source accepted tcp:first.example:443",
      {}, values));
  ASSERT_TRUE(log.Add(
      std::string(kTime) + "from source accepted tcp:192.0.2.1:443", {}, values));
  EXPECT_NE(log.Snapshot().find("tcp:return.example:443"), std::string::npos);
  EXPECT_NE(log.Snapshot().find("tcp:public.example:443"), std::string::npos);
  EXPECT_NE(log.Snapshot().find("tcp:visible.example:443"), std::string::npos);
  EXPECT_NE(log.Snapshot().find("tcp:path-only.example:443"), std::string::npos);
  EXPECT_EQ(log.Snapshot().find("protected.example"), std::string::npos);
  EXPECT_EQ(log.Snapshot().find("private.example"), std::string::npos);
  EXPECT_EQ(log.Snapshot().find("dial.example"), std::string::npos);
  EXPECT_EQ(log.Snapshot().find("url.example"), std::string::npos);
  EXPECT_EQ(log.Snapshot().find("bare.example"), std::string::npos);
  EXPECT_EQ(log.Snapshot().find("account.example"), std::string::npos);
  EXPECT_EQ(log.Snapshot().find("first.example"), std::string::npos);
  EXPECT_EQ(log.Snapshot().find("192.0.2.1"), std::string::npos);
}

TEST(AccessCoreLogTest, DerivesHostsFromBoundedQueryAuthorities) {
  struct Case {
    std::string_view value;
    std::string_view protected_host;
    std::string_view unrelated_host;
  };
  constexpr Case cases[] = {
      {"https://team%40%3A443%2Faccount@hostless-prefix.example/path",
       "hostless-prefix.example", "team"},
      {"https://%5Bteam%20role%5D%2Faccount@bracket-label.example",
       "bracket-label.example", "team"},
      {"https://team@%2Faccount@multiple-delimiter.example/path",
       "multiple-delimiter.example", "account"},
      {"https://team@%2Faccount@literal-with-note.example+contact@note.example",
       "literal-with-note.example", "note.example"},
      {"%2F%2Fteam%40%2Faccount@network-recovery.example",
       "network-recovery.example", "account"},
      {"%2F%2Fnetwork-origin.example%2Fcontact@network-suffix.example",
       "network-origin.example", "network-suffix.example"},
      {"https%3A%2F%2Fouter-origin.example%2Fcontact@outer-note.example/details",
       "outer-origin.example", "outer-note.example"},
      {"https%3A%2F%2F%5Bgroup%5D%40outer-group.example"
       "+contact@outer-group-note.example",
       "outer-group.example", "outer-group-note.example"},
      {"account%2Fteam@encoded-port.example:8%34", "encoded-port.example",
       "account"},
      {"https://url-with-note.example:443+contact%40note.example",
       "url-with-note.example", "note.example"},
      {"https://intranet+contact%40note.example", "intranet", "note.example"},
      {"https://singlelabel%2Fcontact%40note.example", "singlelabel",
       "note.example"},
      {"https://user:"
       "synthetic+pass@url-plus-userinfo.example/path",
       "url-plus-userinfo.example", "user"},
      {"https://user.name:"
       "synthetic+pass@url-dotted-userinfo.example/path",
       "url-dotted-userinfo.example", "user.name"},
      {"https://user%40team:"
       "synthetic+pass@literal-separator.example/path",
       "literal-separator.example", "team"},
      {"https://user%40team:"
       "synthetic+pass%40escaped-separator.example/path",
       "escaped-separator.example", "team"},
      {"https://%5Bgroup%40team%20role%5D@grouped-url.example/path",
       "grouped-url.example", "team"},
      {"https://%5Bgroup%5D%40part%20role@escaped-group-url.example/path",
       "escaped-group-url.example", "part"},
      {"https%3A%2F%2Ffirst.last%2520team%40inner-escape.example%2Fpath",
       "inner-escape.example", "first.last"},
      {"https://first.last%20team@url-space-userinfo.example/path",
       "url-space-userinfo.example", "first.last"},
      {"https://first.last+team@url-plus-username.example/path",
       "url-plus-username.example", "first.last"},
      {"https://first.last%2Fteam%20role@url-slash-space.example/path",
       "url-slash-space.example", "first.last"},
      {"https://first.last%2Fteam%20role@url-slash-no-path.example",
       "url-slash-no-path.example", "first.last"},
      {"+https://first.last%2Fteam@url-form-padding.example/path",
       "url-form-padding.example", "first.last"},
      {"%C2%A0https://first.last%2Fteam@url-unicode-padding.example",
       "url-unicode-padding.example", "first.last"},
      {"%20+tcp%3Ahttps://first.last%2Fteam@url-transport-padding.example",
       "url-transport-padding.example", "first.last"},
      {"+https%3A%2F%2Fouter-padding.example%2Fcontact@padding-note.example",
       "outer-padding.example", "padding-note.example"},
      {"%20 https://first.last%2Fteam@url-percent-space.example:8443/path",
       "url-percent-space.example", "first.last"},
      {"+ https://first.last%2Fteam@url-form-space.example:8443/path",
       "url-form-space.example", "first.last"},
      {"%C2%A0 https://first.last%2Fteam@url-unicode-space.example:8443/path",
       "url-unicode-space.example", "first.last"},
      {"%20+ https%3A%2F%2Fouter-mixed.example%2Fcontact@mixed-note.example",
       "outer-mixed.example", "mixed-note.example"},
      {"%20 https://mixed-space.example:8443/path"
       " note@trailing-space-note.example",
       "mixed-space.example", "trailing-space-note.example"},
      {"https://%5Bgroup%5D%2Fteam@url-brackets-userinfo.example",
       "url-brackets-userinfo.example", "group"},
      {"https://first.last%2Fteam+role@url-slash-plus.example/path",
       "url-slash-plus.example", "first.last"},
      {"https://user%40first.last%2Fteam@url-slash-userinfo.example/path",
       "url-slash-userinfo.example", "first.last"},
      {"https://user%40[2001:" "db8::26]:443+contact@ipv6-form-note.example",
       "[2001:" "db8::26]", "ipv6-form-note.example"},
      {"user@bare-with-note.example:443+contact@note.example",
       "bare-with-note.example", "note.example"},
      {"bare-bracket-note.example+contact@[note.example]",
       "bare-bracket-note.example", "note.example"},
      {"https://[unicode-trim.example]:443%C2%A0", "unicode-trim.example", "["},
      {"%C2%A0[%20bare-unicode-trim.example%20]:443%C2%A0",
       "bare-unicode-trim.example", "["},
      {"[memo@opaque-bracket.example:443]", "", "opaque-bracket.example"},
      {"[relative-bracket.example]/file", "", "relative-bracket.example"},
      {"%5Bencoded-bracket-path.example%5D%3A443%2Ffile", "",
       "encoded-bracket-path.example"},
      {"user@[bracketed-path.example]:443%2Fcontact@path-note.example", "",
       "path-note.example"},
      {"user@[bracketed-path.example]:443%2Fcontact@[path-note.example]", "",
       "path-note.example"},
      {"user@bare-path.example:443%2Fcontact@bare-path-note.example", "",
       "bare-path-note.example"},
      {"user@bare-path.example:443%2Fcontact@[bracket-path-note.example]", "",
       "bracket-path-note.example"},
      {"user%2Fteam@escaped-bare-path.example:443%2Fcontact@second-note.example",
       "", "second-note.example"},
      {"relative/path@raw-path-note.example", "", "raw-path-note.example"},
      {"%5Bgroup%5D@[%20bracketed-username.example%20]:443",
       "bracketed-username.example", "group"},
      {"%5Bgroup%5D@dns-after-bracketed-userinfo.example:443",
       "dns-after-bracketed-userinfo.example", "group"},
      {"%5Bgroup%20team%5D@dns-after-spaced-userinfo.example:443",
       "dns-after-spaced-userinfo.example", "group"},
      {"%5Bgroup%5D%40dns-after-escaped-separator.example:443",
       "dns-after-escaped-separator.example", "group"},
      {"%5Bgroup+team%5D%40dns-after-spaced-separator.example:443",
       "dns-after-spaced-separator.example", "group"},
      {"%5Bgroup%20team%5D%40[%20grouped-bracket.example%20]:443"
       "+contact@note.example",
       "grouped-bracket.example", "note.example"},
      {"%5Bteam%2Fops%5D%40%5Bgrouped-delimiter.example%5D%3A443",
       "grouped-delimiter.example", "team"},
      {"account%2Fteam@[%20padded-bare.example%20]:443+contact@[note.example]",
       "padded-bare.example", "note.example"},
      {"https:8443", "https", "0.0.32.251"},
      {"tcp:8%34", "tcp", "0.0.0.84"},
      {"udp:8%34", "udp", "0.0.0.84"},
  };
  for (const auto& test : cases) {
    SCOPED_TRACE(test.value);
    base::DictValue outbound;
    outbound.SetByDottedPath("streamSettings.network", "ws");
    outbound.SetByDottedPath("streamSettings.wsSettings.path",
                             "/ws?peer=" + std::string(test.value));
    std::vector<std::string> values;
    ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
    if (!test.protected_host.empty())
      EXPECT_TRUE(HasDestinationRedactor(values, test.protected_host));
    EXPECT_FALSE(HasDestinationRedactor(values, test.unrelated_host));
  }
}

TEST(AccessCoreLogTest, SkipsRealityControlsConsumedByXray) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.security", "reality");
  outbound.SetByDottedPath("streamSettings.realitySettings.spiderX",
                           "/probe?p&%70=%0A&%63=4&t=4&i=4&r=4"
                           "&peer=retained.example");
  std::vector<std::string> values;
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "retained.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "4"));
  AccessCoreLog log;
  log.SetLevel("info");
  ASSERT_TRUE(
      log.Add(std::string(kTime) + "from source accepted safe.example:443", {},
              values));
  EXPECT_NE(log.Snapshot().find("safe.example:443"), std::string::npos);
}

TEST(AccessCoreLogTest, SkipsOnlyEarlyDataRemovedFromTheSentQuery) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "ws");
  constexpr std::string_view kPath = "streamSettings.wsSettings.path";
  outbound.SetByDottedPath(kPath, "/ws?%65d=4&ed=%0A&peer=retained.example");
  std::vector<std::string> values;
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "retained.example"));
  EXPECT_FALSE(HasDestinationRedactor(values, "4"));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());

  outbound.SetByDottedPath(kPath, "/ws?ed=&ed=still-private.example");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "still-private.example"));

  outbound.SetByDottedPath(kPath, "9:ws?ed=parse-failed.example");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "parse-failed.example"));

  outbound.SetByDottedPath(kPath, "//edge/stream?ed=4&ed=%0A");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());
  EXPECT_FALSE(HasDestinationRedactor(values, "4"));

  outbound.SetByDottedPath(kPath, "//user@edge/stream?ed=4&ed=%0A");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());

  outbound.SetByDottedPath(kPath, "//edge ?ed=space-authority.example");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "space-authority.example"));

  outbound.SetByDottedPath(
      kPath, "//user@[::ffff:192.0.2.01]/stream?ed=ip-authority.example");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "ip-authority.example"));

  outbound.SetByDottedPath(kPath,
                           "//[fe80::1%25Ethernet%202]/stream?ed=4&ed=%0A");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());

  outbound.SetByDottedPath(kPath, "//edge<test>/stream?ed=4&ed=%0A");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());

  outbound.SetByDottedPath(kPath, "ws://edge.example/stream?ed=4&ed=%0A");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());

  outbound.SetByDottedPath(kPath, "//[fe80::1%25eth[0]/stream?ed=peer.example");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "peer.example"));

  outbound.SetByDottedPath(kPath, "//[fe80::1%25eth%5B0]/stream?ed=4&ed=%0A");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());
}

TEST(AccessCoreLogTest, HidesOpaqueDestinationsButKeepsDiagnosticRecords) {
  auto check = [](const base::DictValue& outbound) {
    std::vector<std::string> values;
    ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
    AccessCoreLog log;
    log.SetLevel("info");
    ASSERT_TRUE(log.Add(
        std::string(kTime) + "from [redacted] accepted expanded.example:443",
        values));
    ASSERT_TRUE(log.Add(
        std::string(kTime) + "from [redacted] accepted expanded.example:443",
        {}, values));
    ASSERT_TRUE(
        log.Add(std::string(kTime) + "[Warning] core: Xray 26.11.9 started", values));
    EXPECT_EQ(log.Snapshot().find("expanded.example"), std::string::npos);
    EXPECT_NE(log.Snapshot().find("[redacted]"), std::string::npos);
    EXPECT_NE(log.Snapshot().find("core: Xray 26.11.9 started"), std::string::npos);
  };

  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "tcp");
  outbound.SetByDottedPath("streamSettings.method", "xdrive");
  outbound.SetByDottedPath("streamSettings.XDriveSettings.service", "template");
  outbound.SetByDottedPath("streamSettings.xdriveSettings.template.put.url",
                           "https://files.example/put?peer={secret0}");
  check(outbound);

  outbound = base::DictValue();
  outbound.SetByDottedPath("streamSettings.network", "tcp");
  outbound.SetByDottedPath("streamSettings.finalmask", base::DictValue());
  check(outbound);

  outbound = base::DictValue();
  outbound.SetByDottedPath("streamSettings.network", "tcp");
  outbound.SetByDottedPath("streamSettings.security", "tls");
  outbound.SetByDottedPath(
      "streamSettings.tlsSettings.echConfigList",
      "query.example+https://dns.example/resolve?peer=value");
  check(outbound);

  outbound = base::DictValue();
  outbound.SetByDottedPath("StreamSettings.security", "reality");
  outbound.SetByDottedPath("streamSettings.network", "tcp");
  check(outbound);
}

TEST(AccessCoreLogTest, ChecksActivePathControlsWithAndWithoutAMask) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "tcp");
  outbound.SetByDottedPath("streamSettings.security", "reality");
  outbound.SetByDottedPath("streamSettings.realitySettings.spiderX",
                           "/probe?value=first%0Asecond");
  std::vector<std::string> values;
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(values, (std::vector<std::string>{""}));

  outbound.SetByDottedPath("streamSettings.finalmask", base::DictValue());
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(values, (std::vector<std::string>{""}));
}

TEST(AccessCoreLogTest, ChecksActiveControlsInOpaqueAndMergedConfigurations) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "tcp");
  outbound.SetByDottedPath("streamSettings.security", "reality");
  outbound.SetByDottedPath("streamSettings.RawSettings", base::DictValue());
  outbound.SetByDottedPath("streamSettings.rawSettings", base::DictValue());
  outbound.SetByDottedPath("streamSettings.realitySettings.spiderX",
                           "/probe?value=first%0Asecond");
  std::vector<std::string> values;
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(values, (std::vector<std::string>{""}));

  outbound = base::DictValue();
  outbound.SetByDottedPath("streamSettings.network", "tcp");
  outbound.SetByDottedPath("streamSettings.security", "reality");
  outbound.SetByDottedPath("streamSettings.Method", "xhttp");
  outbound.SetByDottedPath("streamSettings.method", "xhttp");
  outbound.SetByDottedPath("streamSettings.xhttpSettings.path",
                           "/stream?value=first%0Asecond");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(values, (std::vector<std::string>{""}));

  outbound.SetByDottedPath("streamSettings.xhttpSettings.path", "/stream");
  outbound.SetByDottedPath("streamSettings.xhttpSettings.extra.path",
                           "/ignored?value=first%0Asecond");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());
}

TEST(AccessCoreLogTest, MatchesXraySelectorsAndIgnoresInactivePaths) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "tcp");
  outbound.SetByDottedPath("streamSettings.security", "reality");
  constexpr std::string_view kSecurity =
      "streamSettings.\xC5\xBF"
      "ecurity";
  outbound.SetByDottedPath(kSecurity,
                           "REAL\xC4\xB0"
                           "TY");
  outbound.SetByDottedPath("streamSettings.realitySettings.spiderX",
                           "/probe?peer=active.example");
  std::vector<std::string> values;
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_TRUE(HasDestinationRedactor(values, "active.example"));

  outbound.SetByDottedPath(kSecurity, "TLS");
  outbound.SetByDottedPath("streamSettings.method",
                           "\xE2\x84\xAA"
                           "CP");
  outbound.SetByDottedPath("streamSettings.wsSettings.path", "/unused?v=%0A");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());

  outbound.SetByDottedPath("streamSettings.method", "httpupgrade");
  outbound.SetByDottedPath("streamSettings.httpupgradeSettings.path",
                           "/upgrade?v=%0A");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());

  outbound.SetByDottedPath("streamSettings.method", "xhttp");
  outbound.SetByDottedPath("streamSettings.xhttpSettings.path", "/stream");
  outbound.SetByDottedPath("streamSettings.xhttpSettings.extra", base::Value());
  outbound.SetByDottedPath(
      "streamSettings.xhttpSettings.downloadSettings.network", "xhttp");
  outbound.SetByDottedPath(
      "streamSettings.xhttpSettings.downloadSettings.xhttpSettings.path",
      "/unused-download?v=%0A");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());
}

TEST(AccessCoreLogTest, PreservesEffectiveSettingsAndOneDownloadHop) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "tcp");
  outbound.SetByDottedPath("streamSettings.security", "reality");
  outbound.SetByDottedPath("streamSettings.RawSettings", base::DictValue());
  outbound.SetByDottedPath("streamSettings.rawSettings", base::DictValue());
  outbound.SetByDottedPath("streamSettings.tcpSettings.header.type", "http");
  outbound.SetByDottedPath("streamSettings.tcpSettings.header.request.path",
                           "/unused?v=%0A");
  std::vector<std::string> values;
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());

  outbound.SetByDottedPath("streamSettings.method", "xhttp");
  outbound.SetByDottedPath("streamSettings.xhttpSettings.path", "/up");
  constexpr std::string_view kDownload =
      "streamSettings.xhttpSettings.downloadSettings.";
  outbound.SetByDottedPath(std::string(kDownload) + "network", "xhttp");
  outbound.SetByDottedPath(std::string(kDownload) + "xhttpSettings.path",
                           "/down");
  outbound.SetByDottedPath(
      std::string(kDownload) + "xhttpSettings.downloadSettings.network",
      "xhttp");
  outbound.SetByDottedPath(
      std::string(kDownload) +
          "xhttpSettings.downloadSettings.xhttpSettings.path",
      "/unused-grandchild?v=%0A");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(std::ranges::find(values, ""), values.end());

  outbound.SetByDottedPath(std::string(kDownload) + "xhttpSettings.path",
                           "/down?v=%0A");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(values, (std::vector<std::string>{""}));
}

TEST(AccessCoreLogTest, SuppressesEveryRecordWhenQueryValuesExceedBudget) {
  std::vector<std::string> values;
  for (int i = 0; i < 253; ++i)
    values.push_back("synthetic-value-" + std::to_string(i));
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "ws");
  outbound.SetByDottedPath("streamSettings.wsSettings.path", "/ws?key=value");
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  ASSERT_EQ(values.size(), 256u);
  AccessCoreLog log;
  const auto record = std::string(kTime) + "[Warning] core: Xray 26.11.9 started";
  EXPECT_TRUE(log.Add(record, values));
  outbound.SetByDottedPath("streamSettings.wsSettings.path", "/ws?key=another");
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(values, (std::vector<std::string>{""}));
  EXPECT_FALSE(log.Add(record, values));
  EXPECT_FALSE(log.Add(record, {}, values));
}

TEST(AccessCoreLogTest, AppliesUrlQueryRulesAndBoundsWorkOnActiveFields) {
  base::DictValue outbound;
  outbound.SetByDottedPath("streamSettings.network", "ws");
  outbound.SetByDottedPath("streamSettings.wsSettings.path",
                           "/ws?key=before%0Aafter");
  std::vector<std::string> values;
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(values, (std::vector<std::string>{""}));

  outbound.SetByDottedPath("streamSettings.wsSettings.path",
                           "/entry#note?key=before%0Aafter");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(values,
            (std::vector<std::string>{"ws", "/entry#note?key=before%0aafter"}));

  std::string path = "/ws?key=value";
  for (int i = 0; i < 255; ++i)
    path += "&key=value";
  outbound.SetByDottedPath("streamSettings.wsSettings.path", path);
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(values.size(), 3u);
  outbound.SetByDottedPath("streamSettings.wsSettings.path",
                           path + "&key=value");
  values.clear();
  ASSERT_TRUE(CollectAccessCoreLogProtectedValues(outbound, values));
  EXPECT_EQ(values, (std::vector<std::string>{""}));
}

TEST(AccessCoreLogTest, ClearDiscardsUnreadBytesAndPartialRecord) {
  CoreLogFramer framer;
  std::vector<std::string> accepted;
  auto sink = [&accepted](std::string_view line) { accepted.emplace_back(line); };
  framer.Feed("before", sink);
  framer.DiscardPartial();
  framer.Discard("-clear\nold-complete\nold-tail");
  framer.Feed("-continued\nnew-record\n", sink);
  EXPECT_EQ(accepted, (std::vector<std::string>{"new-record"}));
  framer.Feed("before", sink);
  framer.DiscardPartial();
  framer.Feed("-continued\nnext-record\n", sink);
  EXPECT_EQ(accepted, (std::vector<std::string>{"new-record", "next-record"}));
}

TEST(AccessCoreLogTest, FragmentOversizeAndBoundedHistory) {
  CoreLogFramer framer;
  AccessCoreLog log;
  auto accept = [&log](std::string_view value) { log.Add(value); };
  const std::string record =
      std::string(kTime) + "[Warning] core: Xray 26.1.18 started";
  framer.Feed(std::string(4097, 'x') + record + "\n", accept);
  framer.Feed(record.substr(0, 11), accept);
  EXPECT_TRUE(log.Snapshot().empty());
  framer.Feed(record.substr(11) + "\n", accept);
  EXPECT_EQ(log.Snapshot(), record);
  for (int i = 0; i < 200; ++i)
    framer.Feed(record + "\n", accept);
  const auto bounded = log.Snapshot();
  EXPECT_EQ(std::count(bounded.begin(), bounded.end(), '\n'), 127);
  EXPECT_LE(bounded.size(), 65536u);
}
}  // namespace
}  // namespace aegis::access
