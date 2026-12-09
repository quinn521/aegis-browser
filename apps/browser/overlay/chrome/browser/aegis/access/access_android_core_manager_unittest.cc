// Copyright 2026 GCSA
#include "chrome/browser/aegis/access/access_android_core_manager.h"

#include <cstdint>
#include <string>
#include <vector>

#include "base/functional/bind.h"
#include "base/no_destructor.h"
#include "base/synchronization/lock.h"
#include "base/test/task_environment.h"
#include "base/test/test_future.h"
#include "chrome/browser/aegis/access/access_build_channel.h"
#include "testing/gtest/include/gtest/gtest.h"

namespace aegis::access {
namespace {

struct FakeCoreState {
  base::Lock lock;
  std::vector<std::string> events GUARDED_BY(lock);
  uint64_t next_id GUARDED_BY(lock) = 100;
  uint64_t active_id GUARDED_BY(lock) = 0;
  bool running GUARDED_BY(lock) = false;
  bool prepare_loopback_ok GUARDED_BY(lock) = true;
  bool activate_ok GUARDED_BY(lock) = true;
  uint16_t bound_port GUARDED_BY(lock) = 45678;
  uint32_t last_lease_ms GUARDED_BY(lock) = 0;
  std::string last_user GUARDED_BY(lock);
  std::string last_pass GUARDED_BY(lock);
  bool port_held GUARDED_BY(lock) = false;

  void Reset() {
    base::AutoLock guard(lock);
    events.clear();
    active_id = 0;
    running = false;
    prepare_loopback_ok = true;
    activate_ok = true;
    bound_port = 45678;
    last_lease_ms = 0;
    last_user.clear();
    last_pass.clear();
    port_held = false;
  }
};

FakeCoreState& State() {
  static base::NoDestructor<FakeCoreState> state;
  return *state;
}

uint64_t FakeCreate() {
  base::AutoLock guard(State().lock);
  State().events.push_back("create");
  State().active_id = ++State().next_id;
  return State().active_id;
}

int FakeStart(uint64_t id, const char* config, int size) {
  base::AutoLock guard(State().lock);
  State().events.push_back("start");
  if (id != State().active_id || !config || size <= 0) {
    return -1;
  }
  State().running = true;
  return 0;
}

int FakeIsRunning(uint64_t id) {
  base::AutoLock guard(State().lock);
  return (id == State().active_id && State().running) ? 1 : 0;
}

int64_t FakeDial(uint64_t, const char*, int, uint16_t) {
  return 1;
}
int FakeRead(uint64_t, int64_t, char*, int) {
  return 0;
}
int FakeWrite(uint64_t, int64_t, const char*, int) {
  return 0;
}
int FakeCloseStream(uint64_t, int64_t) {
  return 0;
}

int FakePrepareAuthenticatedHTTPLoopback(uint64_t id,
                                           uint16_t requested_port,
                                           const char* username,
                                           int username_length,
                                           const char* password,
                                           int password_length) {
  base::AutoLock guard(State().lock);
  State().events.push_back("prepare_loopback");
  if (id != State().active_id || requested_port != 0 ||
      !State().prepare_loopback_ok || !username || !password ||
      username_length <= 0 || password_length <= 0) {
    return -3;
  }
  State().last_user.assign(username, static_cast<size_t>(username_length));
  State().last_pass.assign(password, static_cast<size_t>(password_length));
  State().port_held = true;
  return State().bound_port;
}

int FakeActivateLoopback(uint64_t id, uint32_t remaining_milliseconds) {
  base::AutoLock guard(State().lock);
  State().events.push_back("activate_loopback");
  if (id != State().active_id || !State().activate_ok ||
      remaining_milliseconds == 0) {
    return -2;
  }
  State().last_lease_ms = remaining_milliseconds;
  return 0;
}

int FakeRevokeLoopback(uint64_t id) {
  base::AutoLock guard(State().lock);
  State().events.push_back("revoke_loopback");
  if (id != State().active_id) {
    return -2;
  }
  State().last_user.clear();
  State().last_pass.clear();
  // Bound port stays held until FakeDestroy.
  return 0;
}

int FakeDestroy(uint64_t id) {
  base::AutoLock guard(State().lock);
  State().events.push_back("destroy");
  if (id == State().active_id) {
    State().running = false;
    State().port_held = false;
    State().active_id = 0;
  }
  return 0;
}

constexpr AegisAndroidCoreApi kFakeApi = {
    .create = &FakeCreate,
    .start = &FakeStart,
    .is_running = &FakeIsRunning,
    .dial = &FakeDial,
    .read = &FakeRead,
    .write = &FakeWrite,
    .close_stream = &FakeCloseStream,
    .prepare_authenticated_http_loopback =
        &FakePrepareAuthenticatedHTTPLoopback,
    .activate_loopback = &FakeActivateLoopback,
    .revoke_loopback = &FakeRevokeLoopback,
    .destroy = &FakeDestroy,
};

class AccessAndroidCoreManagerTest : public testing::Test {
 protected:
  void SetUp() override {
    if (!CanUseAccountAccelerationForCurrentBuild()) {
      GTEST_SKIP() << "Account acceleration is disabled on Release/Stable.";
    }
    State().Reset();
  }

  base::test::TaskEnvironment task_environment_;
};

TEST_F(AccessAndroidCoreManagerTest,
       FourStageSequenceHoldsPortThroughRevokeUntilDestroy) {
  ScopedAndroidCoreApiForTesting scoped_api(&kFakeApi);
  AccessAndroidCoreManager manager(R"({"outbounds":[{"protocol":"vless"}]})");
  manager.SetUpstreamProbeForTesting(
      base::BindRepeating([](const AegisAndroidCoreApi&, uint64_t) {
        return true;
      }));
  manager.SetLoopbackProbeForTesting(
      base::BindRepeating([](uint16_t port, const net::AuthCredentials&) {
        return port == 45678;
      }));

  base::test::TestFuture<AccessAndroidLoopbackReady> prepared;
  manager.Prepare(prepared.GetCallback());
  const auto ready = prepared.Get();
  ASSERT_TRUE(ready.ready);
  EXPECT_EQ(ready.port, 45678u);
  ASSERT_TRUE(ready.local_credentials.has_value());

  {
    base::AutoLock guard(State().lock);
    EXPECT_EQ(State().events,
              (std::vector<std::string>{"create", "start", "prepare_loopback"}));
    EXPECT_TRUE(State().port_held);
  }

  base::test::TestFuture<bool> activated;
  manager.Activate(base::Minutes(5), activated.GetCallback());
  EXPECT_TRUE(activated.Get());

  base::test::TestFuture<AccessAndroidLoopbackReady> verified;
  manager.Verify(verified.GetCallback());
  EXPECT_TRUE(verified.Get().ready);

  base::test::TestFuture<AccessAndroidLoopbackReady> verified_again;
  manager.Verify(verified_again.GetCallback());
  EXPECT_TRUE(verified_again.Get().ready);

  base::test::TestFuture<void> revoked;
  manager.RevokeForwarding(revoked.GetCallback());
  EXPECT_TRUE(revoked.Wait());
  {
    base::AutoLock guard(State().lock);
    EXPECT_TRUE(State().port_held);
    EXPECT_TRUE(State().last_user.empty());
    EXPECT_EQ(State().events,
              (std::vector<std::string>{"create", "start", "prepare_loopback",
                                        "activate_loopback", "revoke_loopback"}));
  }

  base::test::TestFuture<void> stopped;
  manager.Stop(stopped.GetCallback());
  EXPECT_TRUE(stopped.Wait());
  {
    base::AutoLock guard(State().lock);
    EXPECT_FALSE(State().port_held);
    EXPECT_EQ(State().events.back(), "destroy");
  }
}

TEST_F(AccessAndroidCoreManagerTest,
       UpstreamFailureDestroysCoreBeforeExposingLoopback) {
  ScopedAndroidCoreApiForTesting scoped_api(&kFakeApi);
  AccessAndroidCoreManager manager(R"({"outbounds":[{"protocol":"vless"}]})");
  manager.SetUpstreamProbeForTesting(
      base::BindRepeating([](const AegisAndroidCoreApi&, uint64_t) {
        return false;
      }));

  base::test::TestFuture<AccessAndroidLoopbackReady> prepared;
  manager.Prepare(prepared.GetCallback());
  EXPECT_FALSE(prepared.Get().ready);
  base::AutoLock guard(State().lock);
  EXPECT_FALSE(State().port_held);
  EXPECT_EQ(State().events, (std::vector<std::string>{
                                "create", "start", "prepare_loopback",
                                "revoke_loopback", "destroy"}));
}

TEST_F(AccessAndroidCoreManagerTest,
       UnexpectedCoreExitRevokesCredentialsWhileHoldingPortUntilStop) {
  ScopedAndroidCoreApiForTesting scoped_api(&kFakeApi);
  AccessAndroidCoreManager manager(R"({"outbounds":[{"protocol":"vless"}]})");
  manager.SetUpstreamProbeForTesting(
      base::BindRepeating([](const AegisAndroidCoreApi&, uint64_t) {
        return true;
      }));

  base::test::TestFuture<std::string> stopped_notification;
  manager.SetStoppedCallback(stopped_notification.GetRepeatingCallback());

  base::test::TestFuture<AccessAndroidLoopbackReady> prepared;
  manager.Prepare(prepared.GetCallback());
  const auto ready = prepared.Get();
  ASSERT_TRUE(ready.ready);

  base::test::TestFuture<bool> activated;
  manager.Activate(base::Minutes(5), activated.GetCallback());
  EXPECT_TRUE(activated.Get());

  // Simulate unexpected Xray core exit while NetworkService still holds the
  // loopback route: CheckCoreRunning() must revoke credentials immediately
  // while retaining the bound 127.0.0.1:<port> socket until Stop() runs.
  {
    base::AutoLock guard(State().lock);
    State().running = false;
  }

  EXPECT_EQ(stopped_notification.Get(), ready.registration_id);
  {
    base::AutoLock guard(State().lock);
    EXPECT_TRUE(State().port_held);
    EXPECT_TRUE(State().last_user.empty());
    EXPECT_TRUE(State().last_pass.empty());
    EXPECT_EQ(State().events.back(), "revoke_loopback");
  }

  base::test::TestFuture<void> stopped;
  manager.Stop(stopped.GetCallback());
  EXPECT_TRUE(stopped.Wait());
  {
    base::AutoLock guard(State().lock);
    EXPECT_FALSE(State().port_held);
    EXPECT_EQ(State().events.back(), "destroy");
  }
}

}  // namespace
}  // namespace aegis::access
