// Copyright 2026 GCSA
#include "components/aegis_access/access_account_node_scheduler.h"

#include <cstdlib>
#include <iostream>
#include <string>
#include <vector>

namespace {

void Require(bool condition, const char* message) {
  if (!condition) {
    std::cerr << "FAIL: " << message << "\n";
    std::exit(1);
  }
}

aegis_access::ValidatedPortalProxyNode MakeNode(
    const std::string& id,
    const std::string& host,
    uint16_t port = 443,
    const std::string& key_char = "A") {
  aegis_access::PortalProxyNodeInput raw;
  raw.id = id;
  raw.name = "Node " + id + " · VLESS + REALITY + Vision";
  raw.host = host;
  raw.port = port;
  raw.server_name = "sni.example.com";
  raw.public_key = std::string(43, key_char[0]);
  raw.has_short_id = true;
  raw.short_id = "0123abcd";
  raw.uuid = "550e8400-e29b-41d4-a716-446655440000";
  const auto validated = aegis_access::ValidatePortalProxyNode(raw);
  Require(validated.has_value(), "synthetic test node must validate");
  return *validated;
}

void TestBindingMetadataContract() {
  const auto valid = aegis_access::MakeAccountNodeBindingMetadata();
  Require(valid.source == "account", "source must be 'account'");
  Require(valid.contract_version == 1u, "contract_version must be 1");
  Require(valid.core_id == "xray", "core_id must be 'xray'");
  Require(aegis_access::ValidateAccountNodeBindingMetadata(valid) ==
              aegis_access::SiteBindingCompatibility::kCompatible,
          "default account binding metadata must be compatible");

  auto wrong_core = valid;
  wrong_core.core_id = "sing-box";
  Require(
      aegis_access::ValidateAccountNodeBindingMetadata(wrong_core) ==
          aegis_access::SiteBindingCompatibility::kRequiresRebindUnsupportedCore,
      "sing-box must fail closed");

  auto wrong_version = valid;
  wrong_version.contract_version = 2u;
  Require(aegis_access::ValidateAccountNodeBindingMetadata(wrong_version) ==
              aegis_access::SiteBindingCompatibility::
                  kRequiresRebindUnsupportedVersion,
          "unknown contract_version must fail closed");

  auto wrong_source = valid;
  wrong_source.source = "node:hk01";
  Require(aegis_access::ValidateAccountNodeBindingMetadata(wrong_source) ==
              aegis_access::SiteBindingCompatibility::
                  kRequiresRebindUnsupportedVersion,
          "persisting node ID in source must fail closed");
}

void TestStickyServerOrderSelectionAndReorder() {
  aegis_access::AccountNodeScheduler scheduler;
  const auto n1 = MakeNode("hk01", "hk1.example.com");
  const auto n2 = MakeNode("sg02", "sg2.example.com");
  const auto n3 = MakeNode("jp03", "jp3.example.com");

  const auto initial =
      scheduler.ApplyCatalog("acct-1", 1, /*loading=*/false, /*failed=*/false,
                             {n1, n2, n3});
  Require(initial.action == aegis_access::AccountNodeScheduleAction::kSelectNode,
          "initial catalog must select first node in server order");
  Require(initial.selected_node.has_value() &&
              initial.selected_node->node_id == "@node:hk01",
          "first node in server order must be selected");
  Require(scheduler.RecordProbeSuccess(initial.schedule_epoch),
          "probe success for current epoch must mark ready");
  Require(scheduler.state() == aegis_access::AccountNodeSchedulerState::kReady,
          "scheduler state must be kReady");

  // Reordering the server catalog without changing hk01's parameters must keep
  // hk01 sticky without restarting Xray.
  const auto reordered =
      scheduler.ApplyCatalog("acct-1", 2, /*loading=*/false, /*failed=*/false,
                             {n2, n1, n3});
  Require(
      reordered.action == aegis_access::AccountNodeScheduleAction::kKeepActive,
      "catalog reorder must keep active node sticky");
  Require(reordered.schedule_epoch == initial.schedule_epoch,
          "sticky reorder must not advance schedule_epoch");
  Require(!reordered.retire_active_core, "sticky reorder must not retire core");
  Require(scheduler.active_node()->node_id == "@node:hk01",
          "active node must remain hk01");

  // Stale catalog generation must be ignored (RB08).
  const auto stale =
      scheduler.ApplyCatalog("acct-1", 1, /*loading=*/false, /*failed=*/false,
                             {n3});
  Require(stale.action == aegis_access::AccountNodeScheduleAction::kIgnoreStale,
          "older catalog generation must be ignored");
  Require(scheduler.active_node()->node_id == "@node:hk01",
          "stale catalog must not replace active node");
}

void TestTwoProbeFailuresAndCoreExitFailover() {
  aegis_access::AccountNodeScheduler scheduler;
  const auto n1 = MakeNode("hk01", "hk1.example.com");
  const auto n2 = MakeNode("sg02", "sg2.example.com");
  const auto n3 = MakeNode("jp03", "jp3.example.com");

  const auto initial =
      scheduler.ApplyCatalog("acct-1", 1, false, false, {n1, n2, n3});
  const uint64_t epoch1 = initial.schedule_epoch;
  Require(scheduler.RecordProbeSuccess(epoch1), "epoch1 ready");

  // 1st probe failure must keep current node and retry once.
  const auto fail1 = scheduler.RecordProbeFailure(epoch1);
  Require(fail1.action ==
              aegis_access::AccountNodeScheduleAction::kRetryCurrentNode,
          "single 204 failure must retry current node");
  Require(fail1.consecutive_probe_failures == 1u,
          "consecutive failure counter must be 1");
  Require(scheduler.active_node()->node_id == "@node:hk01",
          "single failure must not thrash nodes");

  // Stale epoch failure must be ignored.
  const auto stale_fail = scheduler.RecordProbeFailure(epoch1 + 99);
  Require(stale_fail.action ==
              aegis_access::AccountNodeScheduleAction::kIgnoreStale,
          "unknown epoch failure must be ignored");

  // 2nd consecutive probe failure must fence and fail over to sg02 in server order (RB14).
  const auto fail2 = scheduler.RecordProbeFailure(epoch1);
  Require(fail2.action ==
              aegis_access::AccountNodeScheduleAction::kFailoverToNextNode,
          "2nd consecutive 204 failure must fail over");
  Require(fail2.fence_before_stop && fail2.retire_active_core &&
              fail2.never_replay_writes,
          "failover must fence, retire old core, and forbid write replay");
  Require(fail2.schedule_epoch > epoch1, "failover must advance epoch");
  Require(fail2.selected_node.has_value() &&
              fail2.selected_node->node_id == "@node:sg02",
          "failover must select next node in server order (sg02)");

  // Late probe success from old epoch1 must be discarded (RB08).
  Require(!scheduler.RecordProbeSuccess(epoch1),
          "late probe success from retired epoch must be rejected");

  // Unexpected core exit on sg02 immediately fails over to jp03 (RB14).
  const uint64_t epoch2 = fail2.schedule_epoch;
  Require(scheduler.RecordProbeSuccess(epoch2), "sg02 ready");
  const auto crashed = scheduler.RecordCoreExitOrPrepareFailure(epoch2);
  Require(crashed.action ==
              aegis_access::AccountNodeScheduleAction::kFailoverToNextNode,
          "unexpected core exit must fail over immediately");
  Require(crashed.selected_node.has_value() &&
              crashed.selected_node->node_id == "@node:jp03",
          "core exit must advance to jp03");

  // Once sg02 crashed and both remaining nodes (jp03, hk01) also fail without a
  // healthy probe, scheduler bounds the cycle to kAllNodesUnavailable instead
  // of immediately re-launching the crashed sg02 in an infinite loop.
  const auto f_hk =
      scheduler.RecordCoreExitOrPrepareFailure(crashed.schedule_epoch);
  Require(f_hk.selected_node && f_hk.selected_node->node_id == "@node:hk01",
          "wrap-around tries hk01 once in current cycle");
  const auto exhausted =
      scheduler.RecordCoreExitOrPrepareFailure(f_hk.schedule_epoch);
  Require(exhausted.action ==
              aegis_access::AccountNodeScheduleAction::kFenceUnavailable,
          "all nodes failing in one cycle must fail closed");
  Require(exhausted.state ==
              aegis_access::AccountNodeSchedulerState::kAllNodesUnavailable,
          "state must be kAllNodesUnavailable");

  // User-initiated retry starts a fresh demand cycle from first server node.
  const auto retry = scheduler.BeginDemandCycle();
  Require(retry.action == aegis_access::AccountNodeScheduleAction::kSelectNode,
          "BeginDemandCycle must restart from first server node");
  Require(retry.selected_node && retry.selected_node->node_id == "@node:hk01",
          "demand cycle must select hk01");
}

void TestNodeRemovalParameterRotationAndAccountRevocation() {
  aegis_access::AccountNodeScheduler scheduler;
  const auto n1 = MakeNode("hk01", "hk1.example.com", 443, "A");
  const auto n2 = MakeNode("sg02", "sg2.example.com", 443, "B");

  const auto initial =
      scheduler.ApplyCatalog("acct-1", 1, false, false, {n1, n2});
  Require(scheduler.RecordProbeSuccess(initial.schedule_epoch), "n1 ready");

  // RB15: Same node ID rotates public key -> immediately retire old core & reselect.
  const auto n1_rotated = MakeNode("hk01", "hk1.example.com", 443, "C");
  const auto rotated =
      scheduler.ApplyCatalog("acct-1", 2, false, false, {n1_rotated, n2});
  Require(rotated.action ==
              aegis_access::AccountNodeScheduleAction::kRotateActiveNode,
          "parameter rotation on active node must rotate core immediately");
  Require(rotated.fence_before_stop && rotated.retire_active_core,
          "rotation must fence and retire old core");
  Require(rotated.selected_node &&
              rotated.selected_node->outbound_json == n1_rotated.outbound_json,
          "rotated outbound_json must be selected");

  // RB15: Active node removed from catalog -> immediately retire & pick first remaining.
  const auto removed =
      scheduler.ApplyCatalog("acct-1", 3, false, false, {n2});
  Require(removed.action ==
              aegis_access::AccountNodeScheduleAction::kReplaceRemovedNode,
          "removed active node must be replaced immediately");
  Require(removed.fence_before_stop && removed.retire_active_core,
          "removal must fence and retire old core");
  Require(removed.selected_node &&
              removed.selected_node->node_id == "@node:sg02",
          "replacement must select first node in server order");

  // RB04: Account switch purges previous account state and selects new account's first node.
  const auto n_acct2 = MakeNode("us01", "us1.example.com");
  const auto switched =
      scheduler.ApplyCatalog("acct-2", 1, false, false, {n_acct2});
  Require(
      switched.action ==
          aegis_access::AccountNodeScheduleAction::kSwitchAccountAndSelectNode,
      "account switch must revoke old account and select new node");
  Require(switched.account_switched && switched.purge_account_state &&
              switched.fence_before_stop && switched.retire_active_core,
          "account switch must purge old account state and fence/retire old core");
  Require(switched.selected_node &&
              switched.selected_node->node_id == "@node:us01",
          "new account's first node must be selected");

  // Catalog failure fails closed without leaking to direct.
  const auto bad_catalog =
      scheduler.ApplyCatalog("acct-2", 2, false, /*failed=*/true, {});
  Require(bad_catalog.action ==
              aegis_access::AccountNodeScheduleAction::kFenceUnavailable,
          "catalog failure must fence unavailable");
  Require(!scheduler.active_node().has_value(),
          "catalog failure must clear active node");

  // Sign-out / 401 / 403 / cookie deletion revokes and purges immediately.
  const auto signed_out =
      scheduler.ApplyCatalog("", 0, false, false, {});
  Require(signed_out.action ==
              aegis_access::AccountNodeScheduleAction::kRevokeAndPurgeAccount,
          "sign-out must revoke and purge account");
  Require(signed_out.purge_account_state && signed_out.fence_before_stop,
          "sign-out must fence and purge account state");
  Require(
      scheduler.state() == aegis_access::AccountNodeSchedulerState::kSignedOut,
      "state must be kSignedOut");
}

}  // namespace

int main() {
  TestBindingMetadataContract();
  TestStickyServerOrderSelectionAndReorder();
  TestTwoProbeFailuresAndCoreExitFailover();
  TestNodeRemovalParameterRotationAndAccountRevocation();
  std::cout << "PASS access_account_node_scheduler_test\n";
  return 0;
}
