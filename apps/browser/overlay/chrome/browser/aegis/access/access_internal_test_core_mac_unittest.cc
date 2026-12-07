// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_internal_test_core_mac.h"

#include <signal.h>
#include <unistd.h>

#include "base/command_line.h"
#include "base/containers/span.h"
#include "base/files/file_util.h"
#include "base/json/json_writer.h"
#include "base/process/process_handle.h"
#include "base/strings/string_number_conversions.h"
#include "base/threading/platform_thread.h"
#include "base/uuid.h"
#include "components/aegis_access/access_test_node_test_fixture.h"
#include "crypto/hash.h"
#include "testing/gtest/include/gtest/gtest.h"

namespace aegis::access {
namespace {
using Status = AccessInternalTestCoreLaunchStatusMac;
std::string Id() { return base::Uuid::GenerateRandomV4().AsLowercaseString(); }
aegis_access::AccessBuildIdentity Identity(aegis_access::AccessProductChannel channel) {
  return aegis_access::ResolveAccessBuildIdentity(channel,
      aegis_access::BrowserReleaseChannel::kUnknown, aegis_access::ChannelNamespace::kInvalid, true);
}
struct OwnedLaunch {
  base::ScopedTempDir directory;
  base::Process process;
  base::ScopedFD listener_channel;
  base::ScopedFD held_listener;
  std::optional<AccessOwnedChildMac> child;
  std::shared_ptr<AccessTestNodeVaultMac::RuntimeLease> lease;
  ~OwnedLaunch() { Stop(); }
  void Stop() {
    if (!process.IsValid()) { held_listener.reset(); listener_channel.reset(); lease.reset(); return; }
    const bool retired = child
        ? RetireAccessOwnedChildMac(*child, 2000) == AccessOwnedChildRetirementMac::kRetired
        : ReapAccessExitedChildMac(process.Pid());
    EXPECT_TRUE(retired);
    if (retired) {
      process.Close();
      held_listener.reset();
      listener_channel.reset();
      lease.reset();
    }
  }
};
AccessInternalTestCoreBindingMac Binding() {
  auto scope = Id() + Id();
  std::erase(scope, '-');
  return {Id(), 1, 1, "debug", scope, {Id()}, {},
          aegis_access::RegisteredProxyTransport::kSocks5};
}

TEST(AccessInternalTestCoreMacTest, RestrictedIdentityCannotReadManifestOrLaunch) {
  for (const auto product : {aegis_access::AccessProductChannel::kBeta,
                            aegis_access::AccessProductChannel::kStable,
                            aegis_access::AccessProductChannel::kUnknown}) {
    OwnedLaunch state;
    EXPECT_EQ(LaunchAccessInternalTestCoreMac(Identity(product), {}, Binding(),
        base::TimeTicks::Now() + base::Seconds(5), state.directory, state.process, state.child, state.lease, state.listener_channel),
        Status::kNotAdmitted);
    EXPECT_FALSE(state.directory.IsValid());
    EXPECT_FALSE(state.process.IsValid());
    EXPECT_FALSE(state.child);
  }
}

TEST(AccessInternalTestCoreMacTest, InvalidBindingAndMissingManifestCreateNoChild) {
  OwnedLaunch state;
  auto binding = Binding();
  binding.authorization_generation = 0;
  EXPECT_EQ(LaunchAccessInternalTestCoreMac(Identity(aegis_access::AccessProductChannel::kDebug),
      {}, binding, base::TimeTicks::Now() + base::Seconds(5),
      state.directory, state.process, state.child, state.lease, state.listener_channel), Status::kInvalidBinding);
  binding.authorization_generation = 1;
  state.lease = AccessTestNodeVaultMac::ReserveRuntimeReference(binding.channel,
      binding.vault_scope_hash, binding.reference);
  EXPECT_EQ(LaunchAccessInternalTestCoreMac(Identity(aegis_access::AccessProductChannel::kDebug),
      {}, binding, base::TimeTicks::Now() + base::Seconds(5),
      state.directory, state.process, state.child, state.lease, state.listener_channel), Status::kInvalidManifest);
  EXPECT_FALSE(state.directory.IsValid());
  EXPECT_FALSE(state.process.IsValid());
}
TEST(AccessInternalTestCoreMacTest, MissingOrForeignReferenceReservationCannotReadManifest) {
  OwnedLaunch state;
  const auto binding = Binding();
  const auto identity = Identity(aegis_access::AccessProductChannel::kDebug);
  EXPECT_EQ(LaunchAccessInternalTestCoreMac(identity, {}, binding,
      base::TimeTicks::Now() + base::Seconds(5), state.directory, state.process,
      state.child, state.lease, state.listener_channel), Status::kSecretUnavailable);
  state.lease = AccessTestNodeVaultMac::ReserveRuntimeReference(
      "alpha", binding.vault_scope_hash, binding.reference);
  ASSERT_TRUE(state.lease);
  EXPECT_EQ(LaunchAccessInternalTestCoreMac(identity, {}, binding,
      base::TimeTicks::Now() + base::Seconds(5), state.directory, state.process,
      state.child, state.lease, state.listener_channel), Status::kSecretUnavailable);
  EXPECT_FALSE(state.directory.IsValid());
  EXPECT_FALSE(state.process.IsValid());
}

TEST(AccessInternalTestCoreMacTest, PinnedCoreLoadsNativeKeychainConfigViaPipeAndOwnsDistinctPorts) {
  const auto executable = base::CommandLine::ForCurrentProcess()->GetSwitchValuePath(
      "aegis-owned-core-test-binary");
  if (executable.empty()) GTEST_SKIP() << "Explicit isolated core binary required for integration";
  const auto bytes = base::ReadFileToBytes(executable);
  ASSERT_TRUE(bytes);
  const auto pin = base::HexEncodeLower(crypto::hash::Sha256(*bytes));
  base::ScopedTempDir fixture;
  ASSERT_TRUE(fixture.CreateUniqueTempDir());
  const auto manifest_path = fixture.GetPath().AppendASCII("core-manifest.json");
  auto manifest = base::DictValue().Set("schemaVersion", 2)
      .Set("binaryPath", executable.AsUTF8Unsafe()).Set("binarySha256", pin)
      .Set("exclusiveLoopbackTcp", true).Set("systemAllocatedTcpPort", true)
      .Set("parentHeldListenerLease", true).Set("parentExitWatch", true).Set("localHttpNoAuth", true).Set("localSocks5NoAuth", true);
  std::string encoded;
  ASSERT_TRUE(base::JSONWriter::Write(manifest, &encoded));
  ASSERT_TRUE(base::WriteFile(manifest_path, encoded));
  auto first_binding = Binding(), second_binding = Binding();
  second_binding.selected_transport = aegis_access::RegisteredProxyTransport::kHttp;
  AccessTestNodeVaultMac first_vault("debug", first_binding.vault_scope_hash),
      second_vault("debug", second_binding.vault_scope_hash);
  auto node = *aegis_access::ParseAccessTestNodeShare(aegis_access::test::kSyntheticTestNodeShare).node;
  node.public_key = std::string(43, 'A');
  node.short_id.clear();
  node.advertises_x25519_mlkem768 = true;
  const auto first_node = first_vault.Stage(Id(), node), second_node = second_vault.Stage(Id(), node);
  ASSERT_TRUE(first_node.reference);
  ASSERT_TRUE(second_node.reference);
  first_binding.reference = *first_node.reference;
  second_binding.reference = *second_node.reference;
  OwnedLaunch first, second;
  for (const auto& [binding, state] : {
           std::pair{&first_binding, &first}, std::pair{&second_binding, &second}}) {
    state->lease = AccessTestNodeVaultMac::ReserveRuntimeReference(binding->channel,
        binding->vault_scope_hash, binding->reference);
    ASSERT_TRUE(state->lease);
    EXPECT_EQ(LaunchAccessInternalTestCoreMac(Identity(aegis_access::AccessProductChannel::kDebug),
        manifest_path, *binding, base::TimeTicks::Now() + base::Seconds(5),
        state->directory, state->process, state->child, state->lease, state->listener_channel), Status::kLaunched);
    ASSERT_TRUE(state->child);
    EXPECT_FALSE(base::PathExists(state->directory.GetPath().AppendASCII("config.json")));
    EXPECT_FALSE(base::PathExists(state->directory.GetPath().AppendASCII("xray")));
    EXPECT_EQ(base::MakeAbsoluteFilePath(
                  base::GetProcessExecutablePath(state->child->pid())),
              base::MakeAbsoluteFilePath(executable));
  }
  const auto deadline = base::TimeTicks::Now() + base::Seconds(5);
  auto one = InspectAccessOwnedListenerMac(*first.child), two = InspectAccessOwnedListenerMac(*second.child);
  while ((!one.proof || !two.proof) && base::TimeTicks::Now() < deadline) {
    base::PlatformThread::Sleep(base::Milliseconds(10));
    one = InspectAccessOwnedListenerMac(*first.child);
    two = InspectAccessOwnedListenerMac(*second.child);
  }
  ASSERT_TRUE(one.proof);
  ASSERT_TRUE(two.proof);
  for (const auto& [state, proof] : {
           std::pair{&first, &*one.proof}, std::pair{&second, &*two.proof}}) {
    auto retained = ReceiveAccessListenerLeaseMac(state->listener_channel.get(), *state->child, *proof);
    while (retained.status == AccessListenerLeaseStatusMac::kPending &&
           base::TimeTicks::Now() < deadline) {
      base::PlatformThread::Sleep(base::Milliseconds(10));
      retained = ReceiveAccessListenerLeaseMac(state->listener_channel.get(), *state->child, *proof);
    }
    ASSERT_EQ(retained.status, AccessListenerLeaseStatusMac::kReady);
    state->held_listener = std::move(retained.descriptor);
    state->listener_channel.reset();
    EXPECT_TRUE(AccessHeldListenerStillMatchesMac(state->held_listener.get(), *proof));
  }
  EXPECT_NE(one.proof->port, two.proof->port);
  EXPECT_TRUE(AccessOwnedListenerStillMatchesMac(*first.child, *one.proof));
  EXPECT_TRUE(AccessOwnedListenerStillMatchesMac(*second.child, *two.proof));
  EXPECT_TRUE(first_vault.IsRuntimeReferenced(first_binding.reference));
  EXPECT_TRUE(second_vault.IsRuntimeReferenced(second_binding.reference));
  first.Stop();
  EXPECT_FALSE(first_vault.IsRuntimeReferenced(first_binding.reference));
  EXPECT_TRUE(second_vault.IsRuntimeReferenced(second_binding.reference));
  EXPECT_FALSE(AccessOwnedListenerStillMatchesMac(*first.child, *one.proof));
  EXPECT_TRUE(AccessOwnedListenerStillMatchesMac(*second.child, *two.proof));
}

TEST(AccessInternalTestCoreMacTest,
     BundledManifestRejectsSymlinkCurrentAliasAndAlphaExternalBinaryPath) {
  base::ScopedTempDir temp;
  ASSERT_TRUE(temp.CreateUniqueTempDir());
  const base::FilePath versions = temp.GetPath()
                                      .AppendASCII("Aegis Browser Framework.framework")
                                      .AppendASCII("Versions");
  const base::FilePath version_dir = versions.AppendASCII("158.0.8127.89");
  const base::FilePath helpers_dir = version_dir.AppendASCII("Helpers");
  const base::FilePath core_dir =
      version_dir.AppendASCII("Resources").AppendASCII("AegisAccessCore");
  ASSERT_TRUE(base::CreateDirectory(helpers_dir));
  ASSERT_TRUE(base::CreateDirectory(core_dir));
  const base::FilePath helper = helpers_dir.AppendASCII("xray");
  ASSERT_TRUE(base::WriteFile(helper, "#!/bin/sh\nexit 0\n"));
  ASSERT_TRUE(base::SetPosixFilePermissions(helper, 0755));
  ASSERT_EQ(symlink("158.0.8127.89",
                    versions.AppendASCII("Current").value().c_str()),
            0);

  auto alpha_binding = Binding();
  alpha_binding.channel = "alpha";
  const auto alpha_identity = Identity(aegis_access::AccessProductChannel::kAlpha);
  const base::FilePath manifest_path = core_dir.AppendASCII("core-manifest.json");

  auto write_manifest = [&](base::DictValue dict) {
    std::string encoded;
    ASSERT_TRUE(base::JSONWriter::Write(dict, &encoded));
    ASSERT_TRUE(base::WriteFile(manifest_path, encoded));
  };
  auto base_manifest = [&]() {
    return base::DictValue()
        .Set("schemaVersion", 2)
        .Set("binarySha256", std::string(64, '0'))
        .Set("exclusiveLoopbackTcp", true)
        .Set("systemAllocatedTcpPort", true)
        .Set("parentHeldListenerLease", true)
        .Set("parentExitWatch", true)
        .Set("localHttpNoAuth", true)
        .Set("localSocks5NoAuth", true);
  };

  // Alpha must reject external binaryPath manifests.
  {
    OwnedLaunch state;
    state.lease = AccessTestNodeVaultMac::ReserveRuntimeReference(
        alpha_binding.channel, alpha_binding.vault_scope_hash,
        alpha_binding.reference);
    ASSERT_TRUE(state.lease);
    auto dict = base_manifest();
    dict.Set("binaryPath", helper.AsUTF8Unsafe());
    write_manifest(std::move(dict));
    EXPECT_EQ(LaunchAccessInternalTestCoreMac(
                  alpha_identity, manifest_path, alpha_binding,
                  base::TimeTicks::Now() + base::Seconds(5), state.directory,
                  state.process, state.child, state.lease,
                  state.listener_channel),
              Status::kInvalidManifest);
  }

  // Versions/Current symlink traversal must be rejected even for a valid relative manifest.
  {
    OwnedLaunch state;
    state.lease = AccessTestNodeVaultMac::ReserveRuntimeReference(
        alpha_binding.channel, alpha_binding.vault_scope_hash,
        alpha_binding.reference);
    ASSERT_TRUE(state.lease);
    auto dict = base_manifest();
    dict.Set("binaryRelativePath", "Helpers/xray");
    dict.Set("sourceArtifactSha256", std::string(64, 'a'));
    write_manifest(std::move(dict));
    const base::FilePath current_manifest =
        versions.AppendASCII("Current")
            .AppendASCII("Resources")
            .AppendASCII("AegisAccessCore")
            .AppendASCII("core-manifest.json");
    EXPECT_EQ(LaunchAccessInternalTestCoreMac(
                  alpha_identity, current_manifest, alpha_binding,
                  base::TimeTicks::Now() + base::Seconds(5), state.directory,
                  state.process, state.child, state.lease,
                  state.listener_channel),
              Status::kInvalidManifest);

    // Real version directory passes manifest layout check and reaches digest check.
    EXPECT_EQ(LaunchAccessInternalTestCoreMac(
                  alpha_identity, manifest_path, alpha_binding,
                  base::TimeTicks::Now() + base::Seconds(5), state.directory,
                  state.process, state.child, state.lease,
                  state.listener_channel),
              Status::kInvalidCorePin);
  }

  // Symlink helper escaping the version directory must be rejected.
  const base::FilePath outside = temp.GetPath().AppendASCII("outside-xray");
  ASSERT_TRUE(base::Move(helper, outside));
  ASSERT_EQ(symlink(outside.value().c_str(), helper.value().c_str()), 0);
  {
    OwnedLaunch state;
    state.lease = AccessTestNodeVaultMac::ReserveRuntimeReference(
        alpha_binding.channel, alpha_binding.vault_scope_hash,
        alpha_binding.reference);
    ASSERT_TRUE(state.lease);
    EXPECT_EQ(LaunchAccessInternalTestCoreMac(
                  alpha_identity, manifest_path, alpha_binding,
                  base::TimeTicks::Now() + base::Seconds(5), state.directory,
                  state.process, state.child, state.lease,
                  state.listener_channel),
              Status::kInvalidManifest);
  }

  // Symlinked .framework directory must also be rejected.
  const base::FilePath real_framework =
      temp.GetPath().AppendASCII("Aegis Browser Framework.framework");
  const base::FilePath symlink_framework =
      temp.GetPath().AppendASCII("Alias Framework.framework");
  ASSERT_EQ(symlink(real_framework.value().c_str(),
                    symlink_framework.value().c_str()),
            0);
  ASSERT_EQ(unlink(helper.value().c_str()), 0);
  ASSERT_TRUE(base::Move(outside, helper));
  {
    OwnedLaunch state;
    state.lease = AccessTestNodeVaultMac::ReserveRuntimeReference(
        alpha_binding.channel, alpha_binding.vault_scope_hash,
        alpha_binding.reference);
    ASSERT_TRUE(state.lease);
    const base::FilePath alias_manifest =
        symlink_framework.AppendASCII("Versions")
            .AppendASCII("158.0.8127.89")
            .AppendASCII("Resources")
            .AppendASCII("AegisAccessCore")
            .AppendASCII("core-manifest.json");
    EXPECT_EQ(LaunchAccessInternalTestCoreMac(
                  alpha_identity, alias_manifest, alpha_binding,
                  base::TimeTicks::Now() + base::Seconds(5), state.directory,
                  state.process, state.child, state.lease,
                  state.listener_channel),
              Status::kInvalidManifest);
  }
}

TEST(AccessInternalTestCoreMacTest,
     BundledFrameworkHelperLaunchesInPlaceInAlphaWithoutTempCopy) {
  const auto executable = base::CommandLine::ForCurrentProcess()->GetSwitchValuePath(
      "aegis-owned-core-test-binary");
  if (executable.empty()) GTEST_SKIP() << "Explicit isolated core binary required for integration";
  const auto bytes = base::ReadFileToBytes(executable);
  ASSERT_TRUE(bytes);
  const auto pin = base::HexEncodeLower(crypto::hash::Sha256(*bytes));
  base::ScopedTempDir bundle;
  ASSERT_TRUE(bundle.CreateUniqueTempDir());
  const base::FilePath version_dir = bundle.GetPath()
                                         .AppendASCII("Aegis Browser Framework.framework")
                                         .AppendASCII("Versions")
                                         .AppendASCII("158.0.8127.89");
  const base::FilePath helper_path = version_dir.AppendASCII("Helpers").AppendASCII("xray");
  const base::FilePath manifest_path = version_dir.AppendASCII("Resources")
                                           .AppendASCII("AegisAccessCore")
                                           .AppendASCII("core-manifest.json");
  ASSERT_TRUE(base::CreateDirectory(helper_path.DirName()));
  ASSERT_TRUE(base::CreateDirectory(manifest_path.DirName()));
  ASSERT_TRUE(base::CopyFile(executable, helper_path));
  ASSERT_TRUE(base::SetPosixFilePermissions(helper_path, 0755));
  auto manifest = base::DictValue()
      .Set("schemaVersion", 2)
      .Set("binaryRelativePath", "Helpers/xray")
      .Set("binarySha256", pin)
      .Set("sourceArtifactSha256", pin)
      .Set("exclusiveLoopbackTcp", true)
      .Set("systemAllocatedTcpPort", true)
      .Set("parentHeldListenerLease", true)
      .Set("parentExitWatch", true)
      .Set("localHttpNoAuth", true)
      .Set("localSocks5NoAuth", true);
  std::string encoded;
  ASSERT_TRUE(base::JSONWriter::Write(manifest, &encoded));
  ASSERT_TRUE(base::WriteFile(manifest_path, encoded));

  auto binding = Binding();
  binding.channel = "alpha";
  AccessTestNodeVaultMac vault("alpha", binding.vault_scope_hash);
  auto node = *aegis_access::ParseAccessTestNodeShare(aegis_access::test::kSyntheticTestNodeShare).node;
  node.public_key = std::string(43, 'A');
  node.short_id.clear();
  node.advertises_x25519_mlkem768 = true;
  const auto staged_node = vault.Stage(Id(), node);
  ASSERT_TRUE(staged_node.reference);
  binding.reference = *staged_node.reference;

  OwnedLaunch state;
  state.lease = AccessTestNodeVaultMac::ReserveRuntimeReference(
      binding.channel, binding.vault_scope_hash, binding.reference);
  ASSERT_TRUE(state.lease);
  EXPECT_EQ(LaunchAccessInternalTestCoreMac(
                Identity(aegis_access::AccessProductChannel::kAlpha),
                manifest_path, binding,
                base::TimeTicks::Now() + base::Seconds(5), state.directory,
                state.process, state.child, state.lease, state.listener_channel),
            Status::kLaunched);
  ASSERT_TRUE(state.child);
  EXPECT_FALSE(base::PathExists(state.directory.GetPath().AppendASCII("xray")));
  EXPECT_EQ(base::MakeAbsoluteFilePath(
                base::GetProcessExecutablePath(state.child->pid())),
            base::MakeAbsoluteFilePath(helper_path));
}
}  // namespace
}  // namespace aegis::access
