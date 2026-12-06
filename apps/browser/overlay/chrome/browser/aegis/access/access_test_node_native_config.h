// Copyright 2026 GCSA
#ifndef CHROME_BROWSER_AEGIS_ACCESS_ACCESS_TEST_NODE_NATIVE_CONFIG_H_
#define CHROME_BROWSER_AEGIS_ACCESS_ACCESS_TEST_NODE_NATIVE_CONFIG_H_

#include <optional>
#include <string>

#include "base/memory/raw_span.h"
#include "base/values.h"
#include "components/aegis_access/access_inbound_preferences.h"
#include "components/aegis_access/access_proxy_route_adapter.h"
#include "components/aegis_access/access_test_node.h"

namespace aegis::access {
enum class AccessTestNodeNativeValidation {
  kStored,
  kFreshDevImport,
};

// Fresh DEV staging uses current import rules. Stored v1 records keep their
// original TCP/REALITY validation, including when generating core config.
std::optional<aegis_access::AccessTestNode> ValidateAccessTestNodeNative(
    const aegis_access::AccessTestNode& node,
    AccessTestNodeNativeValidation validation =
        AccessTestNodeNativeValidation::kStored);

struct AccessNodeGroup {
  base::raw_span<const aegis_access::AccessTestNode> lanes;
};

struct AccessInboundPlan {
  aegis_access::AccessInboundPreferences preferences;
  aegis_access::RegisteredProxyTransport transport =
      aegis_access::RegisteredProxyTransport::kInvalid;
};

// Builds a single-lane configuration from validated, typed inputs. The
// configuration contains upstream credentials and stays on the native path.
// Listener ownership and runtime admission belong to the caller.
std::optional<base::DictValue> BuildAccessCoreConfig(
    const AccessNodeGroup& group,
    const AccessInboundPlan& inbound);

// Ephemeral secret bytes for an anonymous pipe to the exact admitted core.
// Callers must not persist, log or export this result. This serializer neither
// grants channel/runtime admission nor selects a fallback, binds or publishes.
std::optional<std::string> BuildAccessTestNodeCoreConfiguration(
    const aegis_access::AccessTestNode& node,
    const aegis_access::AccessInboundPreferences& preferences,
    aegis_access::RegisteredProxyTransport selected_transport);
}  // namespace aegis::access
#endif  // CHROME_BROWSER_AEGIS_ACCESS_ACCESS_TEST_NODE_NATIVE_CONFIG_H_
