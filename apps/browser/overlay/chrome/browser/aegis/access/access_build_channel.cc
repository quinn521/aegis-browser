// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_build_channel.h"

#include <atomic>

#include "build/build_config.h"
#if BUILDFLAG(IS_ANDROID)
#include "base/android/apk_info.h"  // nogncheck
#include "chrome/browser/android/aegis_access_options_buildflags.h"  // nogncheck
#include "chrome/browser/android/aegis_access_options_identity.h"  // nogncheck
#endif
#include "chrome/browser/aegis/access/access_buildflags.h"
#include "chrome/common/channel_info.h"
#include "components/aegis_access/browser_request_metadata_seed.h"
#include "components/version_info/channel.h"

namespace aegis::access {
namespace {
std::atomic<int> g_fixed_https_denied_for_testing{0};

#if !BUILDFLAG(IS_ANDROID)
aegis_access::BrowserReleaseChannel BrowserReleaseChannel() {
  switch (chrome::GetChannel()) {
    case version_info::Channel::STABLE:
      return aegis_access::BrowserReleaseChannel::kStable;
    case version_info::Channel::BETA:
      return aegis_access::BrowserReleaseChannel::kBeta;
    case version_info::Channel::DEV:
      return aegis_access::BrowserReleaseChannel::kDev;
    case version_info::Channel::CANARY:
      return aegis_access::BrowserReleaseChannel::kCanary;
    case version_info::Channel::UNKNOWN:
      return aegis_access::BrowserReleaseChannel::kUnknown;
  }
  return aegis_access::BrowserReleaseChannel::kInvalid;
}
#endif

#if BUILDFLAG(IS_ANDROID)
std::string_view AndroidDeclaredProductChannel() {
  std::string_view declared = BUILDFLAG(AEGIS_ANDROID_ACCESS_PRODUCT_CHANNEL);
  if (declared == "unknown") {
    declared = BUILDFLAG(AEGIS_ACCESS_PRODUCT_CHANNEL);
  }
  return declared;
}
#endif
}  // namespace

aegis_access::ChannelNamespace BundledAccessTestChannel() {
#if BUILDFLAG(AEGIS_BETA_TEST_NODE_ENABLED)
  return aegis_access::ChannelNamespace::kBeta;
#elif BUILDFLAG(AEGIS_PRIVATE_TEST_NODE_ENABLED)
  return aegis_access::ChannelNamespace::kAlpha;
#else
  return aegis_access::ChannelNamespace::kInvalid;
#endif
}

aegis_access::AccessBuildIdentity AccessBuildIdentityForCurrentBuild() {
#if BUILDFLAG(IS_ANDROID)
  return ResolveAndroidAccessBuildIdentity(
      AndroidDeclaredProductChannel(),
      BUILDFLAG(AEGIS_ANDROID_INTERNAL_ACCESS_OPTIONS), chrome::GetChannel());
#else
  const auto declared = aegis_access::ParseAccessProductChannel(
      BUILDFLAG(AEGIS_ACCESS_PRODUCT_CHANNEL));
  return aegis_access::ResolveAccessBuildIdentity(
      declared, BrowserReleaseChannel(), BundledAccessTestChannel(),
      BUILDFLAG(AEGIS_ACCESS_INTERNAL_OPTIONS));
#endif
}

bool CanUseAccessOptionsForCurrentBuild(aegis_access::AccessOptionsOperation operation) {
  return aegis_access::CanUseAccessOptions(AccessBuildIdentityForCurrentBuild(), operation);
}

bool CanUseFixedHttpsProxyForCurrentBuild() {
  if (g_fixed_https_denied_for_testing.load(std::memory_order_relaxed) > 0) {
    return false;
  }
  return aegis_access::CanUseFixedHttpsProxy(
      AccessBuildIdentityForCurrentBuild(),
      BUILDFLAG(AEGIS_DEV_LOCAL_NODE_ALLOWED));
}

bool CanUseAccountAccelerationForCurrentBuild() {
#if BUILDFLAG(IS_ANDROID)
  return CanUseAndroidAccountAcceleration(
      base::android::apk_info::package_name(),
      base::android::apk_info::host_package_name(),
      AndroidDeclaredProductChannel(),
      BUILDFLAG(AEGIS_ANDROID_INTERNAL_ACCESS_OPTIONS), chrome::GetChannel(),
      BUILDFLAG(AEGIS_DEV_LOCAL_NODE_ALLOWED));
#else
  return aegis_access::CanUseAccountAccelerationInBeta(
      AccessBuildIdentityForCurrentBuild(),
      BUILDFLAG(AEGIS_DEV_LOCAL_NODE_ALLOWED));
#endif
}

bool CanUseAutomaticCategoriesAndCustomRulesForCurrentBuild() {
  return aegis_access::CanUseAutomaticCategoriesAndCustomRules(
      AccessBuildIdentityForCurrentBuild(),
      BUILDFLAG(AEGIS_DEV_LOCAL_NODE_ALLOWED));
}

bool CanUseGlobalAccelerationModeForCurrentBuild() {
  return CanUseAccountAccelerationForCurrentBuild() &&
         aegis_access::CanUseGlobalAccelerationMode(
             AccessBuildIdentityForCurrentBuild(),
             BUILDFLAG(AEGIS_DEV_LOCAL_NODE_ALLOWED));
}

ScopedDisallowFixedHttpsProxyForTesting::
    ScopedDisallowFixedHttpsProxyForTesting() {
  g_fixed_https_denied_for_testing.fetch_add(1, std::memory_order_relaxed);
}

ScopedDisallowFixedHttpsProxyForTesting::
    ~ScopedDisallowFixedHttpsProxyForTesting() {
  g_fixed_https_denied_for_testing.fetch_sub(1, std::memory_order_relaxed);
}

aegis_access::ChannelNamespace AccessChannelForCurrentBuild() {
  return AccessBuildIdentityForCurrentBuild().channel;
}

const char* LocalAccessIdentityChannel(aegis_access::ChannelNamespace channel) {
  if (channel == aegis_access::ChannelNamespace::kBeta) return "beta";
  if (channel == aegis_access::ChannelNamespace::kAlpha) return "alpha";
  return "dev";
}

std::string_view DefaultCoreLogLevelForCurrentBuild() {
  const auto identity = AccessBuildIdentityForCurrentBuild();
  if (identity.conflict) return "warning";
  if (identity.product != aegis_access::AccessProductChannel::kUnknown) {
    if (identity.channel == aegis_access::ChannelNamespace::kDev) return "debug";
    if (identity.channel == aegis_access::ChannelNamespace::kAlpha) return "info";
    return "warning";
  }
  return DefaultCoreLogLevelForBuild(
      BrowserReleaseChannel(), BundledAccessTestChannel(),
      BUILDFLAG(AEGIS_DEV_LOCAL_NODE_ALLOWED));
}
}  // namespace aegis::access
