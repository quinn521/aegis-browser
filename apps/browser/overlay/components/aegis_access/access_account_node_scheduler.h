// Copyright 2026 GCSA
// Pure C++20 hidden node scheduler for Aegis Link portal-managed browser nodes.
// User-facing layers never observe node IDs, server names, latencies, or egress
// addresses; persisted site bindings store only {source: "account",
// contract_version: 1, core_id: "xray"}.
#ifndef COMPONENTS_AEGIS_ACCESS_ACCESS_ACCOUNT_NODE_SCHEDULER_H_
#define COMPONENTS_AEGIS_ACCESS_ACCESS_ACCOUNT_NODE_SCHEDULER_H_

#include <cstddef>
#include <cstdint>
#include <optional>
#include <set>
#include <string>
#include <string_view>
#include <vector>

#include "components/aegis_access/access_link_portal_contract.h"
#include "components/aegis_access/access_route_types.h"

namespace aegis_access {

inline constexpr std::string_view kAccountManagedProxyGroupId =
    "aegis-account-managed-node";
inline constexpr std::string_view kAccountNodeSourceId = "account";
inline constexpr uint32_t kAccountNodeFailoverProbeFailureThreshold = 2;

struct AccountNodeBindingMetadata {
  std::string source = std::string(kAccountNodeSourceId);
  uint32_t contract_version = kCurrentSiteBindingContractVersion;
  std::string core_id = std::string(kDefaultSiteBindingCoreId);

  bool operator==(const AccountNodeBindingMetadata&) const = default;
};

AccountNodeBindingMetadata MakeAccountNodeBindingMetadata();

SiteBindingCompatibility ValidateAccountNodeBindingMetadata(
    const AccountNodeBindingMetadata& metadata);

enum class AccountNodeSchedulerState {
  kSignedOut,
  kWaitingForCatalog,
  kSelected,
  kReady,
  kNoAvailableNodes,
  kCatalogFailed,
  kAllNodesUnavailable,
};

enum class AccountNodeScheduleAction {
  kIgnoreStale,
  kKeepActive,
  kSelectNode,
  kRotateActiveNode,
  kReplaceRemovedNode,
  kRetryCurrentNode,
  kFailoverToNextNode,
  kFenceUnavailable,
  kRevokeAndWaitCatalog,
  kRevokeAndPurgeAccount,
  kSwitchAccountAndSelectNode,
};

struct AccountNodeScheduleTransition {
  AccountNodeScheduleAction action = AccountNodeScheduleAction::kIgnoreStale;
  AccountNodeSchedulerState state = AccountNodeSchedulerState::kSignedOut;
  uint64_t schedule_epoch = 0;
  std::string account_id;
  // Internal-only active node configuration for launching Xray v26.11.9.
  // Must never cross WebUI/prefs/log boundaries.
  std::optional<ValidatedPortalProxyNode> selected_node;
  uint32_t consecutive_probe_failures = 0;
  bool fence_before_stop = false;
  bool retire_active_core = false;
  bool purge_account_state = false;
  bool account_switched = false;
  bool never_replay_writes = false;
};

class AccountNodeScheduler {
 public:
  AccountNodeScheduler();
  ~AccountNodeScheduler();

  AccountNodeScheduler(const AccountNodeScheduler&) = delete;
  AccountNodeScheduler& operator=(const AccountNodeScheduler&) = delete;

  AccountNodeSchedulerState state() const { return state_; }
  uint64_t schedule_epoch() const { return schedule_epoch_; }
  const std::string& account_id() const { return account_id_; }
  uint64_t catalog_generation() const { return catalog_generation_; }
  uint32_t consecutive_probe_failures() const {
    return consecutive_probe_failures_;
  }
  const std::optional<ValidatedPortalProxyNode>& active_node() const {
    return active_node_;
  }
  size_t catalog_size() const { return nodes_.size(); }

  // Applies a portal catalog snapshot (including sign-out when |account_id| is
  // empty, account switches, 401/403 revocations, catalog failures, node
  // removals, and parameter rotations).
  AccountNodeScheduleTransition ApplyCatalog(
      std::string account_id,
      uint64_t catalog_generation,
      bool loading,
      bool failed,
      std::vector<ValidatedPortalProxyNode> nodes);

  // Records a successful authenticated HTTPS 204 probe for |schedule_epoch|.
  // Returns false and leaves state untouched if |schedule_epoch| is stale.
  bool RecordProbeSuccess(uint64_t schedule_epoch);

  // Records an HTTPS 204 health-probe failure on an already-prepared node.
  // Fails over to the next node in server order only after 2 consecutive probe
  // failures (RB14). Stale epochs return kIgnoreStale (RB08).
  AccountNodeScheduleTransition RecordProbeFailure(uint64_t schedule_epoch);

  // Records an initial Prepare() failure or unexpected child exit (RB14) for
  // |schedule_epoch|, immediately fencing and advancing to the next untried
  // node in server order (or kAllNodesUnavailable once every catalog node has
  // failed in the current demand cycle).
  AccountNodeScheduleTransition RecordCoreExitOrPrepareFailure(
      uint64_t schedule_epoch);

  // Starts a fresh on-demand selection cycle when recovering from
  // kAllNodesUnavailable on an explicit user navigation or retry.
  AccountNodeScheduleTransition BeginDemandCycle();

 private:
  AccountNodeScheduleTransition AdvanceToNextNodeInCycle(
      AccountNodeScheduleAction failover_action);
  std::optional<size_t> FindNodeIndex(std::string_view node_id) const;
  uint64_t NextEpoch();

  AccountNodeSchedulerState state_ = AccountNodeSchedulerState::kSignedOut;
  uint64_t schedule_epoch_ = 0;
  std::string account_id_;
  uint64_t catalog_generation_ = 0;
  bool has_catalog_generation_ = false;
  std::vector<ValidatedPortalProxyNode> nodes_;
  std::optional<ValidatedPortalProxyNode> active_node_;
  std::set<std::string> attempted_in_cycle_;
  uint32_t consecutive_probe_failures_ = 0;
};

}  // namespace aegis_access

#endif  // COMPONENTS_AEGIS_ACCESS_ACCESS_ACCOUNT_NODE_SCHEDULER_H_
