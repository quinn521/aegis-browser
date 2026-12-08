// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_build_channel.h"

#include <atomic>

#include "chrome/browser/aegis/access/access_buildflags.h"
#include "chrome/common/channel_info.h"
#include "components/aegis_access/browser_request_metadata_seed.h"
#include "components/version_info/channel.h"

namespace aegis::access {
namespace {
std::atomic<int> g_fixed_https_denied_for_testing{0};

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
  const auto declared = aegis_access::ParseAccessProductChannel(
      BUILDFLAG(AEGIS_ACCESS_PRODUCT_CHANNEL));
  return aegis_access::ResolveAccessBuildIdentity(
      declared, BrowserReleaseChannel(), BundledAccessTestChannel(),
      BUILDFLAG(AEGIS_ACCESS_INTERNAL_OPTIONS));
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
  return aegis_access::CanUseAccountAccelerationInBeta(
      AccessBuildIdentityForCurrentBuild(),
      BUILDFLAG(AEGIS_DEV_LOCAL_NODE_ALLOWED));
}

bool CanUseAutomaticCategoriesAndCustomRulesForCurrentBuild() {
  return aegis_access::CanUseAutomaticCategoriesAndCustomRules(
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
