// Copyright 2026 GCSA
#include "components/aegis_access/access_account_node_scheduler.h"

#include <limits>
#include <utility>

namespace aegis_access {

AccountNodeBindingMetadata MakeAccountNodeBindingMetadata() {
  return AccountNodeBindingMetadata{
      .source = std::string(kAccountNodeSourceId),
      .contract_version = kCurrentSiteBindingContractVersion,
      .core_id = std::string(kDefaultSiteBindingCoreId),
  };
}

SiteBindingCompatibility ValidateAccountNodeBindingMetadata(
    const AccountNodeBindingMetadata& metadata) {
  if (metadata.source != kAccountNodeSourceId) {
    return SiteBindingCompatibility::kRequiresRebindUnsupportedVersion;
  }
  return EvaluateSiteBindingCompatibility(metadata.contract_version,
                                          metadata.core_id);
}

AccountNodeScheduler::AccountNodeScheduler() = default;
AccountNodeScheduler::~AccountNodeScheduler() = default;

uint64_t AccountNodeScheduler::NextEpoch() {
  if (schedule_epoch_ < std::numeric_limits<uint64_t>::max()) {
    ++schedule_epoch_;
  }
  return schedule_epoch_;
}

std::optional<size_t> AccountNodeScheduler::FindNodeIndex(
    std::string_view node_id) const {
  for (size_t i = 0; i < nodes_.size(); ++i) {
    if (nodes_[i].node_id == node_id) {
      return i;
    }
  }
  return std::nullopt;
}

AccountNodeScheduleTransition AccountNodeScheduler::ApplyCatalog(
    std::string account_id,
    uint64_t catalog_generation,
    bool loading,
    bool failed,
    std::vector<ValidatedPortalProxyNode> nodes) {
  const bool had_account = !account_id_.empty();
  const bool had_active_core = active_node_.has_value();

  if (account_id.empty()) {
    account_id_.clear();
    catalog_generation_ = 0;
    has_catalog_generation_ = false;
    nodes_.clear();
    active_node_.reset();
    attempted_in_cycle_.clear();
    consecutive_probe_failures_ = 0;
    state_ = AccountNodeSchedulerState::kSignedOut;
    return AccountNodeScheduleTransition{
        .action = AccountNodeScheduleAction::kRevokeAndPurgeAccount,
        .state = state_,
        .schedule_epoch = NextEpoch(),
        .account_id = {},
        .selected_node = std::nullopt,
        .consecutive_probe_failures = 0,
        .fence_before_stop = had_account || had_active_core,
        .retire_active_core = had_active_core,
        .purge_account_state = had_account,
        .account_switched = false,
        .never_replay_writes = true,
    };
  }

  const bool account_changed = account_id != account_id_;
  const bool account_switched = had_account && account_changed;
  if (!account_changed && has_catalog_generation_ &&
      catalog_generation < catalog_generation_) {
    return AccountNodeScheduleTransition{
        .action = AccountNodeScheduleAction::kIgnoreStale,
        .state = state_,
        .schedule_epoch = schedule_epoch_,
        .account_id = account_id_,
        .selected_node = active_node_,
        .consecutive_probe_failures = consecutive_probe_failures_,
    };
  }

  if (account_changed) {
    account_id_ = std::move(account_id);
    active_node_.reset();
    nodes_.clear();
    attempted_in_cycle_.clear();
    consecutive_probe_failures_ = 0;
  }
  catalog_generation_ = catalog_generation;
  has_catalog_generation_ = true;

  if (failed) {
    nodes_.clear();
    active_node_.reset();
    attempted_in_cycle_.clear();
    consecutive_probe_failures_ = 0;
    state_ = AccountNodeSchedulerState::kCatalogFailed;
    return AccountNodeScheduleTransition{
        .action = AccountNodeScheduleAction::kFenceUnavailable,
        .state = state_,
        .schedule_epoch = NextEpoch(),
        .account_id = account_id_,
        .selected_node = std::nullopt,
        .consecutive_probe_failures = 0,
        .fence_before_stop = true,
        .retire_active_core = had_active_core,
        .purge_account_state = account_switched && had_account,
        .account_switched = account_switched,
        .never_replay_writes = true,
    };
  }

  if (nodes.empty()) {
    nodes_.clear();
    active_node_.reset();
    attempted_in_cycle_.clear();
    consecutive_probe_failures_ = 0;
    if (loading) {
      state_ = AccountNodeSchedulerState::kWaitingForCatalog;
      return AccountNodeScheduleTransition{
          .action = AccountNodeScheduleAction::kRevokeAndWaitCatalog,
          .state = state_,
          .schedule_epoch = NextEpoch(),
          .account_id = account_id_,
          .selected_node = std::nullopt,
          .consecutive_probe_failures = 0,
          .fence_before_stop = had_active_core || (account_switched && had_account),
          .retire_active_core = had_active_core,
          .purge_account_state = account_switched && had_account,
          .account_switched = account_switched,
          .never_replay_writes = true,
      };
    }
    state_ = AccountNodeSchedulerState::kNoAvailableNodes;
    return AccountNodeScheduleTransition{
        .action = AccountNodeScheduleAction::kFenceUnavailable,
        .state = state_,
        .schedule_epoch = NextEpoch(),
        .account_id = account_id_,
        .selected_node = std::nullopt,
        .consecutive_probe_failures = 0,
        .fence_before_stop = true,
        .retire_active_core = had_active_core,
        .purge_account_state = account_switched && had_account,
        .account_switched = account_switched,
        .never_replay_writes = true,
    };
  }

  nodes_ = std::move(nodes);

  if (!account_switched && active_node_.has_value()) {
    const auto found_index = FindNodeIndex(active_node_->node_id);
    if (found_index.has_value()) {
      const auto& updated = nodes_[*found_index];
      if (updated.outbound_json == active_node_->outbound_json &&
          updated.host == active_node_->host &&
          updated.port == active_node_->port) {
        // Keep active node sticky across server list reorders; refresh display
        // metadata without restarting core or interrupting streams.
        active_node_ = updated;
        return AccountNodeScheduleTransition{
            .action = AccountNodeScheduleAction::kKeepActive,
            .state = state_,
            .schedule_epoch = schedule_epoch_,
            .account_id = account_id_,
            .selected_node = active_node_,
            .consecutive_probe_failures = consecutive_probe_failures_,
        };
      }
      // RB15: Same node_id rotated handshake/address parameters -> immediately
      // fence & stop old core before launching the updated configuration.
      active_node_ = updated;
      attempted_in_cycle_ = {updated.node_id};
      consecutive_probe_failures_ = 0;
      state_ = AccountNodeSchedulerState::kSelected;
      return AccountNodeScheduleTransition{
          .action = AccountNodeScheduleAction::kRotateActiveNode,
          .state = state_,
          .schedule_epoch = NextEpoch(),
          .account_id = account_id_,
          .selected_node = active_node_,
          .consecutive_probe_failures = 0,
          .fence_before_stop = true,
          .retire_active_core = true,
          .purge_account_state = false,
          .account_switched = false,
          .never_replay_writes = true,
      };
    }

    // RB15: Active node was removed from catalog -> immediately fence & retire
    // old core, then select the first node in the new server order.
    active_node_ = nodes_.front();
    attempted_in_cycle_ = {active_node_->node_id};
    consecutive_probe_failures_ = 0;
    state_ = AccountNodeSchedulerState::kSelected;
    return AccountNodeScheduleTransition{
        .action = AccountNodeScheduleAction::kReplaceRemovedNode,
        .state = state_,
        .schedule_epoch = NextEpoch(),
        .account_id = account_id_,
        .selected_node = active_node_,
        .consecutive_probe_failures = 0,
        .fence_before_stop = true,
        .retire_active_core = true,
        .purge_account_state = false,
        .account_switched = false,
        .never_replay_writes = true,
    };
  }

  // Initial selection (or new account selection): pick first node in server order.
  active_node_ = nodes_.front();
  attempted_in_cycle_ = {active_node_->node_id};
  consecutive_probe_failures_ = 0;
  state_ = AccountNodeSchedulerState::kSelected;
  return AccountNodeScheduleTransition{
      .action = account_switched
                    ? AccountNodeScheduleAction::kSwitchAccountAndSelectNode
                    : AccountNodeScheduleAction::kSelectNode,
      .state = state_,
      .schedule_epoch = NextEpoch(),
      .account_id = account_id_,
      .selected_node = active_node_,
      .consecutive_probe_failures = 0,
      .fence_before_stop = had_active_core || (account_switched && had_account),
      .retire_active_core = had_active_core,
      .purge_account_state = account_switched && had_account,
      .account_switched = account_switched,
      .never_replay_writes = account_switched || had_active_core,
  };
}

bool AccountNodeScheduler::RecordProbeSuccess(uint64_t schedule_epoch) {
  if (schedule_epoch == 0 || schedule_epoch != schedule_epoch_ ||
      !active_node_.has_value()) {
    return false;
  }
  consecutive_probe_failures_ = 0;
  attempted_in_cycle_ = {active_node_->node_id};
  state_ = AccountNodeSchedulerState::kReady;
  return true;
}

AccountNodeScheduleTransition AccountNodeScheduler::RecordProbeFailure(
    uint64_t schedule_epoch) {
  if (schedule_epoch == 0 || schedule_epoch != schedule_epoch_ ||
      !active_node_.has_value()) {
    return AccountNodeScheduleTransition{
        .action = AccountNodeScheduleAction::kIgnoreStale,
        .state = state_,
        .schedule_epoch = schedule_epoch_,
        .account_id = account_id_,
        .selected_node = active_node_,
        .consecutive_probe_failures = consecutive_probe_failures_,
    };
  }

  ++consecutive_probe_failures_;
  if (consecutive_probe_failures_ < kAccountNodeFailoverProbeFailureThreshold) {
    return AccountNodeScheduleTransition{
        .action = AccountNodeScheduleAction::kRetryCurrentNode,
        .state = state_,
        .schedule_epoch = schedule_epoch_,
        .account_id = account_id_,
        .selected_node = active_node_,
        .consecutive_probe_failures = consecutive_probe_failures_,
    };
  }

  return AdvanceToNextNodeInCycle(
      AccountNodeScheduleAction::kFailoverToNextNode);
}

AccountNodeScheduleTransition
AccountNodeScheduler::RecordCoreExitOrPrepareFailure(uint64_t schedule_epoch) {
  if (schedule_epoch == 0 || schedule_epoch != schedule_epoch_ ||
      !active_node_.has_value()) {
    return AccountNodeScheduleTransition{
        .action = AccountNodeScheduleAction::kIgnoreStale,
        .state = state_,
        .schedule_epoch = schedule_epoch_,
        .account_id = account_id_,
        .selected_node = active_node_,
        .consecutive_probe_failures = consecutive_probe_failures_,
    };
  }

  return AdvanceToNextNodeInCycle(
      AccountNodeScheduleAction::kFailoverToNextNode);
}

AccountNodeScheduleTransition AccountNodeScheduler::AdvanceToNextNodeInCycle(
    AccountNodeScheduleAction failover_action) {
  consecutive_probe_failures_ = 0;
  if (nodes_.empty() || !active_node_.has_value()) {
    active_node_.reset();
    attempted_in_cycle_.clear();
    state_ = AccountNodeSchedulerState::kNoAvailableNodes;
    return AccountNodeScheduleTransition{
        .action = AccountNodeScheduleAction::kFenceUnavailable,
        .state = state_,
        .schedule_epoch = NextEpoch(),
        .account_id = account_id_,
        .selected_node = std::nullopt,
        .fence_before_stop = true,
        .retire_active_core = true,
        .never_replay_writes = true,
    };
  }

  const size_t start_index = FindNodeIndex(active_node_->node_id).value_or(0);
  for (size_t offset = 1; offset <= nodes_.size(); ++offset) {
    const auto& candidate = nodes_[(start_index + offset) % nodes_.size()];
    if (!attempted_in_cycle_.contains(candidate.node_id)) {
      active_node_ = candidate;
      attempted_in_cycle_.insert(candidate.node_id);
      state_ = AccountNodeSchedulerState::kSelected;
      return AccountNodeScheduleTransition{
          .action = failover_action,
          .state = state_,
          .schedule_epoch = NextEpoch(),
          .account_id = account_id_,
          .selected_node = active_node_,
          .consecutive_probe_failures = 0,
          .fence_before_stop = true,
          .retire_active_core = true,
          .never_replay_writes = true,
      };
    }
  }

  // Every node in the catalog has already been attempted without a healthy
  // probe in this cycle: fail closed rather than spinning background launches.
  active_node_.reset();
  state_ = AccountNodeSchedulerState::kAllNodesUnavailable;
  return AccountNodeScheduleTransition{
      .action = AccountNodeScheduleAction::kFenceUnavailable,
      .state = state_,
      .schedule_epoch = NextEpoch(),
      .account_id = account_id_,
      .selected_node = std::nullopt,
      .consecutive_probe_failures = 0,
      .fence_before_stop = true,
      .retire_active_core = true,
      .never_replay_writes = true,
  };
}

AccountNodeScheduleTransition AccountNodeScheduler::BeginDemandCycle() {
  if (account_id_.empty() || nodes_.empty() ||
      state_ != AccountNodeSchedulerState::kAllNodesUnavailable) {
    return AccountNodeScheduleTransition{
        .action = AccountNodeScheduleAction::kIgnoreStale,
        .state = state_,
        .schedule_epoch = schedule_epoch_,
        .account_id = account_id_,
        .selected_node = active_node_,
        .consecutive_probe_failures = consecutive_probe_failures_,
    };
  }
  active_node_ = nodes_.front();
  attempted_in_cycle_ = {active_node_->node_id};
  consecutive_probe_failures_ = 0;
  state_ = AccountNodeSchedulerState::kSelected;
  return AccountNodeScheduleTransition{
      .action = AccountNodeScheduleAction::kSelectNode,
      .state = state_,
      .schedule_epoch = NextEpoch(),
      .account_id = account_id_,
      .selected_node = active_node_,
      .consecutive_probe_failures = 0,
      .fence_before_stop = false,
      .retire_active_core = false,
      .never_replay_writes = false,
  };
}

}  // namespace aegis_access
